"""The Claude Code guard hooks, exercised exactly as Claude Code runs them: the command (and, in exec form, the
arguments) from their own ``settings.json``, with a clean environment, JSON on stdin, Claude Code's decision out
(R7-16, R8-04, R8-05)."""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALLED = ROOT / ".claude" / "hooks"
# Guardrail changes are staged for a human to review and install (the agent never edits .claude/). Every case
# here must hold for the installed hooks AND for any staged proposal, so an install can never regress one.
PROPOSALS = sorted((ROOT / ".agent" / "guardrail-proposals").glob("*/hooks"))
HOOKS = INSTALLED


def _hook_id(path: Path) -> str:
    return "installed" if path == INSTALLED else path.parent.name


@pytest.fixture(autouse=True, params=[INSTALLED, *PROPOSALS], ids=_hook_id)
def hooks_dir(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(sys.modules[__name__], "HOOKS", request.param)
    return request.param


def _hook(name: str) -> dict:
    settings = json.loads((HOOKS.parent / "settings.json").read_text())
    for group in settings["hooks"]["PreToolUse"]:
        for hook in group["hooks"]:
            if name in " ".join([hook["command"], *hook.get("args", [])]):
                return hook
    raise AssertionError(name)


def _argv(name: str) -> list[str]:
    """What Claude Code runs: the exec form's interpreter and arguments (no shell, R8-05), or the shell form's
    command through ``sh -c``; either pointed at the hooks under test."""
    hook = _hook(name)
    if "args" in hook:
        here = str(HOOKS) + "/"
        return [hook["command"], *(a.replace("${CLAUDE_PROJECT_DIR}/.claude/hooks/", here) for a in hook["args"])]
    return ["sh", "-c", hook["command"].replace('"$CLAUDE_PROJECT_DIR"/.claude/hooks/', shlex.quote(str(HOOKS)) + "/")]


def _run(name: str, stdin: str) -> subprocess.CompletedProcess[str]:
    """The hook's run, its return code being Claude Code's decision: exit 2 blocks; with ``onFailure: "block"``
    any other failure blocks too (reported as 2), without it the call goes ahead (reported as 0)."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/root")}
    proc = subprocess.run(
        _argv(name),
        input=stdin,
        capture_output=True,
        text=True,
        timeout=40,
        cwd=ROOT,
        env={**env, "CLAUDE_PROJECT_DIR": str(ROOT)},
    )
    if proc.returncode not in (0, 2):
        proc.returncode = 2 if _hook(name).get("onFailure") == "block" else 0
    return proc


def run_hook(name: str, tool_name: str, tool_input: dict) -> subprocess.CompletedProcess[str]:
    event = {
        "session_id": "t",
        "cwd": str(ROOT),
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": tool_input,
    }
    return _run(name, json.dumps(event))


@pytest.mark.parametrize(
    "command",
    [
        "ALLOW_LIVE_TRADING=true quantradar trade live --confirm-live",
        "uv run quantradar trade live",
        "/usr/local/bin/quantradar trade   live",
        "sh -c 'quantradar kill-switch clear --operator x'",
        "cat .env",
        "cp config/.env.production /tmp/x",
        "grep KEY ./.env",
        "tar czf out.tgz secrets/",
        "printenv",
        "QR_ALLOW_NETWORK=1 uv run pytest",
        # R1-10: quoting, expansion, globs and indirect dumps
        'quantradar trade "live" --confirm-"live"',
        "quantradar trade l''ive --confirm-l''ive",
        "M=live; quantradar trade $M --confirm-$M",
        "env ALLOW_LIVE_TRAD''ING=true quantradar trade 'live'",
        "export ALLOW_LIVE_$(echo TRADING)=true",
        'quantradar kill-switch "clear" --operator x --reason y',
        "quantradar kill-switch \\\nclear --operator x",
        "cat .en?",
        "cat ./.e*",
        'cat ".e""nv"',
        'grep -rn "API_KEY" .',
        "rg -i secret",
        "git grep --untracked -n password",
        "cd secrets && cat *",
        "tar czf /tmp/all.tgz .",
        "cp -r . /tmp/copy",
        "cat .envrc",
        "cat deploy/prod.env",
        "cat DEPLOY/.ENV",
        "env -0",
        "export -p",
        "declare -x",
        "declare -p",
        "cat /proc/self/environ",
        "python3 -c 'import os; print(dict(os.environ))'",
        "QR_ALLOW_NETWORK='1' uv run pytest -m network",
        'QR_ALLOW_NETWORK="1" uv run pytest -m network',
        "uv run pytest --noconftest",
        "uv run pytest -p no:conftest",
        "uv run pytest --confcutdir=tests/core tests/core",
        "echo 'unbalanced quote",
        # Phase 1 review round 2, R2-02: brace expansion, nested shells, wrappers and interpreters
        "quantradar trade {live,} --{confirm-live,}",
        "quantradar kill-switch {clear,} --operator x --reason y",
        'bash -c \'quantradar trade l""ive --confirm-l""ive\'',
        "eval 'quantradar kill-switch cl\"\"ear --operator x --reason y'",
        "export ALLOW_{LIVE,}_TRADING=true",
        'A=ALLOW_; B=LIVE_TRADING; export "$A$B=true"',
        "export QR_ALLOW_{NETWORK,}=1; uv run pytest -m network",
        "cat .e{n,}v",
        'cat "$(echo .env)"',
        "python3 -c \"print(open('.env').read())\"",
        "find . -name '*env' -exec cat {} +",
        "find . -name '*env' | xargs cat",
        "cp -a . /tmp/copy",
        'tar czf /tmp/a.tgz "$PWD"',
        f"grep -r API_KEY ../{ROOT.name}",
        "env -u HOME",
        "timeout 5 printenv",
        "command env",
        "exec env",
        "ps eww -p $$",
        "cat /proc/self/./environ",
        "cat /proc//self/environ",
        "cat /proc/self/task/*/environ",
        "awk 'BEGIN{for(k in ENVIRON) print k\"=\"ENVIRON[k]}'",
        "python3 -c 'import os; e = os.environ; print(e)'",
        "uv run python -c 'import os; print(dict(os.environ))'",
        "python3 - <<'EOF'\nimport os\nx = os.environ\nprint(x)\nEOF",
        "printenv AWS_SECRET_ACCESS_KEY",
        "flock /tmp/l -c 'quantradar kill-switch clear --operator x'",
        # R2-21: the guardrails protect themselves
        "sed -i s/x/y/ .claude/hooks/guard_bash.py",
        "rm .claude/settings.json",
        "cat x > .claude/settings.json",
        "tee tests/_netguard.py < /dev/null",
        "python3 -c \"open('.claude/settings.json','w')\"",
    ],
)
def test_bash_guard_blocks(command: str) -> None:
    result = run_hook("guard_bash.py", "Bash", {"command": command})
    assert result.returncode == 2, command
    assert "Blocked" in result.stderr


@pytest.mark.parametrize(
    "command",
    [
        "uv run pytest -q",
        "source .venv/bin/activate && ruff check .",
        "cat config/env.example",
        "quantradar trade shadow --strategy momentum",
        "quantradar kill-switch engage --reason test",
        "uv run python -m quantradar.core.events --check-schemas schemas/",
        "grep -rn 'def ' src/",
        "grep -rn api_key src/quantradar/core/config.py",
        "env QR_X=1 uv run pytest -q",
        "export PATH=$PATH:/opt/bin",
        "set -euo pipefail; ls",
        "tar czf dist.tgz dist/",
        "cp -r src /tmp/src",
        "git status && git diff --stat",
        # R2-21: ordinary work that the round-1 guard blocked
        "rg -n SecretStr",
        "rg -n get_secret_value",
        "git grep -n api_key",
        "git grep -n password",
        "grep -rn --exclude=.env* --exclude-dir=secrets 'Tokenizer' .",
        "grep -rn ALLOW_LIVE_TRADING src/",
        "git commit -m 'document the ALLOW_LIVE_TRADING opt-in'",
        "git log --grep 'trade live'",
        "declare -A seen",
        "printenv HOME",
        "tar czf ../site.tgz -C build .",
        "cat .claude/settings.json",
        "git diff .claude/settings.json",
        "find src -name '*.py' -exec ruff check {} +",
        "grep -r -A 2 'def ' src/",
        "ps aux",
        "mkdir -p tests/{a,b}",
    ],
)
def test_bash_guard_allows(command: str) -> None:
    result = run_hook("guard_bash.py", "Bash", {"command": command})
    assert result.returncode == 0, (command, result.stderr)


def test_bash_guard_fails_closed_on_malformed_input() -> None:
    assert _run("guard_bash.py", "[]").returncode == 2


def test_write_guard_blocks_secret_paths() -> None:
    for path in (
        ".env",
        "config/.env.local",
        "secrets/broker.json",
        "/abs/proj/.env",
        ".ENV",
        "config/.envrc",
        "deploy/prod.env",
        "certs/key.pem",
    ):
        assert run_hook("guard_write.py", "Write", {"file_path": path, "content": "x"}).returncode == 2, path


def test_write_guard_blocks_credentials_in_content() -> None:
    fake_openai = "sk-" + "a1B2" * 10
    fake_aws = "AKIA" + "ABCDEFGHIJKLMNOP"
    for content in (f"OPENAI_API_KEY={fake_openai}", f"key = '{fake_aws}'", "api_key = '" + "z" * 24 + "'"):
        assert run_hook("guard_write.py", "Write", {"file_path": "src/x.py", "content": content}).returncode == 2
    edit = {"file_path": "src/x.py", "old_string": "a", "new_string": f"token: '{fake_openai}'"}
    assert run_hook("guard_write.py", "Edit", edit).returncode == 2


@pytest.mark.parametrize(
    "content",
    [
        "ALPACA_LIVE_SECRET_KEY=" + "Ab3" * 13 + "x\n",
        'ALPACA_LIVE_SECRET_KEY="' + "Ab3" * 13 + 'x"\n',
        "radar:\n  llm:\n    api_key: " + "Ab3" * 13 + "x\n",
        'OPENAI_API_KEY = "sk-proj-' + "aB3_" * 12 + '"\n',
        'k = "sk-svcacct-' + "aB3d" * 12 + '"\n',
        "DISCORD = 'https://discord.com/api/webhooks/123456789012345678/" + "aB3-" * 16 + "'\n",
        "-----BEGIN ENCRYPTED PRIVATE KEY-----\nMIIF\n",  # pragma: allowlist secret
        "tok = 'github_pat_11" + "A" * 20 + "_" + "b" * 59 + "'\n",
        '{"alpaca_secret_key": "' + "Ab3" * 13 + 'x"}',
    ],
)
def test_write_guard_blocks_project_secret_formats(content: str) -> None:
    """R1-11: prefixed names, unquoted values, sk-proj/sk-svcacct keys, webhooks, PATs, encrypted keys."""
    assert run_hook("guard_write.py", "Write", {"file_path": "deploy/x.yaml", "content": content}).returncode == 2


def test_write_guard_covers_notebooks_and_fails_closed() -> None:
    nb = {"notebook_path": "nb.ipynb", "new_source": "api_key = '" + "Ab3" * 13 + "x'"}
    assert run_hook("guard_write.py", "NotebookEdit", nb).returncode == 2
    assert _run("guard_write.py", "not json").returncode == 2


def test_write_guard_allows_normal_code() -> None:
    ok = {"file_path": "src/quantradar/x.py", "content": "api_key = settings.radar.llm.api_key  # from env\n"}
    assert run_hook("guard_write.py", "Write", ok).returncode == 0
    assert (
        run_hook("guard_write.py", "Write", {"file_path": "config/env.example", "content": "QR_X=\n"}).returncode == 0
    )
    for code in (
        'token = os.environ["QR_TOKEN"]\n',
        "secret = settings.radar.sinks.webhook_secret.get_secret_value()\n",
        "webhook_secret: SecretStr | None = None\n",
        "self._token_verifier = token_verifier_factory\n",  # pragma: allowlist secret
        "file_secret_settings: PydanticBaseSettingsSource,\n",
        "QR_RADAR__LLM__API_KEY=\nQR_RADAR__MCP__X=\n",  # pragma: allowlist secret
    ):
        assert run_hook("guard_write.py", "Write", {"file_path": "src/x.py", "content": code}).returncode == 0, code


def test_settings_json_has_hard_deny_rules() -> None:
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text())
    deny = settings["permissions"]["deny"]
    for rule in (
        "Read(/**/.env)",
        "Edit(/**/.env)",
        "Bash(quantradar trade live *)",
        "Bash(quantradar kill-switch clear *)",
    ):
        assert rule in deny
    matchers = {h["matcher"] for h in settings["hooks"]["PreToolUse"]}
    assert {"Bash", "Edit|Write|MultiEdit|NotebookEdit"} <= matchers


def test_hooks_are_stdlib_only() -> None:
    """The hooks run under ``python3 -I -S``: nothing outside the standard library (and their own helper module)
    can be imported there, and nothing in the checkout's environment can be planted into them."""
    allowed = set(sys.stdlib_module_names) | {"_patterns"}
    for path in HOOKS.glob("*.py"):
        for line in path.read_text().splitlines():
            line = line.strip()
            if line.startswith(("import ", "from ")):
                module = line.split()[1].split(".")[0]
                assert module in allowed, f"{path.name} imports {module}"


def test_write_guard_protects_the_guardrails() -> None:
    """R2-21: hooks, settings and the offline guard are changed by a human only."""
    for path in (".claude/settings.json", ".claude/hooks/guard_bash.py", "tests/_netguard.py"):
        assert run_hook("guard_write.py", "Write", {"file_path": path, "content": "x"}).returncode == 2, path
        assert run_hook("guard_write.py", "Edit", {"file_path": str(ROOT / path), "new_string": "x"}).returncode == 2


def test_write_guard_allows_names_urls_paths_and_certificates() -> None:
    """R2-21: values that NAME a secret (env var names, header names, paths, plain URLs) are not secrets."""
    for code in (
        'TOKEN_URL = "https://oauth2.googleapis.com/token"\n',
        'SECRET_ENV_VAR = "QR_RADAR__SINKS__WEBHOOK_SECRET"\n',
        'credential_source = "environment_variable"\n',
        "alpaca_secret_key_file: /run/secrets/alpaca_key\n",
        'secret_header = "X-Holdout-Signature-256"\n',
    ):
        assert run_hook("guard_write.py", "Write", {"file_path": "src/x.py", "content": code}).returncode == 0, code
    cert = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
    assert run_hook("guard_write.py", "Write", {"file_path": "certs/ca.pem", "content": cert}).returncode == 0
    url = 'TOKEN_URL = "https://user:pa55word@db.internal.io/token"\n'  # pragma: allowlist secret
    assert run_hook("guard_write.py", "Write", {"file_path": "src/x.py", "content": url}).returncode == 2
