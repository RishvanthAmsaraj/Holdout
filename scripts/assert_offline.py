"""Exit non-zero unless a CI step is offline, can leave nothing behind and has no way out of its sandbox (Phase 1
review R8-02, R9-01, R10-01).

``scripts/ci_offline.sh`` runs each step after the install in fresh network, mount, PID, IPC and UTS namespaces, as
a throwaway user with no privileges, on a copy of the checkout, with the host's files read-only. That holds against
deliberate code only if nothing leads back out, so before the step's command runs, this checks from inside that:

- no TCP connection to a public address succeeds (the network namespace is offline);
- ``no_new_privs`` is set and no capability is effective, permitted, ambient or in the bounding set (so neither
  setuid ``sudo`` nor ``nsenter`` leads back), the step runs as neither root nor the runner's user (``SUDO_UID``),
  and it has no supplementary group;
- every mount is read-only, but the memory-backed ones the wrapper made (``WRITABLE``) and, for a step that
  installs the project, the private layer over the environment. This is read from the kernel's own table, not from
  permissions: GitHub's image makes ``/opt``, ``/usr/share`` and a directory on the runner's PATH world-writable, so
  a check of some paths proves nothing about the rest (R10-01). So nothing the runner reads or runs after the step
  can be changed by it, wherever it is;
- every process it can see shares its PID and mount namespaces: one outside them would expose the host's own
  mounts through ``/proc/<pid>/root``;
- no Unix socket of a host process can be reached: neither one the wrapper listed before it entered the sandbox
  (``QR_HOST_SOCKETS``; a read-only mount does not stop a connection) nor any in the places daemons listen. Docker
  would run a container outside, systemd a unit, systemd-resolved would look names up for the step;
- a crash runs no program outside the step (``kernel.core_pattern`` is no pipe: the kernel runs that helper as root
  in the host's namespaces);
- no file-command variable (``GITHUB_ENV`` and the like) is set.

Standard library only, run with ``python3 -I -S``: no file of the environment or of the checkout runs with it.
"""

from __future__ import annotations

import os
import re
import socket
import stat
import sys
from pathlib import Path

PROBES = (("1.1.1.1", 443), ("8.8.8.8", 53), ("2606:4700:4700::1111", 443))
SOCKET_DIRS = ("/run", "/var/run", "/home", "/tmp", "/var/tmp", "/dev/shm")
SOCKET_DEPTH = 4
FILE_COMMANDS = ("GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT", "GITHUB_STATE", "GITHUB_STEP_SUMMARY")
LAYER = "/run/qr-layer"  # holds the writable half of the environment's private layer (root only)
WRITABLE = frozenset({"/run", "/var/run", "/home", "/tmp", "/var/tmp", "/dev/shm", LAYER})


def online() -> str | None:
    for host, port in PROBES:
        try:
            socket.create_connection((host, port), timeout=2).close()
        except OSError:
            continue
        return f"reached {host}:{port}"
    return None


def privileges(status: str) -> list[str]:
    """What in /proc/self/status would let the process regain privileges."""
    fields = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
    out = []
    if fields.get("NoNewPrivs", "").strip() != "1":
        out.append("no_new_privs is not set")
    for cap in ("CapEff", "CapPrm", "CapBnd", "CapAmb"):
        value = fields.get(cap, "").strip()
        if value and int(value, 16) != 0:
            out.append(f"{cap} is {value}")
    return out


def identity(uid: int, groups: list[int], gid: int, environ: dict[str, str]) -> list[str]:
    """The step's user: not root, not the runner's own (whose processes it could signal or trace), no groups."""
    out = []
    if uid == 0:
        out.append("the step runs as root")
    runner = environ.get("SUDO_UID")
    if runner is not None and runner.isdigit() and int(runner) == uid:
        out.append("the step runs as the runner's own user")
    extra = sorted(set(groups) - {gid})
    if extra:
        out.append(f"the step has supplementary groups {extra}")
    return out


def _unescaped(field: str) -> str:
    """A path as /proc/self/mountinfo writes it (spaces, tabs, newlines and backslashes in octal)."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def writable_mounts(mountinfo: str, layer: str = "") -> list[str]:
    """Mounts the step could write other than the ones made for it: a tmpfs at a ``WRITABLE`` path, and the
    overlay over ``layer`` (the environment's directory) whose writable half is in ``LAYER``."""
    out = []
    for line in mountinfo.splitlines():
        before, _, after = line.partition(" - ")
        fields, kind = before.split(), after.split()
        if len(fields) < 6 or len(kind) < 3:
            out.append(f"an entry of /proc/self/mountinfo cannot be read: {line!r}")
            continue
        point, options = _unescaped(fields[4]), fields[5].split(",")
        if "ro" in options:
            continue
        if kind[0] == "tmpfs" and point in WRITABLE:
            continue
        if kind[0] == "overlay" and layer and point == layer and f"upperdir={LAYER}/upper" in kind[2].split(","):
            continue
        out.append(f"{point} ({kind[0]}) is mounted writable")
    if not mountinfo.strip():
        out.append("/proc/self/mountinfo is empty: cannot tell what is writable")
    return out


def foreign_processes(proc: str = "/proc") -> list[str]:
    """Processes visible here that are not in this process's PID and mount namespaces (or cannot be checked)."""
    try:
        own = (os.readlink(f"{proc}/self/ns/pid"), os.readlink(f"{proc}/self/ns/mnt"))
    except OSError:
        return [f"{proc}/self/ns cannot be read: cannot tell which processes are outside the step"]
    out = []
    for entry in os.listdir(proc):
        if not entry.isdigit():
            continue
        try:
            theirs = (os.readlink(f"{proc}/{entry}/ns/pid"), os.readlink(f"{proc}/{entry}/ns/mnt"))
        except FileNotFoundError:
            continue  # it exited
        except OSError:
            out.append(f"process {entry} is visible and its namespaces cannot be read: it is not the step's")
            continue
        if theirs != own:
            out.append(f"process {entry} is outside the step's namespaces ({theirs[0]}, {theirs[1]})")
    return out


def _connects(path: str) -> bool:
    for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM, socket.SOCK_SEQPACKET):
        sock = socket.socket(socket.AF_UNIX, kind)
        sock.settimeout(2)
        try:
            sock.connect(path)
        except OSError:
            continue
        finally:
            sock.close()
        return True
    return False


def daemon_sockets(listed: str = "", roots: tuple[str, ...] = SOCKET_DIRS, depth: int = SOCKET_DEPTH) -> list[str]:
    """Unix sockets this process can connect to: the ones ``listed`` (one path a line: what the host's processes
    listened on), and any below the places daemons listen. Any owner counts: before the step's command runs it
    has made none, so a socket here was put there by something else (R9-01)."""
    found = {path for path in listed.splitlines() if path and _connects(path)}
    for root in roots:
        base = Path(root)
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            if len(Path(dirpath).relative_to(base).parts) >= depth:
                dirnames[:] = []
            for name in filenames:
                path = os.path.join(dirpath, name)
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                if stat.S_ISSOCK(st.st_mode) and _connects(path):
                    found.add(path)
    return sorted(found)


def crash_helper(core_pattern: str) -> list[str]:
    """A ``core_pattern`` that starts with ``|`` or ``@`` hands each crash to a program outside the step."""
    pattern = core_pattern.strip()
    if not pattern.startswith(("|", "@")):
        return []
    return [f"a crash would be handled outside the step: core_pattern is {pattern!r}"]


def _read(path: str, problems: list[str], what: str) -> str:
    try:
        return Path(path).read_text()
    except OSError as exc:
        problems.append(f"{path} cannot be read ({type(exc).__name__}): cannot tell {what}")
        return ""


def problems_here(environ: dict[str, str]) -> list[str]:
    out = []
    reached = online()
    if reached:
        out.append(f"the network namespace is not offline: {reached}")
    status = _read("/proc/self/status", out, "whether privileges can be regained")
    if status:
        out += privileges(status)
    out += identity(os.getuid(), os.getgroups(), os.getgid(), environ)
    mounts = _read("/proc/self/mountinfo", out, "what is writable")
    if mounts:
        out += writable_mounts(mounts, environ.get("QR_LAYER", ""))
    out += foreign_processes()
    if "QR_HOST_SOCKETS" not in environ:
        out.append("QR_HOST_SOCKETS is not set: the host's sockets cannot be checked")
    out += [f"a Unix socket is reachable: {path}" for path in daemon_sockets(environ.get("QR_HOST_SOCKETS", ""))]
    core = _read("/proc/sys/kernel/core_pattern", out, "what handles a crash")
    if core:
        out += crash_helper(core)
    out += [f"{name} is still set" for name in FILE_COMMANDS if name in environ]
    return out


def main() -> int:
    problems = problems_here(dict(os.environ))
    for p in problems:
        print(f"not offline-safe: {p}", file=sys.stderr)
    if problems:
        return 1
    print(
        "offline: no route out, no privileges and no way to regain any, the host's files read-only, no process or "
        "daemon socket of the host in reach"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
