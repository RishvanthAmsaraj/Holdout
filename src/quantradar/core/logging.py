"""Logging setup: one root handler on stderr, chatty HTTP loggers quieted, and secrets redacted.

``SecretStr`` keeps secrets out of ``repr``, but a secret can still reach a log record inside a URL
(Telegram puts the bot token in the path, Discord/Slack webhooks are secret URLs). So httpx/httpcore are
capped at WARNING (they log every request URL at INFO), and a redaction filter on the handler masks every
configured secret value, every environment variable whose NAME looks secret (``*_KEY``, ``*_SECRET``,
``*_TOKEN``, ``*_PASSWORD``...: so broker credentials such as ``ALPACA_LIVE_SECRET_KEY`` are masked even
though they are not Settings fields), and well-known credential shapes (URL paths, query keys, header
dicts) in each formatted record. A secret that is a URL also masks every URL on its host however the host is
spelled (case, a trailing dot, an internationalised domain in Unicode or in punycode under either IDNA 2008, as
httpx writes it, or IDNA 2003, as Python's codec does: ``ß`` and ``ς`` differ between them). When the secret is
a bare origin, or its host carries a token-like label (an endpoint id such as ``eo2xmpbkdk1q3a4.m.pipedream.net``),
the host is the secret: every URL on it is masked whole and the host is masked wherever it appears, in any of
those spellings (R6-09, R7-12, Phase 2 R5-01).
"""

from __future__ import annotations

import logging
import os
import re
import sys
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, SecretStr

_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
QUIET_LOGGERS = ("httpx", "httpcore", "urllib3", "asyncio")
MASK = "[REDACTED]"

_CRED_NAMES = (
    r"authorization|proxy-authorization|x-api-key|api[_-]?key|apca-api-key-id|apca-api-secret-key|"
    r"api[_-]?secret|access[_-]?key|client[_-]?secret|secret[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"id[_-]?token|token|secret|password|passwd|passphrase|signature|auth|credentials?"
)
URL_SECRET_PATTERNS = (
    re.compile(r"(api\.telegram\.org/bot)[^/\s]+"),
    re.compile(r"(discord(?:app)?\.com/api/webhooks/\d+/)[A-Za-z0-9_\-]+"),
    re.compile(r"(hooks\.slack\.com/services/)[A-Za-z0-9/_\-]+"),
    re.compile(rf"((?:[?&](?:{_CRED_NAMES}|key)=))[^&\s'\"]+", re.I),  # query strings
    re.compile(r"(://[^/\s:@]+:)[^@\s/]+(@)"),  # user:password@host
    # an explicit auth scheme always carries a credential: "Authorization": "Bearer v", token v
    re.compile(
        rf"((?<![A-Za-z0-9_])['\"]?(?:{_CRED_NAMES})['\"]?\s*[:=]\s*['\"]?(?:bearer|basic|token)\s+)"
        r"[^'\"\s,;&}\]]+",
        re.I,
    ),
)
# headers and dict/JSON shapes without a scheme ('X-MBX-APIKEY': 'v', client_secret=v, password: v): masked
# only when the value looks like a credential, so "auth: ok" or "signature: verified" stay readable.
KV_SECRET_PATTERN = re.compile(
    rf"((?<![A-Za-z0-9_])['\"]?(?:{_CRED_NAMES})['\"]?\s*[:=]\s*['\"]?)([^'\"\s,;&{{}}\[\]]+)", re.I
)
# Names that only ever hold a credential: their value is masked whatever it looks like, quoted values in full
# (a multi-word passphrase) and unquoted ones up to the end of the field (R4-05).
_STRONG_NAMES = (
    r"password|passwd|passphrase|pwd|client[_-]?secret|secret[_-]?key|private[_-]?key|api[_-]?key|apikey|"
    r"api[_-]?secret|access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|bearer[_-]?token|"
    r"credentials?"
)
# An unquoted value runs to the end of the field: a comma ends it only when the next field (`, name=`) follows,
# so `password=abc,defghij` is masked whole (R5-05). `_json`/`_b64` suffixes still name a credential.
STRONG_SECRET_PATTERN = re.compile(
    rf"((?<![A-Za-z0-9_])['\"]?(?:[A-Za-z0-9]+[_-]+)*(?:{_STRONG_NAMES})(?:[_-](?:json|b64|base64))?['\"]?\s*[:=]\s*)"
    r"(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|(?:[^,;}\]\r\n]|,(?!\s*['\"]?[A-Za-z_][\w.-]*['\"]?\s*[:=]))+)",
    re.I,
)
_SECRET_ENV_NAME = re.compile(r"(?:KEY|SECRET|TOKEN|PASSWORD|PASSWD|PASSPHRASE|CREDENTIALS?)$", re.I)
_NOT_SECRET_ENV = re.compile(r"^GIT_CONFIG_(?:KEY|VALUE)_\d+$|^GIT_CONFIG_COUNT$")


_URL = re.compile(r"https?://[^\s'\"<>]+", re.I)


def _idna2008(host: str) -> str | None:
    try:
        import idna  # httpx's own encoder (a dependency of httpx)

        return str(idna.encode(host, uts46=True).decode("ascii")).lower()
    except Exception:  # not installed, or not a valid IDNA 2008 name
        return None


def _idna2003(host: str) -> str | None:
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None


def _unicode(host: str) -> str | None:
    try:
        import idna

        return str(idna.decode(host)).lower()
    except Exception:
        try:
            return host.encode("ascii").decode("idna").lower()
        except UnicodeError:
            return None


def host_forms(host: str | None) -> set[str]:
    """Every spelling of ``host`` a client or a person may write: lower case without a trailing dot, in Unicode
    and in punycode under IDNA 2008 (httpx) and IDNA 2003 (Python's codec), which differ for ``ß`` and ``ς``."""
    base = (host or "").strip().rstrip(".").lower()
    if not base:
        return set()
    forms = {base}
    for form in (_idna2008(base), _idna2003(base)):
        if form:
            forms.add(form)
    for form in list(forms):
        if (uni := _unicode(form)) is not None:
            forms.add(uni)
            if (enc := _idna2008(uni)) is not None:
                forms.add(enc)
    return forms


def normal_host(url: str) -> str | None:
    """A URL's host the way httpx writes it: IDNA 2008 punycode (Python's IDNA 2003 codec when that fails), lower
    case, no trailing dot. A secret URL on an internationalised domain is reported in that form (R4-04, R5-01)."""
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    host = (host or "").rstrip(".").lower()
    if not host:
        return None
    return _idna2008(host) or _idna2003(host) or host


_TOKEN_LABEL = re.compile(r"^(?=[a-z0-9-]*\d)(?=[a-z0-9-]*[a-z])[a-z0-9-]{12,}$|^[a-z0-9-]{24,}$")


def token_host(host: str) -> bool:
    """A host with a label that looks like a token (12+ characters mixing letters and digits, or 24+): an
    endpoint id, so the host itself is a secret."""
    labels = [label for label in host.lower().split(".") if label and not label.startswith("xn--")]
    return any(_TOKEN_LABEL.match(label) for label in labels[:-1])


def secret_url_hosts(urls: Iterable[str]) -> tuple[set[str], set[str]]:
    """``(hosts, origin_hosts)`` for secret URLs, every spelling included: on ``hosts`` a URL keeps its host and
    loses its path and query; on ``origin_hosts`` (a bare origin, or a host with a token-like label) the host is
    the secret and is masked everywhere."""
    hosts: set[str] = set()
    origins: set[str] = set()
    for url in urls:
        try:
            raw = urlsplit(url).hostname
        except ValueError:
            continue
        forms = host_forms(raw)
        if not forms:
            continue
        if is_origin(url) or any(token_host(f) for f in forms):
            origins |= forms
        else:
            hosts |= forms
    return hosts, origins


_TRAILING = ").,;:!?]}'\""


def is_origin(url: str) -> bool:
    """A URL that is only a scheme and a host (``https://abc123.m.pipedream.net``): then the host is the secret."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return bool(parts.hostname) and parts.path in ("", "/") and not parts.query and not parts.fragment


def mask_urls_on(text: str, hosts: set[str], origin_hosts: set[str] | frozenset[str] = frozenset()) -> str:
    """Every URL in ``text`` whose host (normalised) is one of ``hosts`` reduced to its host (the path and query
    of a secret URL can carry its token); one on ``origin_hosts`` (a secret that is a bare origin, whose host is
    the token) masked whole, and that host masked wherever it appears, in any case (R6-09). Punctuation after a
    URL (``),`` in prose) stays in the text."""
    if not hosts and not origin_hosts:
        return text

    def one(m: re.Match[str]) -> str:
        url = m.group(0)
        stripped = url.rstrip(_TRAILING)
        try:
            forms = host_forms(urlsplit(stripped).hostname)
        except ValueError:
            return url
        if forms & origin_hosts:
            return f"https://{MASK}" + url[len(stripped) :]
        if forms & hosts:
            return f"https://{normal_host(stripped)}/{MASK}" + url[len(stripped) :]
        return url

    text = _URL.sub(one, text)
    for host in sorted(origin_hosts, key=len, reverse=True):  # longest first: one spelling may contain another
        text = re.sub(re.escape(host), MASK, text, flags=re.I)
    return text


def _mask_value(value: str) -> str:
    if MASK in value:
        return value
    quote = value[:1] if value[:1] in "\"'" and value[-1:] == value[:1] and len(value) >= 2 else ""
    trail = value[len(value.rstrip()) :]
    return f"{quote}{MASK}{quote}{trail}" if quote else MASK + trail


def looks_like_credential(value: str) -> bool:
    """At least 8 characters and not a plain word: a digit or symbol in it, mixed case, or 16+ characters."""
    if len(value) < 8:
        return False
    if len(value) >= 16:
        return True
    return any(not c.isalpha() for c in value) or (value.lower() != value and value.upper() != value)


def env_secret_values(environ: Mapping[str, str] | None = None) -> list[str]:
    """Values of environment variables whose names look like credentials (``ALPACA_LIVE_SECRET_KEY``...)."""
    env = os.environ if environ is None else environ
    return [v for k, v in env.items() if _SECRET_ENV_NAME.search(k) and not _NOT_SECRET_ENV.match(k) and len(v) >= 6]


def secret_values(obj: Any) -> list[str]:
    """Every SecretStr value inside a (nested) pydantic model."""
    found: list[str] = []
    if isinstance(obj, SecretStr):
        value = obj.get_secret_value()
        if value:
            found.append(value)
    elif isinstance(obj, BaseModel):
        for name in type(obj).model_fields:
            found += secret_values(getattr(obj, name))
    elif isinstance(obj, dict):
        for v in obj.values():
            found += secret_values(v)
    elif isinstance(obj, list | tuple):
        for v in obj:
            found += secret_values(v)
    return found


class RedactingFilter(logging.Filter):
    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self.secrets: set[str] = set()
        self.secret_hosts: set[str] = set()  # hosts of secret URLs: any URL on them is masked, however spelled
        self.origin_hosts: set[str] = set()  # hosts that are secrets themselves (a bare-origin secret URL)
        self.add(secrets)

    def add(self, secrets: Iterable[str]) -> None:
        for s in secrets:
            if s and len(s) >= 6:
                self.secrets.add(s)
                if s.lower().startswith(("http://", "https://")):
                    hosts, origins = secret_url_hosts([s])
                    self.secret_hosts |= hosts
                    self.origin_hosts |= origins

    def redact(self, text: str) -> str:
        for secret in sorted(self.secrets, key=len, reverse=True):
            text = text.replace(secret, MASK)
        text = mask_urls_on(text, self.secret_hosts, self.origin_hosts)
        for rx in URL_SECRET_PATTERNS:
            text = rx.sub(lambda m: m.group(1) + MASK + (m.group(2) if m.lastindex and m.lastindex >= 2 else ""), text)
        text = STRONG_SECRET_PATTERN.sub(lambda m: m.group(1) + _mask_value(m.group(2)), text)
        return KV_SECRET_PATTERN.sub(
            lambda m: m.group(1) + (MASK if looks_like_credential(m.group(2)) and m.group(2) != MASK else m.group(2)),
            text,
        )

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        clean = self.redact(message)
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = self.redact(record.exc_text)
        record.msg, record.args = clean, ()
        return True


_FILTER = RedactingFilter()


def configure_logging(
    level: str | int = "INFO", *, secrets: Iterable[str] = (), env_secrets: bool = True
) -> RedactingFilter:
    """Install the stderr handler once; ``secrets`` (e.g. ``secret_values(settings)``) and, by default, every
    secret-looking environment variable's value are masked everywhere."""
    _FILTER.add(secrets)
    if env_secrets:
        _FILTER.add(env_secret_values())
    root = logging.getLogger()
    if not any(getattr(h, "_quantradar", False) for h in root.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter(_FORMAT))
        handler.addFilter(_FILTER)
        handler._quantradar = True  # type: ignore[attr-defined]
        root.addHandler(handler)
    root.setLevel(level)
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(max(logging.WARNING, logging.getLogger(name).level))
    return _FILTER


def redact(text: str) -> str:
    """Mask credentials in ``text`` the way log lines are masked (known secret values, bearer tokens, URL
    userinfo, credential-looking key/value pairs): for anything written somewhere durable, such as the audit
    vault, which the log filter never sees."""
    return _FILTER.redact(text)
