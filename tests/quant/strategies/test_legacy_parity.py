"""P3-02: the ported rules reproduce the legacy entry bars with identical parameters.

``tests/fixtures/quant/legacy_signals.json`` was recorded once from the legacy QTB code (default params) on
two seeded synthetic fixtures, with the indicator values it used. The rules are compared on those same
indicator inputs, so the test pins the decision logic; the indicator fixes (SMA-seeded Wilder smoothing,
RSI = 100 when there are no losses) are tested separately in ``test_indicators.py``.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from quantradar.data_hub.synthetic import gbm, regime_switching
from quantradar.quant.strategies.base import BaseStrategy
from quantradar.quant.strategies.ensemble import Ensemble
from quantradar.quant.strategies.mean_reversion import MeanReversion
from quantradar.quant.strategies.momentum import Momentum
from quantradar.quant.strategies.trend_following import TrendFollowing

GOLDEN = json.loads((Path(__file__).parents[2] / "fixtures" / "quant" / "legacy_signals.json").read_text())
FIXTURES = {"gbm_11": lambda: gbm(400, seed=11, sigma=0.02), "regime_5": lambda: regime_switching(400, seed=5)}


def _arr(values: list[float | None]) -> np.ndarray:
    return np.array([np.nan if v is None else v for v in values], dtype=float)


def _fed(cls: type[BaseStrategy], features: dict[str, np.ndarray]) -> BaseStrategy:
    """The strategy with its indicator inputs replaced by the legacy ones."""

    class Fed(cls):  # type: ignore[valid-type,misc]
        def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
            return features

    Fed.__name__ = cls.__name__
    return Fed()


def _entries(signal: np.ndarray) -> list[tuple[int, int]]:
    prev = np.concatenate([[0], signal[:-1]])
    return [(int(i), int(signal[i])) for i in np.flatnonzero((signal != prev) & (signal != 0))]


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_entry_bars_match_legacy(name: str) -> None:
    frame, gold = FIXTURES[name](), GOLDEN["fixtures"][name]
    inp = {k: _arr(v) for k, v in gold["inputs"].items()}
    members = {
        "Momentum": Momentum(),
        "MeanReversion": _fed(MeanReversion, {"rsi": inp["RSI"], "pct_b": inp["BB_percent_b"]}),
        "TrendFollowing": _fed(
            TrendFollowing, {"ma_fast": inp["SMA_fast"], "ma_slow": inp["SMA_slow"], "adx": inp["ADX"]}
        ),
    }
    ours = {k: m.target_positions(frame) for k, m in members.items()}  # type: ignore[attr-defined]
    ours["Ensemble"] = Ensemble(vote="any", member_strategies=list(members.values())).target_positions(frame)
    for key, legacy in gold["signals"].items():
        legacy_arr = np.array(legacy, dtype=float)
        start = max(m.warmup_bars for m in members.values()) if key == "Ensemble" else members[key].warmup_bars
        # before warmup the legacy code traded on partial indicators (RSI filled with 50); we stay flat
        assert _entries(ours[key][start:]) == _entries(legacy_arr[start:]), key
        assert len(_entries(legacy_arr[start:])) >= 5, key  # the comparison is not vacuous


def test_majority_and_unanimous_differ_from_the_legacy_vote() -> None:
    votes = np.array([[1, 1, 0, -1], [0, 1, 0, -1], [0, 1, 1, 0]], dtype=float)
    from quantradar.quant.strategies.ensemble import decide

    assert decide(votes, "any").tolist() == [1, 1, 1, -1]
    assert decide(votes, "majority").tolist() == [0, 1, 0, -1]
    assert decide(votes, "unanimous").tolist() == [0, 1, 0, 0]
