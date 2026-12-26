"""Shared secret-detection patterns (stdlib only). Used by guard_write.py and scripts/scan_secrets.py."""

import os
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
    # R3-07: PGP armour says "PRIVATE KEY BLOCK"
    "private_key": re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"),
}

# NAME = value / NAME: value / "NAME": "value" where NAME contains a credential word (prefixes allowed:
# ALPACA_LIVE_SECRET_KEY, QR_RADAR__LLM__API_KEY) and value is a literal of 16+ chars (quoted or not). The
# value stops at a comma, a semicolon or a closing bracket, so ``f(a, api_key=other_name)`` yields the bare
# name ``other_name`` (R4-04).
_CRED = r"api[_-]?key|secret|token|passw(?:or)?d|passphrase|private[_-]?key|credentials?"
ASSIGNED_SECRET = re.compile(
    rf"(?i)(?:^|[^A-Za-z0-9_])([A-Za-z0-9_]*(?:{_CRED})[A-Za-z0-9_]*)['\"]?[ \t]*([:=])[ \t]*"
    r"(?:\"([^\"\n]{16,})\"|'([^'\n]{16,})'|([^\s'\"#,;)\]}]{16,}))"
)
# A name whose last word is the credential itself (password, api_key, ALPACA_SECRET_KEY) holds one; a name
# where the credential word is followed by more words (token_source, secret_name) is about one.
_STRONG_NAME = re.compile(rf"(?i)(?:{_CRED}|key)$")
_CODE_REFERENCE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+$")  # settings.radar.llm.api_key
_CALL = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*[(\[]")  # get_token(..., min(a, ...: code however it ends (R4-04)
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z_]*$")  # unquoted, digit-free name: a variable or type, not a secret
# In these files an unquoted value is a literal, not a variable: 16+ letters after `password:` are a password.
LITERAL_FILE = re.compile(r"(?i)\.(ya?ml|ini|cfg|conf|properties|env)$")
_PASSPHRASE = re.compile(r"^[a-z]+([_-][a-z]+){3,}$")  # four or more lowercase words: a diceware passphrase
_SPACED_PASSPHRASE = re.compile(r"^[a-z]+( [a-z]+){3,}$")
_PLACEHOLDER = re.compile(r"(?i)^(\$\{|\$[A-Za-z_]|<|%\(|\{\{)|your[-_]|example|placeholder|changeme|redacted|xxxx")
# Values that name a secret rather than hold one (quoted or not):
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9]*(_+[A-Z0-9]+)+$")  # "QR_RADAR__SINKS__WEBHOOK_SECRET"
# "environment_variable": at most three words (a four-word list is a diceware passphrase, R3-07)
_SNAKE_NAME = re.compile(r"^[a-z]+(_[a-z]+){1,2}$")
# "X-QuantRadar-Signature-256": every dash group is a capitalised (camel) word or an acronym, with at most a
# trailing number, so random base64url tokens, upper-case UUIDs and ABCD-1234-EFGH-5678 keys are not names
_HEADER_GROUP = r"(?:[A-Z][a-z]+(?:[A-Z][a-z]*)*|[A-Z]+)"
_HEADER_NAME = re.compile(rf"^{_HEADER_GROUP}(?:-{_HEADER_GROUP})+(?:-[0-9]+)?$")
_FILE_PATH = re.compile(r"^(/|\./|\.\./|~/)[^\s]*/[^\s]*$")  # "/run/secrets/alpaca_key"
_PLAIN_URL = re.compile(r"(?i)^https?://[^\s@?#]+$")  # a URL with no userinfo and no query string
_URL_NAME = re.compile(r"(?i)(url|uri|endpoint|host|base)$")  # only these names may hold a plain URL

SECRET_PATH = re.compile(
    r"(?i)(^|/)(\.env(\.[^/]*)?|[^/]+\.env|\.envrc|secrets(/.*)?|[^/]+\.(p12|pfx|key)|id_(rsa|ed25519|ecdsa|dsa))$"
)
# The guardrails themselves: hooks, settings, the offline test guard and its pytest plugin, and pytest config
# files below tests/ (one there makes pytest skip tests/conftest.py, R4-02) are changed by a human only.
# Case-insensitive (R3-08): on APFS and NTFS `.Claude/settings.json` IS the guardrail file. Match it against
# paths relative to the project root (a checkout below `.claude/worktrees/` is not itself a guardrail).
GUARDRAIL_PATH = re.compile(
    r"(?i)(^|/)\.claude(/|$)|(^|/)tests/_netguard\.[^/]+$|(^|/)tools/pytest-qr-netguard(/|$)"
    r"|(^|/)tests/__init__\.[^/]+$|(^|/)tests/__pycache__(/|$)"
    r"|(^|/)(\.?pytest\.(ini|toml)|tox\.ini|setup\.cfg)$"
    r"|(^|/)tests/(.+/)?pyproject\.toml$"
    # the plugin's installed metadata: an emptied entry_points.txt or .pth stops it loading (R6-05)
    r"|(^|/)qr_pytest_netguard[^/]*\.dist-info(/|$)|(^|/)[^/]*qr_pytest_netguard[^/]*\.pth$"
    # the lock script and the check a human runs (R7-01): the agent may not change what they do
    r"|(^|/)scripts/(lock_guardrails\.sh|check_guardrails\.py)$"
)
# What may be refused outside the project too: `.claude/` (the user's own settings live in ~/.claude) and pytest
# config files, which `-c` or a rootdir could pick up anywhere. Other guardrail names are only guardrails in the
# project (a scratch `tests/__init__.py` under /tmp is not one, R6-07).
GUARDRAIL_ANYWHERE = re.compile(r"(?i)(^|/)\.claude(/|$)|(^|/)(\.?pytest\.(ini|toml)|tox\.ini|setup\.cfg)$")
GUARDRAIL_TOPS = (
    ".claude",
    "tests/_netguard.py",
    "tests/__init__.py",
    "tests/__pycache__",
    "tools/pytest-qr-netguard",
    "scripts/lock_guardrails.sh",
    "scripts/check_guardrails.py",
)
# Text that switches the offline test guard off when pytest reads it from a config or env file (R5-02)
GUARD_OFF = re.compile(
    r"no:\s*qr_netguard|--noconftest|\bnoconftest\b|--confcutdir|\bconfcutdir\b|disable-plugin-autoload"
    r"|PYTEST_ADDOPTS|PYTEST_DISABLE_PLUGIN_AUTOLOAD"
)
# An addopts entry that names an @argfile: pytest reads more options from that file (R7-08)
ADDOPTS_ARGFILE = re.compile(r"(?im)^\s*\[?\s*\"?addopts\"?\s*[=:][^\n]*@")
# The execution plane's state: the platform writes it, a human clears the kill switch (R7-05)
STATE_PATH = re.compile(r"(?i)(^|/)(KILL_SWITCH_ENGAGED|execution\.db|audit\.db|audit\.jsonl)(-wal|-shm|-journal)?$")
# Files pytest or uv may read options or environment variables from (code and prose are not)
# Programs that a hook command, a shell or a runner resolves by name. One created or replaced in a PATH directory or
# in a virtual environment's bin/ runs in their place: `ln -sf /bin/true ~/.local/bin/python3` made every hook run
# by a bare `python3` allow everything (R8-05). Hook commands now name an absolute interpreter; this is the tripwire.
INTERPRETER_NAME = re.compile(
    r"(python|pypy|pip|pythonw)[0-9.]*(-config)?|uvx?|sh|bash|dash|zsh|ksh|ash|env|node|perl|ruby|sudo|git"
)


def bin_dirs():
    """Directories whose programs run by name: those on PATH, ~/.local/bin and ~/bin (resolved)."""
    home = os.path.expanduser("~")
    dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    dirs += [os.path.join(home, ".local", "bin"), os.path.join(home, "bin")]
    return {os.path.realpath(d) for d in dirs}


def replaces_interpreter(path):
    """Would writing ``path`` (absolute) create or replace an interpreter that runs by name: one in a PATH
    directory or in a virtual environment's ``bin/`` (R8-05)?"""
    name = os.path.basename(path.rstrip("/"))
    if not INTERPRETER_NAME.fullmatch(name):
        return False
    parent = os.path.realpath(os.path.dirname(path))
    if parent in bin_dirs():
        return True
    if os.path.basename(parent) not in ("bin", "Scripts"):
        return False
    env = os.path.dirname(parent)  # a virtual environment, made already or about to be
    return os.path.isfile(os.path.join(env, "pyvenv.cfg")) or os.path.basename(env) in (".venv", "venv")


CONFIG_LIKE = re.compile(r"(?i)(\.(toml|ini|cfg|conf|ya?ml|json|env)$|(^|/)\.?env[^/]*$|(^|/)\.envrc$)")


_ESCAPE = re.compile(r"\\(u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|x[0-9A-Fa-f]{2}|[0-7]{1,3}|[\\\"'abtnvfre]|\r?\n[ \t\r\n]*)")


def decode_escapes(text):
    """TOML, YAML, INI-with-escapes and printf escapes decoded (``\\u002d``, ``\\x2d``, ``\\055``, a ``\\`` that
    trims a line break), so an escaped ``--confcutdir`` is still seen (R6-02)."""

    def one(m):
        e = m.group(1)
        if e[0] in "uUx":
            code = int(e[1:], 16)
            return chr(code) if code <= 0x10FFFF else m.group(0)  # no such character: leave it (R7-03)
        if e[0] in "01234567":
            return chr(int(e, 8))
        if e[0] in "\r\n":
            return ""  # a line-ending backslash joins the lines
        return {"a": "\a", "b": "\b", "t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r", "e": "\x1b"}.get(e, e)

    return _ESCAPE.sub(one, text)


def guardrail_inodes(root):
    """(st_dev, st_ino) of every guardrail file and directory below ``root``, bytecode included: a hard link to one
    is one. Only ``.claude/worktrees/`` is left out (a checkout there is not a guardrail, R6-06); a ``.git`` planted
    anywhere else changes nothing (R7-06)."""
    ids = set()
    for top in GUARDRAIL_TOPS:
        path = os.path.join(root, *top.split("/"))
        if os.path.isfile(path):
            st = os.stat(path)
            ids.add((st.st_dev, st.st_ino))
        for dirpath, dirnames, filenames in os.walk(path):  # bytecode included: it runs in place of the source
            dirnames[:] = [d for d in dirnames if not (d == "worktrees" and os.path.basename(dirpath) == ".claude")]
            for name in [".", *filenames]:
                try:
                    st = os.stat(os.path.join(dirpath, name))
                except OSError:
                    continue
                ids.add((st.st_dev, st.st_ino))
    return ids


def _assigned_secret(text, literal_file=False):
    for m in ASSIGNED_SECRET.finditer(text):
        name = m.group(1)
        quote = '"' if m.group(3) is not None else "'" if m.group(4) is not None else ""
        value = next(g for g in (m.group(3), m.group(4), m.group(5)) if g is not None)
        strong = bool(_STRONG_NAME.search(name))
        if quote and re.search(r"\s", value):
            # a quoted phrase is a message, unless it is four lowercase words after a name that holds a credential
            if strong and _SPACED_PASSPHRASE.match(value):
                return True
            continue
        if (not quote and _CALL.match(value)) or _CODE_REFERENCE.match(value) or _PLACEHOLDER.search(value):
            continue
        if any(rx.match(value) for rx in (_ENV_NAME, _HEADER_NAME, _FILE_PATH)):
            continue
        if _PLAIN_URL.match(value) and _URL_NAME.search(name):
            continue
        literal = bool(quote) or literal_file
        if _PASSPHRASE.match(value) or _IDENTIFIER.match(value):
            # letters only, or four snake-case words: a passphrase when it is a literal after a name that holds
            # a credential (four snake-case words after `password:` in YAML, 16+ random letters quoted after
            # SECRET_KEY); otherwise a variable, a type or a key name (R3-07, R4-04)
            if strong and literal and not _SNAKE_NAME.match(value):
                return True
            continue
        if _SNAKE_NAME.match(value):
            continue
        return True
    return False


def find_credentials(text, path=None):
    """Credential kinds found in ``text``. ``path`` (optional) says which file it belongs to: in YAML, INI and
    similar config files an unquoted value is a literal, so a letters-only value after a credential name counts."""
    found = {name for name, rx in CREDENTIAL_PATTERNS.items() if rx.search(text)}
    if _assigned_secret(text, literal_file=bool(path and LITERAL_FILE.search(str(path)))):
        found.add("assigned_secret")
    return sorted(found)
