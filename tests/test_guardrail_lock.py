"""The staged lock script, run end to end: `lock`, `status` and `unlock` as root on a throwaway checkout (Phase 1
review R8-03 asked for this; R8-01, R8-08 and R8-09 are checked the same way).

Nothing here touches this checkout. Each case builds its own tree and bind-mounts it at /mnt inside a private mount
namespace (``unshare --mount``), so that every directory above the throwaway checkout belongs to root, as `lock`
requires. The script runs there with ``nobody`` as the agent's user, and every flag is taken off again however the
case ends. Without root, ``unshare``, ``runuser``, ``pgrep`` and a filesystem that takes the immutable flag, the
root cases skip: CI runs unprivileged, so they are for a developer machine and for the review. The cases at the end
need no root and always run.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STAGED = sorted((ROOT / ".agent" / "guardrail-proposals").glob("*/scripts/lock_guardrails.sh"))
SCRIPT = "sh /mnt/sbin/qr-lock-guardrails"
CO = "/mnt/srv/qr/checkout"


def _can_flag() -> bool:
    if not (os.name == "posix" and os.geteuid() == 0):
        return False
    if not all(shutil.which(tool) for tool in ("unshare", "runuser", "chattr", "lsattr", "pgrep", "mount")):
        return False
    with tempfile.TemporaryDirectory() as tmp:
        probe = Path(tmp) / "probe"
        probe.write_text("x")
        if subprocess.run(["chattr", "+i", str(probe)], capture_output=True, check=False).returncode != 0:
            return False
        subprocess.run(["chattr", "-i", str(probe)], capture_output=True, check=False)
        ns = subprocess.run(["unshare", "--mount", "--", "true"], capture_output=True, check=False)
        return ns.returncode == 0


needs_root = pytest.mark.skipif(not _can_flag(), reason="needs root, a mount namespace and the immutable flag")
pytestmark = pytest.mark.skipif(not STAGED, reason="no staged lock script")


def _staged_id(path: Path) -> str:
    return path.parent.parent.name


def _checkout_files(script: Path) -> dict[str, str]:
    return {
        "pyproject.toml": "[project]\nname = 'quantradar'\n",
        ".claude/settings.json": '{"permissions": {"deny": []}}\n',
        ".claude/hooks/guard_bash.py": "print(1)\n",
        ".claude/hooks/_patterns.py": "X = 1\n",
        ".claude/agents/reviewer.md": "# reviewer\n",
        "tests/__init__.py": "\n",
        "tests/_netguard.py": "def install(): ...\n",
        "tests/core/test_x.py": "def test_x(): ...\n",
        "tests/__pycache__/test_x.cpython-312.pyc": "\0",
        ".claude/hooks/__pycache__/_patterns.cpython-312.pyc": "\0",
        "tools/pytest-qr-netguard/pyproject.toml": "[project]\n",
        "tools/pytest-qr-netguard/src/qr_pytest_netguard/__init__.py": "\n",
        "scripts/lock_guardrails.sh": script.read_text(),
        "scripts/check_guardrails.py": (script.parent / "check_guardrails.py").read_text(),
        "scripts/other.sh": "echo other\n",
    }


@pytest.fixture(params=STAGED, ids=_staged_id)
def world(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Path]:
    """/mnt in the namespace: sbin/qr-lock-guardrails (root's copy), srv/qr/checkout (the agent's), victim."""
    import pwd

    script: Path = request.param
    base = tmp_path / "world"
    for d in (base / "sbin", base / "srv" / "qr"):
        d.mkdir(parents=True)
    installed = base / "sbin" / "qr-lock-guardrails"
    installed.write_text(script.read_text())
    installed.chmod(0o755)
    (base / "victim").write_text("victim\n")
    # one root's file any user may write: Linux lets the agent hard-link it (fs.protected_hardlinks), R9-04
    (base / "victim666").write_text("victim\n")
    (base / "victim666").chmod(0o666)
    checkout = base / "srv" / "qr" / "checkout"
    for rel, text in _checkout_files(script).items():
        (checkout / rel).parent.mkdir(parents=True, exist_ok=True)
        (checkout / rel).write_text(text)
    for d in (base, base / "sbin", base / "srv", base / "srv" / "qr"):
        d.chmod(0o755)
    nobody = pwd.getpwnam("nobody")
    for dirpath, dirnames, filenames in os.walk(checkout):
        for name in (*dirnames, *filenames):
            os.lchown(os.path.join(dirpath, name), nobody.pw_uid, nobody.pw_gid)
    os.lchown(checkout, nobody.pw_uid, nobody.pw_gid)
    try:
        yield base
    finally:
        subprocess.run(["chattr", "-R", "-i", str(base)], capture_output=True, check=False)


def _ns(base: Path, body: str) -> subprocess.CompletedProcess[str]:
    """Run ``body`` as root in a private mount namespace with ``base`` at /mnt."""
    script = f"set -u\nmount --bind '{base}' /mnt || exit 99\ncd /\nL='{SCRIPT}'\nC='{CO}'\n{body}\n"
    return subprocess.run(
        ["unshare", "--mount", "--propagation", "private", "--", "sh", "-c", script],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def _codes(out: str) -> dict[str, int]:
    pairs = (line.split("=", 1) for line in out.splitlines() if "=" in line and " " not in line.split("=", 1)[0])
    return {k: int(v) for k, v in pairs if v.lstrip("-").isdigit()}


AS_AGENT = 'as() { runuser -u nobody -- sh -c "cd $C && $1" >/dev/null 2>&1; echo "$2=$?"; }\n'
FLAGS_LEFT = (  # lsattr -d prints "<attributes> <path>"; an "i" among the attributes is the immutable flag
    'echo "flags_left=$(find /mnt \\( -type f -o -type d \\) -exec lsattr -d {} + 2>/dev/null'
    " | awk '$1 ~ /i/' | wc -l)\"\n"
)


@needs_root
def test_lock_freezes_the_tree_and_the_agent_cannot_swap_any_of_it(world: Path) -> None:
    """R8-03: `scripts/` is flagged with the two scripts in it, so the swap that replaced them after a valid lock
    fails; the agent's own files elsewhere stay writable. status passes, unlock takes every flag off."""
    run = _ns(
        world,
        AS_AGENT
        + """
$L lock nobody $C >/dev/null; echo "lock=$?"
as 'mv scripts scripts.moved' mv_scripts
as ': > scripts/new.sh' new_script
as 'echo x >> scripts/lock_guardrails.sh' edit_lock
as 'echo x >> scripts/check_guardrails.py' edit_check
as 'echo x >> tests/__init__.py' edit_init
as 'mv tests tests.moved' mv_tests
as 'mv tools tools.moved' mv_tools
as 'mv .claude .claude.moved' mv_claude
as ': > .claude/settings.local.json' local_settings
as 'echo x >> .claude/agents/reviewer.md' edit_agent
as ': > tests/__pycache__/_netguard.cpython-312.pyc' plant_pyc
as ': > .claude/hooks/__pycache__/_patterns.cpython-312.pyc' plant_hook_pyc
as 'echo ok >> scripts/other.sh' edit_other
as ': > tests/core/test_new.py' new_test
$L status nobody $C >/dev/null; echo "status=$?"
(cd $C && sha256sum -c --quiet .claude/guardrails.sha256 >/dev/null); echo "manifest=$?"
echo "listed=$(wc -l < $C/.claude/guardrails.sha256)"
echo "pyc_left=$(find $C/tests/__pycache__ $C/.claude/hooks/__pycache__ -name '*.pyc' | wc -l)"
$L unlock $C >/dev/null; echo "unlock=$?"
"""
        + FLAGS_LEFT,
    )
    codes = _codes(run.stdout)
    assert codes.get("lock") == 0, run.stdout + run.stderr
    refused = (
        "mv_scripts new_script edit_lock edit_check edit_init mv_tests mv_tools mv_claude local_settings edit_agent"
        " plant_pyc plant_hook_pyc"
    )
    for key in refused.split():
        assert codes.get(key, 0) != 0, (key, run.stdout)
    assert codes["edit_other"] == 0 and codes["new_test"] == 0, run.stdout
    assert codes["status"] == 0 and codes["manifest"] == 0, run.stdout + run.stderr
    assert codes["listed"] == 10, run.stdout  # 4 named files, 4 under .claude/, 2 in the plugin
    assert codes["pyc_left"] == 0 and codes["unlock"] == 0 and codes["flags_left"] == 0, run.stdout


@needs_root
def test_the_locked_tree_passes_the_humans_own_check(world: Path) -> None:
    """The step that proves the lock pinned the reviewed files: the manifest lock wrote, read by check_guardrails.py
    against a tree with the same files, finds nothing; one changed byte is found."""
    import importlib.util

    run = _ns(world, '$L lock nobody $C >/dev/null; echo "lock=$?"\n$L unlock $C >/dev/null; echo "unlock=$?"')
    assert _codes(run.stdout) == {"lock": 0, "unlock": 0}, run.stdout + run.stderr
    checkout = world / "srv" / "qr" / "checkout"
    check_path = checkout / "scripts" / "check_guardrails.py"
    spec = importlib.util.spec_from_file_location("check_guardrails_e2e", check_path)
    assert spec is not None and spec.loader is not None
    check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check)
    assert check.check(checkout) == []
    (checkout / ".claude" / "hooks" / "guard_bash.py").write_text("print(2)\n")
    assert check.check(checkout) == [".claude/hooks/guard_bash.py: changed since a human recorded it"]


REFUSALS = {
    # R8-09: no review or CI sees it, and it can switch every hook off
    "local_settings": ("printf '{\"disableAllHooks\": true}' > .claude/settings.local.json", "settings.local.json"),
    "disable_all_hooks": ("printf '{\"disableAllHooks\": true}' > .claude/settings.json", "disableAllHooks"),
    # root would follow these: a flag or a write on the victim
    "symlink_out": ("ln -s /mnt/victim .claude/agents/evil.md", "symlink"),
    "manifest_link": ("ln -s /mnt/victim .claude/guardrails.sha256", "symlink"),
    "scripts_link": ("rm scripts/check_guardrails.py && ln -s /mnt/victim scripts/check_guardrails.py", "symlink"),
    # R9-04: a second name for a file outside the checkout; chattr acts on the inode, so root would flag the victim
    "hard_link_out": ("ln /mnt/victim666 .claude/agents/v.md", "a second name"),
    "hard_link_script": ("rm scripts/check_guardrails.py && ln /mnt/victim666 scripts/check_guardrails.py", "a second"),
    "fifo": ("mkfifo .claude/hooks/pipe", "special file"),
    # R8-08: names a one-per-line list cannot carry, or a shell would expand
    "space_name": ("mkdir -p '.claude/agents/x y' && : > '.claude/agents/x y/a.md' && : > .claude/agents/x", "glob"),
    "glob_name": (": > '.claude/agents/[x].md'", "glob"),
    "newline_name": (": > \".claude/agents/a$(printf '\\nb')\"", "glob"),
    # R7-06, now with scripts/ too
    "planted_git": ("mkdir .claude/hooks/.git", ".git"),
    "scripts_git": ("mkdir scripts/.git", ".git"),
}


@needs_root
@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_lock_refuses_what_root_must_not_touch_and_flags_nothing(world: Path, case: str) -> None:
    setup, expected = REFUSALS[case]
    run = _ns(
        world,
        # a quoted here-document: the setup reaches the agent's shell exactly as written
        f"cat > /mnt/setup.sh <<'SETUP_EOF'\ncd {CO}\n{setup}\nSETUP_EOF\n"
        "runuser -u nobody -- sh -e /mnt/setup.sh || echo setup_failed=1\n"
        '$L lock nobody $C; echo "lock=$?"\n'
        "echo \"victim_flagged=$(lsattr -d /mnt/victim /mnt/victim666 | awk '$1 ~ /i/' | wc -l)\"\n" + FLAGS_LEFT,
    )
    codes = _codes(run.stdout)
    assert "setup_failed" not in codes, run.stdout + run.stderr
    assert codes.get("lock") == 3, run.stdout + run.stderr
    assert expected in run.stderr, run.stderr
    assert codes["victim_flagged"] == 0 and codes["flags_left"] == 0, run.stdout
    assert (world / "victim").read_text() == "victim\n" and (world / "victim666").read_text() == "victim\n"
    if case == "newline_name":
        assert any("\n" in p.name for p in (world / "srv" / "qr" / "checkout" / ".claude" / "agents").iterdir())


@needs_root
def test_lock_waits_until_the_agent_runs_nothing(world: Path) -> None:
    """Nothing may swap a path while root works on it: a running process of the agent's user is a refusal."""
    run = _ns(
        world,
        "runuser -u nobody -- sleep 60 &\nsleep 0.5\n"
        '$L lock nobody $C; echo "lock=$?"\n'
        "kill %1 2>/dev/null; pkill -KILL -u nobody 2>/dev/null; wait\n" + FLAGS_LEFT,
    )
    codes = _codes(run.stdout)
    assert codes.get("lock") == 3 and "running processes" in run.stderr, run.stdout + run.stderr
    assert codes["flags_left"] == 0


@needs_root
def test_lock_sees_a_setuid_program_the_agent_started(world: Path) -> None:
    """R10-04: such a process has another effective user (``su`` waiting for a password runs as root), so matching
    the effective one alone missed it. Here one of real user nobody and effective user root."""
    (world / "setuid.py").write_text("import os, time\nos.setresuid(65534, 0, 0)\ntime.sleep(60)\n")
    run = _ns(
        world,
        "/usr/bin/python3 -I -S /mnt/setuid.py &\nsleep 0.5\n"
        'pgrep -u nobody >/dev/null; echo "seen_by_effective_user=$?"\n'
        '$L lock nobody $C; echo "lock=$?"\n'
        "kill %1 2>/dev/null; wait\n" + FLAGS_LEFT,
    )
    codes = _codes(run.stdout)
    assert codes["seen_by_effective_user"] == 1  # the case is what it says
    assert codes.get("lock") == 3 and "running processes" in run.stderr, run.stdout + run.stderr
    assert codes["flags_left"] == 0


# A stand-in for cron: the first chattr lock runs starts a long-running process of the agent's user, mid-run.
CRON = """#!/bin/sh
if [ ! -e /mnt/cron_fired ]; then
    : > /mnt/cron_fired
    runuser -u nobody -- sh /mnt/agent_job.sh >/dev/null 2>&1 &
    sleep 0.3
fi
exec CHATTR "$@"
"""
AGENT_JOB = """while :; do
    echo 'print("agent")' > /mnt/srv/qr/checkout/.claude/hooks/guard_bash.py
    sleep 0.05
done
"""


@needs_root
def test_lock_gives_up_when_the_agent_starts_a_process_mid_run(world: Path) -> None:
    """R9-03: a process of the agent's user that starts after the first idle check (cron, at) could change a file
    before the freeze. lock checks again once everything is frozen, gives up, and leaves no flag and no manifest
    behind (R9-08), so status says nothing is locked instead of telling the human to investigate."""
    fake = world / "fakebin"
    fake.mkdir()
    (fake / "chattr").write_text(CRON.replace("CHATTR", str(shutil.which("chattr"))))
    (fake / "chattr").chmod(0o755)
    (world / "agent_job.sh").write_text(AGENT_JOB)
    run = _ns(
        world,
        'PATH="/mnt/fakebin:$PATH" $L lock nobody $C; echo "lock=$?"\n'
        # the job's killed processes linger as zombies until reaped: wait, so the next case starts clean
        "pkill -KILL -u nobody 2>/dev/null\n"
        "for i in $(seq 50); do pgrep -u nobody >/dev/null || break; sleep 0.1; done\n"
        'test -e $C/.claude/guardrails.sha256; echo "manifest_left=$?"\n'
        '$L status $C; echo "status=$?"\n' + FLAGS_LEFT,
    )
    codes = _codes(run.stdout)
    assert (world / "cron_fired").exists(), run.stderr
    assert codes.get("lock") == 3 and "started a process while lock ran" in run.stderr, run.stdout + run.stderr
    assert codes["manifest_left"] == 1 and codes["flags_left"] == 0, run.stdout
    assert "no manifest yet" in run.stderr and "do NOT run lock again" not in run.stderr


@needs_root
def test_unlock_never_clears_a_flag_through_a_second_name(world: Path) -> None:
    """R9-04: a hard link planted while unlocked would let unlock (or the next lock) clear a flag that belongs to
    a file outside the checkout."""
    run = _ns(
        world,
        '$L lock nobody $C >/dev/null; echo "lock=$?"\n$L unlock $C >/dev/null\n'
        'runuser -u nobody -- ln /mnt/victim666 $C/.claude/agents/v.md; echo "planted=$?"\n'
        "chattr +i /mnt/victim666\n"  # then flagged by its owner, for reasons of its own
        '$L unlock $C; echo "unlock=$?"\n'
        "echo \"victim_flagged=$(lsattr -d /mnt/victim666 | awk '$1 ~ /i/' | wc -l)\"\n"
        "chattr -i /mnt/victim666\n" + FLAGS_LEFT,
    )
    codes = _codes(run.stdout)
    assert codes.get("lock") == 0 and codes["planted"] == 0 and codes["unlock"] == 0, run.stdout + run.stderr
    assert codes["victim_flagged"] == 1 and "left flagged: .claude/agents/v.md" in run.stderr, run.stdout + run.stderr


@needs_root
def test_lock_refuses_an_ancestor_the_agent_can_write(world: Path) -> None:
    run = _ns(world, 'chmod 777 /mnt/srv/qr\n$L lock nobody $C; echo "lock=$?"\nchmod 755 /mnt/srv/qr\n' + FLAGS_LEFT)
    codes = _codes(run.stdout)
    assert codes.get("lock") == 3 and "can write /mnt/srv/qr" in run.stderr, run.stdout + run.stderr
    assert codes["flags_left"] == 0


COPIES = {
    # R8-03: a link to the checkout's copy is that copy
    "link_to_checkout_copy": ("ln -s $C/scripts/lock_guardrails.sh /mnt/sbin/qr-link", "/mnt/sbin/qr-link", 2),
    # R8-01: a copy the agent's user (or anyone) could replace before root runs it
    "agent_owned_dir": (
        "mkdir /mnt/agentbin && cp /mnt/sbin/qr-lock-guardrails /mnt/agentbin/q && chown nobody /mnt/agentbin",
        "/mnt/agentbin/q",
        2,
    ),
    "group_writable_copy": (
        "cp /mnt/sbin/qr-lock-guardrails /mnt/sbin/q && chmod 775 /mnt/sbin/q",
        "/mnt/sbin/q",
        2,
    ),
    "world_writable_dir": (
        "mkdir -m 777 /mnt/wbin && cp /mnt/sbin/qr-lock-guardrails /mnt/wbin/q",
        "/mnt/wbin/q",
        2,
    ),
    # a sticky directory keeps others from replacing what root put there: allowed
    "sticky_dir": ("mkdir -m 1777 /mnt/tmp && cp /mnt/sbin/qr-lock-guardrails /mnt/tmp/q", "/mnt/tmp/q", 0),
}


@needs_root
@pytest.mark.parametrize("case", sorted(COPIES))
def test_root_runs_only_a_copy_nobody_else_can_change(world: Path, case: str) -> None:
    setup, path, expected = COPIES[case]
    run = _ns(world, f'{setup}\nsh {path} lock nobody $C; echo "lock=$?"\n$L unlock $C >/dev/null\n' + FLAGS_LEFT)
    codes = _codes(run.stdout)
    assert codes.get("lock") == expected, run.stdout + run.stderr
    if expected:
        assert "refused" in run.stderr
    assert codes["flags_left"] == 0


@needs_root
def test_status_says_to_investigate_not_to_lock_again(world: Path) -> None:
    """R8-03: a missing flag or hash means something changed a guardrail; locking again would pin it."""
    run = _ns(
        world,
        '$L lock nobody $C >/dev/null; echo "lock=$?"\n'
        "chattr -i $C/tests/_netguard.py && echo 'def install(): return' > $C/tests/_netguard.py\n"
        '$L status nobody $C; echo "status=$?"\n$L unlock $C >/dev/null\n' + FLAGS_LEFT,
    )
    codes = _codes(run.stdout)
    assert codes.get("lock") == 0 and codes["status"] == 1, run.stdout + run.stderr
    assert "do NOT run lock again" in run.stderr and "lock again (a recreated copy" not in run.stderr
    assert codes["flags_left"] == 0


@needs_root
def test_a_second_lock_records_the_new_content(world: Path) -> None:
    run = _ns(
        world,
        '$L lock nobody $C >/dev/null; echo "first=$?"\n$L unlock $C >/dev/null\n'
        "runuser -u nobody -- sh -c \"echo 'print(3)' > $C/.claude/hooks/guard_bash.py\"\n"
        '$L lock nobody $C >/dev/null; echo "second=$?"\n'
        '(cd $C && sha256sum -c --quiet .claude/guardrails.sha256 >/dev/null); echo "manifest=$?"\n'
        '$L status nobody $C >/dev/null; echo "status=$?"\n$L unlock $C >/dev/null\n' + FLAGS_LEFT,
    )
    assert _codes(run.stdout) == {"first": 0, "second": 0, "manifest": 0, "status": 0, "flags_left": 0}, (
        run.stdout + run.stderr
    )


# --- no root needed ---------------------------------------------------------------------------------------------


@pytest.fixture(params=STAGED, ids=_staged_id)
def staged(request: pytest.FixtureRequest) -> Path:
    return request.param


def _plain_checkout(tmp_path: Path, script: Path) -> Path:
    root = (tmp_path / "co").resolve()
    for rel, text in _checkout_files(script).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


def _status(script: Path, root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sh", str(script), "status", str(root)], capture_output=True, text=True, timeout=60)


def test_status_reads_nothing_the_manifest_points_outside_the_checkout(tmp_path: Path, staged: Path) -> None:
    root = _plain_checkout(tmp_path, staged)
    (root / ".claude" / "guardrails.sha256").write_text("0" * 64 + "  /etc/passwd\n")
    run = _status(staged, root)
    assert run.returncode == 1 and "outside the checkout" in run.stderr, run.stderr


def test_status_reports_links_odd_names_and_switched_off_hooks(tmp_path: Path, staged: Path) -> None:
    root = _plain_checkout(tmp_path, staged)
    assert _status(staged, root).returncode == 0
    (root / ".claude" / "agents" / "x y.md").write_text("x")
    run = _status(staged, root)
    assert run.returncode == 1 and "x y.md" in run.stderr
    (root / ".claude" / "agents" / "x y.md").unlink()
    (root / ".claude" / "agents" / "evil.md").symlink_to("/etc/hostname")
    run = _status(staged, root)
    assert run.returncode == 1 and "evil.md" in run.stderr
    (root / ".claude" / "agents" / "evil.md").unlink()
    (root / ".claude" / "settings.json").write_text('{"disableAllHooks": true}')
    run = _status(staged, root)
    assert run.returncode == 1 and "disableAllHooks" in run.stderr


def _harness(script: Path) -> str:
    text = script.read_text()
    return text[text.index("usage() {") : text.index("\ncase ")]


@pytest.mark.parametrize(
    ("flags", "name", "expected"),
    [("schg", "a", True), ("uchg,schg", "a", True), ("-", "schg-notes.md", False), ("uchg", "a", False)],
)
def test_flagged_reads_the_bsd_flag_names_alone(
    tmp_path: Path, staged: Path, flags: str, name: str, expected: bool
) -> None:
    """R9-09: on macOS and the BSDs, the flag is read with ``stat -f %Sf`` (names only), so "schg" in a file's
    name, owner or group is not a flag. ``uname`` and ``stat`` are stood in for here."""
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "uname").write_text("#!/bin/sh\necho Darwin\n")
    (fake / "stat").write_text(f'#!/bin/sh\n[ "$1 $2" = "-f %Sf" ] && echo "{flags}"\n')
    for tool in ("uname", "stat"):
        (fake / tool).chmod(0o755)
    (tmp_path / name).write_text("x")
    body = _harness(staged) + 'cd "$1"\nflagged "$2" && echo FLAGGED || echo PLAIN\n'
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}"}
    run = subprocess.run(
        ["sh", "-c", body, "sh", str(tmp_path), name], capture_output=True, text=True, timeout=60, env=env
    )
    assert run.stdout.split() == (["FLAGGED"] if expected else ["PLAIN"]), run.stderr


def test_through_link_sees_a_symlink_anywhere_on_the_way(tmp_path: Path, staged: Path) -> None:
    (tmp_path / "real" / "b").mkdir(parents=True)
    (tmp_path / "a").symlink_to(tmp_path / "real")
    body = _harness(staged) + 'cd "$1"\nthrough_link a/b && echo LINK\nthrough_link real/b || echo PLAIN\n'
    run = subprocess.run(["sh", "-c", body, "sh", str(tmp_path)], capture_output=True, text=True, timeout=60)
    assert run.stdout.split() == ["LINK", "PLAIN"], run.stderr


@pytest.mark.parametrize(
    ("layout", "trusted"),
    [("plain", True), ("dir_777", False), ("dir_1777", True), ("file_666", False), ("dir_775", False)],
)
def test_trusted_copy_refuses_a_place_others_can_write(
    tmp_path: Path, staged: Path, layout: str, trusted: bool
) -> None:
    """R8-01: root runs only a copy nobody but root can replace (ownership answered as root, so this runs
    unprivileged too; the root cases above check real owners)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    copy = bin_dir / "q"
    copy.write_text("#!/bin/sh\n")
    copy.chmod(0o755)
    for d in (tmp_path, *tmp_path.parents):
        if d != Path("/tmp") and d.stat().st_mode & 0o022 and not d.stat().st_mode & 0o1000:
            pytest.skip(f"{d} is writable by others here")
    modes = {"dir_777": 0o777, "dir_1777": 0o1777, "dir_775": 0o775}
    if layout in modes:
        bin_dir.chmod(modes[layout])
    if layout == "file_666":
        copy.chmod(0o666)
    body = _harness(staged) + 'owner_of() { echo 0; }\nself="$1"\ntrusted_copy && echo TRUSTED\n'
    run = subprocess.run(["sh", "-c", body, "sh", str(copy)], capture_output=True, text=True, timeout=60)
    bin_dir.chmod(0o755)
    assert ("TRUSTED" in run.stdout) is trusted, (run.stdout, run.stderr)
