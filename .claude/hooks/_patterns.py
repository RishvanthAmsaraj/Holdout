"""Shared secret-detection patterns (stdlib only). Used by guard_write.py and scripts/scan_secrets.py."""

import re

CREDENTIAL_PATTERNS = {
    "aws_access_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "openai_key": re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{32,}"),
    "anthropic_key": re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}"),
    "google_api_key": re.compile(r"\bAIza[0-9A-Za-z_\-]{35}"),
    "github_token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}"),
    "github_pat": re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}"),
    "slack_token": re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}"),
    "slack_webhook": re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_\-]{20,}"),
    "discord_webhook": re.compile(
        r"https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_\-]{20,}"
    ),
    "telegram_bot_token": re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{35}\b"),
    "private_key": re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"),
}

# NAME = value / NAME: value / "NAME": "value" where NAME contains a credential word (prefixes allowed:
# ALPACA_LIVE_SECRET_KEY, QR_RADAR__LLM__API_KEY) and value is a literal of 16+ chars (quoted or not).
ASSIGNED_SECRET = re.compile(
    r"(?i)(?:^|[^A-Za-z0-9_])([A-Za-z0-9_]*(?:api[_-]?key|secret|token|passw(?:or)?d|private[_-]?key|credential)"
    r"[A-Za-z0-9_]*)['\"]?[ \t]*[:=][ \t]*(['\"]?)([^\s'\"#,;)]{16,})"
)
_CODE_REFERENCE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+$")  # settings.radar.llm.api_key
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z_]*$")  # unquoted, digit-free name: a variable or type, not a secret
_PLACEHOLDER = re.compile(r"(?i)^(\$\{|\$[A-Za-z_]|<|%\(|\{\{)|your[-_]|example|placeholder|changeme|redacted|xxxx")
# Values that name a secret rather than hold one (quoted or not):
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9]*(_+[A-Z0-9]+)+$")  # "QR_RADAR__SINKS__WEBHOOK_SECRET"
_SNAKE_NAME = re.compile(r"^[a-z]+(_[a-z]+)+$")  # "environment_variable"
_HEADER_NAME = re.compile(r"^[A-Z][A-Za-z0-9]*(-[A-Za-z0-9]+)+$")  # "X-QuantRadar-Signature-256"
_FILE_PATH = re.compile(r"^(/|\./|\.\./|~/)[^\s]*/[^\s]*$")  # "/run/secrets/alpaca_key"
_PLAIN_URL = re.compile(r"(?i)^https?://[^\s@?#]+$")  # a URL with no userinfo and no query string

SECRET_PATH = re.compile(
    r"(?i)(^|/)(\.env(\.[^/]*)?|[^/]+\.env|\.envrc|secrets(/.*)?|[^/]+\.(p12|pfx|key)|id_(rsa|ed25519|ecdsa|dsa))$"
)
# The guardrails themselves: hooks, settings and the offline test guard are changed by a human only.
GUARDRAIL_PATH = re.compile(r"(^|/)\.claude(/|$)|(^|/)tests/_netguard\.py$")


def _assigned_secret(text):
    for m in ASSIGNED_SECRET.finditer(text):
        quote, value = m.group(2), m.group(3)
        if "(" in value or "[" in value or _CODE_REFERENCE.match(value) or _PLACEHOLDER.search(value):
            continue
        if not quote and _IDENTIFIER.match(value):
            continue
        if any(rx.match(value) for rx in (_ENV_NAME, _SNAKE_NAME, _HEADER_NAME, _FILE_PATH, _PLAIN_URL)):
            continue
        return True
    return False


def find_credentials(text):
    found = {name for name, rx in CREDENTIAL_PATTERNS.items() if rx.search(text)}
    if _assigned_secret(text):
        found.add("assigned_secret")
    return sorted(found)
