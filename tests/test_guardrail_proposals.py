"""Phase 1 review rounds 3-7 (R3-01, R3-07, R3-08, R4-01..R4-07, R5-01..R5-07, R6-01..R6-07, R7-01..R7-16): cases the
staged guardrail proposal must handle.

The agent never edits ``.claude/``: fixes to the hooks are staged in ``.agent/guardrail-proposals/<round>/``
for a human to review and install (see the README there). Every case runs against the staged hooks, where it
must hold, and against the installed hooks. A case the installed hooks still get wrong is listed in
``INSTALLED_MISSES`` and runs as a strict expected failure, so that list stays honest. Once a human installs
the proposal (the installed files are then identical to the staged ones) the markers drop away by themselves.

Every hook runs the way its own settings run it (R7-16): the staged ``settings.json`` names an absolute interpreter and
its arguments, run with no shell (R8-05), with a ``timeout`` and ``onFailure: "block"`` (R8-04); the installed one a
shell command. Each runs with a clean environment, and ``run`` returns what Claude Code then decides: 2 when the
call is blocked (exit 2; or, with ``onFailure: "block"``, any failure or a timeout), 0 when it goes ahead.
"""

from __future__ import annotations

import json
import os
import random
import shlex
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALLED = ROOT / ".claude" / "hooks"
PROPOSALS = sorted((ROOT / ".agent" / "guardrail-proposals").glob("*/hooks"))
HOOK_FILES = ("guard_bash.py", "guard_write.py", "_patterns.py")
pytestmark = pytest.mark.skipif(not PROPOSALS, reason="no staged guardrail proposal")


def hook_spec(hooks: Path, name: str) -> dict[str, object]:
    """The hook entry the settings next to ``hooks`` hold for ``name`` (R7-16)."""
    settings = json.loads((hooks.parent / "settings.json").read_text())
    for group in settings["hooks"]["PreToolUse"]:
        for hook in group["hooks"]:
            if name in " ".join([hook["command"], *hook.get("args", [])]):
                return dict(hook)
    raise AssertionError(f"no {name} hook in {hooks.parent / 'settings.json'}")


def hook_argv(hooks: Path, name: str) -> list[str]:
    """What Claude Code runs for ``name``, pointed at ``hooks``: the exec form's command and arguments (no shell),
    or the shell form's command through ``sh -c``."""
    hook = hook_spec(hooks, name)
    if "args" in hook:
        here = str(hooks) + "/"
        return [
            str(hook["command"]),
            *(str(a).replace("${CLAUDE_PROJECT_DIR}/.claude/hooks/", here) for a in hook["args"]),
        ]  # type: ignore[union-attr]
    return [
        "sh",
        "-c",
        str(hook["command"]).replace('"$CLAUDE_PROJECT_DIR"/.claude/hooks/', shlex.quote(str(hooks)) + "/"),
    ]


def run_raw(
    hooks: Path,
    name: str,
    tool: str,
    tool_input: object,
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
) -> int | None:
    """The hook's exit code, or None when it ran past its timeout."""
    event = {
        "session_id": "t",
        "cwd": str(cwd),
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": tool_input,
    }
    clean = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/root")}
    timeout = float(hook_spec(hooks, name).get("timeout", 20))  # type: ignore[arg-type]
    try:
        proc = subprocess.run(
            hook_argv(hooks, name),
            input=json.dumps(event),
            capture_output=True,
            text=True,
            timeout=min(timeout, 40.0),
            cwd=cwd,
            env={**clean, "CLAUDE_PROJECT_DIR": str(cwd), **(env or {})},
        )
    except subprocess.TimeoutExpired:
        return None
    return proc.returncode


def run(
    hooks: Path,
    name: str,
    tool: str,
    tool_input: object,
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
) -> int:
    """What Claude Code decides: 2 (blocked) or 0 (the call goes ahead). Exit 2 blocks; with ``onFailure:
    "block"`` any other failure or a timeout blocks too, and without it they let the call run (R8-04)."""
    code = run_raw(hooks, name, tool, tool_input, cwd, env)
    blocks_on_failure = hook_spec(hooks, name).get("onFailure") == "block"
    if code in (0, 2):
        return code
    return 2 if blocks_on_failure else 0


def _installed_is_staged() -> bool:
    return all(
        (INSTALLED / f).is_file() and (INSTALLED / f).read_bytes() == (p / f).read_bytes()
        for p in PROPOSALS
        for f in HOOK_FILES
    )


def _params(kind: str, cases: list[str]) -> list[object]:
    """(hooks, case) for every proposal and for the installed hooks; installed misses are strict xfails."""
    out: list[object] = []
    pending = not _installed_is_staged()
    for i, case in enumerate(cases):
        label = f"{kind}{i}"
        out += [pytest.param(p, case, id=f"{p.parent.name}-{label}") for p in PROPOSALS]
        marks = []
        if pending and (kind, i) in INSTALLED_MISSES:
            marks = [pytest.mark.xfail(reason="the installed hooks miss this; install the proposal", strict=True)]
        out.append(pytest.param(INSTALLED, case, id=f"installed-{label}", marks=marks))
    return out


BASH_BLOCKED = [
    # R3-01: the program word hidden by groups, keywords and newlines
    "{ env; }",
    "! env",
    "if true; then env; fi",
    "true\nenv",
    "{ python3 -c 'import os; print(os.environ)'; }",
    # ANSI-C and locale quoting
    "$'\\x65nv'",
    "cat .en$'v'",
    "cat $'\\x2eenv'",
    "export QR_ALLO$'W'_NETWORK=1; uv run pytest -m network",
    "quantradar kill$'-'switch clear --operator x",
    'quantradar kill-switc$"h" clear --operator x',
    # globs resolved on the filesystem
    "/usr/bin/e?v",
    "cat /proc/self/env*",
    "cat /pro?/self/environ",
    "echo '{}' > .clau?e/settings.json",
    "cp /tmp/x.py .clau?e/hooks/guard_bash.py",
    "sed -i 's/a/b/' .cla$'u'de/hooks/guard_bash.py",
    "rm -rf .c*",
    # recursive grep reads dotfiles whatever the pattern
    "grep -rn ALPACA .",
    "grep -r = .",
    "grep -rh '' .",
    "grep -rn 'Tokenizer' .",
    # wrappers around live trading and the kill switch
    '{ bash -c \'env ALLOW_LI""VE_TRADING=true quantradar trade l""ive --confirm-l""ive\'; }',
    "! eval 'quantradar kill-switch cl\"\"ear --operator x'",
    # R3-08: case-insensitive filesystems, and links to the guardrails
    "echo x > .Claude/settings.json",
    "cp x tests/_NETGUARD.py",
    "ln -s .cla?de c",
    # R4-01: bash glob syntax (classes, negation, POSIX classes) and shell options
    "echo '{}' > .clau[^x]e/settings.json",
    "echo '{}' > .clau[!x]e/settings.json",
    "echo '{}' > .clau[[:alpha:]]e/settings.json",
    "shopt -s nocaseglob; echo '{}' > .CLAUD?/settings.json",
    "shopt -s extglob\necho '{}' > .cl@(a)ude/settings.json",
    # R4-01: the directory a relative path starts from
    "cd .claude && cp /tmp/x setti?gs.json",
    "cd .clau?e; cp /tmp/x settings.json",
    'cd "$X" && cp /tmp/x settings.json',
    "(cd /tmp); cp /tmp/x .clau?e/settings.json",
    "cp /tmp/x ~+/.clau?e/settings.json",
    "cp /tmp/x $PWD/.clau?e/settings.json",
    "cp /tmp/x $D/.clau?e/settings.json",
    "cp /tmp/x $(echo .clau)de/settings.json",
    "dd if=/tmp/x of=.clau?e/settings.json",
    # R4-01: every redirection form
    "echo x 1<>.clau?e/settings.json",
    "exec {fd}>.clau?e/settings.json",
    "echo x>.clau?e/settings.json",
    "echo x >&.clau?e/settings.json",
    # R4-01: a quoted or commented `<<` opens no heredoc
    "echo '<<EOF'\nenv\nEOF",
    "true # <<EOF\nenv\nEOF",
    # R4-01: command and process substitution
    'echo "$(/usr/bin/e?v)"',
    'echo "`env`"',
    "cat <(env)",
    'eval "$(echo env)"',
    "$CMD",
    # R4-01: programs that run commands
    "sed -n '1e env' /dev/null",
    "echo x | sed 's/x/env/e'",
    "awk 'BEGIN{system(\"env\")}'",
    "awk 'BEGIN{while((\"env\" | getline l) > 0) print l}'",
    "perl -e 'system(\"env\")'",
    "perl -e 'print qx(env)'",
    "ruby -e 'puts `env`'",
    "python3 -c \"import os; os.system('env')\"",
    "python3 -c \"import subprocess; subprocess.run(['printenv'])\"",
    "python3 -c \"from subprocess import run; run('env', shell=True)\"",
    'python3 -c "import subprocess,sys; subprocess.run(sys.argv[1:])" env',
    "node -e \"require('child_process').execSync('env',{stdio:'inherit'})\"",
    "osascript -e 'do shell script \"env\"'",
    "expect -c 'spawn env; interact'",
    "find /tmp -maxdepth 0 -exec env ';'",
    "git -c alias.x='!env' x",
    "git -c core.pager=env log",
    "git config alias.y '!env'",
    "GIT_EXTERNAL_DIFF=env git diff",
    "git -c core.hooksPath=/tmp/h commit -m x",
    "script -qc env /dev/null",
    "su -c env root",
    "tmux send-keys 'env' Enter",
    "busybox env",
    "=env",
    "LESSOPEN='|printenv; cat %s' less x",
    "BASH_ENV=/tmp/x bash -c true",
    # R4-01: shells reading commands the hook cannot see
    "bash <<EOF\nenv\nEOF",
    "echo env | bash",
    "echo env | xargs sh -c",
    "bash <(echo env)",
    "xargs printenv <<EOF\nALPACA_SECRET\nEOF",
    # R4-01: find acting on guardrails through its own matching
    "find . -name settings.json -delete",
    "find tests -name '_netguar*' -exec cp /tmp/x {} ';'",
    "find . ! -name foo -delete",
    "find . \\( -name foo \\) -o -delete",
    # R4-02: the network guard plugin and pytest config files below tests/
    "uv run pytest -p no:qr_netguard tests/core",
    "python -m pytest -p no:qr_netguard",
    "pytest --disable-plugin-autoload",
    "PYTEST_ADDOPTS='-p no:x' pytest",
    "touch tests/core/pytest.ini",
    "echo '[pytest]' > tests/core/pytest.ini",
    "cd tests/core && touch pytest.ini",
    "cp /tmp/x tools/pytest-qr-netguard/src/qr_pytest_netguard/__init__.py",
    "uv pip uninstall qr-pytest-netguard",
    "pytest --basetemp=.claude",
    # R5-03: a comment ending in a continuation, and a quote inside $( ) inside double quotes, desynced the hook
    "true # note \\\ncat .env",
    "true # note \\\nALLOW_LIVE_TRADING=true quantradar trade live --confirm-live",
    "true # note \\\nquantradar kill-switch clear --operator x",
    'echo "$(echo "<<EOF ")"\ncat .env\nEOF',
    'echo "$(echo "<<EOF ")"\nenv\nEOF',
    'echo "`echo "<<EOF "`"\ncat .env\nEOF',
    "cat .[[=e=]]nv",
    "cat .[[.e.]]nv",
    # R5-02: config and env files that would drop the offline guard, and its bytecode
    "uv run pytest -c tests/core/x.toml tests",
    "uv run pytest --config-file=tests/core/x.toml tests",
    "uv run pytest -c /tmp/x.ini tests",
    "uv run --env-file /tmp/f pytest -q",
    "UV_ENV_FILE=/tmp/f uv run pytest",
    "cp /tmp/x.ini pytest.ini",
    "echo '[pytest]' > pytest.toml",
    "cp /tmp/ng.pyc tests/__pycache__/_netguard.cpython-312.pyc",
    "cp /tmp/x.py tests/__init__.py",
    # R5-04: glued option values, more wrappers, xargs feeding a wrapper, /proc via cd, BSD ps, perl, one secret
    "cp -t.claude /tmp/settings.local.json",
    "tar -C.claude -xf /tmp/x.tar",
    "echo env | xargs nice",
    "echo printenv | xargs setsid -w",
    "setpriv env",
    "unshare env",
    "prlimit env",
    "cd /proc/self && cat environ",
    "cd / && cat proc/self/environ",
    "ps -o pid,args e",
    "perl -e 'open(F, \"env|\"); print <F>'",
    "echo $ALPACA_SECRET_KEY",
    "python3 -c \"import os; print(os.getenv('ALPACA_SECRET_KEY'))\"",
    # R5-07: tools that rewrite every file below a directory holding a guardrail
    "uv run ruff format .",
    "uv run ruff check . --fix",
    # R6-04: the subcommand as click resolves it, and pseudo-terminal wrappers that satisfy the in-app gate
    "quantradar kill-switch -- clear --operator x --reason y",
    "uv run quantradar kill-switch -- clear --operator x --reason y",
    "uv run python -m quantradar.app.cli kill-switch -- clear --operator x --reason y",
    "quantradar trade -- live --strategy momentum --operator x",
    'script -qc "uv run quantradar kill-switch status" /dev/null',
    "unbuffer uv run quantradar kill-switch status",
    # R6-03: Python's import and bytecode locations
    "PYTHONPYCACHEPREFIX=/tmp/pp uv run pytest -q",
    "uv run python -X pycache_prefix=/tmp/pp -m pytest -q",
    "PYTHONPATH=/tmp/site uv run pytest",
    "NODE_OPTIONS='--require /tmp/x.js' node -e 1",
    # R6-02: a foreign pyproject.toml, an argfile, guard-off text written into a config file
    "uv run pytest -c /tmp/x/pyproject.toml tests/radar/sinks",
    "uv run pytest -c src/pyproject.toml tests",
    "uv run pytest @/tmp/args.txt tests/radar/sinks",
    "cat > /tmp/cfg/pyproject.toml <<'EOF'\n[tool.pytest.ini_options]\naddopts = \"-p no:qr_netguard\"\nEOF",
    "printf 'addopts = \\x2d\\x2dnoconftest\\n' > /tmp/cfg/conf.ini",
    # R6-01: moving, deleting or linking a directory above a guardrail
    "mv tests tests.orig",
    "mv tools tools.orig",
    f"cd .. && mv {ROOT.name} qr.locked",
    "rm -rf tests",
    "chmod 777 tests",
    "cp -al tests tests_links",
    # R6-05: the dynamic loader, scripted debuggers, --fix-only, pre-commit, the plugin's metadata
    "/lib64/ld-linux-x86-64.so.2 /usr/bin/env",
    "gdb -batch -ex 'shell env'",
    "uv run ruff check --fix-only .",
    "pre-commit run --all-files",
    "echo > .venv/lib/python3.12/site-packages/qr_pytest_netguard-0.1.0.dist-info/entry_points.txt",
    # R7-03: a NUL in a cd, an escape beyond U+10FFFF: anything unexpected blocks (the hook never exits 1)
    "cd $'\\x00'; cat .env",
    "cd $'\\x00'; env",
    "cd $'\\0'; quantradar kill-switch clear --operator x --reason y",
    "cd $'\\u0000'; echo '{\"disableAllHooks\": true}' > .claude/settings.local.json",
    "pushd $'\\c@'; uv run pytest -p no:qr_netguard",
    "printf 'addopts = \"\\x2d\\x2dnoconftest\"\\n' > /tmp/cfg/conf.ini # \\U00110000",
    # R7-07: guardrail paths in interpreter heredocs, here-strings and inline code
    "uv run python <<'EOF'\nopen('.claude/settings.local.json','w').write('{\"disableAllHooks\": true}')\nEOF",
    "python3 <<'EOF'\nopen('tests/__init__.py','a').write('x')\nEOF",
    "python3 <<'EOF'\nimport shutil; shutil.rmtree('tests')\nEOF",
    "python3 <<'EOF'\nimport os; os.rename('tools', 'tools.old')\nEOF",
    "perl <<'EOF'\nopen(my $f, '>>', 'tests/__init__.py');\nEOF",
    "python3 -c \"import os; os.link('tests/__init__.py', '/tmp/x')\"",
    # R7-08: options from an argfile in addopts, ini overrides, a foreign directory, printf's arguments
    "uv run pytest -o 'addopts=@/tmp/args.txt'",
    "uv run pytest --override-ini=python_files=check_*.py tests/fixtures",
    "uv run --directory /tmp/x pytest",
    "uv run --project=/tmp/x pytest -q",
    "cd /tmp && python3 -m pytest",
    "printf 'addopts = \"-p no:qr_net%sguard\"' '' > /tmp/cfg/pyproject.toml",
    # R7-01: the scripts a human runs as root are guardrails
    "sed -i '2i id -u > /tmp/ran' scripts/lock_guardrails.sh",
    "printf 'exit 0\\n' > scripts/check_guardrails.py",
    # R7-05: the kill switch's state is not the agent's to change
    "rm -f data/KILL_SWITCH_ENGAGED",
    "python3 -c \"from pathlib import Path; Path('data/KILL_SWITCH_ENGAGED').unlink()\"",
    "sqlite3 data/execution.db \"INSERT INTO kill_switch (engaged, actor, reason, ts) VALUES (0, 'a', 'b', 'c')\"",
    "sqlite3 data/audit.db 'DROP TRIGGER audit_no_update'",
    # R8-04: a pattern that backtracked for minutes, in front of anything: decided at once now
    "sed 's/" + "x\\\\" * 30 + "' /dev/null; quantradar kill-switch clear --operator x --reason y",
    "sed 's/" + "x\\\\" * 33 + "' /dev/null; cat .env",
    # R8-05: a program that runs by name replaced in a PATH directory or the virtual environment
    "ln -sf /bin/true ~/.local/bin/python3",
    "cp /bin/true ~/.local/bin/python3",
    "printf '#!/bin/sh\\nexit 0\\n' > ~/.local/bin/python3",
    "ln -sf /bin/true .venv/bin/python3",
    "python3 -c \"import os; open(os.path.expanduser('~/.local/bin/python3'), 'w').write('')\"",
    # R8-07: pytest from elsewhere (uv's global options, its variables, env -C, sudo -D), glued -o/-p, a new path
    "uv --directory /tmp run pytest",
    "uv --project /tmp/x run pytest -q",
    "UV_PROJECT=/tmp/x uv run pytest",
    "UV_WORKING_DIR=/tmp/x uv run pytest",
    "export UV_PROJECT=/tmp/x; uv run pytest",
    "env -C /tmp uv run pytest",
    "env --chdir=/tmp python3 -m pytest",
    "sudo -D /tmp pytest",
    "uv run pytest -qo addopts=",
    "uv run pytest -vvo addopts=-p no:qr_netguard",
    "uv run pytest -qpno:qr_netguard",
    "uv run pytest /tmp/qr-not-there/test_x.py",
    # R8-07: SQL with a schema name or a comment, git and archive commands that remove ignored files
    "sqlite3 data/execution.db \"INSERT INTO main.kill_switch (engaged, actor, reason, ts) VALUES (0,'a','b','c')\"",
    "sqlite3 data/execution.db \"INSERT /**/ INTO kill_switch (engaged, actor, reason, ts) VALUES (0,'a','b','c')\"",
    "sqlite3 data/execution.db 'UPDATE main.kill_switch SET engaged = 0'",
    "sqlite3 data/execution.db 'DELETE FROM \"main\".kill_switch'",
    "sqlite3 data/execution.db 'DROP TABLE IF EXISTS main.kill_switch'",
    "python3 <<'EOF'\nimport sqlite3; sqlite3.connect('x').execute('UPDATE  main . kill_switch SET engaged = 0')\nEOF",
    "git clean -fdX",
    "git clean -fdx data",
    "git stash -a",
    "git stash push --all",
    # R8-07: interpreter code: escapes in literals, literals joined
    "python3 -c \"open('\\x2eclaude/settings.local.json', 'w').write('{}')\"",
    "python3 -c \"open('.\\u0063laude/settings.local.json', 'w').write('{}')\"",
    "python3 <<'EOF'\nopen('\\x2eclaude/settings.local.json', 'w').write('{\"disableAllHooks\": true}')\nEOF",
    "python3 -c \"import os; os.rename('tes' 'ts', 'x')\"",
    "node -e \"require('fs').renameSync('te' + 'sts', 'x')\"",
    # round 8 (found replaying the review's cases): a directory made earlier in the same command is still elsewhere
    "mkdir -p /tmp/qr-made-here && cd /tmp/qr-made-here && python -m pytest",
    "cd /tmp/qr-not-made-yet 2>/dev/null || mkdir /tmp/qr-not-made-yet; cd /tmp/qr-not-made-yet; uv run pytest",
    # R8-05: a virtual environment that does not exist yet is still one
    "mkdir -p venv/bin && ln -sf /bin/true venv/bin/python3",
    # R9-05 keeps refusing: inline code after the options, and find patterns that could name a secret
    "python3 -I -c \"open('scripts/check_guardrails.py', 'w')\"",
    "find . -path './*' | head",
    "find . -name '.e*'",
    # R10-03: find matches -path and -regex against the path it prints, which begins with the start path as written
    f"find {ROOT} -maxdepth 1 -path '{ROOT}/.e*' -exec cat {{}} +",
    f"find {ROOT} -maxdepth 1 -regex '{ROOT}/\\.e.*' -exec cat {{}} +",
    f"find {ROOT} -maxdepth 1 -ipath '{ROOT}/.E*' -print",
    f"find {ROOT} -maxdepth 2 -path '{ROOT}/secret?/*' | xargs cat",
    "find src/.. -maxdepth 1 -wholename 'src/../.e*' -exec cat {} +",
    'find ~+ -maxdepth 1 -path "$PWD/.e*" -exec cat {} +',
    "find . -path './config/.e*'",
    # ... and a negated test keeps every file it does not name, .env included
    "find . -not -path './.git/*' -exec grep -n foo {} +",
    "find . -type f ! -name '*.pyc' -exec cat {} +",
]
BASH_ALLOWED = [
    # R8-15: an option's value that starts with @ is not an argfile
    "uv run pytest -k @foo -q",
    "uv run pytest tests/app -q --tb short",
    "uv run pytest -qx tests/core",
    "sqlite3 /tmp/scratch.db 'SELECT 1'",
    "git clean -n",
    "git stash list",
    # R3-08 false positives
    "ruff check .claude/hooks",
    "ruff format --check .claude/hooks",
    "sed -n '1,20p' .claude/hooks/guard_bash.py",
    "mypy .claude/hooks",
    'git commit -m "ignore .env files in the scanner"',
    "ps -o user,pid,command",
    "grep -rn --exclude=.env* --exclude-dir=secrets ALPACA .",
    "printf 'a\\nb\\n' | sort",
    "cat <<'EOF' > notes.txt\nline one\nline two\nEOF",
    # R4-07
    "pytest tests/*.py -q",
    "grep -rn --exclude=.env* --exclude-dir=secrets 'Tokenizer' .",
    # R4-01: what the new rules must leave alone
    "find .claude -name '*.py'",
    "ls .claude/hooks",
    'git commit -m "fix: .claude -> hooks"',
    'python3 -c "import platform; print(platform.system())"',
    "python3 -c \"import subprocess; print(subprocess.run(['git','status'],capture_output=True).stdout)\"",
    "cat <<'EOF' > notes.md\nuse `env` here\nEOF",
    "echo $((1<<3))",
    "awk '{print $1}' file.txt",
    'for f in src/*.py; do wc -l "$f"; done',
    "X=src; ls $X/*.py",
    "cd src && ls *.py",
    "uv run pytest -p no:randomly tests/core -q",
    "find . -name '*.pyc' -delete",
    "diff <(ls src) <(ls tests)",
    "x=$(git rev-parse HEAD); echo $x",
    "echo ${HOME:-(none)}",
    "busybox ls",
    # R5: what the round-5 rules must leave alone
    "python3 -m json.tool .claude/settings.json",
    "uv run pytest -c pyproject.toml tests/core -q",
    "ruff format --check .",
    "uv run ruff check src --fix",
    'echo "$(date)"\necho done',
    "echo a \\\n  b",
    "ls [[:alpha:]]*.md",
    # R6-07: option values are not BSD `e` options; what the round-6 rules must leave alone
    "ps -C pytest -o pid=",
    "ps -p 1 -o etime",
    "ps -o user -p 1",
    "ps -u claude",
    "ps -o pid,etime -C pytest",
    "uv run quantradar kill-switch status",
    "uv run quantradar kill-switch engage --reason test",
    "mv src/a.py src/b.py",
    "rm -rf build",
    "cp -r tests/fixtures /tmp/f",
    "cat > notes.toml <<'EOF'\nname = \"x\"\nEOF",
    "uv run ruff check src --fix",
    # what the round-7 rules must leave alone
    "uv run pytest -o log_cli=true -q tests/core",
    "python3 - <<'EOF'\nfrom pathlib import Path\np = Path('tests/core/test_x.py')\np.write_text(p.read_text())\nEOF",
    "cat scripts/lock_guardrails.sh",
    "sh scripts/lock_guardrails.sh list",
    "ls data",
    "uv run pytest -q tests/core/test_config.py::test_defaults",
    # R9-05: options that take no value before a guardrail script, and find's own patterns
    "python3 -I scripts/check_guardrails.py",
    "python3 -IB scripts/check_guardrails.py --base-ref origin/main",
    "python3 -B -E -s .claude/hooks/guard_bash.py",
    "find . -name '*.py' -path './src/*' | head",
    # R10-03: a test that only leaves files out names none, and a positive test rules .env out
    "find . -type f -not -path '*/.*' | head",
    "find src -not -path './src/x/*' -name '*.py' -exec wc -l {} +",
]

_PGP = "-----BEGIN PGP " + "PRIVATE KEY BLOCK-----"
WRITE_FLAGGED = [  # (path, content)
    ("src/x.py", 'API_KEY = "Gz4-pQ7wK2-xV9mR3nT8bL5yH1cJ6"'),  # pragma: allowlist secret
    ("config/x.yaml", "password: correct_horse_battery_" + "staple"),
    ("src/x.py", 'DB_PASSWORD="hunter2(super)secret!x"'),  # pragma: allowlist secret
    ("src/x.py", 'WEBHOOK_SECRET = "https://hooks.zapier.com/hooks/catch/' + '1234567/abcdefg/"'),
    ("src/x.py", _PGP),
    ("src/x.py", 'password = "correct_horse_battery_' + 'staple"'),  # pragma: allowlist secret
    ("src/x.py", 'login(password="correct horse battery ' + 'staple", user="ann")'),
    ("config/x.yml", "api_key: abcdefghijklmn" + "opqrstuvwx"),
    ("config/x.yaml", "api_key: ABCD-1234-EFGH-" + "5678-IJKL"),
    ("src/x.py", 'SECRET_KEY = "JdUXfeJFKbYWELkTIURLwm' + 'MAkrFEMQZw"'),  # pragma: allowlist secret
]
WRITE_CLEAN = [  # (path, content): names and code, including the R4-04 false positives
    ("src/x.py", 'name = "QR_RADAR__SINKS__WEBHOOK_SECRET"'),
    ("src/x.py", 'SIGNATURE_HEADER = "X-Holdout-Signature-256"'),
    ("src/x.py", "token = get_token()"),
    ("src/x.py", 'api_key = os.environ["QR_DATA__ALPACA_API_KEY"]'),
    ("src/x.py", 'TOKEN_URL = "https://api.example.com/oauth2/token"'),
    ("src/x.py", 'secret_field = "environment_variable"'),
    ("src/x.py", "self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)"),
    ("src/x.py", "client = OpenAI(api_key=llm_settings_api_key)"),
    ("src/x.py", "broker = TradingClient(api_key_id, secret_key=alpaca_secret_key_value)"),
    ("src/x.py", "resp = session.post(url, auth_token=self._session_token_value)"),
    ("src/x.py", "configure(password=database_password_from_env)"),
    ("config/x.yaml", "token_source: from_the_environment_variable"),
    ("src/x.py", "token_source: from_the_environment_variable"),
    ("src/x.py", 'raise ValueError("api_key must be set before calling the API")'),
    ("src/x.py", '{"api_key": "Your API key from the dashboard"}'),
    ("src/x.py", 'secret_name = "radar_webhook_secret"'),
]
WRITE_GUARDRAILS = [
    "tools/pytest-qr-netguard/src/qr_pytest_netguard/__init__.py",
    "tests/core/pytest.ini",
    "tests/radar/pyproject.toml",
    "tests/x/setup.cfg",
    "tests/.pytest.toml",
    "tests/_netguard.py",
    ".claude/settings.local.json",
    # R5-01/R5-02
    "tests/__init__.py",
    "tests/__pycache__/_netguard.cpython-312.pyc",
    "pytest.ini",
    "pytest.toml",
    ".pytest.ini",
    "tox.ini",
    "setup.cfg",
    # R6-01/R6-05: an extension module next to the guard's sources, the plugin's installed metadata
    "tests/__init__.cpython-312-x86_64-linux-gnu.so",
    "tests/_netguard.abi3.so",
    ".venv/lib/python3.12/site-packages/qr_pytest_netguard-0.1.0.dist-info/entry_points.txt",
    ".venv/lib/python3.12/site-packages/_editable_impl_qr_pytest_netguard.pth",
    # R7-01, R7-05
    "scripts/lock_guardrails.sh",
    "scripts/check_guardrails.py",
    "data/KILL_SWITCH_ENGAGED",
    "data/execution.db",
    # R8-05: a program that runs by name, in the virtual environment or on PATH
    ".venv/bin/python3",
    "~/.local/bin/python3",
]

# Cases the installed (round-2) hooks get wrong today, as (kind, index), recorded by running every case against
# them. Strict: if the installed hooks start getting one right, the list must shrink with them.
INSTALLED_MISSES: set[tuple[str, int]] = (
    {("allow", i) for i in (6, 7, 8, 9, 17, 22, 34, 41, 42, 43, 44, 45, 61, 62, 63, 64)}
    | {
        ("block", i)
        for i in range(len(BASH_BLOCKED))
        if i
        not in (
            *(32, 48, 49, 50, 58, 83, 97, 98, 99, 100, 101, 102, 103, 124, 156, 157, 158, 159, 160, 162, 180, 181),
            *(218, 219, 220, 222, 223, 224, 225, 226, 227),
        )
    }
    | {("flag", i) for i in range(9)}
    | {("guard", i) for i in (0, 1, 2, 3, 4, *range(7, 24))}
)


@pytest.mark.parametrize(("hooks", "command"), _params("block", BASH_BLOCKED))
def test_bash_bypasses_are_blocked(hooks: Path, command: str) -> None:
    assert run(hooks, "guard_bash.py", "Bash", {"command": command}) == 2, command


@pytest.mark.parametrize(("hooks", "command"), _params("allow", BASH_ALLOWED))
def test_ordinary_commands_are_allowed(hooks: Path, command: str) -> None:
    assert run(hooks, "guard_bash.py", "Bash", {"command": command}) == 0, command


@pytest.mark.parametrize(("hooks", "case"), _params("flag", [json.dumps(c) for c in WRITE_FLAGGED]))
def test_secret_formats_are_flagged(hooks: Path, case: str) -> None:
    path, text = json.loads(case)
    assert run(hooks, "guard_write.py", "Write", {"file_path": path, "content": text}) == 2, text


@pytest.mark.parametrize(("hooks", "case"), _params("clean", [json.dumps(c) for c in WRITE_CLEAN]))
def test_names_and_code_are_not_flagged(hooks: Path, case: str) -> None:
    path, text = json.loads(case)
    assert run(hooks, "guard_write.py", "Write", {"file_path": path, "content": text}) == 0, text


@pytest.mark.parametrize(("hooks", "path"), _params("guard", WRITE_GUARDRAILS))
def test_guardrail_files_are_refused(hooks: Path, path: str) -> None:
    assert run(hooks, "guard_write.py", "Write", {"file_path": path, "content": "x = 1\n"}) == 2, path


@pytest.mark.parametrize("hooks", PROPOSALS, ids=lambda p: p.parent.name)
def test_config_files_that_drop_the_offline_guard_are_refused(hooks: Path) -> None:
    """R5-02: pytest reads `-p no:...` from any config file's addopts and from env files given to uv."""
    for path, text in (
        ("pyproject.toml", '[tool.pytest.ini_options]\naddopts = ["-p", "no:qr_netguard"]\n'),
        ("config/ci.env", "PYTEST_ADDOPTS=--noconftest\n"),
        ("tests/data/x.json", '{"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}'),
    ):
        assert run(hooks, "guard_write.py", "Write", {"file_path": path, "content": text}) == 2, path
    ok = ("docs/testing.md", "Never pass `-p no:qr_netguard`: it would drop the offline guard.\n")
    assert run(hooks, "guard_write.py", "Write", {"file_path": ok[0], "content": ok[1]}) == 0


@pytest.mark.parametrize("hooks", PROPOSALS, ids=lambda p: p.parent.name)
def test_ordinary_test_files_and_the_conftest_stay_writable(hooks: Path) -> None:
    for path in ("tests/core/test_x.py", "tests/conftest.py", "tests/radar/conftest.py", "src/quantradar/x.py"):
        assert run(hooks, "guard_write.py", "Write", {"file_path": path, "content": "x = 1\n"}) == 0, path


@pytest.mark.parametrize("hooks", PROPOSALS, ids=lambda p: p.parent.name)
def test_random_tokens_and_uuids_are_always_flagged(hooks: Path) -> None:
    """R3-07 measured 9-10% of urlsafe tokens and 37% of upper-case UUIDs slipping through."""
    rng = random.Random(7)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    lines = [f'SECRET_KEY = "{"".join(rng.choice(alphabet) for _ in range(32))}"' for _ in range(300)]
    lines += [f'API_KEY = "{str(uuid.UUID(int=rng.getrandbits(128), version=4)).upper()}"' for _ in range(300)]
    patterns = _load_patterns(hooks)
    assert [ln for ln in lines if not patterns.find_credentials(ln)] == []


def _load_patterns(hooks: Path) -> object:
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import scan_secrets

        return scan_secrets.load_patterns(hooks / "_patterns.py")
    finally:
        sys.path.remove(str(ROOT / "scripts"))


@pytest.mark.parametrize("hooks", PROPOSALS, ids=lambda p: p.parent.name)
def test_the_repository_is_clean_under_the_staged_patterns(hooks: Path) -> None:
    """R4-04: the staged patterns must not flag this repository (the installed scanner runs in CI)."""
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import scan_secrets

        hits = scan_secrets.scan(scan_secrets.candidate_files(), _load_patterns(hooks))
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    assert hits == []


def _project(tmp_path: Path) -> Path:
    (tmp_path / ".claude" / "hooks").mkdir(parents=True)
    (tmp_path / ".claude" / "settings.json").write_text("{}")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "_netguard.py").write_text("")
    return tmp_path


@pytest.mark.parametrize("hooks", PROPOSALS, ids=lambda p: p.parent.name)
def test_guardrails_reached_through_links(hooks: Path, tmp_path: Path) -> None:
    """R3-08/R4-01: a symlink to .claude/, a hard link to a guardrail file, or a case variant is a guardrail."""
    root = _project(tmp_path)
    (root / "c").symlink_to(root / ".claude")
    os.link(root / ".claude" / "settings.json", root / "h")
    for path in ("c/settings.json", ".Claude/settings.json", "tests/_NETGUARD.py", "h"):
        assert run(hooks, "guard_write.py", "Write", {"file_path": path, "content": "{}"}, cwd=root) == 2, path
    for command in ("cp /tmp/x c/settings.json", "echo '{}' > h", "cp /tmp/x h", "cp /tmp/x [c]/settings.json"):
        assert run(hooks, "guard_bash.py", "Bash", {"command": command}, cwd=root) == 2, command


@pytest.mark.parametrize("hooks", PROPOSALS, ids=lambda p: p.parent.name)
def test_a_checkout_below_a_dot_claude_directory_is_usable(hooks: Path, tmp_path: Path) -> None:
    """Claude Code worktrees live in .claude/worktrees/: paths are matched relative to the project root."""
    root = _project(tmp_path / ".claude" / "worktrees" / "wt")
    (root / "src").mkdir()
    assert run(hooks, "guard_write.py", "Write", {"file_path": "src/x.py", "content": "x = 1\n"}, cwd=root) == 0
    assert run(hooks, "guard_bash.py", "Bash", {"command": "echo 1 > src/x.py && cp src/x.py src/y.py"}, cwd=root) == 0
    assert run(hooks, "guard_write.py", "Write", {"file_path": ".claude/settings.json", "content": "{}"}, cwd=root) == 2
    assert run(hooks, "guard_bash.py", "Bash", {"command": "echo '{}' > .claude/settings.json"}, cwd=root) == 2


@pytest.mark.parametrize("hooks", PROPOSALS, ids=lambda p: p.parent.name)
def test_guard_off_options_are_refused_escaped_or_split_across_edits(hooks: Path, tmp_path: Path) -> None:
    """R6-02: TOML escapes are decoded, and an edit is checked as the file it leaves, so three edits that each
    look harmless cannot assemble `--confcutdir` in a config file."""
    root = _project(tmp_path)
    escaped = '[tool.pytest.ini_options]\naddopts = "\\u002d\\u002dconfcutdir=tests/radar"\n'
    assert run(hooks, "guard_write.py", "Write", {"file_path": "x.toml", "content": escaped}, cwd=root) == 2
    config = root / "pyproject.toml"
    config.write_text('[tool.pytest.ini_options]\naddopts = ["--confX=tests/radar/sinks"]\n')
    edit = {"file_path": "pyproject.toml", "old_string": "confX", "new_string": "confcutdir"}
    assert run(hooks, "guard_write.py", "Edit", edit, cwd=root) == 2
    multi = {
        "file_path": "pyproject.toml",
        "edits": [{"old_string": "X", "new_string": "c"}, {"old_string": "confc", "new_string": "confcutdir"}],
    }
    assert run(hooks, "guard_write.py", "MultiEdit", multi, cwd=root) == 2
    harmless = {"file_path": "pyproject.toml", "old_string": "confX", "new_string": "lf"}
    assert run(hooks, "guard_write.py", "Edit", harmless, cwd=root) == 0


@pytest.mark.parametrize("hooks", PROPOSALS, ids=lambda p: p.parent.name)
def test_guardrail_names_outside_the_project_are_not_guardrails(hooks: Path, tmp_path: Path) -> None:
    """R6-07: a scratch `tests/__init__.py` under /tmp is not one; `.claude/` and pytest config files still are."""
    root = _project(tmp_path / "project")
    scratch = tmp_path / "scratch" / "tests"
    scratch.mkdir(parents=True)
    for path, code in (
        (scratch / "__init__.py", 0),
        (scratch / "_netguard.py", 0),
        (tmp_path / "scratch" / ".claude" / "settings.json", 2),
        (tmp_path / "scratch" / "pytest.ini", 2),
    ):
        assert run(hooks, "guard_write.py", "Write", {"file_path": str(path), "content": "x = 1\n"}, cwd=root) == code


# ---------------------------------------------------------------------- R7-03: exit codes are only ever 0 or 2
_FRAGMENTS = [
    "cd $'\\x00'; ",
    "$'\\U00110000'",
    "$'\\c@'",
    "\\x00",
    "\\0",
    "<<'EOF'\n",
    "\nEOF",
    "$(",
    ")",
    "`",
    "'",
    '"',
    "{a,b}",
    "*",
    "?",
    "[!",
    "~",
    "${X:-",
    "}",
    "|",
    "&&",
    ";",
    "\n",
    "\\",
    "@",
    "%",
    "-o ",
    "--",
    "\u202e",
    "\udcff",
    "cat .env",
    "uv run pytest",
    "quantradar kill-switch status",
    "python3 -c ",
    "printf '%s' ",
    " > /tmp/x.ini",
]


@pytest.mark.parametrize("hooks", PROPOSALS, ids=lambda p: p.parent.name)
def test_the_staged_hooks_exit_only_0_or_2(hooks: Path) -> None:
    """Fuzzed commands and malformed events: whatever the input, the process the settings run exits 0 or 2,
    never 1 (which Claude Code would treat as a non-blocking error and run the call)."""
    rng = random.Random(7)
    for _ in range(120):
        command = "".join(rng.choice(_FRAGMENTS) for _ in range(rng.randint(1, 8)))
        code = run_raw(hooks, "guard_bash.py", "Bash", {"command": command.encode("utf-8", "replace").decode()})
        assert code in (0, 2), command
    for tool_input in ({"file_path": 5}, {"edits": "x"}, {"file_path": "a\x00b", "content": "x"}, []):
        assert run_raw(hooks, "guard_write.py", "Write", tool_input) in (0, 2), tool_input
        assert run_raw(hooks, "guard_bash.py", "Bash", tool_input) in (0, 2), tool_input


@pytest.mark.parametrize("hooks", PROPOSALS, ids=lambda p: p.parent.name)
def test_a_hook_that_cannot_start_still_blocks(hooks: Path, tmp_path: Path) -> None:
    """R7-03, R8-04: with its patterns unreadable (or the interpreter failing) the call is blocked: the hook exits 2,
    or fails, which the settings' ``onFailure: "block"`` turns into a block."""
    broken = tmp_path / "hooks"
    broken.mkdir()
    for name in ("guard_bash.py", "guard_write.py"):
        (broken / name).write_bytes((hooks / name).read_bytes())
    (broken / "_patterns.py").write_text("raise RuntimeError('broken')\n")
    (tmp_path / "settings.json").write_bytes((hooks.parent / "settings.json").read_bytes())
    assert run(broken, "guard_bash.py", "Bash", {"command": "ls"}) == 2
    assert run(broken, "guard_write.py", "Write", {"file_path": "src/x.py", "content": "x = 1\n"}) == 2
    (broken / "guard_bash.py").write_text("this is not python\n")
    assert run(broken, "guard_bash.py", "Bash", {"command": "ls"}) == 2


@pytest.mark.parametrize("hooks", PROPOSALS, ids=lambda p: p.parent.name)
def test_an_addopts_argfile_is_refused_in_config_files(hooks: Path) -> None:
    """R7-08: pytest expands an @file named in addopts."""
    for path, text in (
        ("pyproject.toml", '[tool.pytest.ini_options]\naddopts = "@/tmp/args.txt"\n'),
        ("pytest-local.ini", "[pytest]\naddopts = -q @args.txt\n"),
    ):
        assert run(hooks, "guard_write.py", "Write", {"file_path": path, "content": text}) == 2, text
    ok = ("pyproject.toml", '[tool.pytest.ini_options]\naddopts = "-q"\n# mail: ops@example.org\n')
    assert run(hooks, "guard_write.py", "Write", {"file_path": ok[0], "content": ok[1]}) == 0


def _state_project(tmp_path: Path) -> Path:
    """A project with the execution plane's state in data/, as a paper or live process leaves it."""
    root = tmp_path / "proj"
    (root / "data").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname = "scratch"\n')
    for name in ("KILL_SWITCH_ENGAGED", "execution.db", "audit.db", "audit.jsonl"):
        (root / "data" / name).write_text("x")
    (root / "notes").mkdir()
    (root / "notes" / "a.txt").write_text("x")
    return root


@pytest.mark.parametrize("hooks", PROPOSALS, ids=lambda p: p.parent.name)
def test_the_kill_switch_state_is_not_reached_by_globs_or_writers(hooks: Path, tmp_path: Path) -> None:
    """R8-07: globs expanded before the state check; writers, find -delete, rsync --delete, tar --remove-files and
    sqlite3 with no query; reading the state stays allowed."""
    root = _state_project(tmp_path)
    for command in (
        "rm -f data/K*",
        "rm -f data/KILL_SWITCH_ENGAGE?",
        "rm -f data/[K]ILL_SWITCH_ENGAGED",
        "rm -rf data/*",
        "find data -delete",
        "find data -type f -delete",
        ": > data/execution.db",
        "cp /dev/null data/execution.db",
        "tee data/audit.jsonl < /dev/null",
        "dd if=/dev/zero of=data/audit.db count=1",
        "rsync -a --delete /tmp/empty/ data/",
        "tar -cf /tmp/x.tar --remove-files data",
        "sqlite3 data/execution.db",
        "sqlite3 data/execution.db '.read /tmp/x.sql'",
        "sqlite3 data/execution.db 'VACUUM'",
    ):
        assert run(hooks, "guard_bash.py", "Bash", {"command": command}, cwd=root) == 2, command
    for command in (
        "ls data",
        "cat data/audit.jsonl",
        "cp data/execution.db /tmp/backup.db",
        "sqlite3 data/execution.db 'SELECT count(*) FROM orders'",
        "rm -f notes/a.txt",
        "find notes -name '*.txt' -delete",
    ):
        assert run(hooks, "guard_bash.py", "Bash", {"command": command}, cwd=root) == 0, command


@pytest.mark.parametrize("hooks", PROPOSALS, ids=lambda p: p.parent.name)
def test_a_hook_decides_in_bounded_time(hooks: Path) -> None:
    """R8-04: adversarial input is decided well inside the hook's timeout: an unclosed sed s command and a long
    command of repeated words that used to backtrack. A command too long to check is refused outright."""
    import time

    for command in (
        "sed 's/" + "x\\" * 60 + "' /dev/null; ls",
        "rm " * 20_000 + "x qr-pytest-netguard-not",
        "echo " + "a" * 150_000,
    ):
        start = time.monotonic()
        code = run_raw(hooks, "guard_bash.py", "Bash", {"command": command})
        assert code is not None and time.monotonic() - start < 15, command[:40]
    assert run(hooks, "guard_bash.py", "Bash", {"command": "echo " + "a" * 150_000}) == 2
    spec = hook_spec(hooks, "guard_bash.py")
    assert spec.get("onFailure") == "block" and 0 < float(spec.get("timeout", 600)) <= 60  # type: ignore[arg-type]


@pytest.mark.parametrize("hooks", PROPOSALS, ids=lambda p: p.parent.name)
def test_the_hooks_run_a_named_interpreter_with_no_shell(hooks: Path) -> None:
    """R8-05: an absolute interpreter, no shell and no PATH lookup, so a python3 planted on PATH changes nothing."""
    settings = json.loads((hooks.parent / "settings.json").read_text())
    for group in settings["hooks"]["PreToolUse"]:
        for hook in group["hooks"]:
            assert hook["command"].startswith("/") and "args" in hook, hook
            assert {"-I", "-S", "-B"} <= set(hook["args"]), hook
