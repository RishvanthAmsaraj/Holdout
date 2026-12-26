"""Work that takes longer than a request may: one at a time, on a thread of its own, and how the last one ended."""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import datetime
from typing import Any


class Busy(RuntimeError):
    """One is running already."""


class Job:
    def __init__(self, name: str) -> None:
        self.name = name
        self._lock = threading.Lock()
        self._last: dict[str, Any] = {"state": "none"}

    def start(self, about: str, work: Callable[[], dict[str, Any]], now: datetime) -> dict[str, Any]:
        """Begin ``work``, which gives what is to be told of it. ``Busy`` while another one runs."""
        with self._lock:
            if self._last["state"] == "running":
                raise Busy(f"{self.name} {self._last['about']} is still going: wait for it")
            self._last = {"state": "running", "about": about, "since": now.isoformat()}
        threading.Thread(target=self._do, args=(work,), name=self.name, daemon=True).start()
        return self.state()

    def _do(self, work: Callable[[], dict[str, Any]]) -> None:
        try:
            said = {"state": "done", **work()}
        except Exception as exc:  # whatever it is, whoever waits for it has to hear of it
            said = {"state": "failed", "why": str(exc)[:500]}
        with self._lock:
            self._last = {**self._last, **said}

    def state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._last)
