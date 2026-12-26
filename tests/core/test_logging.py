"""R1-09: secrets must not reach logs, neither as configured values nor inside request URLs."""

import io
import logging

from quantradar.core.config import load_settings
from quantradar.core.logging import RedactingFilter, configure_logging, secret_values


def _capture(filt: RedactingFilter) -> tuple[logging.Logger, io.StringIO]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(filt)
    logger = logging.getLogger("qr.test.redaction")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    return logger, stream


def test_configured_secrets_and_secret_urls_are_masked(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    bot = "1234567890:" + "A" * 35
    monkeypatch.setenv("QR_RADAR__SINKS__TELEGRAM_BOT_TOKEN", bot)
    monkeypatch.setenv("QR_RADAR__LLM__API_KEY", "sk-live-" + "Q" * 30)
    settings = load_settings()
    logger, stream = _capture(RedactingFilter(secret_values(settings)))
    logger.info("HTTP Request: POST https://api.telegram.org/bot%s/sendMessage", bot)
    logger.info("key=%s", "sk-live-" + "Q" * 30)
    logger.info("POST https://discord.com/api/webhooks/123456789012345678/%s", "w" * 40)
    logger.info("GET https://x.test/v1?api_key=%s&q=1", "z" * 20)
    try:
        raise RuntimeError(f"failed with token {bot}")
    except RuntimeError:
        logger.exception("boom")
    out = stream.getvalue()
    assert bot not in out and "Q" * 30 not in out and "w" * 40 not in out and "z" * 20 not in out
    assert out.count("[REDACTED]") >= 5


def test_http_client_loggers_are_quiet() -> None:
    configure_logging("DEBUG")
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
    assert logging.getLogger("httpcore").getEffectiveLevel() >= logging.WARNING


def test_header_dicts_query_keys_and_env_credentials_are_masked(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """R2-20: header dicts, client_secret= and broker credentials that are not Settings fields."""
    from quantradar.core.logging import RedactingFilter, env_secret_values

    monkeypatch.setenv("ALPACA_LIVE_SECRET_KEY", "alpaca-live-secret-value-123")
    f = RedactingFilter(env_secret_values())
    text = f.redact(
        "headers={'x-api-key': 'k-123456789', 'Authorization': 'Bearer tok-abcdef123'} "  # pragma: allowlist secret
        "url=https://h/x?client_secret=cs-987654321&page=2 password: hunter2xyz "  # pragma: allowlist secret
        "using alpaca-live-secret-value-123"
    )
    for leaked in ("k-123456789", "tok-abcdef123", "cs-987654321", "hunter2xyz", "alpaca-live-secret-value-123"):
        assert leaked not in text, (leaked, text)
    assert "page=2" in text and "max_tokens: 800" in f.redact("max_tokens: 800")


def test_ordinary_words_stay_readable_and_exchange_headers_are_masked() -> None:
    """R3-09: values are masked only when they look like credentials; dash-prefixed exchange headers count."""
    from quantradar.core.logging import RedactingFilter, env_secret_values

    f = RedactingFilter()
    for plain in (
        "auth: ok",
        "signature: verified for order 42",
        "secret: rotated 2 keys",
        '{"auth": {"type": "oauth", "scopes": 2}}',
        "token=abc",
    ):
        assert f.redact(plain) == plain, plain
    leaky = (
        "{'OK-ACCESS-PASSPHRASE': 'hunter2hunter2', 'OK-ACCESS-KEY': 'ok-0f3c9a71', "  # pragma: allowlist secret
        "'KC-API-KEY': 'kc6Bd0e3a9', 'KC-API-SECRET': 'kcSecret77x'} "  # pragma: allowlist secret
        "headers={'X-MBX-APIKEY': 'mbxKey9876543'} "  # pragma: allowlist secret
        "apiSecret=AbCdEfGh12 password: correcthorsebatterystaple"  # pragma: allowlist secret
    )
    out = f.redact(leaky)
    for value in (
        "hunter2hunter2",
        "ok-0f3c9a71",
        "kc6Bd0e3a9",
        "kcSecret77x",
        "mbxKey9876543",
        "AbCdEfGh12",
        "correcthorsebatterystaple",
    ):
        assert value not in out, (value, out)
    env = {
        "GIT_CONFIG_KEY_0": "http.sslCAInfo",
        "GIT_CONFIG_COUNT": "1",
        "MY_SERVICE_TOKEN": "svc-token-abc123",  # pragma: allowlist secret
        "PRIMARY_KEY_ID": "public-id-123",
    }
    assert env_secret_values(env) == ["svc-token-abc123"]


def test_short_and_multi_word_passwords_are_masked() -> None:
    """R4-05: credential-only names are masked whatever their value looks like."""
    from quantradar.core.logging import RedactingFilter

    f = RedactingFilter()
    cases = {
        "password: hunter2": "hunter2",  # pragma: allowlist secret
        'login(password="correct horse battery", user="ann")': "correct horse battery",  # pragma: allowlist secret
        "DB_PASSWORD=abc12 next=1": "abc12",  # pragma: allowlist secret
        "{'api_key': 'k1'}": "k1",  # pragma: allowlist secret
        "passphrase = open sesame": "open sesame",  # pragma: allowlist secret
        # R5-05
        '{"credentials": "Zq8vT2mN4kLp7XwR1s"}': "Zq8vT2mN4kLp7XwR1s",  # pragma: allowlist secret
        "credential=Zq8vT2mN4kLp7XwR": "Zq8vT2mN4kLp7XwR",  # pragma: allowlist secret
        "GOOGLE_APPLICATION_CREDENTIALS_JSON=Zq8vT2mN4kLp7XwR": "Zq8vT2mN4kLp7XwR",  # pragma: allowlist secret
        "password=abc,defghij next=1": "defghij",  # pragma: allowlist secret
    }
    for line, secret in cases.items():
        out = f.redact(line)
        assert secret not in out and "[REDACTED]" in out, (line, out)
    assert f.redact('login(password="x y", user="ann")').endswith('user="ann")')  # only the value goes
    assert f.redact("password=abc, user=ann").endswith("user=ann")  # a comma before the next field ends it
    assert f.redact("auth: ok") == "auth: ok" and f.redact("secret: rotated 2 keys") == "secret: rotated 2 keys"


# ---------------------------------------------------------------------- host-normalised URL masking (R4-04, R6-09)
def test_normal_host_writes_hosts_the_way_an_http_client_does() -> None:
    from quantradar.core.logging import normal_host

    assert normal_host("https://bücher.example./u/T/rss") == "xn--bcher-kva.example"
    assert normal_host("https://XN--BCHER-KVA.Example:443/x") == "xn--bcher-kva.example"
    assert normal_host("not a url") is None


def test_every_spelling_of_a_secret_feed_url_is_masked_and_punctuation_survives() -> None:
    from quantradar.core.logging import RedactingFilter

    feed = "https://bücher.example./u/TOKENfeed777/rss"
    f = RedactingFilter([feed])
    for spelling in (
        "https://xn--bcher-kva.example/u/TOKENfeed777/rss",
        "https://XN--BCHER-KVA.example:443/u/TOKENfeed777/rss",
        "https://bücher.example/u/TOKENfeed777/other",
    ):
        assert "TOKENfeed777" not in f.redact(f"GET {spelling} 404")
    out = f.redact("redirect (https://xn--bcher-kva.example/u/TOKENfeed777/rss2), retrying")
    assert out.endswith("), retrying") and "TOKENfeed777" not in out


def test_a_bare_origin_secret_masks_its_host_in_any_case() -> None:
    from quantradar.core.logging import RedactingFilter

    f = RedactingFilter(["https://EndPointId42.m.pipedream.net"])
    out = f.redact("POST https://endpointid42.m.pipedream.net/ failed; endpointid42.m.pipedream.net unreachable")
    assert "endpointid42" not in out.lower()


def test_idna_2008_hosts_are_masked_as_httpx_writes_them() -> None:
    """Phase 2 R5-01: httpx writes `ß` and `ς` hosts in IDNA 2008, Python's codec in IDNA 2003; a secret feed on
    such a host is masked in both spellings and in Unicode."""
    import httpx

    from quantradar.core.logging import RedactingFilter, normal_host

    for host in ("straße.example", "ςxample.org", "BÜCHER.example"):
        secret = f"https://{host}/feed/abc123"
        f = RedactingFilter([secret])
        assert normal_host(secret) == httpx.URL(secret).raw_host.decode()
        for seen in (f"https://{httpx.URL(secret).raw_host.decode()}/feed/abc123", f"https://{host.lower()}/x?t=1"):
            out = f.redact(f"GET {seen} failed")
            assert "abc123" not in out and "t=1" not in out and "[REDACTED]" in out, (host, out)


def test_a_host_with_a_token_label_is_a_secret_wherever_it_appears() -> None:
    """R7-12: an endpoint-id host is the secret even when the URL has a path: masked whole, in any case, and as a
    bare mention; an internationalised origin is masked in Unicode prose too."""
    from quantradar.core.logging import RedactingFilter

    f = RedactingFilter(["https://eo2xmpbkdk1q3a4.m.pipedream.net/hook"])
    for text in (
        "POST HTTPS://EO2XMPBKDK1Q3A4.M.PIPEDREAM.NET/Hook failed",
        "could not resolve eo2xmpbkdk1q3a4.m.pipedream.net, retrying",
    ):
        out = f.redact(text)
        assert "eo2xmpbkdk1q3a4" not in out.lower() and "[REDACTED]" in out, out
    g = RedactingFilter(["https://bücher.example"])
    out = g.redact("the feed bücher.example and xn--bcher-kva.example are down")
    assert "bücher" not in out and "xn--bcher" not in out, out
    plain = RedactingFilter(["https://hooks.slack.com/services/T000/B000/XXXX"])
    out = plain.redact("POST https://HOOKS.SLACK.COM/services/T000/B000/XXXX")  # not the exact string
    assert "hooks.slack.com" in out and "XXXX" not in out  # an ordinary host stays readable
