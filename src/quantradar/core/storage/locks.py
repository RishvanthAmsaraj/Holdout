"""Inter-process exclusive file locks (``fcntl.flock``), re-entrant within one thread.

Two threads of one process exclude each other too: each takes the lock through its own file descriptor,
and ``flock`` treats separate descriptors independently. A thread that already holds a lock re-enters it
without blocking (``ingest`` calling ``write`` under the same lock, for example).
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Iterator
from pathlib import Path

_local = threading.local()
_fallback_locks: dict[str, threading.RLock] = {}
_fallback_guard = threading.Lock()


def _depths() -> dict[str, int]:
    depths: dict[str, int] | None = getattr(_local, "depths", None)
    if depths is None:
        depths = {}
        _local.depths = depths
    return depths


@contextlib.contextmanager
def file_lock(path: Path | str, *, wait_s: float | None = None) -> Iterator[None]:
    """Hold an exclusive lock on ``path`` (created if missing) for the duration of the block. ``TimeoutError`` when
    somebody else holds it for longer than ``wait_s`` (None: wait for as long as it takes)."""
    target = Path(path)
    key = str(target.resolve())
    depths = _depths()
    if depths.get(key, 0) > 0:
        depths[key] += 1
        try:
            yield
        finally:
            depths[key] -= 1
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows: one process only, threads still exclude each other
        with _fallback_guard:
            lock = _fallback_locks.setdefault(key, threading.RLock())
        if not lock.acquire(timeout=-1 if wait_s is None else wait_s):
            raise TimeoutError(f"{target} is locked") from None
        depths[key] = 1
        try:
            yield
        finally:
            depths[key] = 0
            lock.release()
        return
    with open(target, "a") as fh:
        until = None if wait_s is None else time.monotonic() + wait_s
        while until is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= until:
                    raise TimeoutError(f"{target} is locked") from exc
            time.sleep(0.05)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        depths[key] = 1
        try:
            yield
        finally:
            depths[key] = 0
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
