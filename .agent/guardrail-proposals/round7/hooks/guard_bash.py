#!/usr/bin/env python3
"""PreToolUse hook for Bash: block live trading, kill-switch clearing, secret reads, environment dumps,
network-guard bypass and edits to the guardrails themselves. Exit 2 with a reason on stderr blocks the call
(Claude Code feeds it back).

The rules run on what bash would actually execute, as far as a static check can tell:
- Line continuations are joined (never after a comment: a ``\\`` ending a comment continues nothing) and each
  command is tokenised with shell quoting rules (shlex), so
  ``trade "live"``, ``l''ive`` and ``.e""nv`` are seen as ``trade live`` and ``.env``. Quoted and escaped
  ``; & | ( )`` stay inside their words; ``$(...)``, backticks and ``<(...)`` stay one (unknown) word, and their
  bodies are checked as commands of their own, as are the strings given to ``bash -c``, ``eval``, ``su -c``,
  ``script -c``, ``find -exec``, git aliases, pagers and editors (``git -c core.pager=...``, ``GIT_*`` and
  ``LESSOPEN``), and the commands inline code runs (``system``, ``subprocess``, ``child_process``, backticks,
  ``qx``, awk pipes, sed's ``e``). A shell reading commands from a pipe, a heredoc or a here-string, inline code
  that runs a computed command, and a computed program name fail closed.
- Brace expressions are expanded (``.e{n,}v`` is ``.env``; ``trade {live,}`` is ``trade live``), and literal
  variable assignments, ``$HOME``, ``$PWD`` and ``~+`` are substituted.
- Wrapper words are peeled off (``command``, ``exec``, ``timeout 5``, ``nice``, ``sudo``, ``xargs``,
  ``env VAR=x``, ``busybox``, zsh's ``=cmd``...), as are shell keywords and group openers.
- Globs are matched with bash's syntax (classes, ``[!...]``/``[^...]``, POSIX classes, equivalence classes and
  collating symbols; case ignored and ``**``
  recursing, in case the user's shell sets nocaseglob or globstar) against the filesystem, from every
  directory a ``cd``/``pushd`` may have moved to; after a ``cd`` the hook cannot resolve, a relative write that
  could name a guardrail is refused. Extended globs, glob-changing ``shopt`` options and a glob next to an
  expansion the hook cannot resolve fail closed.
- Every path-like argument and every redirection target (``>``, ``>>``, ``>|``, ``&>``, ``<>``, ``>&file``,
  with an fd or ``{name}`` prefix, glued or not) is resolved through symlinks and compared by inode with the
  guardrail files, so links and hard links count; paths are matched relative to the project root.
- Unquoted newlines separate commands; a heredoc opens only on an unquoted ``<<`` outside a comment and outside
  a ``$( )`` or backtick substitution (which nests its own quotes, also inside double quotes), and its body is
  stdin data (inline code read from it is checked on the raw text). ANSI-C ``$'...'`` strings are
  decoded and locale ``$"..."`` strings unquoted before matching.
- Text that is only a message or a search pattern (``git commit -m``, ``git log --grep``, grep/rg patterns)
  is not treated as a command. A recursive grep over the whole tree must exclude ``.env*`` and ``secrets/``.
- pytest may not drop the ``qr_netguard`` plugin (``-p no:``, autoload switches, ``PYTEST_ADDOPTS``), read a
  config file other than ``pyproject.toml`` (``-c``, ``--config-file``, ``--rootdir``) or take an env file
  (``uv run --env-file``, ``UV_ENV_FILE``); pytest config files anywhere, ``tests/__init__.py`` and the guard's
  bytecode are guardrails. ``ruff --fix`` and ``ruff format`` over a directory that holds a guardrail are writes.
- Credential variables are not printed (``$ALPACA_SECRET_KEY``, ``getenv("...TOKEN")``); ``xargs`` feeding a
  wrapper, perl's piped ``open`` and ``/proc/*/environ`` reached through ``cd`` are refused.
- Round 6: ``quantradar``'s subcommand path is resolved the way click parses it (options and ``--`` skipped), so
  ``kill-switch -- clear`` and ``trade -- live`` are refused, and quantradar never runs under a pseudo-terminal
  wrapper (``script``, ``unbuffer``, ``expect``, ``socat``, ``ssh -t``...). pytest reads no ``@argfile`` and no
  config file but the project's own ``pyproject.toml`` (resolved from every possible directory); Python's
  import, startup and bytecode locations (``PYTHONPATH``, ``PYTHONPYCACHEPREFIX``, ``-X pycache_prefix``...)
  come from the project; text written into a config-like file (a heredoc included) may not switch the guard
  off, escapes decoded. Moving, deleting, linking or re-permissioning an ancestor of a guardrail (``tests``,
  ``tools``, the checkout and the directories above it) is a guardrail write, as are ``cp -l``/``-al`` of a
  directory holding one, ``ruff check --fix-only`` and ``pre-commit run``. The dynamic loader and scripted
  debuggers (``gdb -ex``) are refused. ``_patterns`` is executed from source and its inode set is the one both
  hooks use.
Anything that cannot be parsed is blocked.

This hook is a tripwire, not a wall: a script written in one call and run in the next, or a path computed at
run time, defeats any static check. The boundaries are elsewhere (SECURITY.md): an agent that runs as its own
OS user (or in a sandbox) with no write access to the checkout's ancestors, guardrail files made immutable with
``scripts/lock_guardrails.sh`` (which verifies that) and pinned by hash in CI, managed settings, secrets kept
out of the agent's reach, and CI's network namespace for offline tests.
"""

import codecs
import faulthandler
import fnmatch
import functools
import json
import os
import re
import shlex
import signal
import sys
import types


def _load_patterns():
    """The shared patterns, executed from their source: bytecode planted in ``__pycache__`` (or in a pycache
    prefix tree) cannot stand in for them (R6-03)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_patterns.py")
    module = types.ModuleType("_patterns")
    module.__file__ = path
    with open(path, encoding="utf-8") as fh:
        exec(compile(fh.read(), path, "exec"), module.__dict__)  # noqa: S102 - our own file
    return module


try:
    PATTERNS = _load_patterns()
    _LOAD_ERROR = None
except Exception as exc:  # the hook still runs, and blocks everything (fail closed, R7-03)
    PATTERNS = None
    _LOAD_ERROR = f"{type(exc).__name__}: {exc}"

SECRET_NAMES = (".env", ".env.local", ".env.production", ".envrc", "secrets", "prod.env")
CRED_WORDS = re.compile(r"(?i)api[_-]?key|secret|token|passw(or)?d|private[_-]?key|credential")
CRED_WORDS_UPPER = re.compile(r"API_?KEY|SECRET|TOKEN|PASSW(OR)?D|PRIVATE_?KEY|CREDENTIAL")
CRED_ASSIGN = re.compile(r"(?i)(api[_-]?key|secret|token|passw(or)?d|credential)\w*['\"]?\s*[=:]")
SECRET_VAR = re.compile(r"(?i)(KEY|SECRET|TOKEN|PASSW(OR)?D|PASSPHRASE|CREDENTIALS?)(_|$)")
SEPARATORS = {";", "&", "&&", "|", "||", "(", ")", "|&", ";;", "\n"}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
GLOB = re.compile(r"[*?\[]")
OPAQUE = re.compile(r"[$`]")  # parameter/command substitution: its value cannot be known here
BRACE = re.compile(r"\{[^{}]*(,|\.\.)[^{}]*\}")
SENSITIVE = re.compile(
    r"(?i)\btrade\b|kill-switch|ALLOW_|QR_ALLOW|environ|printenv|\benv\b|\.env|(?<![A-Za-z0-9_])\.e?n?(?=[\"'$`{\\])"
    r"|secrets"
    r"|/proc/|\.claude|_netguard"
)
PROC_ENVIRON = re.compile(r"/proc/\S*environ")
# The guardrail files: .claude/, tests/_netguard.py and tests/__init__.py (which installs the guard from source),
# their bytecode, the qr_netguard pytest plugin (tools/pytest-qr-netguard), pytest config files anywhere (any of them
# can carry `-p no:qr_netguard` in addopts, R5-02) and pyproject.toml below tests/. Case-insensitive (R3-08).
# Matched against words and against paths relative to the project root. A glued option value (`-t.claude`) is
# matched too: `.claude` may follow any character but a word character or a dot (R5-04).
PROTECTED = re.compile(
    r"(?i)(^|[^A-Za-z0-9_.]|(?<=^-[A-Za-z]))\.claude(/|$)|_netguard\.py|(^|[^A-Za-z0-9_.-])pytest-qr-netguard(/|$)"
    r"|(^|[^A-Za-z0-9_])qr_pytest_netguard(/|$)|qr_pytest_netguard[^/\s]*\.(dist-info|pth)(/|$)"
    r"|(^|[^A-Za-z0-9_.])tests/__init__\.[^/\s]+$|(^|[^A-Za-z0-9_.])tests/__pycache__(/|$)"
    r"|(^|[^A-Za-z0-9_.-])(\.?pytest\.(ini|toml)|tox\.ini|setup\.cfg)$"
    r"|(^|[^A-Za-z0-9_.])tests/([^\s]*/)?pyproject\.toml$"
    r"|(^|[^A-Za-z0-9_.])scripts/(lock_guardrails\.sh|check_guardrails\.py)$"
)
GUARDRAILS_REASON = (
    "the guardrails (.claude/, tests/_netguard.py, tests/__init__.py, the qr_netguard pytest plugin, pytest config "
    "files, scripts/lock_guardrails.sh and scripts/check_guardrails.py) are changed by a human, not by the agent"
)
# Last components a write may name relative to a directory the hook cannot resolve (cd "$X"; cp f settings.json)
GUARDRAIL_BASENAMES = {
    ".claude",
    "hooks",
    "settings.json",
    "settings.local.json",
    "guard_bash.py",
    "guard_write.py",
    "_patterns.py",
    "_netguard.py",
    "guardrails.sha256",
    "lock_guardrails.sh",
    "check_guardrails.py",
    "pytest-qr-netguard",
    "qr_pytest_netguard",
    "__init__.py",
    "__pycache__",
    "pytest.ini",
    ".pytest.ini",
    "pytest.toml",
    ".pytest.toml",
    "tox.ini",
    "setup.cfg",
    "pyproject.toml",
}
KEYWORDS = {"{", "}", "!", "if", "then", "elif", "else", "fi", "do", "done", "while", "until", "time", "coproc"}
GLOB_LIMIT = 256
# shopt options that change what a glob matches (or how bash parses one): the hook could not see the result
GLOB_SHOPTS = {"extglob", "globstar", "nocaseglob", "dotglob", "nullglob", "failglob", "globasciiranges", "nocasematch"}
EXTGLOB = re.compile(r"[?*+@!]\(")
# `-p no:NAME` that cannot switch the network guard off (the qr_netguard plugin and the conftest are not here)
PYTEST_NO_OK = {
    "cacheprovider",
    "randomly",
    "xdist",
    "cov",
    "warnings",
    "faulthandler",
    "doctest",
    "pastebin",
    "stepwise",
}
# pytest options whose (separate) value pytest writes to or reads its configuration from
PYTEST_WRITE_OPTS = {
    "-c",
    "--config-file",
    "--rootdir",
    "-o",
    "--override-ini",
    "--basetemp",
    "--junitxml",
    "--junit-xml",
    "--html",
    "--report-log",
    "--result-log",
    "--log-file",
    "--cov-report",
    "--json-report-file",
    "--alluredir",
    "--confcutdir",
}
# Environment variables whose value is a command another program runs (git, pagers, editors, ssh askpass)
COMMAND_VARS = re.compile(
    r"^(GIT_(EXTERNAL_DIFF|PAGER|EDITOR|SEQUENCE_EDITOR|SSH_COMMAND|SSH|ASKPASS|PROXY_COMMAND)|PAGER|MANPAGER"
    r"|EDITOR|VISUAL|SSH_ASKPASS|LESSOPEN|LESSCLOSE|BROWSER|PROMPT_COMMAND|GIT_CONFIG_VALUE_\d+)="
)
# ...and ones that make a program load code from a file the hook cannot read
CODE_FILE_VARS = re.compile(
    r"^(BASH_ENV|ENV|LD_PRELOAD|LD_AUDIT|LD_LIBRARY_PATH|DYLD_INSERT_LIBRARIES|DYLD_LIBRARY_PATH|GIT_CONFIG_PARAMETERS"
    r"|NODE_OPTIONS|NODE_PATH|PERL5OPT|PERL5LIB|PERLLIB|RUBYOPT|RUBYLIB|PYTHONSTARTUP|PYTHONPATH|PYTHONHOME"
    r"|PYTHONUSERBASE|PYTHONPYCACHEPREFIX|JAVA_TOOL_OPTIONS|_JAVA_OPTIONS|JDK_JAVA_OPTIONS|GCONV_PATH|LUA_INIT"
    r"|LUA_PATH|LUA_CPATH)="
)
# Wrappers that give a program a pseudo-terminal: quantradar's human gates ask for one (R6-04)
PTY_WRAPPERS = {"script", "unbuffer", "expect", "socat", "empty", "zpty", "ptyrun", "faketty", "pty", "ttyexec"}
QUANTRADAR = re.compile(r"(?i)quantradar")
LOADER = re.compile(r"ld(-linux[\w.-]*|-musl[\w.-]*)?\.so[\w.]*")  # the dynamic loader runs any program
DEBUGGERS = {"gdb", "lldb", "cgdb", "gdb-multiarch"}
# Commands that move, delete, link or re-permission a path given as an argument
PATH_CHANGERS = {
    "mv",
    "rm",
    "rmdir",
    "unlink",
    "rename",
    "ln",
    "chmod",
    "chown",
    "chgrp",
    "chattr",
    "chflags",
    "setfacl",
    "mount",
    "umount",
}
# git config keys whose value is a command git runs, or a file of commands/config it loads
GIT_COMMAND_KEY = re.compile(
    r"(?i)^(alias\..+|core\.(pager|editor|sshcommand|fsmonitor|askpass|gitproxy)|sequence\.editor|diff\.external"
    r"|diff\..+\.(textconv|command)|merge\..+\.driver|filter\..+\.(clean|smudge|process)|credential(\..+)?\.helper"
    r"|gpg(\..+)?\.program|pager\..+|interactive\.difffilter|uploadpack\.packobjectshook|web\.browser"
    r"|browser\..+\.cmd|man\..+\.cmd|mergetool\..+\.cmd|difftool\..+\.cmd)$"
)
GIT_FILE_KEY = re.compile(r"(?i)^(core\.hookspath|include\.path|includeif\..+\.path|core\.worktree)$")
ANSI_ESCAPES = {
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "E": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "?": "?",
}

TEXT_RULES = [
    (re.compile(r"ALLOW_LIVE", re.I), "enabling live trading is reserved for a human operator"),
    (re.compile(r"\btrade\s+live\b", re.I), "`quantradar trade live` is reserved for a human operator"),
    (re.compile(r"\btrade\s+[$`]"), "the trade mode must be a literal (an expansion could be `live`)"),
    (re.compile(r"--confirm-(live\b|[$`])", re.I), "live-trading confirmation flags are reserved for a human operator"),
    (re.compile(r"\bkill-switch\s+(clear\b|[$`])", re.I), "only a human operator may clear the kill switch"),
    (re.compile(r"QR_ALLOW_NETWORK", re.I), "tests must stay offline; do not touch the network guard"),
    (
        re.compile(r"\bPYTHON(PYCACHEPREFIX|PATH|HOME|USERBASE|STARTUP)\b|pycache_prefix"),
        "Python's import, startup and bytecode locations come from the project only (a planted file could stand "
        "in for the offline guard's installer)",
    ),
    (
        re.compile(r"--env-file|\bUV_ENV_FILE\b|\bPYTEST_PLUGINS\b|--inifile|--rootdir"),
        "pytest's options and environment come from pyproject.toml only (an env or config file could drop the "
        "network guard)",
    ),
    (
        re.compile(r"(?i)\$\{?[A-Za-z0-9_]*(KEY|SECRET|TOKEN|PASSW(OR)?D|PASSPHRASE|CREDENTIALS?)(?![A-Za-z0-9])"),
        "printing a credential variable is not allowed",
    ),
    (
        re.compile(
            r"--noconftest|--confcutdir|-p\s*no:\s*conftest|PYTEST_DISABLE_PLUGIN_AUTOLOAD|--disable-plugin-autoload"
            r"|PYTEST_ADDOPTS|PYTEST_PLUGINS|qr_netguard"
        ),
        "tests must stay offline; do not bypass the qr_netguard network guard (or its conftest check)",
    ),
    (
        re.compile(r"(?i)\b(uninstall|remove|rm)\b.*qr[-_]pytest[-_]netguard"),
        "the qr_netguard test guard plugin stays installed; a human changes it",
    ),
    (
        re.compile(
            r"\b(export|declare\s+-\w*x\w*|typeset\s+-\w*x\w*)\s+(UV_PROJECT|UV_WORKING_DIR(ECTORY)?|UV_DIRECTORY)\b"
        ),
        "run uv from the project: do not export another project or working directory (R8-07)",
    ),
    (
        re.compile(r"(?i)KILL_SWITCH_ENGAGED"),
        "the kill switch's state is changed by quantradar (engage) or by a human at a terminal (clear), not by "
        "editing its files; use `quantradar kill-switch status` to read it",
    ),
]
SQL_STATE_WRITE = re.compile(
    r"(?i)\b(insert(\s+or\s+\w+)?\s+into|replace\s+into|update(\s+or\s+\w+)?|delete\s+from"
    r"|drop\s+(table|trigger|index|view)(\s+if\s+exists)?|alter\s+table|create\s+(temp(orary)?\s+)?trigger"
    r"(\s+if\s+not\s+exists)?)\s+(?:[\"'`\[]?\w+[\"'`\]]?\s*\.\s*)?[\"'`\[]?(kill_switch|audit_log|orders"
    r"|order_transitions|fills|approvals|risk_history|audit_no_\w+)\b"
)
SQL_STATE_REASON = "the execution and audit stores are written by the platform's own code paths only"


def _sql_writes_state(text):
    """SQL that writes the execution or audit tables (or drops their triggers), with a schema name (``main.``) or
    comments between its keywords (``INSERT /**/ INTO``) as well (R8-07)."""
    bare = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    bare = re.sub(r"--[^\n]*", " ", bare)
    return SQL_STATE_WRITE.search(bare) is not None


STATE_FILES = {"KILL_SWITCH_ENGAGED", "execution.db", "audit.db", "audit.jsonl"}
DELETERS = {"rm", "rmdir", "unlink", "shred", "truncate", "mv", "srm", "wipe"}
STATE_WRITERS = {"cp", "install", "dd", "tee", "ln", "touch", "chmod", "chown", "chgrp", "rsync", "sqlite3", "mkfifo"}
# Programs a hook command or a shell resolves by name: one planted in a PATH directory or a virtual environment runs in
# their place (`ln -sf /bin/true ~/.local/bin/python3` made every hook allow everything, R8-05).
INTERPRETER_NAME = re.compile(
    r"(python|pypy|pip|pythonw)[0-9.]*(-config)?|uvx?|sh|bash|dash|zsh|ksh|ash|env|node|perl|ruby|sudo|git"
)
PATH_WRITERS = {"cp", "install", "ln", "mv", "tee", "touch", "chmod", "rsync", "dd", "curl", "wget", "ditto", "rename"}
# pytest's short options that take a value, and long ones whose value is not a test path (R8-07, R8-15)
PYTEST_SHORT_VALUES = set("kmcopWr")
PYTEST_VALUE_OPTS = {
    "-k", "-m", "-c", "-o", "-p", "-W", "-r", "--tb", "--junitxml", "--junit-xml", "--basetemp", "--rootdir",
    "--confcutdir", "--cov", "--cov-report", "--cov-config", "--cov-fail-under", "--log-file", "--log-level",
    "--log-cli-level", "--maxfail", "--durations", "--deselect", "--ignore", "--ignore-glob", "--config-file",
    "--override-ini", "--capture", "--import-mode", "--color", "--code-highlight", "--pythonwarnings",
    "--result-log", "--doctest-glob", "--strict-markers", "--randomly-seed", "-n", "--timeout",
}  # fmt: skip
CODE_RULES = [
    (
        re.compile(r"(?<![A-Za-z0-9_])\.env(?![A-Za-z0-9_])|\.envrc\b|(?<![A-Za-z0-9_])secrets/"),
        "reading .env files or secrets/ from code is not allowed",
    ),
    (
        re.compile(
            r"\bos\.environ\b(?!\s*(\.get\s*\(|\[|\.setdefault\s*\())|\bfrom\s+os\s+import\b[^;\n]*\benviron\b"
            r"|\bENVIRON\b(?!\s*\[)|%ENV\b|\bENV\.(to_h|to_a|to_s|each\w*|inspect|keys|values|map|select|filter"
            r"|reject|sort\w*|entries)\b|\b(p|pp|puts|print)\s*\(?\s*ENV\b(?!\s*[\[{])"
            r"|process\.env\b(?!\s*(\.\s*[A-Za-z_]|\[))|\$_ENV\b(?!\s*\[)|\bgetenv\s*\(\s*\)"
        ),
        "reading the whole environment could leak credentials",
    ),
    (
        re.compile(
            r"(?i)(getenv\s*\(|environ\s*(\.\s*get\s*\(|\[)|ENV\s*[\[{]|process\.env\s*(\.|\[))\s*[\"']?"
            r"[A-Za-z0-9_]*(KEY|SECRET|TOKEN|PASSW(OR)?D|PASSPHRASE|CREDENTIALS?)(?![A-Za-z0-9])"
        ),
        "reading a credential variable from code is not allowed",
    ),
    (
        re.compile(r"\bopen\s*\(?\s*[\w$]+\s*,\s*[\"'][^\"']*\|\s*[\"']"),
        "perl's piped open runs a shell command the hook cannot check",
    ),
]
ARCHIVERS = {"tar", "zip", "7z", "rsync", "scp", "cpio", "ditto"}
SEARCHERS = {"grep", "egrep", "fgrep", "rg", "ag", "ack"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "ash", "busybox"}
INTERPRETER = re.compile(
    r"^(python[0-9.]*|pypy[0-9.]*|perl[0-9.]*|ruby[0-9.]*|node|nodejs|deno|bun|php[0-9.]*|[gmn]?awk|lua[0-9.]*"
    r"|Rscript|osascript|tclsh|wish|expect)$"
)
READERS = {
    "cat",
    "less",
    "more",
    "head",
    "tail",
    "grep",
    "egrep",
    "fgrep",
    "rg",
    "ag",
    "ls",
    "wc",
    "diff",
    "file",
    "stat",
    "sha256sum",
    "shasum",
    "md5sum",
    "cmp",
    "bat",
    "tree",
}
GIT_READ_ONLY = {"status", "diff", "log", "show", "blame", "ls-files", "grep", "cat-file", "rev-parse", "shortlog"}
WRAPPER_VALUE_OPTS = {
    "setpriv": {
        "--reuid",
        "--regid",
        "--groups",
        "--inh-caps",
        "--ambient-caps",
        "--bounding-set",
        "--securebits",
        "--selinux-label",
        "--apparmor-profile",
        "--pdeathsig",
    },
    "unshare": {
        "--mount-proc",
        "--map-user",
        "--map-group",
        "--setgroups",
        "-S",
        "--setuid",
        "-G",
        "--setgid",
        "-R",
        "--root",
        "-w",
        "--wd",
    },
    "prlimit": {"-p", "--pid"},
    "chroot": {"--userspec", "--groups"},
    "systemd-run": {"-p", "--property", "-u", "--unit", "-E", "--setenv", "--uid", "--gid", "-M", "--machine"},
    "firejail": set(),
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "gtimeout": {"-s", "--signal", "-k", "--kill-after"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid", "-u", "--uid"},
    "stdbuf": {"-i", "--input", "-o", "--output", "-e", "--error"},
    "sudo": {
        "-u",
        "--user",
        "-g",
        "--group",
        "-C",
        "--close-from",
        "-p",
        "--prompt",
        "-r",
        "--role",
        "-t",
        "--type",
        "-U",
        "--other-user",
        "-h",
        "--host",
        "-D",
        "--chdir",
        "-R",
        "--chroot",
        "-T",
    },
    "doas": {"-u", "-C"},
    "xargs": {
        "-n",
        "--max-args",
        "-I",
        "--replace",
        "-L",
        "--max-lines",
        "-P",
        "--max-procs",
        "-d",
        "--delimiter",
        "-a",
        "--arg-file",
        "-E",
        "--eof",
        "-s",
        "--max-chars",
        "--process-slot-var",
    },
    "time": {"-f", "--format", "-o", "--output"},
    "exec": {"-a"},
    "watch": {"-n", "--interval"},
    "strace": {"-e", "-o", "-p", "-s", "-u", "-E", "-a", "-b", "-I", "-O", "-S", "-X", "-P"},
    "ltrace": {"-e", "-o", "-p", "-s", "-u", "-a", "-n"},
    "flock": {"-w", "--timeout", "-E", "--conflict-exit-code"},
    "caffeinate": {"-t", "-w"},
    "taskset": set(),
    "chrt": set(),
    "setsid": set(),
    "nohup": set(),
    "command": set(),
    "builtin": set(),
    "unbuffer": set(),
}
WRAPPER_POSITIONALS = {"timeout": 1, "gtimeout": 1, "taskset": 1, "chrt": 1, "flock": 1}
RUNNERS = {"uv", "poetry", "pdm", "hatch", "pipenv", "rye", "conda"}  # `<runner> [opts] run [opts] CMD...`
RUNNER_DIR_OPTS = {"--directory", "--project", "-C", "--cwd", "--chdir"}  # the runner moves to another directory
DIR_VARS = re.compile(r"(UV_PROJECT|UV_WORKING_DIR(ECTORY)?|UV_DIRECTORY|PDM_PROJECT|POETRY_PROJECT_DIR)=(.*)")
RUNNER_VALUE_OPTS = {
    "--with",
    "--with-editable",
    "--with-requirements",
    "--python",
    "-p",
    "--extra",
    "--group",
    "--only-group",
    "--no-group",
    "--package",
    "--directory",
    "--project",
    "--env-file",
    "--index",
    "--default-index",
    "--index-url",
    "--find-links",
    "-f",
    "-n",
    "--name",
    "--prefix",
    "-e",
}
GREP_VALUE_OPTS = {
    "-A",
    "-B",
    "-C",
    "-m",
    "--max-count",
    "-d",
    "-D",
    "--include",
    "--exclude",
    "--exclude-dir",
    "--label",
    "--context",
    "--after-context",
    "--before-context",
}
RG_VALUE_OPTS = GREP_VALUE_OPTS | {
    "-g",
    "--glob",
    "--iglob",
    "-t",
    "--type",
    "-T",
    "--type-not",
    "-M",
    "--max-columns",
    "-j",
    "--threads",
    "--max-depth",
    "-E",
    "--encoding",
    "--pre",
    "--sort",
    "--sortr",
    "--context-separator",
    "-r",
    "--replace",
    "--max-filesize",
    "--path-separator",
    "-G",
    "--file-search-regex",
}
BARE_CRED = re.compile(r"(?i)\W*(api[_-]?key|secrets?|tokens?|passw(or)?ds?|private[_-]?key|credentials?)\W*")


def _project_root():
    return os.path.realpath(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())


def brace_variants(word, limit=64):
    """Bash brace expansion of one word (``{a,b}`` and ``{1..3}``), capped; the word itself if none."""
    out, todo = [], [word]
    while todo and len(out) < limit:
        w = todo.pop()
        m = None
        for cand in re.finditer(r"\{([^{}]*)\}", w):
            inner = cand.group(1)
            if "," in inner or re.fullmatch(r"-?\w+\.\.-?\w+(\.\.-?\d+)?", inner):
                m = cand
                break
        if m is None:
            out.append(w)
            continue
        inner = m.group(1)
        if "," in inner:
            parts = inner.split(",")
        else:
            lo, hi = inner.split("..")[:2]
            if lo.lstrip("-").isdigit() and hi.lstrip("-").isdigit():
                a, b = int(lo), int(hi)
                step = 1 if b >= a else -1
                parts = [str(i) for i in range(a, b + step, step)][:limit]
            elif len(lo) == 1 and len(hi) == 1:
                step = 1 if ord(hi) >= ord(lo) else -1
                parts = [chr(c) for c in range(ord(lo), ord(hi) + step, step)]
            else:
                parts = [inner]
        todo.extend(w[: m.start()] + p + w[m.end() :] for p in reversed(parts))
    return out or [word]


def _decode_ansi(body):
    """The text bash makes of ``$'body'``: backslash escapes decoded (\\xHH, \\NNN, \\uHHHH, \\cX, \\n...)."""
    out, i = [], 0
    while i < len(body):
        c = body[i]
        if c != "\\" or i + 1 >= len(body):
            out.append(c)
            i += 1
            continue
        n = body[i + 1]
        if n in "xuU":
            width = {"x": 2, "u": 4, "U": 8}[n]
            m = re.match(rf"[0-9A-Fa-f]{{1,{width}}}", body[i + 2 :])
            if m:
                code = int(m.group(0), 16)
                if code > 0x10FFFF:  # no such character: keep the escape as text (R7-03)
                    out.append(body[i : i + 2 + len(m.group(0))])
                elif code == 0:
                    break  # bash ends the string at a NUL (R7-03)
                else:
                    out.append(chr(code))
                i += 2 + len(m.group(0))
                continue
        elif n in "01234567":
            m = re.match(r"[0-7]{1,3}", body[i + 1 :])
            code = int(m.group(0), 8) & 0xFF
            if code == 0:
                break
            out.append(chr(code))
            i += 1 + len(m.group(0))
            continue
        elif n == "c" and i + 2 < len(body):
            code = ord(body[i + 2]) & 0x1F
            if code == 0:
                break
            out.append(chr(code))
            i += 3
            continue
        out.append(ANSI_ESCAPES.get(n, "\\" + n))
        i += 2
    return "".join(out)


def unquote_ansi(text):
    """Rewrite ``$'...'`` as a plain single-quoted literal of its decoded text and ``$"..."`` as ``"..."``,
    outside other quotes, so the rules see what bash runs (``.en$'v'`` is ``.env``)."""
    out, i, quote = [], 0, None
    while i < len(text):
        c = text[i]
        if quote == "'":
            out.append(c)
            quote = None if c == "'" else quote
            i += 1
            continue
        if quote == '"':
            out.append(c)
            if c == "\\" and i + 1 < len(text):
                out.append(text[i + 1])
                i += 2
                continue
            quote = None if c == '"' else quote
            i += 1
            continue
        if c == "\\" and i + 1 < len(text):
            out.append(text[i : i + 2])
            i += 2
            continue
        if c == "$" and text[i + 1 : i + 2] == "'":
            j, body = i + 2, []
            while j < len(text) and text[j] != "'":
                if text[j] == "\\" and j + 1 < len(text):
                    body.append(text[j : j + 2])
                    j += 2
                    continue
                body.append(text[j])
                j += 1
            if j >= len(text):
                raise ValueError("unterminated $'...' string")
            decoded = _decode_ansi("".join(body))
            out.append("'" + decoded.replace("'", "'\"'\"'") + "'")
            i = j + 1
            continue
        if c == "$" and text[i + 1 : i + 2] == '"':
            i += 1  # $"..." is an ordinary double-quoted string (locale translation aside)
            continue
        if c in "'\"":
            quote = c
        out.append(c)
        i += 1
    return "".join(out)


_POSIX_CLASSES = {
    "alpha": "a-zA-Z",
    "digit": "0-9",
    "alnum": "a-zA-Z0-9",
    "upper": "A-Z",
    "lower": "a-z",
    "space": r"\s",
    "blank": r" \t",
    "punct": r"!-/:-@\[-`{-~",
    "xdigit": "0-9A-Fa-f",
    "word": r"\w",
    "print": r" -~",
    "graph": r"!-~",
    "cntrl": r"\x00-\x1f\x7f",
}


@functools.lru_cache(maxsize=512)
def glob_regex(pattern, cross_slash=False):
    """A bash glob as a regex: ``*``, ``?``, ``[...]`` with ``!``/``^`` negation, ranges and POSIX classes, and
    backslash escapes (R4-01). Case-insensitive, because the user's shell may set nocaseglob; ``**`` may cross
    directories, because it may set globstar. An unterminated ``[`` is a literal, as in bash."""
    out, i, n = [], 0, len(pattern)
    star = ".*" if cross_slash else "[^/]*"
    while i < n:
        c = pattern[i]
        if c == "\\" and i + 1 < n:
            out.append(re.escape(pattern[i + 1]))
            i += 2
        elif c == "*":
            j = i
            while j < n and pattern[j] == "*":
                j += 1
            out.append(".*" if j - i >= 2 else star)
            i = j
        elif c == "?":
            out.append("." if cross_slash else "[^/]")
            i += 1
        elif c == "[":
            j = i + 1
            if j < n and pattern[j] in "!^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                kind = pattern[j + 1 : j + 2]
                if pattern[j] == "[" and kind in (":", "=", ".") and pattern.find(kind + "]", j + 2) != -1:
                    j = pattern.find(kind + "]", j + 2) + 2
                else:
                    j += 1
            if j >= n:
                out.append(re.escape(c))
                i += 1
                continue
            body = pattern[i + 1 : j]
            negate = body[:1] in ("!", "^")
            body = body[1:] if negate else body
            parts, k = [], 0
            while k < len(body):
                if body.startswith("[:", k) and body.find(":]", k + 2) != -1:
                    end = body.find(":]", k + 2)
                    parts.append(_POSIX_CLASSES.get(body[k + 2 : end], ""))
                    k = end + 2
                elif body.startswith(("[=", "[."), k) and body.find(body[k + 1] + "]", k + 2) != -1:
                    end = body.find(body[k + 1] + "]", k + 2)  # [=e=] and [.e.]: the character itself (R5-03)
                    parts.append(re.escape(body[k + 2 : end]))
                    k = end + 2
                elif body[k] == "\\" and k + 1 < len(body):
                    parts.append(re.escape(body[k + 1]))
                    k += 2
                elif k + 2 < len(body) and body[k + 1] == "-":
                    lo, hi = body[k], body[k + 2]
                    parts.append(f"{re.escape(lo)}-{re.escape(hi)}" if lo <= hi else "")
                    k += 3
                else:
                    parts.append(re.escape(body[k]))
                    k += 1
            inner = "".join(parts)
            out.append(f"[^/{inner}]" if negate else (f"[{inner}]" if inner else "(?!)"))
            i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("".join(out) + r"\Z", re.I | re.S)


def glob_match(name, pattern):
    return glob_regex(pattern).match(name) is not None


def _delimiter(text, j):
    """The heredoc delimiter word starting at ``text[j]``, dequoted, and the index after it (None if absent)."""
    word, quote, n, quoted = [], None, len(text), False
    while j < n:
        c = text[j]
        quoted = quoted or c in "'\"\\"
        if quote:
            if c == quote:
                quote = None
            else:
                word.append(c)
        elif c in "'\"":
            quote = c
        elif c == "\\" and j + 1 < n:
            word.append(text[j + 1])
            j += 1
        elif c in " \t\n;&|()<>":
            break
        else:
            word.append(c)
        j += 1
    delim = "".join(word)
    return (delim, j, quoted) if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", delim) else (None, j, quoted)


def logical_lines(text):
    """(line, scan) pairs, split on unquoted newlines. A comment (an unquoted ``#`` that starts a word) is dropped,
    as bash drops it. A heredoc is opened only by an unquoted ``<<`` outside a comment (``'<<EOF'`` and
    ``# <<EOF`` open none, R4-01). Its body is the command's stdin: not words of the command and not commands
    of its own (inline code read from it is checked on the raw text). ``scan`` is the text bash expands: the
    line and the bodies of unquoted-delimiter heredocs."""
    lines, buf, i, quote, delims, n = [], [], 0, None, [], len(text)
    prev, arith = None, 0  # arith: inside $(( )) or (( )), where << is a shift
    while i < n:
        c = text[i]
        if c == "\\" and quote != "'" and text.startswith(("\n", "\r\n"), i + 1):
            i += 2 if text[i + 1] == "\n" else 3  # a line continuation (never inside a comment: see below, R5-03)
            continue
        if quote:
            if quote == '"' and (text.startswith("$(", i) or c == "`"):  # a substitution nests its own quotes
                end = _matching_paren(text, i + 1) if c == "$" else _closing_backtick(text, i)
                buf.append(text[i : end + 1])
                prev = text[end]
                i = end + 1
                continue
            buf.append(c)
            if c == "\\" and quote == '"' and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if c == quote:
                quote = None
            prev = c
            i += 1
            continue
        if c in "'\"":
            quote = c
        elif c == "\\" and i + 1 < n:
            buf.append(text[i : i + 2])
            prev = text[i + 1]
            i += 2
            continue
        elif c == "#" and (prev is None or prev in " \t\n;&|()"):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("((", i):
            arith += 1
            buf.append("((")
            prev = "("
            i += 2
            continue
        elif text.startswith("))", i) and arith:
            arith -= 1
            buf.append("))")
            prev = ")"
            i += 2
            continue
        elif text.startswith("<<<", i):  # a here-string: a word, not a heredoc
            buf.append("<<<")
            prev = "<"
            i += 3
            continue
        elif text.startswith("<<", i) and not arith:
            j = i + 2
            strip_tabs = j < n and text[j] == "-"
            j += 1 if strip_tabs else 0
            while j < n and text[j] in " \t":
                j += 1
            delim, end, quoted = _delimiter(text, j)
            if delim is not None:
                delims.append((delim, quoted))
            buf.append(text[i:end])
            prev = text[end - 1]
            i = end
            continue
        elif c == "\n":
            line = "".join(buf)
            buf = []
            prev = None
            if delims:  # the heredoc bodies are data for this command: keep them in its segment
                rest = text[i + 1 :].split("\n")
                used, scan = 0, [line]
                for d, quoted in delims:
                    first = used
                    while used < len(rest) and rest[used].strip() != d:
                        used += 1
                    used += 1
                    if not quoted:  # an unquoted delimiter: bash expands $(...) and backticks in the body
                        scan.extend(rest[first:used])
                delims = []
                body = "\n".join(rest[:used])
                lines.append((line, "\n".join(scan)))  # the body is stdin data, not words of the command
                i += 1 + len(body) + 1
                continue
            lines.append((line, line))
            i += 1
            continue
        buf.append(c)
        prev = c
        i += 1
    lines.append(("".join(buf), "".join(buf)))
    return [ln for ln in lines if ln[0].strip()]


def _closing_backtick(text, j):
    """Index of the backtick that closes the one at ``text[j]`` (escapes respected; the end if unclosed)."""
    k = j + 1
    while k < len(text):
        if text[k] == "\\":
            k += 2
            continue
        if text[k] == "`":
            return k
        k += 1
    return len(text) - 1


def substitutions(text):
    """Bodies of ``$(...)``, backticks, ``<(...)`` and ``>(...)`` outside single quotes: commands bash runs
    while it expands a word (R4-01). ``$(...)`` and backticks count inside double quotes too."""
    out, i, n, quote = [], 0, len(text), None
    while i < n:
        c = text[i]
        if quote == "'":
            quote = None if c == "'" else quote
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if c == '"':
            quote = None if quote == '"' else '"'
            i += 1
            continue
        if c == "'" and quote is None:
            quote = "'"
            i += 1
            continue
        if c == "`":
            j = i + 1
            while j < n and text[j] != "`":
                j += 2 if text[j] == "\\" else 1
            out.append(text[i + 1 : j])
            i = j + 1
            continue
        if text.startswith("(", i + 1) and (c == "$" or (c in "<>" and quote is None)):
            depth, j, q = 1, i + 2, None
            while j < n and depth:
                d = text[j]
                if q:
                    if d == "\\" and q == '"':
                        j += 2
                        continue
                    q = None if d == q else q
                elif d in "'\"":
                    q = d
                elif d == "\\":
                    j += 2
                    continue
                elif d == "(":
                    depth += 1
                elif d == ")":
                    depth -= 1
                j += 1
            out.append(text[i + 2 : j - 1] if depth == 0 else text[i + 2 :])
            i = j
            continue
        i += 1
    return out


def _blank_quotes(text):
    """``text`` with quoted characters replaced by spaces (to look for unquoted syntax such as extglobs)."""
    out, quote = [], None
    for c in text:
        if quote:
            out.append(" ")
            quote = None if c == quote else quote
        elif c in "'\"":
            quote = c
            out.append(" ")
        else:
            out.append(c)
    return "".join(out)


_HIDE = {c: chr(0xE000 + k) for k, c in enumerate(";&|()")}
_SHOW = str.maketrans({v: k for k, v in _HIDE.items()})


SUBST = "\ue010"  # stands for a $(...) or `...` substitution inside a word (its value is unknown)
PROCSUB = "\ue011"  # stands for a <(...) or >(...) process substitution (a /dev/fd path)


def _matching_paren(text, j):
    """Index of the ``)`` that closes the ``(`` at ``text[j]`` (quotes respected; the end if unbalanced)."""
    depth, k, quote = 0, j, None
    while k < len(text):
        c = text[k]
        if quote:
            if c == "\\" and quote == '"':
                k += 2
                continue
            quote = None if c == quote else quote
        elif c in "'\"":
            quote = c
        elif c == "\\":
            k += 2
            continue
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return k
        k += 1
    return len(text) - 1


def _protect(line):
    """Prepare a line for shlex, which only knows quotes: quoted or backslash-escaped ``; & | ( )`` are parts of
    words, not operators (shlex would return a quoted ``(`` as a bare ``(`` and split ``find . \\( -name x \\)
    -delete`` into three commands, R4-01), so they are hidden; ``normalise`` puts them back in each word. A
    substitution ``$(...)``, ``$((...))`` or backticks becomes one opaque ``$`` + SUBST inside its word, and
    ``<(...)``/``>(...)`` a ``/dev/fd/`` path: ``cp f $(echo .clau)de/settings.json`` stays one word whose value
    is unknown (the bodies are checked as commands of their own)."""
    out, quote, i, n = [], None, 0, len(line)
    while i < n:
        c = line[i]
        if quote == "'":
            out.append(c if c == "'" else _HIDE.get(c, c))
            quote = None if c == "'" else quote
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            nxt = line[i + 1]
            out.append(c + _HIDE.get(nxt, nxt) if quote else _HIDE[nxt] if nxt in _HIDE else c + nxt)
            i += 2
            continue
        if c == "$" and line.startswith("(", i + 1):
            out.append("$" + SUBST)
            i = _matching_paren(line, i + 1) + 1
            continue
        if c == "`":
            j = i + 1
            while j < n and line[j] != "`":
                j += 2 if line[j] == "\\" else 1
            out.append("$" + SUBST)
            i = j + 1
            continue
        if quote is None and c in "<>" and line.startswith("(", i + 1):
            out.append("/dev/fd/" + PROCSUB)
            i = _matching_paren(line, i + 1) + 1
            continue
        if c == "$" and line.startswith("{", i + 1):
            close = line.find("}", i + 2)
            close = n - 1 if close == -1 else close
            out.append("${" + "".join(_HIDE.get(ch, ch) for ch in line[i + 2 : close]) + "}")
            i = close + 1
            continue
        if c == '"':
            quote = None if quote == '"' else '"'
            out.append(c)
        elif c == "'" and quote is None:
            quote = "'"
            out.append(c)
        else:
            out.append(_HIDE.get(c, c) if quote else c)
        i += 1
    return "".join(out)


def normalise(command):
    """(segments, piped, lines): the segments (lists of dequoted words) of a command, whether each one reads a
    pipe, and the text bash expands, per logical line (comments and quoted heredoc bodies dropped). Raises
    ValueError if unparseable."""
    # line continuations are joined by logical_lines, which knows that a `\` ending a comment continues nothing
    segments, piped, pairs = [], [], logical_lines(unquote_ansi(command))
    lines = [scan for _, scan in pairs]
    for line, _ in pairs:
        lexer = shlex.shlex(_protect(line), posix=True, punctuation_chars=";&|()")
        lexer.whitespace_split = True
        lexer.commenters = ""
        current, after_pipe = [], False
        for w in lexer:
            if w in SEPARATORS or set(w) <= set(";&|()"):
                if current:
                    segments.append(current)
                    piped.append(after_pipe)
                current = []
                after_pipe = w in ("|", "|&")
            else:
                current.append(w.translate(_SHOW))
        if current:
            segments.append(current)
            piped.append(after_pipe)
    return segments, piped, lines


def expand_glob(word, base=None):
    """What bash would make of an unquoted glob word: matches on the filesystem, dotfiles included, case
    ignored, ``**`` recursing (the user's shell options are unknown, so this errs on the side of more matches; a
    pattern that matches nothing stays as written). Capped at GLOB_LIMIT matches."""
    if not GLOB.search(word):
        return [word]
    absolute = word.startswith("/")
    start = "/" if absolute else (base or os.getcwd())
    parts = [p for p in word.split("/") if p]
    found = [("" if not absolute else "/", start)]
    for part in parts:
        nxt = []
        for shown, real in found:
            join = (lambda s, x: s + x) if shown in ("", "/") else (lambda s, x: s + "/" + x)
            if part == "**":  # globstar: this directory and every one below it (bounded)
                nxt.append((shown or ".", real))
                for dirpath, dirnames, _ in os.walk(real):
                    dirnames[:] = [d for d in dirnames if d not in (".git", ".venv", "node_modules", "__pycache__")]
                    for d in dirnames:
                        full = os.path.join(dirpath, d)
                        nxt.append((join(shown, os.path.relpath(full, real)), full))
                    if len(nxt) > GLOB_LIMIT:
                        break
            elif GLOB.search(part):
                try:
                    names = sorted(os.listdir(real))
                except OSError:
                    continue
                nxt.extend((join(shown, name), os.path.join(real, name)) for name in names if glob_match(name, part))
            else:
                nxt.append((join(shown, part), os.path.join(real, part)))
            if len(nxt) > GLOB_LIMIT:
                break
        found = nxt[:GLOB_LIMIT]
        if not found:
            return [word]
    return [shown for shown, real in found if os.path.lexists(real)] or [word]


def _program(word):
    return word.rsplit("/", 1)[-1]


def _is_secret_path(word):
    base = word.rstrip("/").rsplit("/", 1)[-1].lower()
    if base in (".env", ".envrc", "secrets") or base.startswith(".env.") or base.endswith(".env"):
        return True
    return re.search(r"(^|/)secrets(/|$)", word) is not None


def _glob_hits_secret(word, dotfiles_need_dot=True):
    if not GLOB.search(word):
        return False
    base = word.rstrip("/").rsplit("/", 1)[-1]
    for name in SECRET_NAMES:
        if dotfiles_need_dot and name.startswith(".") and not base.startswith("."):
            continue  # shell globs only match dotfiles when the pattern itself starts with a dot
        if glob_match(name, base):
            return True
    return False


def _whole_tree(word, base=None):
    """Could this path argument cover the whole project (or more)? Expansions cannot be resolved: yes."""
    if word in ("*", "./*", ".*", "~", "~/") or OPAQUE.search(word):
        return True
    full = os.path.realpath(os.path.join(base or os.getcwd(), os.path.expanduser(word)))
    root = _project_root()
    return full == root or root.startswith(full.rstrip(os.sep) + os.sep)


@functools.lru_cache(maxsize=1)
@functools.lru_cache(maxsize=1)
def guardrail_inodes():
    """(st_dev, st_ino) of every guardrail file and directory, bytecode and ``tests/__init__.py`` included, so a
    hard link or a symlink to one is still one. The same set guard_write uses (R6-05)."""
    return frozenset(PATTERNS.guardrail_inodes(_project_root()))


def _guardrail_ancestor(path):
    """Is ``path`` (absolute) the checkout, a directory above it, or a directory between it and a guardrail
    (``tests``, ``tools``, ``tools/pytest-qr-netguard/src``...)? Moving one aside recreates the guardrail paths
    with other content (R6-01)."""
    try:
        real = os.path.realpath(path)
    except (OSError, ValueError):
        return False
    root = _project_root()
    if real == root or root.startswith(real.rstrip(os.sep) + os.sep) or real == os.sep:
        return True
    if not real.startswith(root + os.sep):
        return False
    rel = real[len(root) + 1 :].replace(os.sep, "/").lower()
    return any(top.lower().startswith(rel + "/") for top in PATTERNS.GUARDRAIL_TOPS)


def _relative(real):
    """A resolved path relative to the project root when inside it (a checkout below a `.claude/worktrees/` or
    `secrets` directory is not itself a guardrail or a secret), else the absolute path."""
    root = _project_root()
    return real[len(root) + 1 :] if real.startswith(root + os.sep) else real


def hits_guardrail(path):
    """Is this (absolute) path a guardrail file, through any symlink or hard link?"""
    try:
        real = os.path.realpath(path)
    except (OSError, ValueError):
        return False
    if PROTECTED.search(_relative(real).replace("\\", "/")):
        return True
    try:
        st = os.stat(real)
    except (OSError, ValueError):
        return False
    return (st.st_dev, st.st_ino) in guardrail_inodes()


def hits_secret(path):
    try:
        real = os.path.realpath(path)
    except (OSError, ValueError):
        return False
    return _is_secret_path(_relative(real).replace("\\", "/"))


def unwrap(words):
    """The command a segment really runs: leading assignments, shell keywords and group openers, and wrapper
    words (with their options) removed. ``env`` with nothing left to run returns ``["env"]`` (a dump)."""
    i = 0
    while True:
        while i < len(words) and (ASSIGNMENT.match(words[i]) or words[i] in KEYWORDS):
            i += 1
        if i >= len(words):
            return []
        if re.fullmatch(r"=[A-Za-z_][\w.+-]*", words[i]):  # zsh: `=env` is the path of env (R4-01)
            words = [*words[:i], words[i][1:], *words[i + 1 :]]
        prog = _program(words[i])
        if prog == "env":
            j = i + 1
            while j < len(words):
                w = words[j]
                if w in ("-u", "--unset", "-C", "--chdir"):
                    j += 2
                elif w in ("-S", "--split-string") and j + 1 < len(words):
                    return unwrap(shlex.split(words[j + 1]) + words[j + 2 :])
                elif w.startswith(("--split-string=", "-S")) and len(w) > 2:
                    return unwrap(shlex.split(w.split("=", 1)[1] if w.startswith("--") else w[2:]) + words[j + 1 :])
                elif w.startswith("-") or ASSIGNMENT.match(w):
                    j += 1
                else:
                    break
            if j >= len(words):
                return ["env"]
            i = j
            continue
        if prog in RUNNERS:
            j = i + 1  # global options may come before `run` (`uv --directory X run ...`, R8-07)
            while j < len(words) and words[j].startswith("-") and words[j] != "-":
                j += 2 if words[j] in RUNNER_VALUE_OPTS or words[j] in RUNNER_DIR_OPTS else 1
            if words[j : j + 1] == ["run"]:
                j += 1
                while j < len(words) and words[j].startswith("-") and words[j] != "-":
                    j += 2 if words[j] in RUNNER_VALUE_OPTS or words[j] in RUNNER_DIR_OPTS else 1
                i = j
                continue
        if GLOB.search(words[i]):  # bash expands a glob in the program position too (/usr/bin/e?v is env)
            matches = expand_glob(words[i])
            if matches[0] != words[i]:
                return unwrap([matches[0], *words[i + 1 :]])
        if prog not in WRAPPER_VALUE_OPTS:
            return words[i:]
        takes_value, j = WRAPPER_VALUE_OPTS[prog], i + 1
        while j < len(words) and words[j].startswith("-") and words[j] != "-":
            j += 2 if words[j] in takes_value else 1
        j += WRAPPER_POSITIONALS.get(prog, 0)
        if prog == "flock" and j < len(words) and words[j] in ("-c", "--command"):
            return ["sh", "-c", *words[j + 1 :]]
        i = j


def _rule_words(cmd):
    """The command's words minus text that is only a message or a search pattern."""
    return [cmd[k] for k in _rule_indices(cmd)]


def _rule_indices(cmd):
    """Indexes of the command's words that are not only a message or a search pattern."""
    if not cmd:
        return []
    prog, args = _program(cmd[0]), cmd[1:]
    drop = set()
    if prog == "git" and args:
        sub, rest, off = args[0], args[1:], 2
        flags = {
            "commit": ("-m", "--message"),
            "tag": ("-m", "--message"),
            "merge": ("-m", "--message"),
            "notes": ("-m", "--message"),
            "log": ("--grep", "-S", "-G"),
            "rev-list": ("--grep", "-S", "-G"),
            "shortlog": ("--grep",),
        }.get(sub, ())
        for k, a in enumerate(rest):
            for f in flags:
                if a == f:
                    drop.add(off + k + 1)
                elif a.startswith(f + "=") or (len(f) == 2 and a.startswith(f) and len(a) > 2):
                    drop.add(off + k)
        if sub == "grep":
            drop |= {off + k for k in _pattern_positions(rest)}
    elif prog in SEARCHERS:
        drop |= {1 + k for k in _pattern_positions(args, prog)}
    return [k for k in range(len(cmd)) if k not in drop]


def _value_opts(prog):
    return RG_VALUE_OPTS if prog in ("rg", "ag") else GREP_VALUE_OPTS


def _pattern_positions(args, prog="grep"):
    """Indexes (within ``args``) of a grep-style search pattern: ``-e P`` values, else the first positional
    (option values such as ``-A 2`` or ``-t py`` are skipped)."""
    found, k = [], 0
    while k < len(args):
        a = args[k]
        if a in ("-e", "--regexp", "-f", "--file"):
            found.append(k + 1)
            k += 2
            continue
        if a.startswith("--regexp=") or (a.startswith("-e") and len(a) > 2):
            found.append(k)
        k += 1
    if found:
        return found
    k = 0
    while k < len(args):
        a = args[k]
        if a in _value_opts(prog):
            k += 2
            continue
        if not a.startswith("-"):
            return [k]
        k += 1
    return []


def _search_paths(args, pos, prog="grep"):
    """Positional path arguments of a grep-style command (not the pattern, not option values)."""
    paths, k = [], 0
    while k < len(args):
        a = args[k]
        if a in _value_opts(prog) or a in ("-e", "--regexp", "-f", "--file"):
            k += 2
            continue
        if not a.startswith("-") and k not in pos:
            paths.append(a)
        k += 1
    return paths


def _search_risky(prog, args):
    """A recursive search over the whole tree whose pattern could print credential lines from .env."""
    if prog == "git":  # git grep: tracked files only, unless told otherwise
        if not any(a in ("--untracked", "--no-index", "--no-exclude-standard") for a in args):
            return False
        args = args[1:]
    skips_hidden = prog in ("rg", "ag") and not any(
        a
        in (
            "--hidden",
            "-.",
            "--no-ignore",
            "--no-ignore-vcs",
            "--no-ignore-dot",
            "--no-ignore-files",
            "--unrestricted",
            "--skip-vcs-ignores",
            "-U",
        )
        or re.fullmatch(r"-u+", a)
        for a in args
    )
    recursive = prog in ("rg", "ag", "ack", "git") or any(
        a in ("-r", "-R", "--recursive", "-d=recurse", "--directories=recurse")
        or (a.startswith("-") and not a.startswith("--") and ("r" in a or "R" in a))
        for a in args
    )
    if not recursive:
        return False
    nocase = any(
        a in ("-i", "-y", "--ignore-case", "-S", "--smart-case") or (re.fullmatch(r"-[A-Za-z]+", a) and "i" in a)
        for a in args
    )
    pos = _pattern_positions(args, prog)
    pattern = " ".join(args[k] for k in pos if k < len(args))
    paths = _search_paths(args, set(pos), prog)
    if paths and not any(_whole_tree(p) for p in paths):
        return False
    if prog in ("grep", "egrep", "fgrep") and not _excludes_secrets(args):
        return True  # grep -r reads dotfiles: any pattern that matches a .env line would print it (R3-01)
    risky = bool(CRED_WORDS_UPPER.search(pattern) or CRED_ASSIGN.search(pattern) or BARE_CRED.fullmatch(pattern))
    risky = risky or (nocase and bool(CRED_WORDS.search(pattern)))
    if skips_hidden and not risky:
        return False
    return risky


def _excludes_secrets(args):
    """Does a recursive grep exclude .env files and the secrets directory?"""

    def values(opt):
        out = []
        for k, a in enumerate(args):
            if a.startswith(opt + "="):
                out.append(a.split("=", 1)[1])
            elif a == opt and k + 1 < len(args):
                out.append(args[k + 1])
        return out

    env = any(fnmatch.fnmatchcase(".env", v) and fnmatch.fnmatchcase(".env.local", v) for v in values("--exclude"))
    sec = any(fnmatch.fnmatchcase("secrets", v) for v in values("--exclude-dir"))
    return env and sec


def _dumps_environment(prog, args):
    names = [a for a in args if not a.startswith(("-", "+"))]
    if prog == "printenv":
        return not names or any(SECRET_VAR.search(n) or OPAQUE.search(n) for n in names)
    if prog == "env":
        return not args
    if prog == "set":
        return not args
    if prog in ("declare", "typeset", "local"):
        if any(a.startswith("-") and "p" in a for a in args):
            return not names or any(SECRET_VAR.search(n) for n in names)
        return not names and prog != "local"
    if prog == "export":
        return not names or "-p" in args
    if prog == "compgen":
        return any(a in ("-v", "-e", "-A") for a in args)
    if prog == "ps":  # BSD-style `e` (a dash-less word, also after dash options: `ps -o args e`) prints environments
        bare, skip = [], False
        for a in args:
            if skip:
                skip = False
            elif a in PS_VALUE_OPTS:
                skip = True  # its value (`-C pytest`, `-u claude`, `-o pid,etime`) is not an option (R6-07)
            elif not a.startswith("-"):
                bare.append(a)
        return any(re.fullmatch(r"[A-Za-z]+", a) is not None and "e" in a for a in bare)
    return False


PS_VALUE_OPTS = {
    "-C",
    "-u",
    "-U",
    "-g",
    "-G",
    "-o",
    "-O",
    "-p",
    "-q",
    "-t",
    "-s",
    "--sort",
    "--pid",
    "--ppid",
    "--user",
    "--User",
    "--group",
    "--Group",
    "--tty",
    "--sid",
    "--format",
    "--cols",
    "--rows",
    "--width",
    "--lines",
    "--columns",
    "--quick-pid",
}


FIND_TESTS = (
    "-name",
    "-iname",
    "-path",
    "-ipath",
    "-wholename",
    "-iwholename",
    "-regex",
    "-iregex",
    "-lname",
    "-ilname",
)
FIND_EXEC = ("-exec", "-execdir", "-ok", "-okdir")
FIND_WRITE = ("-delete", "-fprint", "-fprint0", "-fprintf", "-fls", *FIND_EXEC)


def _find_parts(args):
    """(start paths, [(test, pattern, negated, index of the pattern)], [command words run by -exec...], simple) of a
    find command. ``simple``: the tests are joined by "and" alone, each negated on its own or not at all, so a file
    passes when every one of them holds; with ``-o``, ``,`` or parentheses nothing is concluded from that."""
    starts, k = [], 0
    while k < len(args) and not args[k].startswith(("-", "(", "!")):
        starts.append(args[k])
        k += 1
    tests, execs, simple, negate = [], [], True, False
    while k < len(args):
        a = args[k]
        if a in ("!", "-not"):
            negate = not negate
            k += 1
            continue
        if a in ("-o", "-or", ",", "(", ")"):
            simple = False
        elif a in FIND_TESTS and k + 1 < len(args):
            tests.append((a, args[k + 1], negate, k + 1))
            k += 2
            negate = False
            continue
        elif a in FIND_EXEC:
            j = k + 1
            while j < len(args) and args[j] not in (";", "+"):
                j += 1
            execs.append(args[k + 1 : j])
            k = j + 1
            negate = False
            continue
        negate = False
        k += 1
    return starts or ["."], tests, execs, simple


def _find_samples(starts, state):
    """[(name, path)] of secret files as find would print them: each start path as it is written, then the path
    below it, the project's own place included when the start is above it. ``-path`` and ``-regex`` match that whole
    text, so a pattern anchored to ``/abs/repo`` or ``src/..`` is only seen this way (R10-03)."""
    root, out = _project_root(), []
    for start in starts:
        for shown in _expanded(start, state):
            prefixes = [shown]
            for real in _candidates(shown, state):
                below = os.path.relpath(root, os.path.realpath(real))
                if below != "." and not below.startswith(".."):
                    prefixes.append(os.path.join(shown, below))
            for prefix in prefixes:
                for name in SECRET_NAMES:
                    out += [(name, os.path.join(prefix, name)), (name, os.path.join(prefix, "x", name))]
                out.append((None, os.path.join(prefix, "secrets", "x")))
    return out


def _find_pattern_hits_secret(opt, pat, samples):
    """Could find's test ``opt pat`` accept a secret file, as find reads the pattern? (Errs to yes.) Besides the
    samples, the pattern's last component counts on its own (``./config/.e*``, ``"$DIR/.e*"``), unless it is a bare
    wildcard: then the directories before it say what it covers (``./src/*``, R9-05)."""
    if any(_find_test_matches(opt, pat, name, path) for name, path in samples):
        return True
    head, slash, tail = pat.rpartition("/")
    if not slash or tail in FIND_WILD:
        # a start or a directory the hook cannot resolve ("$DIR/secret?/*"): the last directory counts
        return bool(slash) and bool(OPAQUE.search(pat)) and _find_component_hits(opt, head.rpartition("/")[2])
    return _find_component_hits(opt, tail)


FIND_WILD = ("", "*", "**", ".*", ".+", "[^/]*", "[^/]+")


def _find_component_hits(opt, part):
    if part in FIND_WILD:
        return False
    if "regex" not in opt:
        return any(glob_match(name, part) for name in SECRET_NAMES)
    try:
        return any(re.fullmatch(part, name, re.I | re.S) for name in SECRET_NAMES)
    except re.error:  # half of a group: the samples have tried the whole pattern
        return False


def _find_test_matches(opt, pat, name, path):
    """Could find's test ``opt pat`` accept the file ``name`` it prints as ``path``? (Errs to yes; a file in
    secrets/ has no name to go by, None: only its path can match.)"""
    if "regex" in opt:
        try:
            return re.fullmatch(pat, path, re.I | re.S) is not None
        except re.error:
            return True
    if "name" in opt and "whole" not in opt:
        return name is not None and glob_match(name, pat)
    return glob_regex(pat, cross_slash=True).match(path) is not None


def _find_reaches_secret(tests, simple, samples):
    """Could a secret file pass the command's tests, so that its actions run on it? (Errs to yes.) ``-not -path
    './.git/*'`` keeps every other file, .env included."""
    if not simple:
        return any(neg or _find_pattern_hits_secret(opt, pat, samples) for opt, pat, neg, _ in tests)
    return any(
        all(_find_test_matches(opt, pat, name, path) != neg for opt, pat, neg, _ in tests) for name, path in samples
    )


@functools.lru_cache(maxsize=1)
@functools.lru_cache(maxsize=2)
def guardrail_files(bytecode=True):
    """Resolved paths of the guardrail files (for find, whose own matching decides what it acts on). Bytecode is
    included unless only deletion is at stake: a planted .pyc runs in place of its source (R5-01)."""
    root, out = _project_root(), []
    tops = (
        ".claude",
        os.path.join("tests", "_netguard.py"),
        os.path.join("tests", "__init__.py"),
        os.path.join("tests", "__pycache__"),
        os.path.join("tools", "pytest-qr-netguard"),
    )
    for top in tops:
        path = os.path.join(root, top)
        if os.path.isfile(path):
            out.append(os.path.realpath(path))
        for dirpath, dirnames, filenames in os.walk(path):
            if not bytecode:
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                if os.path.basename(dirpath) == "__pycache__":
                    continue
            out.extend(os.path.realpath(os.path.join(dirpath, f)) for f in filenames)
            if len(out) > 4096:
                break
    return tuple(out)


def _find_risky(args, state):
    """(reason, lists_secrets) for a find command. -exec over files that could include .env or secrets/, and any
    acting test (-delete, -exec, -fprint...) that could reach a guardrail file, are refused; the commands -exec
    runs are checked like any other command (R4-01)."""
    starts, tests, execs, simple = _find_parts(args)
    samples = _find_samples(starts, state)
    hits = any(_find_pattern_hits_secret(opt, pat, samples) for opt, pat, neg, _ in tests if not neg)
    executes = any(a in FIND_EXEC for a in args)
    whole = any(_whole_tree(s) for s in starts)
    if executes and (hits or (whole and (not tests or _find_reaches_secret(tests, simple, samples)))):
        return "find -exec over files that could include .env or secrets/ is not allowed", hits
    acting = [a for a in args if a in FIND_WRITE]
    if acting:
        loose = not simple or any(neg for _, _, neg, _ in tests)  # the action may run where a test fails
        files = guardrail_files(bytecode=any(a != "-delete" for a in acting))  # deleting a .pyc plants nothing
        for start in starts:
            for cand in _candidates(start, state) or [os.getcwd()]:
                real = os.path.realpath(cand)
                for g in files:
                    if g != real and not g.startswith(real.rstrip(os.sep) + os.sep):
                        continue
                    shown = (os.path.join(start, os.path.relpath(g, real)), g)
                    if (
                        loose
                        or not tests
                        or any(
                            _find_test_matches(opt, pat, os.path.basename(g), path)
                            for opt, pat, _, _ in tests
                            for path in shown
                        )
                    ):
                        return GUARDRAILS_REASON, hits
    for words in execs:
        reason = check(" ".join(shlex.quote(w) for w in words), state["depth"] + 1, state["ctx"])
        if reason:
            return reason, hits
    return None, hits


SED_E_CMD = re.compile(
    r"(^|[;{}\n])\s*(\d+|\$|/(?:[^/\\]|\\.)*/)?(\s*,\s*(\d+|\$|/(?:[^/\\]|\\.)*/))?\s*!?\s*e(\s|;|$)"
)
# The body's alternatives are disjoint (an escape, or one character that is neither the delimiter nor a backslash):
# with `(?!\1).` a backslash could be read either way, and an unclosed s command backtracked 2^n times (R8-04).
SED_S_CMD = re.compile(r"s([^\w\s\\])((?:\\.|(?!\1)[^\\])*)\1((?:\\.|(?!\1)[^\\])*)\1([A-Za-z0-9]*)")


def _sed_scripts(args):
    scripts, k, positional = [], 0, []
    while k < len(args):
        a = args[k]
        if a in ("-e", "--expression", "-f", "--file") and k + 1 < len(args):
            scripts.append(args[k + 1])
            k += 2
            continue
        if a.startswith(("--expression=", "--file=")):
            scripts.append(a.split("=", 1)[1])
        elif not a.startswith("-"):
            positional.append(a)
        k += 1
    if not scripts and positional:
        scripts.append(positional[0])
    return scripts


def _sed_executes(args):
    """GNU sed's `e` command and the `e` flag of `s` run shell commands (R4-01)."""
    for script in _sed_scripts(args):
        if SED_E_CMD.search(script) or any("e" in m.group(4) for m in SED_S_CMD.finditer(script)):
            return True
    return False


def _sed_read_only(args):
    """sed without -i whose script(s) write no file (no w/W command): reading a guardrail is fine."""
    if any(a.startswith("-i") or a.startswith("--in-place") for a in args):
        return False
    scripts = _sed_scripts(args)
    return not any(re.search(r"(^|[;}\s])[wW]\b|/w\s", s_) for s_ in scripts) and not any(
        PROTECTED.search(s_) for s_ in scripts
    )


def _read_only(prog, args):
    if prog in READERS:
        return True
    if prog == "sed":
        return _sed_read_only(args)
    if prog == "find":  # listing is reading; -delete, -exec and -fprint are not
        return not any(a in FIND_WRITE for a in args)
    if prog == "ruff" and args[:1] == ["check"]:
        return not any(
            a in ("--fix", "--fix-only", "--unsafe-fixes", "--add-noqa") or a.startswith(("--fix=", "--fix-only="))
            for a in args
        )
    if prog == "ruff" and args[:1] == ["format"]:
        return "--check" in args or "--diff" in args
    if prog in ("mypy", "pyright"):
        return True
    if prog == "git":
        return bool(args) and args[0] in GIT_READ_ONLY
    if INTERPRETER.match(prog) and args[:2] == ["-m", "json.tool"]:  # pretty-print to stdout (no outfile, R5-07)
        return len([a for a in args[2:] if not a.startswith("-")]) <= 1 and "--outfile" not in args
    if INTERPRETER.match(prog):  # running a guardrail script is fine; inline code touching it is not
        script = _python_script(args) if PYTHON.match(prog) else (args[0] if args else None)
        return script is not None and not script.startswith("-") and PROTECTED.search(script) is not None
    return False


# Python's options that take no value and run no code of their own: `python3 -I scripts/check_guardrails.py` runs
# the script like `python3 scripts/check_guardrails.py`, only more isolated (R9-05). -c, -m, -W, -X, -i and every
# long option are not among them.
PYTHON = re.compile(r"^(python|pypy)[0-9.]*$")
PYTHON_FLAGS = re.compile(r"-[bBdEIOPqRsSuvx]+")


def _python_script(args):
    """The script a python command runs, after options that take no value (None for -c, -m and the like)."""
    for a in args:
        if not PYTHON_FLAGS.fullmatch(a):
            return None if a.startswith("-") else a
    return None


def _contains_guardrail(word, state):
    """Does the directory ``word`` (resolved from every possible cwd) hold a guardrail file?"""
    files = guardrail_files()
    for c in _candidates(word, state):
        base = os.path.realpath(c)
        if os.path.isdir(base) and any(f.startswith(base.rstrip(os.sep) + os.sep) for f in files):
            return True
    return False


VAR_REF = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")


def _substitute(words, state):
    """Words with the variables the hook can know replaced: $HOME and ~, $PWD/~+ while the directory is known,
    and literal values assigned earlier in the command (``D=.claude; cp f "$D/x"``)."""
    ctx, out = state["ctx"], []
    for w in words:
        if w.startswith("~+"):
            w = "$PWD" + w[2:]
        elif w.startswith("~-"):
            w = "$OLDPWD" + w[2:]

        def value(m):
            name = m.group(1) or m.group(2)
            if name == "HOME":
                return os.path.expanduser("~")
            if name == "PWD" and len(ctx["cwds"]) == 1 and not ctx["unknown"]:
                return ctx["cwds"][0]
            known = state["vars"].get(name)
            return known if known is not None else m.group(0)

        out.append(VAR_REF.sub(value, w))
    return out


def _record_assignments(cmd, lead, state):
    """Remember NAME=literal assignments (standalone, as a command prefix, or via export/declare/local)."""
    words = list(lead)
    if cmd and _program(cmd[0]) in ("export", "declare", "typeset", "local", "readonly"):
        words += [w for w in cmd[1:] if ASSIGNMENT.match(w)]
    for w in words:
        if ASSIGNMENT.match(w):
            name, value = w.split("=", 1)
            state["vars"][name] = None if OPAQUE.search(value) else value


def _candidates(word, state):
    """Absolute paths a path word may name: brace variants and glob matches, from every directory the command
    may be in (a `cd` in a subshell or in a branch that did not run leaves several candidates)."""
    out = []
    if not word or OPAQUE.search(word):
        return out
    for v in brace_variants(word):
        v = os.path.expanduser(v) if v.startswith("~") else v
        for base in ["/"] if v.startswith("/") else state["ctx"]["cwds"]:
            for m in expand_glob(v, base) if GLOB.search(v) else [v]:
                out.append(os.path.normpath(os.path.join(base, m)))
    return out


def _path_words(words):
    """Each word, plus the value of a ``--option=value`` or ``name=value`` word (``dd of=PATH``)."""
    for w in words:
        yield w
        if "=" in w:
            yield w.split("=", 1)[1]


def _hits_guardrail_word(word, state):
    if PROTECTED.search(word):
        return True
    if OPAQUE.search(word) and word.rstrip("/").rsplit("/", 1)[-1].lower() in GUARDRAIL_BASENAMES:
        return True  # "$(echo .clau)de/settings.json": a computed directory, then a guardrail's name
    return any(hits_guardrail(c) for c in _candidates(word, state))


def _unknown_dir_risk(word, state):
    """After `cd` to a directory the hook cannot resolve, a relative path that could name a guardrail."""
    if not state["ctx"]["unknown"] or word.startswith(("/", "~", "-")) or not word:
        return False
    base = word.rstrip("/").rsplit("/", 1)[-1].lower()
    return (
        word in (".", "..") or word.startswith(("./", "../")) or bool(GLOB.search(word)) or base in GUARDRAIL_BASENAMES
    )


def _change_dir(prog, args, state):
    """Track the directories a `cd`/`pushd`/`popd` may move to (R4-01). Unresolvable moves mark the directory
    unknown; relative writes that could name a guardrail are then refused."""
    ctx = state["ctx"]
    targets = [a for a in args if not re.fullmatch(r"-[LPe@]+", a)]
    if (
        prog == "popd"
        or (targets and re.fullmatch(r"[+-]\d*", targets[0]))
        or os.environ.get("CDPATH")
        or "CDPATH" in state["vars"]
    ):
        ctx["unknown"] = True
        return
    target = targets[0] if targets else "~"
    if OPAQUE.search(target):
        ctx["unknown"] = True
        return
    for cand in _candidates(target, state):
        real = os.path.realpath(cand)
        # tracked whether or not it exists yet: an earlier step of the same command can create it (`mkdir -p /x &&
        # cd /x && pytest`), and a `cd` into a missing directory only fails (Phase 1 review round 8, R7-08's class)
        if real not in ctx["cwds"]:
            ctx["cwds"].append(real)


REDIR_OP = re.compile(r"(?:\d+|\{[A-Za-z_][A-Za-z0-9_]*\})?(&>>|&>|>>|>\||<>|>&|>)")


def _redirect_targets(words):
    """Write targets of every output redirection: ``>``, ``>>``, ``>|``, ``&>``, ``<>``, ``>&file``, with an fd
    number or ``{name}`` prefix, glued to other text or not (``x>f``, ``1<>f``, ``{fd}>f``; R4-01)."""
    out = []
    for k, w in enumerate(words):
        rest = w
        m = REDIR_OP.search(rest)
        while m:
            tail = rest[m.end() :]
            nxt = REDIR_OP.search(tail)
            target = tail[: nxt.start()] if nxt else tail
            if not target and not nxt:
                target = words[k + 1] if k + 1 < len(words) else ""
            if not (m.group(1) == ">&" and re.fullmatch(r"\d*-?", target)) and target:
                out.append(target)
            rest, m = tail, nxt
    return out


def _glob_and_expansion(word):
    """A path word with both a glob and an expansion the hook cannot resolve (``$D/.clau?e``)."""
    if re.search(r"\s", word) or word.startswith("-"):
        return False
    bare = re.sub(r"\$\(\(.*?\)\)|\$\{[^}]*\}|\$\([^)]*\)", "$", word)
    return bool(OPAQUE.search(bare) and GLOB.search(bare))


SHELL_OUT = re.compile(
    r"(?:\b(?:os\.(?:system|popen\d?|exec[a-z]*|spawn[a-z]*)|subprocess\.[A-Za-z_]+|pty\.spawn|commands\.getoutput"
    r"|asyncio\.create_subprocess_(?:shell|exec)|IO\.popen|Open3\.\w+|io\.popen|os\.execute)"
    r"|(?<![A-Za-z0-9_.])(?:system2?|popen\d?|shell_exec|passthru|proc_open|exec|spawn|execSync|execFileSync|spawnSync)"
    r"|(?<!platform)\.(?:system|popen\d?|execSync|execFileSync|spawnSync|execFile)|do\s+shell\s+script)"
    r"\s*(?=[(\s'\"`{\[])"
)
IMPORTED_SHELL_OUT = re.compile(
    r"(?<![A-Za-z0-9_.])(?:run|call|check_output|check_call|Popen|getoutput|getstatusoutput|exec|execFile|spawn|fork"
    r"|execSync|execFileSync|spawnSync)\s*\(|\.(?:exec|spawn|fork)\s*\("
)
STRING_LIT = re.compile(r"'((?:[^'\\\n]|\\.)*)'|\"((?:[^\"\\\n]|\\.)*)\"|`((?:[^`\\]|\\.)*)`")
QX = re.compile(r"\bqx\s*([{(\[/|!])|%x\s*([{(\[])")


def _call_args(code, i):
    """The argument text of a call whose name ends at ``code[i]``: the balanced (...) or up to the statement end."""
    j = i
    while j < len(code) and code[j] in " \t":
        j += 1
    if j < len(code) and code[j] == "(":
        depth, k, quote = 0, j, None
        while k < len(code):
            c = code[k]
            if quote:
                if c == "\\":
                    k += 2
                    continue
                quote = None if c == quote else quote
            elif c in "'\"`":
                quote = c
            elif c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    return code[j + 1 : k]
            k += 1
        return code[j + 1 :]
    end = re.search(r"[;\n|&)\]]|(?<=\w)['\"]", code[j:])
    return code[j : j + end.start()] if end else code[j:]


def _shell_outs(code):
    """(commands, computed) of inline code: the shell commands it runs, from string literals at system/exec/popen/
    subprocess/child_process calls, backticks, qx// and %x(), and awk pipes (R4-01). ``computed`` is True when a
    call's command is not a literal the hook can read."""
    cmds, computed = [], False
    calls = list(SHELL_OUT.finditer(code))
    if re.search(r"\b(subprocess|child_process|pty|commands)\b", code):
        calls += list(IMPORTED_SHELL_OUT.finditer(code))
    for m in calls:
        lits = ["".join(g) for g in STRING_LIT.findall(_call_args(code, m.end()))]
        args = _call_args(code, m.end()).strip()
        if lits:  # an argv list joined, and the first literal alone: execSync('env', {stdio: 'inherit'})
            cmds.extend({" ".join(lits), lits[0]})
        elif re.fullmatch(r"[\w./ -]+", args):  # Tcl/expect: `exec env`, `spawn env` take bare words
            cmds.append(args)
        elif m.group(0).strip().lstrip(".") not in ("exec", "spawn"):
            computed = True
    cmds += re.findall(r"(?<![\\\w])`([^`]*)`", code)
    for m in QX.finditer(code):
        opening = m.group(1) or m.group(2)
        closing = {"{": "}", "(": ")", "[": "]"}.get(opening, opening)
        end = code.find(closing, m.end())
        cmds.append(code[m.end() : end if end != -1 else len(code)])
    for m in re.finditer(r"\"([^\"]*)\"\s*\|&?\s*getline|\|&?\s*\"([^\"]*)\"", code):
        cmds.append(m.group(1) or m.group(2))
    return cmds, computed


def _git_config_risk(args, state):
    """`git -c key=value`, `--config-env` and `git config key value`: a value git runs as a command is checked as
    one (aliases with `!`, pagers, editors, ssh commands, diff/merge drivers...); keys that point git at hooks or
    config files it would load are refused (R4-01)."""
    pairs, k = [], 0
    while k < len(args) and args[k].startswith("-"):
        a = args[k]
        if a == "-c" and k + 1 < len(args):
            pairs.append(args[k + 1])
            k += 2
            continue
        if a.startswith(("--config-env", "--exec-path")):
            return "git options that load commands or config from elsewhere cannot be checked"
        k += 2 if a in ("-C", "--git-dir", "--work-tree", "--namespace") else 1
    rest = [a for a in args[k + 1 :] if not a.startswith("-")] if args[k : k + 1] == ["config"] else []
    if rest[:1] in (["set"], ["add"]):
        rest = rest[1:]
    if len(rest) >= 2:
        pairs.append(f"{rest[0]}={rest[1]}")
    for pair in pairs:
        key, _, value = pair.partition("=")
        if GIT_FILE_KEY.match(key):
            return "git config that loads hooks or config from a file cannot be checked"
        if GIT_COMMAND_KEY.match(key):
            reason = check(value.lstrip("!"), state["depth"] + 1, state["ctx"])
            if reason:
                return reason
    return None


def _pytest_args(prog, args):
    if prog in ("pytest", "py.test"):
        return args
    if INTERPRETER.match(prog) and prog.startswith(("python", "pypy")):
        for k, a in enumerate(args):
            if a == "-m" and args[k + 1 : k + 2] in (["pytest"], ["py.test"]):
                return args[k + 2 :]
            if a in ("-mpytest", "-mpy.test"):
                return args[k + 1 :]
    return None


PYTEST_INI_OK = {"log_cli", "log_cli_level", "log_level", "console_output_style", "verbosity_assertions"}


def _inside_project(path):
    root = _project_root()
    real = os.path.realpath(path)
    return real == root or real.startswith(root + os.sep)


def _pytest_options(args):
    """(option, value, position) for pytest's options, read as argparse reads them: a short group's flags up to
    the first option that takes a value, whose value is the rest of the word or the next word (``-qo addopts=``,
    ``-qpno:x``, R8-07); a long option's ``=value`` or next word. Positional words come as (None, word, k): a value
    is never taken for a test path or an ``@argfile`` (``-k @foo``, R8-15)."""
    out, k = [], 0
    while k < len(args):
        a = args[k]
        if a.startswith("--"):
            name, eq, value = a.partition("=")
            if eq:
                out.append((name, value, k))
            elif name in PYTEST_VALUE_OPTS and k + 1 < len(args):
                out.append((name, args[k + 1], k))
                k += 1
            else:
                out.append((name, None, k))
        elif a.startswith("-") and len(a) > 1:
            for j, ch in enumerate(a[1:], start=1):
                if ch in PYTEST_SHORT_VALUES:
                    rest = a[j + 1 :]
                    if rest:
                        out.append(("-" + ch, rest, k))
                    elif k + 1 < len(args):
                        out.append(("-" + ch, args[k + 1], k))
                        k += 1
                    else:
                        out.append(("-" + ch, "", k))
                    break
                out.append(("-" + ch, None, k))
        else:
            out.append((None, a, k))
        k += 1
    return out


def _pytest_foreign_config(args, state):
    """A config file other than the project's own ``pyproject.toml`` (``-c``/``--config-file``, resolved from every
    directory the command may be in: ``-c /tmp/x/pyproject.toml`` is foreign), an ``@argfile`` (pytest reads
    options from it), an ini override of anything but logging and output (``-o addopts=@file``, ``-qo addopts=``,
    ``-o python_files=...``), a run from a directory outside the project, or a test path outside it, existing or not
    (pytest takes its config from the paths' common ancestor) (R5-02, R6-02, R7-08, R8-07)."""
    project = os.path.join(_project_root(), "pyproject.toml")
    ctx = state["ctx"]
    if ctx.get("unknown") or any(not _inside_project(cwd) for cwd in ctx["cwds"]):
        return True
    for opt, value, _k in _pytest_options(args):
        if opt is None:  # a test path (or an @argfile)
            if value.startswith("@") or OPAQUE.search(value):
                return True
            target = value.split("::", 1)[0]
            for base in ["/"] if target.startswith("/") else ctx["cwds"]:
                if not _inside_project(os.path.join(base, os.path.expanduser(target))):
                    return True
            continue
        overrides = opt in ("-o", "--override-ini")
        if overrides and (value is None or value.split("=", 1)[0].strip().lower() not in PYTEST_INI_OK):
            return True
        if opt in ("-c", "--config-file", "-C"):
            if not value or OPAQUE.search(value):
                return True
            for base in ["/"] if value.startswith("/") else ctx["cwds"]:
                if os.path.realpath(os.path.join(base, os.path.expanduser(value))) != project:
                    return True
    return False


def _pytest_drops_plugin(args):
    """`-p no:NAME` (also glued, ``-qpno:NAME``) for anything but a few harmless plugins: the qr_netguard guard is
    not one of them (R4-02, R8-07)."""
    for opt, value, _k in _pytest_options(args):
        if opt == "-p" and value:
            dropped = value.split(":", 1)[1].strip() if value.replace(" ", "").startswith("no:") else None
            if dropped is not None and dropped not in PYTEST_NO_OK:
                return True
    return False


def _runner_elsewhere(words, state):
    """The command runs from a directory outside the project: a runner's ``--directory``/``--project`` (before or
    after ``run``), ``env -C``/``--chdir``, ``sudo -D``/``--chdir``, or ``UV_PROJECT``/``UV_WORKING_DIR`` and the
    like assigned in front of it (R7-08, R8-07)."""
    values = []
    for i, w in enumerate(words):
        m = DIR_VARS.fullmatch(w)
        if m:
            values.append(m.group(3))
        prog = _program(w)
        opts = RUNNER_DIR_OPTS if prog in RUNNERS else ("-C", "--chdir") if prog == "env" else ("-D", "--chdir")
        if prog not in RUNNERS and prog not in ("env", "sudo"):
            continue
        for k in range(i + 1, len(words)):
            a = words[k]
            if a in opts and k + 1 < len(words):
                values.append(words[k + 1])
            elif a.startswith(tuple(o + "=" for o in opts if o.startswith("--"))):
                values.append(a.split("=", 1)[1])
            elif prog == "sudo" and a.startswith("-D") and len(a) > 2:
                values.append(a[2:])
    for value in values:
        if not value or OPAQUE.search(value) or state["ctx"].get("unknown"):
            return True
        for base in ["/"] if value.startswith("/") else state["ctx"]["cwds"]:
            if not _inside_project(os.path.join(base, os.path.expanduser(value))):
                return True
    return False


def _pytest_writes(args, k):
    """Is ``args[k]`` (a word that names a guardrail) something pytest writes or loads config from, rather than a
    test path it reads (``pytest tests/*.py`` reads tests/_netguard.py, R4-07)?"""
    a = args[k]
    return a.startswith("-") or (k > 0 and args[k - 1] in PYTEST_WRITE_OPTS)


def _quantradar_words(prog, args):
    """The words after the program when this runs quantradar's CLI (the console script or ``python -m
    quantradar...``), else None."""
    if prog.lower() == "quantradar":
        return args
    if INTERPRETER.match(prog) and prog.startswith(("python", "pypy")):
        for k, a in enumerate(args):
            if a == "-m" and k + 1 < len(args):
                return args[k + 2 :] if args[k + 1].split(".")[0].lower() == "quantradar" else None
            if a.startswith("-m"):
                return args[k + 1 :] if a[2:].split(".")[0].lower() == "quantradar" else None
            if not a.startswith("-"):
                return None
    return None


def _quantradar_gate(prog, args):
    """``kill-switch ... clear`` and ``trade ... live`` in any spelling: the subcommand is the first word after
    the group that is not an option, the way click parses it (``kill-switch -- clear`` runs ``clear``, R6-04)."""
    words = _quantradar_words(prog, args)
    if words is None:
        return None
    plain = [w for w in words if not w.startswith("-")]
    for group, sub, reason in (
        ("kill-switch", "clear", "only a human operator may clear the kill switch"),
        ("trade", "live", "`quantradar trade live` is reserved for a human operator"),
    ):
        if group in plain:
            rest = plain[plain.index(group) + 1 :]
            if rest and (rest[0] == sub or OPAQUE.search(rest[0])):
                return reason
    return None


def _xargs_wrapper(words):
    """`... | xargs nice` and friends: xargs appends its input as the wrapper's program (R5-04)."""
    for k, w in enumerate(words):
        if _program(w) == "xargs":
            rest = [x for x in words[k + 1 :] if not x.startswith("-")]
            return bool(rest) and (_program(rest[0]) in WRAPPER_VALUE_OPTS or _program(rest[0]) in ("env", "xargs"))
    return False


def _feeds_shell(words, cmd, state):
    """A shell or eval whose commands come from its input, a heredoc, a here-string, a process substitution or
    xargs: the hook cannot read them."""
    if state.get("piped") or any(w.startswith("<") or w.endswith(("<", ">")) or PROCSUB in w for w in cmd[1:]):
        return True
    return any(_program(w) == "xargs" for w in words[: len(words) - len(cmd)])


STATE_REASON = (
    "the execution plane's state (the kill switch, execution.db, the audit vault) is not deleted, moved or written "
    "by the agent"
)
INTERPRETER_REASON = (
    "creating or replacing a program that runs by name (in a PATH directory or a virtual environment) would change "
    "what hooks, shells and runners run"
)


def _state_or_interpreter(words, state):
    """The reason when a word names the execution plane's state or would replace an interpreter that runs by name
    (R7-05, R8-05, R8-07); globs are expanded first (``rm -f data/K*``)."""
    for w in words:
        for c in _candidates(w, state):
            if _holds_state(c):
                return STATE_REASON
            if PATTERNS.replaces_interpreter(c):
                return INTERPRETER_REASON
    return None


def _write_targets(prog, args):
    """The words a writing command writes to: a copy's destination (the last word, or ``-t DIR``), every operand of
    tee, touch, chmod and the like, dd's ``of=``, curl's ``-o`` and wget's ``-O``."""
    named = [a for a in args if not a.startswith("-")]
    if prog in ("cp", "install", "ln", "rsync", "ditto", "mv"):
        for k, a in enumerate(args):
            if a in ("-t", "--target-directory") and k + 1 < len(args):
                return [args[k + 1]]
            if a.startswith("--target-directory="):
                return [a.split("=", 1)[1]]
        return named[-1:]
    if prog == "dd":
        return [a[3:] for a in args if a.startswith("of=")]
    if prog in ("curl", "wget"):
        flags = ("-o", "--output") if prog == "curl" else ("-O", "--output-document")
        return [args[k + 1] for k, a in enumerate(args[:-1]) if a in flags]
    if prog == "sqlite3":
        return named[:1]
    return named


def _sqlite_writes(args):
    """sqlite3 on a database with no SQL to read (it would read commands from its input), a dot-command or SQL that
    is not a plain query."""
    named = [a for a in args if not a.startswith("-")]
    if len(named) < 2:
        return True
    sql = " ".join(named[1:]).strip()
    return sql.startswith(".") or not re.match(r"(?is)\s*(select|with|explain|pragma\s+\w+\s*;?\s*$)", sql)


def _git_removes_ignored(args):
    """`git clean` with -x/-X (ignored files go too: the data directory) and `git stash --all` (R8-07)."""
    sub = next((a for a in args if not a.startswith("-")), None)
    rest = args[args.index(sub) + 1 :] if sub else []
    if sub == "clean":
        return any(a in ("-x", "-X") or re.fullmatch(r"-[A-Za-z]*[xX][A-Za-z]*", a) for a in rest)
    if sub == "stash":
        return any(a in ("-a", "--all") or re.fullmatch(r"-[A-Za-z]*a[A-Za-z]*", a) for a in rest)
    return False


def check_segment(words, depth, state):
    words = _substitute(words, state)
    for target in _redirect_targets(words):
        if _hits_guardrail_word(target, state) or _unknown_dir_risk(target, state):
            return GUARDRAILS_REASON
        if _is_secret_path(target) or any(hits_secret(c) for c in _candidates(target, state)):
            return "reading, copying or listing .env files or secrets/ is not allowed"
        reason = _state_or_interpreter([target], state)  # `: > data/execution.db`, `> ~/.local/bin/python3`
        if reason:
            return reason
    cmd = unwrap(words)
    if words and words[0] in ("while", "until") and "read" in words:
        state["pipes_names"] = True
    lead = words[: len(words) - len(cmd)] if cmd else words
    rules = _rule_indices(cmd) if cmd else []
    path_words = lead + [cmd[k] for k in rules] if cmd else words  # not messages/patterns
    find = _find_parts(cmd[1:]) if cmd and _program(cmd[0]) == "find" else None
    tests = {i + 1: (opt, neg and find[3]) for opt, _, neg, i in find[1]} if find else {}
    samples = _find_samples(find[0], state) if tests else []
    test_of = [None] * len(lead) + [tests.get(k) for k in rules] if cmd else [None] * len(words)
    for k, w in enumerate(path_words):  # (no zip(strict=): the hook runs on whatever python3 the system has)
        test = test_of[k]
        for v in _expanded(w, state):
            if v.startswith("/proc") and GLOB.search(w):
                return "a glob under /proc could reach a process environment"
            if _is_secret_path(v):
                return "reading, copying or listing .env files or secrets/ is not allowed"
            # find matches its tests' patterns itself, by its own rules (`-path './src/*'` names only what is under
            # ./src): they are read that way, not as globs the shell would expand (R9-05). A test that only leaves
            # files out (`! -name '.*'`) names none
            if test is None and _glob_hits_secret(v):
                return f"the glob {w!r} could match a secret file"
            if test is not None and not test[1] and _find_pattern_hits_secret(test[0], v, samples):
                return f"find's pattern {w!r} could match a secret file"
            if PROC_ENVIRON.search(v):
                return "dumping a process environment could leak credentials"
        resolved = _candidates(w, state)
        if any(hits_secret(c) for c in resolved):
            return "reading, copying or listing .env files or secrets/ is not allowed"
        if any(PROC_ENVIRON.search(c) for c in resolved):  # `cd /proc/self && cat environ` (R5-04)
            return "dumping a process environment could leak credentials"
    rule_text = " ".join(lead + _rule_words(cmd))
    state.setdefault("texts", []).append(rule_text)
    for variant in brace_variants(rule_text):
        for rx, reason in TEXT_RULES:
            if rx.search(variant):
                return reason
        if _sql_writes_state(variant):
            return SQL_STATE_REASON
    for w in lead + (cmd[1:] if cmd and _program(cmd[0]) in ("export", "declare", "typeset", "local") else []):
        if CODE_FILE_VARS.match(w):
            return "BASH_ENV, ENV, LD_PRELOAD and similar make a program run code the hook cannot read"
        if COMMAND_VARS.match(w):
            reason = check(w.split("=", 1)[1].lstrip("|"), depth + 1, state["ctx"])
            if reason:
                return reason
    _record_assignments(cmd, lead, state)
    if any(_program(w) == "xargs" for w in lead):
        state["pipes_names"] = True
    if _xargs_wrapper(words):
        return "xargs feeding a wrapper runs a program read from its input; the hook cannot tell which"
    if not cmd:
        return None
    prog, args = _program(cmd[0]), cmd[1:]
    if OPAQUE.search(cmd[0]):
        return "the program to run is computed by an expansion; the hook cannot tell what runs"
    reason = _quantradar_gate(prog, args)
    if reason:
        return reason
    ssh_tty = prog == "ssh" and any(re.fullmatch(r"-[A-Za-z]*t[A-Za-z]*", a) for a in args)
    wrapped = prog in PTY_WRAPPERS or ssh_tty or any(_program(w) in PTY_WRAPPERS for w in lead)
    if wrapped and QUANTRADAR.search(" ".join(cmd)):  # a pty satisfies the "interactive terminal" the gates ask for
        return "running quantradar under a pseudo-terminal wrapper is reserved for a human operator"
    if LOADER.fullmatch(prog):
        return "running a program through the dynamic loader hides what runs"
    if prog in DEBUGGERS and any(
        a
        in (
            "-ex",
            "-x",
            "-ix",
            "-iex",
            "--eval-command",
            "--init-eval-command",
            "--command",
            "--init-command",
            "-batch",
            "--batch",
            "-o",
            "-s",
            "--source",
        )
        or a.startswith(("--eval-command=", "--command=", "-ex=", "--source="))
        for a in args
    ):
        return "a scripted debugger can run shell commands the hook cannot check"
    if prog in PATH_CHANGERS:
        for a in args:
            if a.startswith("-") and a != "-":
                continue
            if any(_guardrail_ancestor(c) for c in _candidates(a, state)):
                return GUARDRAILS_REASON + "; moving, deleting or re-linking a directory above one recreates it"
    linked_copy = prog == "cp" and any(
        a in ("--link", "--symbolic-link") or re.fullmatch(r"-[A-Za-z]*[ls][A-Za-z]*", a) for a in args
    )
    named = [a for a in args if not a.startswith("-")]
    if linked_copy and any(_contains_guardrail(a, state) or _hits_guardrail_word(a, state) for a in named):
        return GUARDRAILS_REASON + "; a linked copy shares the guardrail files' inodes"
    if prog == "pre-commit" and args[:1] == ["run"]:
        named = [a for a in args[1:] if not a.startswith("-")]
        if "--files" not in args or any(_hits_guardrail_word(a, state) or _contains_guardrail(a, state) for a in named):
            return GUARDRAILS_REASON + "; pre-commit rewrites files in place: run the gates directly"
    if cmd[0].startswith("/proc/"):
        return "running a program through /proc hides what runs"
    if prog in ("busybox", "toybox") and args and not args[0].startswith("-"):
        return check(" ".join(shlex.quote(a) for a in args), depth + 1, state["ctx"])
    if not INTERPRETER.match(prog) and prog not in SEARCHERS and prog != "sed":
        for w in _path_words(path_words):
            if _glob_and_expansion(w):
                return f"the glob in {w!r} sits next to an expansion the hook cannot resolve; write the path out"
    if prog in ("cd", "pushd", "popd", "chdir"):
        _change_dir(prog, args, state)
        return None
    if prog == "ruff" and args[:1] in (["check"], ["format"]) and not _read_only(prog, args):
        targets = [a for a in args[1:] if not a.startswith("-")] or ["."]
        if any(_contains_guardrail(t, state) for t in targets):  # ruff --fix / format rewrite files in place (R5-07)
            return GUARDRAILS_REASON + "; fix or format the other paths explicitly"
    if prog == "shopt" and any(a in GLOB_SHOPTS for a in args):
        return "shell options that change what a glob matches are not allowed (the hook could not see the matches)"
    if prog in SHELLS:
        for k, a in enumerate(args):
            if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a):
                if k + 1 >= len(args) or _feeds_shell(words, cmd, state):
                    return "a shell whose commands come from its input cannot be checked; pass them with -c"
                return check(args[k + 1], depth + 1, state["ctx"])
        if not [a for a in args if not a.startswith("-")] or _feeds_shell(words, cmd, state):
            return "a shell reading commands from a pipe, heredoc or here-string cannot be checked; use -c"
        return None
    if prog in ("eval", "source", "."):
        if prog == "eval" and not _feeds_shell(words, cmd, state):
            return check(" ".join(args), depth + 1, state["ctx"])
        if prog == "eval" or _feeds_shell(words, cmd, state) or any(re.match(r"/dev/(stdin|fd/)", a) for a in args):
            return f"{prog} of commands the hook cannot read is not allowed"
    if prog == "script" or prog in ("su", "runuser", "sg"):
        for k, a in enumerate(args):
            short_c = re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a) is not None
            if (short_c or a in ("--command", "--session-command")) and k + 1 < len(args):
                return check(args[k + 1], depth + 1, state["ctx"])
            if a.startswith(("--command=", "--session-command=")):
                return check(a.split("=", 1)[1], depth + 1, state["ctx"])
    if prog in ("tmux", "screen"):
        if any(a in ("send-keys", "send", "paste-buffer", "pasteb", "stuff", "-X") for a in args):
            return "typing into another shell cannot be checked"
        reason = check(" ".join(shlex.quote(a) for a in args if not a.startswith("-")), depth + 1, state["ctx"])
        if reason:
            return reason
    if prog == "parallel":
        upto = args.index(":::") if ":::" in args else len(args)
        reason = check(" ".join(shlex.quote(a) for a in args[:upto] if not a.startswith("-")), depth + 1, state["ctx"])
        if reason:
            return reason
    if prog == "sed" and _sed_executes(args):
        return "sed's e command runs shell commands the hook cannot check"
    if prog == "git":
        reason = _git_config_risk(args, state)
        if reason:
            return reason
    pytest_args = _pytest_args(prog, args)
    if pytest_args is not None and (
        _pytest_drops_plugin(pytest_args)
        or _pytest_foreign_config(pytest_args, state)
        or _runner_elsewhere(words, state)
    ):
        return (
            "tests must stay offline: `-p no:` may only drop harmless plugins, never the qr_netguard guard, and "
            "pytest reads its options from the project's pyproject.toml only (run it from the project, with no other "
            "-c file, no @argfile, no -o override of its options and no test path or uv --directory elsewhere)"
        )
    if INTERPRETER.match(prog):
        state["interpreter"] = True
    if prog in DELETERS:
        reason = _state_or_interpreter([a for a in args if not a.startswith("-")], state)
        if reason == STATE_REASON:
            return reason
    if prog in STATE_WRITERS | PATH_WRITERS:
        targets = _write_targets(prog, args)
        reason = _state_or_interpreter(targets, state)
        if reason and (prog != "sqlite3" or _sqlite_writes(args)):
            return reason
    if prog == "git" and _git_removes_ignored(args):
        return STATE_REASON + "; git clean -x/-X and git stash --all remove ignored files such as the data directory"
    if prog == "find" and any(a in FIND_WRITE for a in args):
        starts = _find_parts(args)[0] or ["."]
        if _state_or_interpreter(starts, state) == STATE_REASON:
            return STATE_REASON
    removes = prog in ARCHIVERS and any(a == "--remove-files" or a.startswith("--delete") for a in args)
    if removes and _state_or_interpreter([a for a in args if not a.startswith("-")], state) == STATE_REASON:
        return STATE_REASON
    touching = [k for k in _rule_indices(cmd) if any(_hits_guardrail_word(v, state) for v in _path_words([cmd[k]]))]
    lead_touches = any(_hits_guardrail_word(w, state) for w in _path_words(lead))
    if pytest_args is not None:
        offset = len(cmd) - len(pytest_args)
        writes = any(k < offset or _pytest_writes(pytest_args, k - offset) for k in touching)
    else:
        writes = bool(touching) and not _read_only(prog, args)
    if (lead_touches and not _read_only(prog, args)) or writes:
        return GUARDRAILS_REASON
    if not _read_only(prog, args) and any(_unknown_dir_risk(w, state) for w in args):
        return GUARDRAILS_REASON
    if _dumps_environment(prog, args):
        return "dumping the environment could leak credentials"
    xargs_fed = any(_program(w) == "xargs" for w in lead)
    if xargs_fed and prog in ("printenv", "env", "export", "declare", "typeset", "set", "compgen"):
        return "variable names fed by xargs could name credentials"
    if prog == "while" and "read" in args:
        state["pipes_names"] = True
    if prog in ARCHIVERS:
        base = None
        for k, a in enumerate(args):
            if a in ("-C", "--directory") and k + 1 < len(args):
                base = os.path.join(os.getcwd(), args[k + 1])
            elif a.startswith("--directory="):
                base = os.path.join(os.getcwd(), a.split("=", 1)[1])
            elif (
                not a.startswith("-")
                and (k == 0 or args[k - 1] not in ("-C", "--directory", "-f", "--file"))
                and _whole_tree(a, base)
            ):
                return "archiving or syncing the whole tree could capture .env and secrets/"
    recursive_copy = prog == "cp" and any(
        a in ("--archive", "--recursive") or re.fullmatch(r"-[A-Za-z]*[rRa][A-Za-z]*", a) for a in args
    )
    if recursive_copy and any(_whole_tree(a) for a in args if not a.startswith("-")):
        return "copying the whole tree could capture .env and secrets/"
    if prog == "find":
        reason, lists = _find_risky(args, state)
        if reason:
            return reason
        state["lists_secrets"] = state.get("lists_secrets", False) or lists
    searches = prog in SEARCHERS or (prog == "git" and args[:1] == ["grep"])
    if searches and _search_risky(prog, args):
        return (
            "a recursive search over the whole tree reads .env files; exclude them (--exclude='.env*' "
            "--exclude-dir=secrets) or search specific paths"
        )
    return None


def _expanded(word, state):
    """A word as bash may see it: brace variants, each glob expanded on the filesystem from every directory the
    command may be in."""
    out = []
    for v in brace_variants(word):
        out.append(v)
        if GLOB.search(v):
            for base in state["ctx"]["cwds"]:
                out.extend(m for m in expand_glob(v, base) if m != v)
    return out


def check(command, depth=0, ctx=None):
    """The reason to block ``command``, or None. ``ctx`` carries what a parent command knows: the directories it
    may be in (shared, so a `cd` anywhere widens them) and whether one of them is unknown."""
    if depth > 4:
        return "the command nests shells too deeply to check"
    try:
        segments, piped, lines = normalise(command)
    except ValueError as exc:
        return f"the command could not be parsed safely ({exc})"
    ctx = ctx if ctx is not None else {"cwds": [os.path.realpath(os.getcwd())], "unknown": False}
    state = {"depth": depth, "ctx": ctx, "vars": {}}
    scan = "\n".join(lines)
    if EXTGLOB.search(_blank_quotes(scan)):
        return "extended glob patterns cannot be checked; list the paths instead"
    for body in substitutions(scan):  # $(...), backticks and <(...) run before the command itself
        reason = check(body, depth + 1, ctx)
        if reason:
            return reason
    for seg, after_pipe in zip(segments, piped, strict=True):
        state["piped"] = after_pipe
        reason = check_segment(seg, depth, state)
        if reason:
            return reason
    # Variables set in one segment are used in another, so an opaque expansion anywhere in a command that
    # mentions a sensitive word anywhere fails closed (A=ALLOW_; B=LIVE_TRADING; export "$A$B=true").
    joined = " ".join(state.get("texts", []))
    if (OPAQUE.search(joined) or BRACE.search(joined)) and SENSITIVE.search(joined):
        return "an expansion next to a sensitive word could hide what runs; write the command out literally"
    if state.get("interpreter"):  # inline code and heredocs span segments: scan the whole command
        full = " ".join(" ".join(seg) for seg in segments)
        raw = unquote_ansi(command)
        for rx, reason in CODE_RULES:
            if rx.search(full) or rx.search(raw):
                return reason
        if _sql_writes_state(full) or _sql_writes_state(raw):
            return SQL_STATE_REASON
        reason = _code_touches_guardrail(raw, state)
        if reason:
            return reason
        commands, computed = _shell_outs(raw)
        for cmd in commands:
            reason = check(cmd, depth + 1, ctx)
            if reason:
                return reason
        if computed:
            return "inline code that runs a computed shell command cannot be checked; run the command directly"
    if state.get("lists_secrets") and state.get("pipes_names"):
        return "piping names of .env files or secrets/ into another command is not allowed"
    if _writes_guard_off(segments, command):
        return "options that switch off the offline test guard may not be written into a config file"
    return None


CODE_WRITES = re.compile(
    r"(?i)\b(open|fopen|fdopen|write_text|write_bytes|writeFile\w*|appendFile\w*|createWriteStream|truncate|touch"
    r"|mkdir|makedirs|copy\w*|copyfile|copytree|move|rename\w*|replace|unlink\w*|remove|rmdir|rmtree|rm\w*"
    r"|link|symlink\w*|hardlink_to|symlink_to|link_to|chmod|lchmod|chown|lchown|chflags|utime|mknod|sysopen)\b"
    r"|>>?\s*['\"$]|\bprint\s*\{|\bsystem\b|\bexec\b"
)
CODE_MOVES = re.compile(
    r"(?i)\b(rename\w*|replace|move|rmtree|rmdir|remove|unlink\w*|rm\w*|link|symlink\w*|hardlink_to|symlink_to"
    r"|link_to|chmod|lchmod|chown|lchown|chflags)\b"
)


def _literals(code, depth=0):
    """String literals in ``code``, and the literals inside those (``-c "os.link('tests/__init__.py', ...)"``), each
    also with its escapes decoded (``'\\x2eclaude'``) and joined with the literals right after it (``'tes' 'ts'``,
    ``'tes' + 'ts'``) (R8-07)."""
    out = []
    matches = list(STRING_LIT.finditer(code))
    values = [next(g for g in m.groups() if g is not None) for m in matches]
    for i, value in enumerate(values):
        joined = value
        for j in range(i + 1, len(matches)):
            if not re.fullmatch(r"[\s+]*", code[matches[j - 1].end() : matches[j].start()]):
                break
            joined += values[j]
            out.append(joined)
        out.append(value)
        if depth < 3 and any(q in value for q in "'\"`"):
            out += _literals(value, depth + 1)
    decoded = []
    for v in out:
        if "\\" in v:
            try:
                decoded.append(codecs.decode(v, "unicode_escape"))
            except (UnicodeDecodeError, ValueError):
                decoded.append(PATTERNS.decode_escapes(v))
    return out + decoded


def _code_touches_guardrail(code, state):
    """Interpreter code (inline, a heredoc or a here-string) that names a guardrail and can write, or names a
    directory above one (``tests``, ``tools``, the checkout) and can move, delete, link or re-permission it
    (R7-07). Paths it computes are a documented residual: the lock is the boundary for those."""
    if not CODE_WRITES.search(code):
        return None
    for value in _literals(code):
        if not value or len(value) > 4096:
            continue
        if PROTECTED.search(value) or PATTERNS.GUARDRAIL_PATH.search(value.replace("\\", "/")):
            return GUARDRAILS_REASON
        for base in ["/"] if value.startswith("/") else state["ctx"]["cwds"]:
            path = os.path.join(base, os.path.expanduser(value))
            if PATTERNS.replaces_interpreter(path):  # open(os.path.expanduser('~/.local/bin/python3'), 'w') (R8-05)
                return INTERPRETER_REASON
            if os.path.basename(path) in STATE_FILES:
                return STATE_REASON
        if not CODE_MOVES.search(code):
            continue
        for base in ["/"] if value.startswith("/") else state["ctx"]["cwds"]:
            try:
                if _guardrail_ancestor(os.path.join(base, os.path.expanduser(value))):
                    return GUARDRAILS_REASON
            except (OSError, ValueError):
                return GUARDRAILS_REASON
    return None


def _holds_state(path):
    """Is ``path`` the execution plane's state (the kill switch's sentinel, ``execution.db``, the audit vault), or a
    directory holding it within two levels? Deleting or moving it clears the kill switch (R7-05)."""
    try:
        real = os.path.realpath(path)
    except (OSError, ValueError):
        return True
    if os.path.basename(real) in STATE_FILES:
        return True
    if not os.path.isdir(real):
        return False
    for dirpath, dirnames, filenames in os.walk(real):
        if STATE_FILES & set(filenames):
            return True
        if dirpath.count(os.sep) - real.count(os.sep) >= 1:
            dirnames[:] = []
    return False


def _printf_texts(segments):
    """What each ``printf FORMAT ARGS...`` writes, with ``%s``/``%b``/``%c``/``%d`` filled from its arguments, so a
    guard-off option split across them is still seen (R7-08)."""
    out = []
    for seg in segments:
        words = unwrap(seg)
        if not words or _program(words[0]) != "printf":
            continue
        args = words[1:]
        if args[:1] == ["-v"]:
            args = args[2:]
        if args[:1] == ["--"]:
            args = args[1:]
        if not args:
            continue
        out.append(_printf_fill(args[0], args[1:]))
    return out


def _printf_fill(fmt, args):
    values = iter(args)

    def one(m):
        return "%" if m.group(1) == "%" else next(values, "")

    return re.sub(r"%(%|[-+ #0]*\d*(?:\.\d+)?[sbcdiuxXoq])", one, fmt)


def _writes_guard_off(segments, command):
    """A config-like file named anywhere in the command (a redirect target, ``tee``'s argument...) while the
    command's text, a heredoc body included and escapes decoded, switches the offline guard off (R6-02)."""
    texts = [unquote_ansi(command), *_printf_texts(segments)]
    texts += [PATTERNS.decode_escapes(t) for t in texts]
    if not any(PATTERNS.GUARD_OFF.search(t) or PATTERNS.ADDOPTS_ARGFILE.search(t) for t in texts):
        return False
    for seg in segments:
        for w in [*seg, *_redirect_targets(seg)]:
            name = w.lstrip("<>&|0123456789").split("=", 1)[-1]
            if name and PATTERNS.CONFIG_LIKE.search(name):
                return True
    return False


BUDGET_S = 10.0  # well under the hook's timeout in settings.json (30 s): a check that takes longer blocks (R8-04)
MAX_COMMAND = 100_000  # characters; a longer command is refused rather than checked slowly


def _out_of_time(_signum, _frame):
    """The check ran past its budget: block now. A timed-out hook does not block in Claude Code (R8-04)."""
    os.write(2, f"Blocked by .claude/hooks/guard_bash.py: the check ran past its {BUDGET_S:.0f} s budget.\n".encode())
    os._exit(2)


def start_budget(budget=BUDGET_S):
    """Block when the check runs past ``budget`` seconds: SIGALRM interrupts even a backtracking regular
    expression, and faulthandler's watchdog thread ends the process (exit 1, which settings.json's
    ``onFailure: "block"`` blocks) should anything hold the interpreter longer."""
    if hasattr(signal, "SIGALRM"):
        signal.signal(signal.SIGALRM, _out_of_time)
        signal.setitimer(signal.ITIMER_REAL, budget)
    faulthandler.dump_traceback_later(budget + 5, exit=True)


def main():
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict):
            raise ValueError("hook input must be a JSON object")
        command = str((event.get("tool_input") or {}).get("command", ""))
    except (ValueError, AttributeError) as exc:
        print(f"Blocked by .claude/hooks/guard_bash.py: unreadable hook input ({exc}).", file=sys.stderr)
        return 2
    if len(command) > MAX_COMMAND:
        print(
            f"Blocked by .claude/hooks/guard_bash.py: a command of {len(command)} characters is too long to check; "
            "write long content with the Write tool.",
            file=sys.stderr,
        )
        return 2
    if PATTERNS is None:
        print(f"Blocked by .claude/hooks/guard_bash.py: its patterns could not load ({_LOAD_ERROR}).", file=sys.stderr)
        return 2
    try:
        cwd = event.get("cwd")
        if isinstance(cwd, str) and os.path.isdir(cwd):  # the Bash tool's directory, where relative paths start
            os.chdir(cwd)
        reason = check(command)
    except Exception as exc:  # anything unexpected blocks: an exit code other than 2 would let the call run (R7-03)
        reason = f"the command could not be checked ({type(exc).__name__})"
    if reason:
        print(f"Blocked by .claude/hooks/guard_bash.py: {reason}.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    try:
        start_budget()
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as exc:
        print(f"Blocked by .claude/hooks/guard_bash.py: internal error ({type(exc).__name__}).", file=sys.stderr)
        sys.exit(2)
