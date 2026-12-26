from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from quantradar.data_hub.synthetic import gbm, planted_signal, regime_switching


@pytest.fixture(autouse=True)
def _research_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Research runs record trials in the data directory's registry by default: give every test its own."""
    d = tmp_path / "data"
    monkeypatch.setenv("QR_DATA_DIR", str(d))
    return d


@pytest.fixture(scope="session")
def bars() -> pd.DataFrame:
    """A seeded random walk with enough history for every built-in strategy's warmup."""
    return gbm(700, seed=3, sigma=0.018)


@pytest.fixture(scope="session")
def regime_bars() -> pd.DataFrame:
    return regime_switching(700, seed=5)


@pytest.fixture(scope="session")
def planted() -> pd.DataFrame:
    return planted_signal(900, seed=1)
