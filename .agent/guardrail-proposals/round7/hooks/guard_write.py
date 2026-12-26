#!/usr/bin/env python3
"""PreToolUse hook for Edit/Write: block writes to secret files, to the guardrails themselves (.claude/,
tests/_netguard.py, tests/__init__.py, guarded bytecode, the qr_netguard pytest plugin and pytest config files: a
human changes those), config or env files carrying options that switch off the offline test guard, and content
that looks like a credential. A .pem file may be written when it holds certificates only; a private
key in any file is blocked by its content.

Paths are checked as written AND as resolved (symlinks followed, R3-08), case-insensitively, and an existing
file is compared by inode with the guardrail files (R4-01), so a symlink such as ``c -> .claude``, a hard link,
or a differently-cased name on a case-insensitive filesystem cannot reach a guardrail. In YAML/INI-style files
an unquoted value after a credential name is a literal, so the content check knows the file's path.

Round 6: ``_patterns`` is executed from source; a config file is checked as the write or edit would leave it
(edits applied to the file on disk) with escapes decoded; outside the project only ``.claude/`` and pytest config
files are guardrail names.

Round 7: the lock script and the guardrail check are guardrails (R7-01); the execution plane's state (the kill
switch's sentinel, ``execution.db``, the audit vault) is never written by the agent (R7-05); an ``addopts`` that
names an ``@argfile`` is refused in config-like files (R7-08); and anything unexpected blocks (R7-03)."""

import faulthandler
import json
import os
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
    _p = _load_patterns()
    _LOAD_ERROR = None
except Exception as exc:  # the hook still runs, and blocks everything (fail closed, R7-03)
    _p, _LOAD_ERROR = None, f"{type(exc).__name__}: {exc}"


def _texts(tool_input):
    for key in ("content", "new_string", "new_source"):  # Write, Edit, NotebookEdit
        if isinstance(tool_input.get(key), str):
            yield tool_input[key]
    for edit in tool_input.get("edits") or []:
        if isinstance(edit, dict) and isinstance(edit.get("new_string"), str):
            yield edit["new_string"]


def _root():
    return os.path.realpath(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())


def _forms(path):
    """The path as written and as resolved (symlinks followed), each relative to the project root when inside
    it (a checkout below `.claude/worktrees/` or a `secrets` directory is not itself special), forward slashes."""
    if not path:
        return []
    root, out = _root(), []
    absolute = os.path.join(root, path)  # an absolute path stays as it is
    for form in (os.path.normpath(absolute), os.path.realpath(absolute)):
        rel = form[len(root) + 1 :] if form.startswith(root + os.sep) else form
        out.append(rel.replace("\\", "/"))
    return out


def _guardrail(forms):
    """A guardrail name: inside the project any guardrail path, outside it only `.claude/` and pytest config files
    (a scratch ``/tmp/x/tests/__init__.py`` is not one, R6-07)."""
    return any((_p.GUARDRAIL_ANYWHERE if p.startswith("/") else _p.GUARDRAIL_PATH).search(p) for p in forms)


def _resulting(tool_input, path):
    """The whole file as this Write, Edit or MultiEdit would leave it: guard-off text split across edits (or calls)
    is checked whole (R6-02)."""
    if isinstance(tool_input.get("content"), str):
        return tool_input["content"]
    try:
        with open(os.path.join(_root(), path), encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        text = ""
    edits = tool_input.get("edits") if isinstance(tool_input.get("edits"), list) else [tool_input]
    for e in edits:
        if not isinstance(e, dict):
            continue
        old, new = e.get("old_string"), e.get("new_string")
        if isinstance(old, str) and isinstance(new, str):
            text = text.replace(old, new) if e.get("replace_all") else text.replace(old, new, 1)
    return text


def _hard_link_to_guardrail(path):
    """Does ``path`` already exist as another name (a hard link) of a guardrail file (R4-01)?"""
    try:
        st = os.stat(os.path.join(_root(), path))
    except (OSError, ValueError):
        return False
    return (st.st_dev, st.st_ino) in _p.guardrail_inodes(_root())


def check(tool_input):
    path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "").replace("\\", "/")
    forms = _forms(path)
    if any(_p.SECRET_PATH.search(p) for p in forms):
        return f"writing to {path} is not allowed (secret file)"
    if any(_p.STATE_PATH.search(p) for p in forms):
        return f"{path} is the execution plane's state; the platform writes it, and a human clears the kill switch"
    if path and _p.replaces_interpreter(os.path.join(_root(), os.path.expanduser(path))):
        return f"{path} would replace a program that runs by name (hooks, shells and runners would run it instead)"
    if _guardrail(forms) or (path and _hard_link_to_guardrail(path)):
        return f"{path} is a guardrail; a human changes it, not the agent"
    if path.lower().endswith(".pem"):
        texts = list(_texts(tool_input))
        if not texts or not all("-----BEGIN CERTIFICATE-----" in t and "PRIVATE KEY" not in t for t in texts):
            return f"{path}: a .pem file may hold certificates only (keys belong in the environment or a vault)"
    if _p.CONFIG_LIKE.search(path):  # addopts or env that drop the guard (R5-02), escaped or split (R6-02)
        texts = [*_texts(tool_input), _resulting(tool_input, path)]
        texts += [_p.decode_escapes(t) for t in texts]
        if any(_p.GUARD_OFF.search(t) for t in texts):
            return f"{path}: options that switch off the offline test guard are not allowed"
        if any(_p.ADDOPTS_ARGFILE.search(t) for t in texts):  # pytest would read options from that file (R7-08)
            return f"{path}: addopts may not name an @argfile"
    for text in _texts(tool_input):
        found = _p.find_credentials(text, path=path)
        if found:
            return f"content looks like a credential ({', '.join(found)}); use environment variables instead"
    return None


BUDGET_S = 10.0  # well under the hook's timeout in settings.json (30 s): a check that takes longer blocks (R8-04)


def _out_of_time(_signum, _frame):
    os.write(2, f"Blocked by .claude/hooks/guard_write.py: the check ran past its {BUDGET_S:.0f} s budget.\n".encode())
    os._exit(2)


def start_budget(budget=BUDGET_S):
    """As in guard_bash.py: block when the check runs past its budget (a timed-out hook does not block)."""
    if hasattr(signal, "SIGALRM"):
        signal.signal(signal.SIGALRM, _out_of_time)
        signal.setitimer(signal.ITIMER_REAL, budget)
    faulthandler.dump_traceback_later(budget + 5, exit=True)


def main():
    if _p is None:
        print(f"Blocked by .claude/hooks/guard_write.py: its patterns could not load ({_LOAD_ERROR}).", file=sys.stderr)
        return 2
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict):
            raise ValueError("hook input must be a JSON object")
        tool_input = event.get("tool_input") or {}
        if not isinstance(tool_input, dict):
            raise ValueError("tool_input must be a JSON object")
        reason = check(tool_input)
    except (ValueError, AttributeError) as exc:  # fail closed: an unreadable event is not an allowed event
        print(f"Blocked by .claude/hooks/guard_write.py: unreadable hook input ({exc}).", file=sys.stderr)
        return 2
    except Exception as exc:  # anything unexpected blocks: another exit code would let the call run (R7-03)
        print(
            f"Blocked by .claude/hooks/guard_write.py: the write could not be checked ({type(exc).__name__}).",
            file=sys.stderr,
        )
        return 2
    if reason:
        print(f"Blocked by .claude/hooks/guard_write.py: {reason}.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    try:
        start_budget()
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as exc:
        print(f"Blocked by .claude/hooks/guard_write.py: internal error ({type(exc).__name__}).", file=sys.stderr)
        sys.exit(2)
