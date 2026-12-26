"""A pool's workers end with the process that started them (``quant/workers.py``)."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from quantradar.quant.workers import worker_pool

SCRIPT = """
import time
from quantradar.quant.workers import worker_pool

if __name__ == "__main__":
    with worker_pool(2) as pool:
        jobs = [pool.submit(time.sleep, s) for s in (0, 0, 600)]
        jobs[0].result(), jobs[1].result()
        print("ready", flush=True)
        jobs[2].result()
"""


def test_a_killed_run_leaves_no_workers_behind(tmp_path: Path) -> None:
    (tmp_path / "run.py").write_text(SCRIPT)
    run = subprocess.Popen([sys.executable, str(tmp_path / "run.py")], stdout=subprocess.PIPE, text=True)
    assert run.stdout is not None and run.stdout.readline() == "ready\n"
    run.kill()
    try:
        run.communicate(timeout=30)  # its workers have the same stdout: this waits for the last of them
    except subprocess.TimeoutExpired:
        pytest.fail("a worker is still there")


def test_a_pool_works_as_any_other() -> None:
    with worker_pool(2) as pool:
        assert list(pool.map(abs, [-1, 2, -3])) == [1, 2, 3]
        started = time.monotonic()
    assert time.monotonic() - started < 20
