"""Loss-free replacement for the legacy ``alerts_queue.txt`` contract (RP5).

The legacy drain did ``read_text()`` then ``write_text("")``: any line appended in between was lost.
Writers and the drainer now take the same exclusive ``flock`` on the queue file, so a drain is atomic
with respect to appends. Lines keep the legacy keys (kind/title/body) and add ``alert_id`` and ``schema``.

Framing never depends on the content: lines are written as pure ASCII JSON (every non-ASCII character,
including U+2028/U+2029/U+0085, is escaped) and split on ``\n`` only. A line that still cannot be decoded is
moved to ``<queue>.rejected`` for an operator, never dropped. POSIX only (Linux, macOS, Docker).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

from quantradar.core.events import RadarAlertEvent
from quantradar.radar.sinks.base import SinkError, legacy_record

# How long a send waits for the queue's lock. Well inside the outbox's send deadline, so a write either lands
# before the deadline or never: a timed-out send is retried, and the abandoned thread cannot append a duplicate
# line later or pile up blocked behind a holder that never releases the lock (round 4 N3).
LOCK_TIMEOUT_S = 10.0


@contextlib.contextmanager
def locked(path: Path, mode: str, *, timeout_s: float | None = None) -> Iterator[IO[str]]:
    """The queue file opened under an exclusive ``flock``; with ``timeout_s``, ``TimeoutError`` if the lock is
    not free within that time (polled, so the waiting thread always returns)."""
    try:
        import fcntl
    except ImportError as exc:  # pragma: no cover - Windows
        raise RuntimeError("the JSONL compat queue needs POSIX file locks (fcntl)") from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode, encoding="utf-8") as fh:
        if timeout_s is None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + timeout_s
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"the queue {path.name} stayed locked for {timeout_s:.0f}s") from None
                    time.sleep(0.05)
        try:
            yield fh
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def append_line(path: Path, record: dict[str, Any], *, timeout_s: float | None = None) -> None:
    line = json.dumps(record, ensure_ascii=True, sort_keys=True) + "\n"
    with locked(path, "a", timeout_s=timeout_s) as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def drain_queue(path: Path | str) -> list[dict[str, Any]]:
    """Read and clear the queue under the writers' lock. Malformed lines are skipped, never silently lost data."""
    path = Path(path)
    if not path.exists():
        return []
    with locked(path, "r+") as fh:
        text = fh.read()
        fh.seek(0)
        fh.truncate()
        fh.flush()
        os.fsync(fh.fileno())
    out, rejected = [], []
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            rejected.append(line)
            continue
        if isinstance(record, dict):
            out.append(record)
        else:
            rejected.append(line)
    if rejected:
        with locked(path.with_name(path.name + ".rejected"), "a") as fh:
            fh.write("".join(r + "\n" for r in rejected))
            fh.flush()
            os.fsync(fh.fileno())
    return out


class JsonlCompatSink:
    name = "jsonl_compat"

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def write(self, alert: RadarAlertEvent, *, timeout_s: float | None = None) -> None:
        append_line(self.path, legacy_record(alert), timeout_s=timeout_s)

    async def send(self, alert: RadarAlertEvent) -> None:
        """Append off the event loop, waiting at most ``LOCK_TIMEOUT_S`` for the lock: a busy queue is a
        retryable failure, never a write that lands after the send was given up."""
        try:
            await asyncio.to_thread(self.write, alert, timeout_s=LOCK_TIMEOUT_S)
        except TimeoutError as exc:
            raise SinkError(str(exc), retryable=True) from exc
