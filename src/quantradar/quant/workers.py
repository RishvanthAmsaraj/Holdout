"""Worker processes for research: a pool that ends with the process that started it, however that one ends. A pool's
own workers wait for their next task for good when it is killed, with their copy of the data in memory."""

from __future__ import annotations

import multiprocessing
import os
import threading
from concurrent.futures import ProcessPoolExecutor
from typing import Any


def _end_with(parent: Any) -> None:
    parent.join()
    os._exit(1)


def _start() -> None:
    if (parent := multiprocessing.parent_process()) is not None:
        threading.Thread(target=_end_with, args=(parent,), daemon=True).start()


def worker_pool(workers: int) -> ProcessPoolExecutor:
    """Spawned, not forked: forking a process with threads can deadlock, and this behaves the same on every OS."""
    return ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn"), initializer=_start)
