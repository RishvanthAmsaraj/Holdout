"""scripts/check_guardrails.py: CI fails when a guardrail file changes without the human-recorded manifest.

Every case runs against the scripts in ``scripts/`` AND against each staged copy under
``.agent/guardrail-proposals/<round>/scripts/`` (the agent never edits the guardrail scripts; a human installs a
reviewed proposal), so installing a proposal can never regress one."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import shutil
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALLED = ROOT / "scripts"
PROPOSALS = sorted(p.parent for p in (ROOT / ".agent" / "guardrail-proposals").glob("*/scripts/lock_guardrails.sh"))


def _scripts_id(path: Path) -> str:
    return "installed" if path == INSTALLED else path.parent.name


def _load_check(scripts: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        f"check_guardrails_{_scripts_id(scripts)}", scripts / "check_guardrails.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(params=[INSTALLED, *PROPOSALS], ids=_scripts_id)
def scripts(request: pytest.FixtureRequest) -> Path:
    """The directory holding the lock script and the check under test."""
    return request.param


@pytest.fixture
def check_guardrails(scripts: Path) -> ModuleType:
    return _load_check(scripts)


@pytest.fixture
def LOCK(scripts: Path) -> Path:
    return scripts / "lock_guardrails.sh"


def _tree(tmp_path: Path) -> Path:
    files = {
        ".claude/settings.json": "{}",
        ".claude/hooks/guard_bash.py": "print(1)\n",
        ".claude/hooks/_patterns.py": "X = 1\n",
        "tests/_netguard.py": "def install(): ...\n",
        "tests/__init__.py": "\n",
        "tools/pytest-qr-netguard/pyproject.toml": "[project]\n",
        "tools/pytest-qr-netguard/src/qr_pytest_netguard/__init__.py": "\n",
    }
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    (tmp_path / ".claude" / "hooks" / "__pycache__").mkdir()  # an empty cache directory is fine
    (tmp_path / "tests" / "__pycache__").mkdir()
    (tmp_path / "tests" / "__pycache__" / "test_x.cpython-312.pyc").write_bytes(b"\0")  # not a guardrail's
    lines = [f"{hashlib.sha256((tmp_path / r).read_bytes()).hexdigest()}  {r}" for r in sorted(files)]
    (tmp_path / ".claude" / "guardrails.sha256").write_text("\n".join(lines) + "\n")
    return tmp_path


def test_a_matching_tree_passes(tmp_path: Path, check_guardrails: ModuleType) -> None:
    assert check_guardrails.check(_tree(tmp_path)) == []
    assert check_guardrails.main(["--root", str(tmp_path)]) == 0


def test_no_manifest_only_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], check_guardrails: ModuleType
) -> None:
    root = _tree(tmp_path)
    (root / ".claude" / "guardrails.sha256").unlink()
    assert check_guardrails.main(["--root", str(root)]) == 0
    assert "::warning::" in capsys.readouterr().out


@pytest.mark.parametrize(
    "change",
    [
        "edit",
        "extra",
        "missing",
        "symlink",
        "local_settings",
        "hook_bytecode",
        "guard_bytecode",
        "init",
        "native_init",
        "native_guard",
    ],
)
def test_any_change_to_a_guardrail_fails(tmp_path: Path, change: str, check_guardrails: ModuleType) -> None:
    root = _tree(tmp_path)
    hook = root / ".claude" / "hooks" / "guard_bash.py"
    if change == "edit":
        hook.write_text("print(2)\n")
    elif change == "extra":
        (root / "tools" / "pytest-qr-netguard" / "src" / "qr_pytest_netguard" / "off.py").write_text("")
    elif change == "missing":
        (root / "tests" / "_netguard.py").unlink()
    elif change == "local_settings":  # R5-01: it can set disableAllHooks
        (root / ".claude" / "settings.local.json").write_text('{"disableAllHooks": true}')
    elif change == "hook_bytecode":  # R5-01: an unchecked-hash .pyc runs without its source
        (root / ".claude" / "hooks" / "__pycache__" / "_patterns.cpython-312.pyc").write_bytes(b"\0")
    elif change == "guard_bytecode":
        (root / "tests" / "__pycache__" / "_netguard.cpython-312.pyc").write_bytes(b"\0")
    elif change == "init":
        (root / "tests" / "__init__.py").write_text("# the guard is not installed here any more\n")
    elif change == "native_init":  # R6-01: an extension module is imported before the source
        (root / "tests" / "__init__.cpython-312-x86_64-linux-gnu.so").write_bytes(b"\x7fELF")
    elif change == "native_guard":
        (root / "tests" / "_netguard.abi3.so").write_bytes(b"\x7fELF")
    else:
        hook.unlink()
        hook.symlink_to(root / ".claude" / "hooks" / "_patterns.py")
    problems = check_guardrails.check(root)
    assert problems and len(problems) == 1, problems
    assert check_guardrails.main(["--root", str(root)]) == 1


def test_the_lock_script_parses_and_reports_status(LOCK: Path) -> None:
    """`status` needs no root and changes nothing (`lock`/`unlock` run only on throwaway trees, in
    tests/test_guardrail_lock.py, never on this checkout)."""
    assert subprocess.run(["sh", "-n", str(LOCK)], check=False).returncode == 0
    args = ["status"] if LOCK.parent == INSTALLED else ["status", str(ROOT)]  # a staged copy names the checkout
    run = subprocess.run(["sh", str(LOCK), *args], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    assert "guardrail" in run.stdout


def test_lock_would_flag_every_claude_file_the_guard_and_the_bytecode_dirs(tmp_path: Path, LOCK: Path) -> None:
    """R5-01: `list` prints what `lock` flags (no root, nothing changes), here on a copy of the script."""
    root = _tree(tmp_path)
    (root / ".claude" / "settings.local.json").write_text("{}")
    (root / "scripts").mkdir()
    (root / "scripts" / "lock_guardrails.sh").write_text(LOCK.read_text())
    out = subprocess.run(
        ["sh", str(root / "scripts" / "lock_guardrails.sh"), "list"], capture_output=True, text=True, timeout=60
    )
    assert out.returncode == 0, out.stderr
    listed = set(out.stdout.split())
    assert {".claude/settings.local.json", ".claude/settings.json", "tests/__init__.py", "tests/_netguard.py"} <= listed
    assert {".claude/hooks/__pycache__", "tests/__pycache__", ".claude"} <= listed
    assert {"tests", "tools"} <= listed  # R6-01: the directories that lead to a guardrail cannot be renamed
    assert not any(p.endswith(".pyc") or p.endswith("guardrails.sha256") for p in listed)


def test_a_worktree_below_dot_claude_is_neither_locked_nor_hashed(
    tmp_path: Path,
    LOCK: Path,
    check_guardrails: ModuleType,
) -> None:
    """R6-06: Claude Code puts its worktrees in .claude/worktrees/; they are checkouts, not guardrails."""
    root = _tree(tmp_path)
    tree = root / ".claude" / "worktrees" / "feature-x"
    (tree / "src").mkdir(parents=True)
    (tree / ".git").write_text("gitdir: elsewhere\n")
    (tree / "src" / "strategy.py").write_text("X = 1\n")
    (tree / "src" / "__pycache__").mkdir()
    (tree / "src" / "__pycache__" / "strategy.cpython-312.pyc").write_bytes(b"\0")
    assert check_guardrails.check(root) == []  # neither hashed nor reported as planted bytecode
    (root / "scripts").mkdir()
    (root / "scripts" / "lock_guardrails.sh").write_text(LOCK.read_text())
    out = subprocess.run(
        ["sh", str(root / "scripts" / "lock_guardrails.sh"), "list"], capture_output=True, text=True, timeout=60
    )
    assert out.returncode == 0, out.stderr
    assert not any("worktrees" in line for line in out.stdout.split())


@pytest.fixture
def _functions(LOCK: Path):
    def functions() -> str:
        script = LOCK.read_text()
        return script[script.index("usage() {") : script.index("\ncase ")]

    return functions


@pytest.mark.parametrize("writable", ["parent", "grandparent", "root", None])
def test_lock_refuses_when_the_agent_user_can_write_any_ancestor(
    tmp_path: Path, writable: str | None, _functions
) -> None:
    """R6-01: `lock` refuses when the agent's user can write the checkout's parent or any directory above it
    (it could move the checkout aside and recreate every guardrail path). The script's own walk runs here with
    `as_user` stubbed to answer for one directory; `lock` itself is for a human with sudo and never runs in tests."""
    checkout = (tmp_path / "a" / "b" / "checkout").resolve()
    checkout.mkdir(parents=True)
    targets = {"parent": checkout.parent, "grandparent": checkout.parent.parent, "root": Path("/"), None: None}
    target = targets[writable]
    stub = (
        'as_user() { shift; if [ "$1" = sh ] && [ "$3" = "echo ok" ]; then echo ok; return; fi; '
        f'if [ "$5" = "{target if target else "/nonexistent"}" ]; then echo W; else echo R; fi; }}\n'
        "owner_of() { echo 0; }\n"
    )
    harness = _functions() + stub + f"checkout={checkout}\nancestors_safe nobody && echo SAFE\n"
    run = subprocess.run(["sh", "-c", harness], capture_output=True, text=True, timeout=60)
    if writable is None:
        assert run.returncode == 0 and "SAFE" in run.stdout, run.stderr
    else:
        assert run.returncode != 0 and "can write" in run.stderr and "SAFE" not in run.stdout


@pytest.mark.parametrize("answer", ["", "maybe", "W R"])
def test_the_ancestor_check_fails_closed_when_it_cannot_tell(tmp_path: Path, answer: str, _functions) -> None:
    """R7-09: a check that cannot run as the agent's user (no runuser, sudo -n refused) is a refusal."""
    checkout = (tmp_path / "c").resolve()
    checkout.mkdir()
    stub = f'as_user() {{ shift; if [ "$3" = "echo ok" ]; then echo ok; return; fi; printf "{answer}"; }}\n'
    stub += "owner_of() { echo 0; }\n"
    run = subprocess.run(
        ["sh", "-c", _functions() + stub + f"checkout={checkout}\nancestors_safe nobody && echo SAFE"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode != 0 and "could not tell" in run.stderr
    broken = "as_user() { return 1; }\nowner_of() { echo 0; }\n"
    run = subprocess.run(
        ["sh", "-c", _functions() + broken + f"checkout={checkout}\nancestors_safe nobody"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode != 0 and "cannot run a check" in run.stderr


def test_an_ancestor_the_agent_owns_is_refused_even_read_only(tmp_path: Path, _functions) -> None:
    """R7-02: a directory the agent owns at mode 555 is not writable now, but its owner can chmod it back."""
    checkout = (tmp_path / "home" / "checkout").resolve()
    checkout.mkdir(parents=True)
    stub = (
        'as_user() { shift; if [ "$3" = "echo ok" ]; then echo ok; return; fi; echo R; }\n'
        f'owner_of() {{ if [ "$1" = "{checkout.parent}" ]; then id -u nobody; else echo 0; fi; }}\n'
    )
    run = subprocess.run(
        ["sh", "-c", _functions() + stub + f"checkout={checkout}\nancestors_safe nobody"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode != 0 and "owns" in run.stderr


def _checkout(tmp_path: Path) -> Path:
    root = _tree(tmp_path / "co")
    (root / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    return root.resolve()


def test_a_checkout_given_through_a_symlink_is_refused(tmp_path: Path, LOCK: Path) -> None:
    """R7-02: the check walks the physical path, and the human must give it (a symlink can be re-pointed)."""
    root = _checkout(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(root, target_is_directory=True)
    for args in (["list", str(link)], ["status", "nobody", str(link)], ["list", "relative/path"]):
        run = subprocess.run(["sh", str(LOCK), *args], capture_output=True, text=True, timeout=60, cwd=tmp_path)
        assert run.returncode == 2 and "refused" in run.stderr, (args, run.stderr)
    run = subprocess.run(["sh", str(LOCK), "list", str(root)], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0 and "tests/__init__.py" in run.stdout


def test_root_never_runs_the_copy_inside_the_checkout(tmp_path: Path, LOCK: Path, _functions) -> None:
    """R7-01: lock and unlock refuse to run from inside the checkout they would lock (the agent can edit that
    copy); `require_root` is exercised with the root check stubbed (and, for a copy that also checks who owns
    it, ownership answered as root), so nothing is locked."""
    root = _checkout(tmp_path)
    (root / "scripts").mkdir(exist_ok=True)
    inside = root / "scripts" / "lock_guardrails.sh"
    inside.write_text(LOCK.read_text())
    harness = _functions().replace('if [ "$(id -u)" -ne 0 ]; then', "if false; then") + "owner_of() { echo 0; }\n"
    run = subprocess.run(
        ["sh", "-c", harness + f"self={inside}\ncheckout={root}\naction=lock\nrequire_root && echo RAN"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode != 0 and "inside the checkout" in run.stderr and "RAN" not in run.stdout
    outside = tmp_path / "sbin" / "qr-lock-guardrails"
    outside.parent.mkdir()
    outside.write_text(LOCK.read_text())
    run = subprocess.run(
        ["sh", "-c", harness + f"self={outside}\ncheckout={root}\naction=lock\nrequire_root && echo RAN"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0 and "RAN" in run.stdout


def test_a_planted_git_below_the_guardrails_is_refused(
    tmp_path: Path,
    LOCK: Path,
    check_guardrails: ModuleType,
) -> None:
    """R7-06: a `.git` anywhere below the guardrails but `.claude/worktrees/` no longer hides a subtree."""
    root = _checkout(tmp_path)
    (root / ".claude" / "hooks" / ".git").mkdir()
    problems = check_guardrails.check(root)
    assert problems is not None and any(".claude/hooks/.git" in p for p in problems)
    files = check_guardrails.guarded_files(root)
    assert ".claude/hooks/guard_bash.py" in files  # still hashed
    listed = subprocess.run(["sh", str(LOCK), "list", str(root)], capture_output=True, text=True, timeout=60)
    assert ".claude/hooks/guard_bash.py" in listed.stdout


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() != 0 or not shutil.which("runuser"), reason="needs root and runuser"
)
@pytest.mark.parametrize("layout", ["owned_read_only", "world_writable"])
def test_the_real_ancestor_walk_refuses_an_agent_reachable_parent(tmp_path: Path, layout: str, _functions) -> None:
    """R7-02 without stubs: the script's own walk, run as root, asks the real `nobody` user. A parent that
    `nobody` owns (even at mode 555, which it can chmod back) or can write is refused."""
    import pwd

    nobody = pwd.getpwnam("nobody")
    parent = tmp_path / "agenthome"
    checkout = parent / "checkout"
    checkout.mkdir(parents=True)
    tmp_path.chmod(0o755)
    if layout == "owned_read_only":
        os.chown(parent, nobody.pw_uid, nobody.pw_gid)
        parent.chmod(0o555)
        expected = "owns"
    else:
        parent.chmod(0o777)
        expected = "can write"
    try:
        run = subprocess.run(
            ["sh", "-c", _functions() + f"checkout={checkout.resolve()}\nancestors_safe nobody && echo SAFE"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        parent.chmod(0o755)
        os.chown(parent, 0, 0)
    assert run.returncode != 0 and expected in run.stderr and "SAFE" not in run.stdout, run.stderr


def test_a_change_may_not_delete_a_manifest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], check_guardrails: ModuleType
) -> None:
    """R7-04: once pinned, a missing manifest fails CI: always with --require-manifest, and with --base-ref when
    the target branch has one."""
    root = _tree(tmp_path)
    (root / ".claude" / "guardrails.sha256").unlink()
    assert check_guardrails.main(["--root", str(root), "--require-manifest"]) == 1
    git = ["git", "-c", "user.email=t@example.org", "-c", "user.name=t", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "init", "-q", str(root)], check=True)
    (root / ".claude" / "guardrails.sha256").write_text("x  .claude/settings.json\n")
    subprocess.run([*git, "-C", str(root), "add", "-A"], check=True)
    subprocess.run([*git, "-C", str(root), "commit", "-qm", "pinned"], check=True)
    (root / ".claude" / "guardrails.sha256").unlink()  # this change deletes it
    assert check_guardrails.main(["--root", str(root), "--base-ref", "HEAD"]) == 1
    assert "deletes it" in capsys.readouterr().out
    assert check_guardrails.main(["--root", str(root), "--base-ref", "no-such-ref"]) == 1  # cannot tell: fail
    subprocess.run([*git, "-C", str(root), "rm", "-q", "--cached", ".claude/guardrails.sha256"], check=True)
    subprocess.run([*git, "-C", str(root), "commit", "-qm", "never pinned"], check=True)
    assert check_guardrails.main(["--root", str(root), "--base-ref", "HEAD"]) == 0  # not pinned there either


def test_the_lock_script_and_the_check_are_guardrails(
    tmp_path: Path,
    LOCK: Path,
    check_guardrails: ModuleType,
) -> None:
    """R7-01: CI pins the scripts a human runs, so a change to them shows."""
    root = _tree(tmp_path)
    (root / "scripts").mkdir()
    for name in ("lock_guardrails.sh", "check_guardrails.py"):
        (root / "scripts" / name).write_text("# reviewed\n")
    problems = check_guardrails.check(root)
    assert problems is not None and {p.split(":")[0] for p in problems} == {
        "scripts/lock_guardrails.sh",
        "scripts/check_guardrails.py",
    }
    text = LOCK.read_text()
    assert "lock AGENT_USER CHECKOUT" in text and "agent must not run as root" in text


def test_a_git_in_scripts_is_refused_too(tmp_path: Path, scripts: Path, check_guardrails: ModuleType) -> None:
    """R8-03: scripts/ holds two guardrails, so a .git there would hide them from review like one below .claude/."""
    if scripts == INSTALLED:
        pytest.xfail("the installed check covers .claude/, the plugin and tests/ only; round 7 adds scripts/")
    root = _tree(tmp_path)
    (root / "scripts" / ".git").mkdir(parents=True)
    problems = check_guardrails.check(root)
    assert problems is not None and any("scripts/.git" in p for p in problems)
