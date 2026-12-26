"""Every app test gets its own data directory: the API's stores (execution, radar, journal, certifications) live
there, never in the working tree."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _app_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "qr-data"
    d.mkdir()
    monkeypatch.setenv("QR_DATA_DIR", str(d))
    return d
