"""Every execution test gets its own data directory: a runtime or CLI built from default settings writes its
execution store, audit vault and kill-switch sentinel there, never into the working tree."""

from __future__ import annotations

from pathlib import Path

import pytest

import quantradar.execution.closing as closing
import quantradar.execution.halting as halting


@pytest.fixture(autouse=True)
def _execution_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "qr-data"
    d.mkdir()
    monkeypatch.setenv("QR_DATA_DIR", str(d))
    return d


@pytest.fixture(autouse=True)
def _no_waiting_for_brokers(monkeypatch: pytest.MonkeyPatch) -> None:
    """A halt gives brokers seconds to confirm; the fakes here need none."""
    monkeypatch.setattr(halting, "HALT_WAIT_S", 0.6)
    monkeypatch.setattr(halting, "CANCEL_WAIT_S", 0.3)
    monkeypatch.setattr(halting, "POLL_S", 0.01)
    monkeypatch.setattr(closing, "POLL_S", 0.01)
    monkeypatch.setattr(closing, "FILL_WAIT_S", 0.05)
