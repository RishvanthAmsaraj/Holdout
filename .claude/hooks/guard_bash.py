#!/usr/bin/env python3
"""PreToolUse hook for Bash: block live trading, kill-switch clearing, secret reads, environment dumps,
network-guard bypass and edits to the guardrails themselves. Exit 2 with a reason on stderr blocks the call
(Claude Code feeds it back).

The rules run on what bash would actually execute, as far as a static check can tell:
- Line continuations are joined and each command is tokenised with shell quoting rules (shlex), so
  ``trade "live"``, ``l''ive`` and ``.e""nv`` are seen as ``trade live`` and ``.env``.
- Brace expressions are expanded (``.e{n,}v`` is ``.env``; ``trade {live,}`` is ``trade live``).
- Wrapper words are peeled off (``command``, ``exec``, ``timeout 5``, ``nice``, ``sudo``, ``xargs``,
  ``env VAR=x``...), and the strings given to ``bash -c`` and ``eval`` are checked recursively.
- Interpreter one-liners (python -c, perl -e, node -e, awk programs, heredocs) are checked for reads of
  .env/secrets and for whole-environment dumps.
- Anywhere a command mentions a sensitive word (trade, kill-switch, ALLOW_, env, secrets, environ, the
  guardrail files...), an expansion it cannot see through (``$X``, ``$(...)``, backticks) makes it fail
  closed.
- Text that is only a message or a search pattern (``git commit -m``, ``git log --grep``, grep/rg patterns)
  is not treated as a command.
Anything that cannot be parsed is blocked. Permission deny rules in settings.json stay the hard boundary;
this hook catches what prefix rules cannot see.
"""

import fnmatch
import json
import os
import re
import shlex
import sys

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
    r"(?i)\btrade\b|kill-switch|ALLOW_|QR_ALLOW|environ|printenv|\benv\b|\.env|\.e(?=[\"'$`{\\])|secrets"
    r"|/proc/|\.claude|_netguard"
)
PROC_ENVIRON = re.compile(r"/proc/\S*environ")
PROTECTED = re.compile(r"(^|[^A-Za-z0-9_.])\.claude(/|$)|_netguard\.py")

TEXT_RULES = [
    (re.compile(r"ALLOW_LIVE", re.I), "enabling live trading is reserved for a human operator"),
    (re.compile(r"\btrade\s+live\b", re.I), "`quantradar trade live` is reserved for a human operator"),
    (re.compile(r"\btrade\s+[$`]"), "the trade mode must be a literal (an expansion could be `live`)"),
    (re.compile(r"--confirm-(live\b|[$`])", re.I), "live-trading confirmation flags are reserved for a human operator"),
    (re.compile(r"\bkill-switch\s+(clear\b|[$`])", re.I), "only a human operator may clear the kill switch"),
    (re.compile(r"QR_ALLOW_NETWORK", re.I), "tests must stay offline; do not touch the network guard"),
    (
        re.compile(r"--noconftest|--confcutdir|-p\s*no:\s*conftest|PYTEST_DISABLE_PLUGIN_AUTOLOAD"),
        "tests must stay offline; do not bypass the conftest network guard",
    ),
]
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
]
ARCHIVERS = {"tar", "zip", "7z", "rsync", "scp", "cpio", "ditto"}
SEARCHERS = {"grep", "egrep", "fgrep", "rg", "ag", "ack"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "ash", "busybox"}
INTERPRETER = re.compile(
    r"^(python[0-9.]*|pypy[0-9.]*|perl[0-9.]*|ruby[0-9.]*|node|nodejs|deno|bun|php[0-9.]*|[gmn]?awk|lua[0-9.]*"
    r"|Rscript|osascript|tclsh)$"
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
RUNNERS = {"uv", "poetry", "pdm", "hatch", "pipenv", "rye", "conda"}  # `<runner> run [opts] CMD...`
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
REDIRECT = re.compile(r"^\d*(>>?|>\||&>>?)$")
REDIRECT_GLUED = re.compile(r"^\d*(>>?|>\||&>>?)(?=\S)")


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


def normalise(command):
    """Segments (lists of dequoted words) of a command. Raises ValueError if unparseable."""
    text = command.replace("\\\r\n", "").replace("\\\n", "")
    lexer = shlex.shlex(text, posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    segments, current = [], []
    for w in lexer:
        if w in SEPARATORS or set(w) <= set(";&|()"):
            if current:
                segments.append(current)
            current = []
        else:
            current.append(w)
    if current:
        segments.append(current)
    return segments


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
        if fnmatch.fnmatchcase(name, base) or fnmatch.fnmatchcase(name.upper(), base.upper()):
            return True
    return False


def _whole_tree(word, base=None):
    """Could this path argument cover the whole project (or more)? Expansions cannot be resolved: yes."""
    if word in ("*", "./*", ".*", "~", "~/") or OPAQUE.search(word):
        return True
    full = os.path.realpath(os.path.join(base or os.getcwd(), os.path.expanduser(word)))
    root = _project_root()
    return full == root or root.startswith(full.rstrip(os.sep) + os.sep)


def unwrap(words):
    """The command a segment really runs: leading assignments and wrapper words (with their options)
    removed. ``env`` with nothing left to run returns ``["env"]`` (a dump)."""
    i = 0
    while True:
        while i < len(words) and ASSIGNMENT.match(words[i]):
            i += 1
        if i >= len(words):
            return []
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
        if prog in RUNNERS and words[i + 1 : i + 2] == ["run"]:
            j = i + 2
            while j < len(words) and words[j].startswith("-") and words[j] != "-":
                j += 2 if words[j] in RUNNER_VALUE_OPTS else 1
            i = j
            continue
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
    return [w for k, w in enumerate(cmd) if k not in drop]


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
    risky = bool(CRED_WORDS_UPPER.search(pattern) or CRED_ASSIGN.search(pattern) or BARE_CRED.fullmatch(pattern))
    risky = risky or (nocase and bool(CRED_WORDS.search(pattern)))
    if skips_hidden and not risky:
        return False
    return risky


def _dumps_environment(prog, args):
    names = [a for a in args if not a.startswith(("-", "+"))]
    if prog == "printenv":
        return not names or any(SECRET_VAR.search(n) for n in names)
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
    if prog == "ps":  # BSD-style `ps e`/`ps eww` print every process's environment
        return any(re.fullmatch(r"[A-Za-z]+", a) and "e" in a for a in args)
    return False


def _find_risky(args):
    """(blocks, lists_secrets) for a find command."""
    starts, k = [], 0
    while k < len(args) and not args[k].startswith(("-", "(", "!")):
        starts.append(args[k])
        k += 1
    patterns = []
    for j, a in enumerate(args):
        if a in ("-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-regex", "-iregex") and (
            j + 1 < len(args)
        ):
            patterns.append((a, args[j + 1]))
    hits = False
    for opt, pat in patterns:
        for name in SECRET_NAMES:
            if "regex" in opt:
                try:
                    hits |= re.search(pat, "./" + name, re.I if opt.startswith("-i") else 0) is not None
                except re.error:
                    hits = True
            elif "name" in opt:
                hits |= fnmatch.fnmatchcase(
                    name.lower() if opt == "-iname" else name, pat.lower() if opt == "-iname" else pat
                )
            else:
                hits |= any(fnmatch.fnmatchcase(p, pat) for p in (f"./{name}", f"./x/{name}", "./secrets/x"))
    executes = any(a in ("-exec", "-execdir", "-ok", "-okdir") for a in args)
    whole = any(_whole_tree(s) for s in (starts or ["."]))
    return executes and (hits or (not patterns and whole)), hits


def _read_only(prog, args):
    if prog in READERS:
        return True
    if prog == "git":
        return bool(args) and args[0] in GIT_READ_ONLY
    if INTERPRETER.match(prog):  # running a guardrail script is fine; inline code touching it is not
        return bool(args) and not args[0].startswith("-") and PROTECTED.search(args[0]) is not None
    return False


def check_segment(words, depth, state):
    for k, w in enumerate(words):
        target = words[k + 1] if REDIRECT.match(w) and k + 1 < len(words) else w if REDIRECT_GLUED.match(w) else ""
        if target and PROTECTED.search(target):
            return "the guardrails (.claude/ and tests/_netguard.py) are changed by a human, not by the agent"
    for w in words:
        for v in brace_variants(w):
            if _is_secret_path(v):
                return "reading, copying or listing .env files or secrets/ is not allowed"
            if _glob_hits_secret(v):
                return f"the glob {w!r} could match a secret file"
            if PROC_ENVIRON.search(v):
                return "dumping a process environment could leak credentials"
    cmd = unwrap(words)
    lead = words[: len(words) - len(cmd)] if cmd else words
    rule_text = " ".join(lead + _rule_words(cmd))
    state.setdefault("texts", []).append(rule_text)
    for variant in brace_variants(rule_text):
        for rx, reason in TEXT_RULES:
            if rx.search(variant):
                return reason
    if any(_program(w) == "xargs" for w in lead):
        state["pipes_names"] = True
    if not cmd:
        return None
    prog, args = _program(cmd[0]), cmd[1:]
    if prog in SHELLS:
        for k, a in enumerate(args):
            if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a):
                return check(args[k + 1], depth + 1) if k + 1 < len(args) else None
        return None
    if prog == "eval":
        return check(" ".join(args), depth + 1)
    if INTERPRETER.match(prog):
        state["interpreter"] = True
    if any(PROTECTED.search(w) for w in words) and not _read_only(prog, args):
        return "the guardrails (.claude/ and tests/_netguard.py) are changed by a human, not by the agent"
    if _dumps_environment(prog, args):
        return "dumping the environment could leak credentials"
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
        blocks, lists = _find_risky(args)
        if blocks:
            return "find -exec over files that could include .env or secrets/ is not allowed"
        state["lists_secrets"] = state.get("lists_secrets", False) or lists
    searches = prog in SEARCHERS or (prog == "git" and args[:1] == ["grep"])
    if searches and _search_risky(prog, args):
        return "a recursive search for credential names over the whole tree could print .env contents"
    return None


def check(command, depth=0):
    if depth > 4:
        return "the command nests shells too deeply to check"
    try:
        segments = normalise(command)
    except ValueError as exc:
        return f"the command could not be parsed safely ({exc})"
    state = {}
    for seg in segments:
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
        for rx, reason in CODE_RULES:
            if rx.search(full):
                return reason
    if state.get("lists_secrets") and state.get("pipes_names"):
        return "piping names of .env files or secrets/ into another command is not allowed"
    return None


def main():
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict):
            raise ValueError("hook input must be a JSON object")
        command = str((event.get("tool_input") or {}).get("command", ""))
    except (ValueError, AttributeError) as exc:
        print(f"Blocked by .claude/hooks/guard_bash.py: unreadable hook input ({exc}).", file=sys.stderr)
        return 2
    reason = check(command)
    if reason:
        print(f"Blocked by .claude/hooks/guard_bash.py: {reason}.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
