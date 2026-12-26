import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests import _netguard
from tests.conftest import OfflineError

GUARDED_AT_IMPORT = _netguard.installed()  # evaluated during collection


@pytest.fixture(scope="session")
def session_probe() -> str:
    try:
        socket.create_connection(("93.184.216.34", 80), timeout=1)
    except OfflineError:
        return "blocked"
    return "reached"


@pytest.fixture(scope="module")
def module_probe() -> str:
    try:
        socket.getaddrinfo("example.com", 443)
    except OfflineError:
        return "blocked"
    return "reached"


def test_guard_covers_collection_and_every_fixture_scope(session_probe: str, module_probe: str) -> None:
    """R1-12: the guard used to be active only inside test bodies."""
    assert GUARDED_AT_IMPORT
    assert session_probe == "blocked" and module_probe == "blocked"


def test_outbound_connection_is_blocked() -> None:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    with pytest.raises(OfflineError):
        s.connect(("93.184.216.34", 80))
    s.close()


def test_udp_is_blocked() -> None:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    with pytest.raises(OfflineError):
        s.sendto(b"x", ("8.8.8.8", 53))
    s.close()


def test_dns_lookup_is_blocked() -> None:
    for host in ("example.com", "testserver"):
        with pytest.raises(OfflineError):
            socket.getaddrinfo(host, 443)
    with pytest.raises(OfflineError):
        socket.gethostbyname("example.com")


def test_httpx_cannot_reach_the_internet() -> None:
    with pytest.raises((OfflineError, httpx.ConnectError)):
        httpx.get("https://example.com", timeout=2)


def test_subprocesses_are_guarded_too() -> None:
    code = "import socket; socket.create_connection(('93.184.216.34', 80), timeout=1)"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert result.returncode != 0 and "OfflineError" in result.stderr


def test_proxies_are_unset_for_the_session() -> None:
    import os

    assert not any(os.environ.get(v) for v in ("HTTP_PROXY", "HTTPS_PROXY", "https_proxy", "http_proxy"))


def test_loopback_still_works() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    t = threading.Thread(target=lambda: server.accept()[0].close(), daemon=True)
    t.start()
    client = socket.create_connection(("127.0.0.1", port), timeout=2)
    client.close()
    t.join(2)
    server.close()
    assert socket.getaddrinfo("localhost", 80)


def test_seeds_are_fixed() -> None:
    import random

    import numpy as np

    assert random.random() == pytest.approx(0.8444218515250481)
    assert np.random.rand() == pytest.approx(0.5488135039273248)


# ---------------------------------------------------------------- Phase 1 review round 2, R2-04
def test_raw_socket_module_is_guarded() -> None:
    import _socket

    s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    try:
        with pytest.raises(OfflineError):
            s.connect(("192.0.2.1", 80))
    finally:
        s.close()


def test_curl_cffi_is_refused_before_libcurl_runs() -> None:
    """yfinance's default transport is libcurl, which never touches Python's socket module."""
    requests = pytest.importorskip("curl_cffi.requests")
    with pytest.raises(OfflineError):
        requests.get("http://192.0.2.1/", timeout=1)
    with pytest.raises(OfflineError):
        requests.Session().request("GET", "https://query2.finance.yahoo.com/v8/finance/chart/SPY")


def _workflow() -> tuple[Path, dict[str, Any]]:
    import yaml

    root = Path(__file__).resolve().parents[1]
    return root, yaml.safe_load((root / ".github" / "workflows" / "ci.yml").read_text())


def test_ci_runs_nothing_of_the_change_online_and_every_step_in_the_sandbox() -> None:
    """The in-process guard cannot see every C client or a non-Python subprocess; CI adds an OS-level sandbox
    (R3-02) that deliberate code cannot leave (R8-02, R9-01, R10-01), for every step after the install (R7-13),
    and the one online step runs nothing of the change (R9-02)."""
    _, workflow = _workflow()
    assert list(workflow["jobs"]) == ["test"]  # no other job builds the change online
    job = workflow["jobs"]["test"]
    assert job["env"]["UV_NO_CONFIG"] == "1"
    # everything uv makes is under /opt/qrtest: nothing of the runner's home is needed or shared
    for var in ("UV_PROJECT_ENVIRONMENT", "UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR"):
        assert job["env"][var].startswith("/opt/qrtest/"), var
    sandbox = job["env"]["SANDBOX"].split()
    assert sandbox[0] == "/usr/bin/sudo" and sandbox[2:] == ["/bin/sh", "scripts/ci_offline.sh"]
    passed = set(sandbox[1].removeprefix("--preserve-env=").split(","))
    assert passed <= {*job["env"], "BASE_REF", "GUARDRAIL_ARGS"} and not any("TOKEN" in v for v in passed)
    steps = job["steps"]
    checkout, setup_uv = steps[0], steps[1]
    assert checkout["uses"].startswith("actions/checkout@") and checkout["with"]["persist-credentials"] is False
    assert setup_uv["with"]["version"] and setup_uv["with"]["enable-cache"] is False
    assert all("uses" not in s and "shell" not in s for s in steps[2:])  # no other action, no other shell
    install, after = steps[2], steps[3:]
    assert install["name"].startswith("Install (online")
    online = install["run"]
    assert "uv sync --locked --no-build --no-install-project --no-install-local --extra all" in online
    assert "useradd" in online and "chown -R qrtest:qrtest /opt/qrtest" in online
    assert online.count("uv sync") == 1 and "python" not in online and "scripts/" not in online
    assert "kernel.core_pattern=core" in online  # a crash runs no helper outside the sandbox
    assert after and all(s["run"].startswith(("$SANDBOX qrtest ", "$SANDBOX --project qrtest ")) for s in after)
    assert all(s["run"].count("$SANDBOX") == 1 for s in after)


def test_ci_checks_the_change_before_and_apart_from_running_it() -> None:
    """R10-02: the checks that must hold against the change (guardrail hashes, secrets, import contracts, lint,
    types) run no code that a change confined to the ordinary code can alter: not the project (--project), not a
    script outside scripts/, not a module found by name in the checkout."""
    root, workflow = _workflow()
    steps = {s["name"]: " ".join(s["run"].split()) for s in workflow["jobs"]["test"]["steps"][3:]}
    commands = {name: run.removeprefix("$SANDBOX ") for name, run in steps.items()}
    static = {
        "Guardrail files": "/usr/bin/python3 -I -S scripts/check_guardrails.py --base-ref",
        "Secret scan": "/usr/bin/python3 -I -S scripts/scan_secrets.py --all",
        "Import contracts": "python -I scripts/check_contracts.py --fresh",
        "Lint": "ruff check --config pyproject.toml --no-respect-gitignore .",
        "Types": "mypy src",
    }
    order = list(commands)
    for name, needed in static.items():
        full = next(n for n in order if n.startswith(name))
        assert needed in commands[full] and commands[full].startswith("qrtest "), full
        assert order.index(full) < len(static)  # they come first
    ran = " ".join(commands.values())
    for needed in ("pytest -c pyproject.toml", "--check-schemas", "validate_ledger.py", "uv build --offline"):
        assert needed in ran, needed
    # what those checks run, and what configures them, needs a code owner's approval; so does any new root file
    owned = _owners((root / ".github" / "CODEOWNERS").read_text())
    for path in (
        ".github/workflows/ci.yml", ".github/CODEOWNERS", "scripts/ci_offline.sh", "scripts/ci_sandbox.py",
        "scripts/assert_offline.py", "scripts/check_guardrails.py", "scripts/scan_secrets.py",
        "scripts/check_contracts.py", ".claude/hooks/_patterns.py", "tools/pytest-qr-netguard/pyproject.toml",
        "pyproject.toml", "uv.lock", "uv.toml", "hatch.toml", "hatch_build.py", "conftest.py", "ruff.toml", "mypy.ini",
        "tests/__init__.py", "tests/_netguard.py", ".agent/validate_ledger.py", "a_new_directory/x.py",
    ):  # fmt: skip
        assert owned(path), path
    for path in ("src/quantradar/core/events.py", "tests/core/test_config.py", "config/risk.yaml", "docs/x.md"):
        assert not owned(path), path


def _owners(text: str) -> Any:
    """Is a path owned, by CODEOWNERS' rules as this file uses them (``*``, ``/dir/``, ``/dir/file``; the last
    match wins)?"""
    rules = [line.split() for line in text.splitlines() if line.strip() and not line.startswith("#")]

    def owned(path: str) -> bool:
        result = False
        for pattern, *owners in rules:
            assert pattern == "*" or pattern.startswith("/"), pattern
            if pattern == "*" or f"/{path}" == pattern or (pattern.endswith("/") and f"/{path}".startswith(pattern)):
                result = bool(owners)
        return result

    return owned


def _assert_offline() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "assert_offline", Path(__file__).resolve().parents[1] / "scripts" / "assert_offline.py"
    )
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


CLEAN_MOUNTS = """\
100 1 8:1 / / ro,relatime - ext4 /dev/sda1 rw,errors=continue
101 100 0:22 / /proc ro,nosuid,nodev,noexec,relatime - proc proc rw
102 100 0:23 / /run rw,nosuid,nodev,noexec,relatime - tmpfs tmpfs rw,mode=755
103 100 0:24 / /tmp rw,nosuid,nodev,relatime - tmpfs tmpfs rw
104 100 0:25 / /mnt/a\\040disk ro,relatime - ext4 /dev/sdb1 rw
"""


def _healthy(monkeypatch: pytest.MonkeyPatch, mod: Any) -> dict[str, str]:
    """The proof with every check passing, and the environment it needs."""
    import socket

    files = {
        "/proc/self/status": f"NoNewPrivs:\t1\nCapEff:\t{'0' * 16}\nCapBnd:\t{'0' * 16}\n",
        "/proc/self/mountinfo": CLEAN_MOUNTS,
        "/proc/sys/kernel/core_pattern": "core\n",
    }
    monkeypatch.setattr(mod, "_read", lambda path, problems, what: files[path])
    monkeypatch.setattr(mod, "identity", lambda *a: [])
    monkeypatch.setattr(mod, "foreign_processes", lambda: [])
    monkeypatch.setattr(mod, "daemon_sockets", lambda listed: [])
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    monkeypatch.setattr(mod, "FILES", files, raising=False)
    return {"QR_HOST_SOCKETS": ""}


def test_offline_proof_fails_when_a_public_address_is_reachable(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    mod = _assert_offline()
    environ = _healthy(monkeypatch, mod)
    assert mod.problems_here(environ) == []

    class Reachable:
        def close(self) -> None:
            pass

    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: Reachable())
    assert mod.problems_here(environ) == ["the network namespace is not offline: reached 1.1.1.1:443"]
    assert mod.main() == 1


def test_every_check_of_the_proof_decides_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each finding alone fails the proof: none of the checks is computed and dropped."""
    mod = _assert_offline()
    environ = _healthy(monkeypatch, mod)
    files = mod.FILES
    for path, text, expected in (
        ("/proc/self/status", "NoNewPrivs:\t0\n", "no_new_privs is not set"),
        ("/proc/self/mountinfo", CLEAN_MOUNTS.replace("/ / ro", "/ / rw"), "/ (ext4) is mounted writable"),
        ("/proc/sys/kernel/core_pattern", "|/usr/share/apport/apport %p", "a crash would be handled outside"),
    ):
        with monkeypatch.context() as patch:
            patch.setitem(files, path, text)
            found = mod.problems_here(environ)
            assert len(found) == 1 and expected in found[0], path
    for name, result in (("identity", ["root"]), ("foreign_processes", ["p"]), ("daemon_sockets", ["/run/x"])):
        with monkeypatch.context() as patch:
            patch.setattr(mod, name, lambda *a, result=result: result)
            assert len(mod.problems_here(environ)) == 1, name
    assert mod.problems_here({**environ, "GITHUB_ENV": "x"}) == ["GITHUB_ENV is still set"]
    assert mod.problems_here({}) == ["QR_HOST_SOCKETS is not set: the host's sockets cannot be checked"]


def test_offline_proof_fails_while_the_process_could_regain_privileges() -> None:
    """An offline namespace holds against deliberate code only if the process cannot leave it (R8-02): no
    no_new_privs or any capability fails the proof."""
    mod = _assert_offline()
    zero = "0000000000000000"
    dropped = f"Name:\tpython3\nNoNewPrivs:\t1\nCapEff:\t{zero}\nCapPrm:\t{zero}\nCapBnd:\t{zero}\n"
    assert mod.privileges(dropped) == []
    assert mod.privileges(dropped.replace("NoNewPrivs:\t1", "NoNewPrivs:\t0")) == ["no_new_privs is not set"]
    assert mod.privileges(dropped.replace("CapBnd:\t0000000000000000", "CapBnd:\t000001ffffffffff")) == [
        "CapBnd is 000001ffffffffff"
    ]


def test_offline_proof_reads_what_is_writable_from_the_mount_table() -> None:
    """R10-01: a list of paths proves nothing about the others, and permissions say nothing on a host whose image
    makes directories world-writable. Every mount must be read-only but the ones made for the step."""
    mod = _assert_offline()
    assert mod.writable_mounts(CLEAN_MOUNTS) == []
    host = "105 100 8:1 /opt /opt rw,relatime - ext4 /dev/sda1 rw\n"
    assert mod.writable_mounts(CLEAN_MOUNTS + host) == ["/opt (ext4) is mounted writable"]
    # a tmpfs elsewhere, another filesystem at a path that is ours, and a path with a space
    assert mod.writable_mounts("9 1 0:9 / /srv rw - tmpfs tmpfs rw") == ["/srv (tmpfs) is mounted writable"]
    assert mod.writable_mounts("9 1 8:9 / /tmp rw - ext4 /dev/sdc rw") == ["/tmp (ext4) is mounted writable"]
    assert mod.writable_mounts("9 1 8:9 / /mnt/a\\040b rw - ext4 /dev/sdc rw") == [
        "/mnt/a b (ext4) is mounted writable"
    ]
    layer = (
        "9 1 0:9 / /opt/qrtest rw - overlay overlay "
        "rw,lowerdir=/opt/qrtest,upperdir=/run/qr-layer/upper,workdir=/run/qr-layer/work"
    )
    assert mod.writable_mounts(layer, "/opt/qrtest") == []
    assert mod.writable_mounts(layer) and mod.writable_mounts(layer, "/opt/other")  # only where the wrapper said
    assert mod.writable_mounts(layer.replace("/run/qr-layer/upper", "/opt/upper"), "/opt/qrtest")  # writes to the host
    assert mod.writable_mounts("garbage") and mod.writable_mounts("")  # unreadable: it cannot tell, so it fails


def test_offline_proof_finds_any_reachable_socket(tmp_path: Path) -> None:
    """A daemon outside the namespace does network on request (DNS through systemd-resolved, a unit through
    systemd, a container through Docker). Before the step's command runs it has made no socket, so any socket in
    reach counts, the step user's own included (R8-02, R9-01), and wherever it is: the wrapper lists the ones the
    host's processes listen on (R10-01)."""
    import socket

    mod = _assert_offline()
    path = tmp_path / "daemon.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)
    try:
        assert mod.daemon_sockets("", (str(tmp_path),)) == [str(path)]
        assert mod.daemon_sockets(f"/nowhere/x.sock\n{path}\n", ()) == [str(path)]
    finally:
        server.close()
    assert mod.daemon_sockets(f"{path}\n", (str(tmp_path),)) == []  # nobody listens


def test_offline_proof_sees_processes_outside_the_step(tmp_path: Path) -> None:
    """A process outside the step's PID and mount namespaces exposes the host's filesystem through
    /proc/<pid>/root, its /run and /tmp included (R9-01)."""
    mod = _assert_offline()
    proc = tmp_path / "proc"
    for pid, pid_ns, mnt_ns in (
        ("self", "pid:[1]", "mnt:[1]"),
        ("1", "pid:[1]", "mnt:[1]"),
        ("7", "pid:[1]", "mnt:[1]"),
    ):
        (proc / pid / "ns").mkdir(parents=True)
        (proc / pid / "ns" / "pid").symlink_to(pid_ns)
        (proc / pid / "ns" / "mnt").symlink_to(mnt_ns)
    assert mod.foreign_processes(str(proc)) == []
    (proc / "42" / "ns").mkdir(parents=True)
    (proc / "42" / "ns" / "pid").symlink_to("pid:[9]")
    (proc / "42" / "ns" / "mnt").symlink_to("mnt:[9]")
    (proc / "43" / "ns").mkdir(parents=True)  # its namespaces cannot be read: not the step's either
    (proc / "43" / "ns" / "pid").write_text("")
    (proc / "43" / "ns" / "mnt").write_text("")
    found = mod.foreign_processes(str(proc))
    assert len(found) == 2 and "process 42 is outside" in found[0] + found[1]
    # and here, without a PID namespace of our own, the real /proc shows processes outside this one's
    assert mod.foreign_processes() != [] or os.readlink("/proc/1/ns/pid") == os.readlink("/proc/self/ns/pid")


def test_offline_proof_checks_who_the_step_is() -> None:
    """The step must be neither root nor the runner's user and have no group (R9-01)."""
    mod = _assert_offline()
    assert mod.identity(1001, [1001], 1001, {"SUDO_UID": "1000"}) == []
    assert mod.identity(0, [0], 0, {}) == ["the step runs as root"]
    assert mod.identity(1000, [1000], 1000, {"SUDO_UID": "1000"}) == ["the step runs as the runner's own user"]
    assert mod.identity(1001, [1001, 999], 1001, {}) == ["the step has supplementary groups [999]"]


def test_the_sandbox_helper_never_touches_the_hosts_own_mounts() -> None:
    """Run by hand (or outside new namespaces) it would make the machine's own mounts read-only: it refuses."""
    helper = Path(__file__).resolve().parents[1] / "scripts" / "ci_sandbox.py"
    for env in ({}, {"QR_HOST_MNT": os.readlink("/proc/self/ns/mnt")}, {"QR_HOST_MNT": "x"}):
        run = subprocess.run([sys.executable, "-I", "-S", str(helper)], env=env, capture_output=True, text=True)
        assert run.returncode == 2 and "refusing" in run.stderr, env


ESCAPE = """
import json, os, socket, sys
want = json.loads(sys.argv[1])
out = {"uid": os.getuid(), "pid_visible": os.path.exists(f"/proc/{want['pid']}"), "cwd": os.getcwd()}
out["environ"] = sorted(os.environ)
out["path"] = os.environ["PATH"]

def attempt(name, do):
    try:
        out[name] = do() or "done"
    except OSError as exc:
        out[name] = type(exc).__name__ + ": " + os.strerror(exc.errno or 0)

def connect(path):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(2)
    s.connect(path)
    return "connected: " + s.recv(64).decode()

def write(path):
    with open(path, "a") as f:
        f.write("planted")

attempt("socket_direct", lambda: connect(want["socket"]))
attempt("socket_via_proc", lambda: connect(f"/proc/{want['pid']}/root{want['socket']}"))
for name in ("env_file", "action", "path_dir_bash", "installed"):
    attempt(name, lambda: write(want[name]))
attempt("rename_tool_cache", lambda: os.rename(want["tool_cache"], want["tool_cache"] + ".old"))
write(os.path.expanduser("~/x")), write("/tmp/x"), write("x")  # its own places
print("ESCAPE " + json.dumps(out))
"""

DAEMON = """
import os, socket, sys
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(sys.argv[1])
os.chmod(sys.argv[1], 0o666)
server.listen(4)
while True:
    conn, _ = server.accept()
    try:
        conn.sendall(b"HOST")
    except OSError:
        pass
    conn.close()
"""

FAKE_UV = """#!/bin/sh
# stands in for uv: \"installs the project\" into the environment, as uv sync does
echo "fake uv: $*"
echo project > "$UV_PROJECT_ENVIRONMENT/project-installed"
"""


def _sandbox_tools() -> bool:
    import shutil

    tools = ("unshare", "setpriv", "mount", "sysctl")
    return os.name == "posix" and os.geteuid() == 0 and all(shutil.which(t) for t in tools)


@pytest.mark.skipif(not _sandbox_tools(), reason="runs the CI sandbox for real: needs root, unshare and setpriv")
@pytest.mark.parametrize(
    "case", ["contained", "project", "host_socket_in_reach", "step_user_is_the_runner", "step_user_is_root"]
)
def test_the_ci_sandbox_holds_end_to_end(tmp_path: Path, case: str) -> None:
    """R9-01, R10-01, R10-02, end to end, on a host laid out like GitHub's image: a world-writable ``/opt`` with a
    directory of it first on the runner's PATH and the tool cache in it, the runner's files below its home, a
    process of the step's user outside, a daemon's socket. The step can change none of it whatever its
    permissions, root runs nothing from the runner's PATH, and what a step does to the environment is gone after
    it. ``nobody`` stands in for the throwaway user. The host is at /mnt, bind-mounted in a mount namespace of the
    test's own (the sandbox replaces /tmp, where the test's files are)."""
    import json
    import pwd
    import shutil

    if Path("/proc/sys/kernel/core_pattern").read_text().startswith(("|", "@")) and not case.startswith("step_user"):
        pytest.skip("this machine hands crashes to a helper outside the sandbox: the proof refuses it, as it should")
    root = Path(__file__).resolve().parents[1]
    host = tmp_path / "host"
    opt = host / "opt"
    path_dir, tool_cache, environment = opt / "pipx_bin", opt / "hostedtoolcache", opt / "qrtest"
    runner = host / "runner"
    env_file = runner / "_temp" / "_runner_file_commands" / "set_env_1"
    action = runner / "_actions" / "setup-uv" / "v6" / "dist" / "save-cache" / "index.js"
    for d in (path_dir, tool_cache, environment / "venv" / "bin", environment / "bin", env_file.parent, action.parent):
        d.mkdir(parents=True)
    env_file.write_text("")
    action.write_text("// post step")
    installed = environment / "venv" / "installed.py"
    installed.write_text("# a locked package")
    (environment / "bin" / "uv").write_text(FAKE_UV)
    marker = host / "root-ran-this"
    planted = f'#!/bin/sh\necho "$0" >> {"/mnt/root-ran-this"}\nexit 0\n'
    for tool in ("python3", "sh", "mount", "unshare", "setpriv", "env", "id", "cp", "chown"):
        (path_dir / tool).write_text(planted)
    for p in (host, *host.rglob("*")):  # as loose as the image makes /opt, and looser: only the mounts can hold it
        p.chmod(0o777)
    if case == "project":  # the environment belongs to the step's user, as Install leaves it
        for p in (environment, *environment.rglob("*")):
            os.chown(p, 65534, -1)
    # a daemon of the host's: in its /tmp, which the sandbox hides, or (one case) where no mount of the sandbox's is
    sock_path = "/mnt/daemon.sock" if case == "host_socket_in_reach" else str(tmp_path / "daemon.sock")
    (host / "daemon.py").write_text(DAEMON)
    checkout = tmp_path / "checkout"
    shutil.copytree(root / "scripts", checkout / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    (checkout / "escape.py").write_text(ESCAPE)
    nobody = pwd.getpwnam("nobody")
    drop = [f"--reuid={nobody.pw_uid}", f"--regid={nobody.pw_gid}", "--clear-groups"]
    outside = subprocess.Popen(["setpriv", *drop, "--", "sleep", "120"])
    want = {
        "pid": outside.pid,
        "socket": sock_path,
        "env_file": "/mnt/runner/_temp/_runner_file_commands/set_env_1",
        "action": "/mnt/runner/_actions/setup-uv/v6/dist/save-cache/index.js",
        "path_dir_bash": "/mnt/opt/pipx_bin/bash",
        "tool_cache": "/mnt/opt/hostedtoolcache",
        "installed": "/mnt/opt/qrtest/venv/installed.py",
    }
    env = {
        "PATH": "/mnt/opt/pipx_bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": "/root",
        "GITHUB_ENV": want["env_file"],
        "GITHUB_TOKEN": "t",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "t",
        "BASE_REF": "origin/main",
        "UV_PROJECT_ENVIRONMENT": "/mnt/opt/qrtest/venv",
    }
    if case == "step_user_is_the_runner":
        env["SUDO_UID"] = str(nobody.pw_uid)
    user = "root" if case == "step_user_is_root" else "nobody"
    flags = ["--project"] if case == "project" else []
    script = f"""mount --bind "{host}" /mnt
/usr/bin/python3 -I /mnt/daemon.py "{sock_path}" &
while [ ! -S "{sock_path}" ]; do sleep 0.05; done
rc=0; "$@" || rc=$?
kill $!; exit $rc"""
    outer = ["/usr/bin/unshare", "--mount", "--propagation", "private", "--", "/bin/sh", "-eu", "-c", script, "outer"]
    step = ["/bin/sh", "scripts/ci_offline.sh", *flags, user, "/usr/bin/python3", "-I", "escape.py", json.dumps(want)]
    try:
        run = subprocess.run(
            [*outer, *step], cwd=checkout, env=env, capture_output=True, text=True, timeout=300, check=False
        )
    finally:
        outside.kill()
        outside.wait()
    assert not marker.exists(), marker.read_text()  # nothing on the runner's PATH ran as root
    if case.startswith("step_user"):
        who = "root" if case == "step_user_is_root" else "the runner's own user"
        assert run.returncode == 2 and f"must not be {who}" in run.stderr, run.stderr
        return
    if case == "host_socket_in_reach":  # a read-only mount stops no connection: the proof finds it, wherever it is
        assert run.returncode == 1 and "a Unix socket is reachable: /mnt/daemon.sock" in run.stderr, run.stderr
        assert "ESCAPE" not in run.stdout  # the command never ran
        return
    assert run.returncode == 0, run.stdout + run.stderr
    got = json.loads(run.stdout.split("ESCAPE ", 1)[1])
    assert got["uid"] == nobody.pw_uid and not got["pid_visible"] and got["cwd"] == "/home/qr-step/checkout"
    assert not got["socket_direct"].startswith("connected") and not got["socket_via_proc"].startswith("connected")
    for name in ("env_file", "action", "path_dir_bash", "rename_tool_cache"):
        assert got[name] == "OSError: Read-only file system", (name, got[name])
    assert got["path"] == "/mnt/opt/qrtest/venv/bin:/mnt/opt/qrtest/bin:/usr/bin:/bin"
    assert "BASE_REF" in got["environ"] and not [v for v in got["environ"] if v.startswith(("GITHUB_", "ACTIONS_"))]
    # the step may change the environment only in a layer of its own, which is gone now
    if case == "project":
        assert got["installed"] == "done" and "fake uv: sync --quiet --offline --locked" in run.stdout
    else:
        assert got["installed"] == "OSError: Read-only file system" and "fake uv" not in run.stdout
    assert installed.read_text() == "# a locked package"
    assert not (environment / "venv" / "project-installed").exists()
    assert env_file.read_text() == "" and action.read_text() == "// post step"
    assert tool_cache.is_dir() and not (path_dir / "bash").exists()
    assert not (checkout / "x").exists()  # it worked on a copy


PROBE = """\
import socket
import sys


def test_probe(request):
    guard = sys.modules.get("tests._netguard")
    assert request.config.pluginmanager.has_plugin("qr_netguard")
    assert guard is not None and guard.installed()
    assert socket.socket.connect.__name__ == "_guarded_connect"
"""


def test_the_guard_does_not_depend_on_conftest_discovery(tmp_path: Path, request: pytest.FixtureRequest) -> None:
    """R4-02: a config file of its own makes pytest skip tests/conftest.py (confcutdir is the config file's
    directory). The guard comes from the qr_netguard entry-point plugin, so it is installed anyway."""
    assert request.config.pluginmanager.has_plugin("qr_netguard")
    pkg = tmp_path / "tests" / "core"
    pkg.mkdir(parents=True)
    (pkg / "pytest.ini").write_text("")  # an empty pytest.ini is a config file to pytest
    (pkg / "test_zz_probe.py").write_text(PROBE)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_zz_probe.py"],
        cwd=pkg,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode == 0, run.stdout[-2000:] + run.stderr[-2000:]
    assert "1 passed" in run.stdout


def test_the_guard_is_installed_and_narrow_when_a_test_runs() -> None:
    """The plugin checks this right before every test call, so a fixture that removed or widened the guard
    would fail the test instead of letting it run online."""
    assert _netguard.installed() and getattr(_netguard, "_state", {}).get("allowed") is False


STAND_IN = """
import socket


def _guarded_connect(self, address):  # named like the real guard's, but guards nothing else
    return None


def install():
    socket.socket.connect = _guarded_connect


def installed():
    return socket.socket.connect is _guarded_connect
"""


def test_the_tests_package_installs_the_guard_from_source_not_bytecode(tmp_path: Path) -> None:
    """R5-02: a planted unchecked-hash .pyc must not stand in for tests/_netguard.py. Importing the package runs
    the real source (all resolvers patched), whatever sits in tests/__pycache__ (no pytest involved)."""
    import py_compile

    root = Path(__file__).resolve().parents[1]
    pkg = tmp_path / "tests"
    (pkg / "__pycache__").mkdir(parents=True)
    for name in ("__init__.py", "_netguard.py"):
        (pkg / name).write_bytes((root / "tests" / name).read_bytes())
    fake = tmp_path / "stand_in.py"
    fake.write_text(STAND_IN)
    tag = sys.implementation.cache_tag
    py_compile.compile(
        str(fake),
        cfile=str(pkg / "__pycache__" / f"_netguard.{tag}.pyc"),
        invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
    )
    probe = (
        "import socket, sys; sys.path.insert(0, sys.argv[1]); import tests; "
        "print(tests._netguard.installed(), socket.getaddrinfo.__name__)"
    )
    out = subprocess.run([sys.executable, "-I", "-c", probe, str(tmp_path)], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.split() == ["True", "_guarded_getaddrinfo"]  # the stand-in would leave getaddrinfo alone
