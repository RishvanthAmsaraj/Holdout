"""P3-04 benchmark: >= 100k bars/s for one strategy on one core (``-m slow``)."""

from __future__ import annotations

import time

import pytest

from quantradar.data_hub.synthetic import gbm
from quantradar.quant.backtest.engine import BacktestEngine
from quantradar.quant.strategies import build_strategy


@pytest.mark.slow
def test_vectorised_backtest_throughput() -> None:
    bars = gbm(300_000, seed=1, sigma=0.01)
    strategy, engine = build_strategy("momentum"), BacktestEngine()
    engine.run(strategy, bars.iloc[:2000], mode="vectorized")  # warm caches
    start = time.perf_counter()
    engine.run(strategy, bars, mode="vectorized")
    rate = len(bars) / (time.perf_counter() - start)
    assert rate >= 100_000, f"{rate:,.0f} bars/s"
