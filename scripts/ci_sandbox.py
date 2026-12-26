"""The two things ``scripts/ci_offline.sh`` needs that util-linux does not do well (Phase 1 review R10-01).

The wrapper runs this as root inside a CI step's own network and mount namespaces, before it mounts anything there:

- it brings loopback up, the only interface the step has;
- it makes every mount private and read-only, with one ``mount_setattr(2)`` call on the whole mount tree. The host
  is not laid out for a sandbox (GitHub's Ubuntu image makes ``/opt`` and ``/usr/share`` world-writable, and one of
  the directories below ``/opt`` is on the runner's PATH), so what the step may write cannot be left to the host's
  permissions, nor to a list of paths. The call walks the mount tree itself, so it covers every submount and a
  mount hidden under another one, and it changes no other mount flag. ``mount -o remount,bind,ro`` does neither.

The wrapper then mounts the few places the step may write, and ``scripts/assert_offline.py`` checks the result from
inside the step. This refuses to run unless it is in another mount namespace than the one the wrapper was started
in (``QR_HOST_MNT``): there it would make the host itself read-only. Standard library only, run with
``python3 -I -S``. Needs Linux 5.12 or later.
"""

from __future__ import annotations

import ctypes
import fcntl
import os
import socket
import struct
import sys

SIOCGIFFLAGS, SIOCSIFFLAGS, IFF_UP = 0x8913, 0x8914, 0x1
SYS_MOUNT_SETATTR = 442  # the same number on every architecture Linux has added it to since 5.12, but alpha
AT_FDCWD, AT_RECURSIVE = -100, 0x8000
MOUNT_ATTR_RDONLY, MS_PRIVATE = 0x1, 1 << 18


class MountAttr(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in ("attr_set", "attr_clr", "propagation", "userns_fd")]


def loopback_up() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        request = fcntl.ioctl(s, SIOCGIFFLAGS, struct.pack("16sH22x", b"lo", 0))
        flags = struct.unpack("16sH22x", request)[1]
        fcntl.ioctl(s, SIOCSIFFLAGS, struct.pack("16sH22x", b"lo", flags | IFF_UP))


def read_only_tree(path: bytes = b"/") -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    attr = MountAttr(attr_set=MOUNT_ATTR_RDONLY, propagation=MS_PRIVATE)
    size = ctypes.c_size_t(ctypes.sizeof(attr))
    if libc.syscall(SYS_MOUNT_SETATTR, AT_FDCWD, path, AT_RECURSIVE, ctypes.byref(attr), size) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"cannot make the mount tree read-only: {os.strerror(err)}")


def main() -> int:
    host = os.environ.get("QR_HOST_MNT", "")  # the mount namespace ci_offline.sh was started in
    if not host.startswith("mnt:[") or os.readlink("/proc/self/ns/mnt") == host:
        print("ci_sandbox: not in a mount namespace of its own (ci_offline.sh makes one): refusing to make the host's "
              "mounts read-only", file=sys.stderr)  # fmt: skip
        return 2
    loopback_up()
    read_only_tree()
    return 0


if __name__ == "__main__":
    sys.exit(main())
