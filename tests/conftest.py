"""Test harness: no network for the whole session (loopback only), fixed seeds, a temp data dir per test.

The network guard is installed first by ``tests/__init__.py``, from the source in ``tests/_netguard.py``: every
test directory is a package, so every test module imports it before anything else, whatever config file,
conftest or plugin options pytest was given (a config file below ``tests/`` makes pytest skip this conftest, but
not that import). The ``qr_netguard`` pytest plugin (``tools/pytest-qr-netguard``, a dev dependency, loaded
through its entry point) completes it: it removes proxy variables, guards Python subprocesses through a
``sitecustomize`` on ``PYTHONPATH``, checks the guard around every test and fixture, and lets only tests marked
``network`` AND run with ``QR_ALLOW_NETWORK=1`` reach the internet. This conftest refuses to run without it. Both
stop accidents. What holds against deliberate code is CI's sandbox (``scripts/ci_offline.sh``: offline, a throwaway
user, every file of the machine read-only, nothing left behind), for what lands under branch protection.
"""

from __future__ import annotations

import os
import random
from pathlib import Path

import numpy as np
import pytest

from tests import _netguard
from tests._netguard import OfflineError

__all__ = ["OfflineError"]

HARNESS = ("QR_ALLOW_NETWORK", "QR_TEST_OFFLINE", "QR_HOST_")  # what the guard and CI's sandbox say to each other


@pytest.hookimpl(trylast=True)
def pytest_configure(config: pytest.Config) -> None:
    if not config.pluginmanager.has_plugin("qr_netguard") or not _netguard.installed():
        raise pytest.UsageError(
            "the offline test guard is not active: the qr_netguard pytest plugin (tools/pytest-qr-netguard, in "
            "the dev dependency group) must be installed and enabled; run `uv sync`"
        )
    # The settings of whoever runs the tests are not the tests' (a token exported for Docker made one serve for ever).
    for name in list(os.environ):
        if name.startswith(("QR_", "QUANTRADAR_", "ALLOW_LIVE_TRADING")) and not name.startswith(HARNESS):
            del os.environ[name]


@pytest.fixture(autouse=True)
def _seeded() -> None:
    random.seed(0)
    np.random.seed(0)


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setenv("QR_DATA_DIR", str(d))
    return d


FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
