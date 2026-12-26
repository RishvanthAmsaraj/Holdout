"""Symbols on different calendars (R3r7-12)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from quantradar.data_hub.synthetic import gbm
from quantradar.execution.runner import ReplayRunner
from quantradar.quant.backtest.align import align, untraded
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.backtest.engine import BacktestConfig, BacktestEngine, as_universe
from quantradar.quant.strategies.base import BarContext, BaseStrategy
from tests.execution.helpers import runtime


def coin(n: int = 60) -> pd.DataFrame:
    out = gbm(n, seed=1)
    out.index = pd.date_range("2024-01-01", periods=n, freq="D", tz="UTC")
    return out


def share(n: int = 60) -> pd.DataFrame:
    every = coin(n).iloc[2:]
    return every[every.index.day_of_week < 5]


def test_a_bar_repeated_to_fill_a_gap_is_refused() -> None:
    whole, gappy = coin(), share()
    filled = gappy.reindex(whole.index).ffill().iloc[2:]
    with pytest.raises(ValueError, match="repeats the one before it"):
        as_universe({"BTC": whole.iloc[2:], "SPY": filled})
    silent = filled.assign(volume=filled["volume"].where(filled.index.isin(gappy.index), 0.0))
    with pytest.raises(ValueError, match="no volume"):  # without volume it is no better: the open is still old
        as_universe({"SPY": silent})
    with pytest.raises(ValueError, match="align the frames first"):
        as_universe({"BTC": whole, "SPY": gappy})


def test_bars_that_only_look_alike_are_not_refused() -> None:
    frame = coin(6)
    flat = frame.assign(open=100.0, high=100.0, low=100.0, close=100.0, volume=0.0)  # nothing traded: no older price
    as_universe(flat)
    twin = frame.copy()
    twin.iloc[3] = twin.iloc[2]
    twin.iloc[3, twin.columns.get_loc("volume")] += 1  # it traded, and happened to print the same prices
    as_universe(twin)


def test_aligned_frames_fill_a_gap_flat_at_the_last_close() -> None:
    whole, gappy = coin(), share()
    out = align({"BTC": whole, "SPY": gappy})
    frames = as_universe(out)
    assert list(frames) == ["BTC", "SPY"] and frames["SPY"].index.equals(frames["BTC"].index)
    assert out["SPY"].index[0] == gappy.index[0]  # not before every symbol has a price
    saturday = out["SPY"].index[out["SPY"].index.day_of_week == 5][0]
    friday = saturday - pd.Timedelta(days=1)
    bar = out["SPY"].loc[saturday]
    assert set(bar[["open", "high", "low", "close"]]) == {gappy.loc[friday, "close"]} and bar["volume"] == 0
    pd.testing.assert_frame_equal(out["SPY"].loc[gappy.index], gappy, check_freq=False)
    pd.testing.assert_frame_equal(out["BTC"], whole.loc[gappy.index[0] :], check_freq=False)
    assert align({}) == {}


def test_an_order_waits_until_its_symbol_trades(tmp_path: Path) -> None:
    """R3r8-02: a decision on Saturday, when the coin has moved, bought the share on Sunday at Friday's close."""
    out = align({"BTC": coin(), "SPY": share()})
    n, spy = len(out["SPY"]), out["SPY"]
    traded = np.flatnonzero(spy["volume"].to_numpy() > 0)
    targets = np.tile(np.where(np.arange(n) // 2 % 2 == 0, 1.0, -1.0)[:, None], 2)
    result = BacktestEngine(CostModel.zero(), _record=False).run_targets(targets, out)
    fills = [f for f in result.fills if f.symbol == "SPY" and f.reason == "signal"]
    assert len(fills) > 10 and all(spy["volume"].iloc[f.t] > 0 and f.reference == spy["open"].iloc[f.t] for f in fills)
    monday = next(f for f in fills if f.ts.day_of_week == 0)  # what was decided last before it, at whichever close
    assert np.sign(monday.qty) == targets[monday.t - 1, 1] and monday.t in traded

    class Tilts(BaseStrategy):  # the same decisions, on the event path and through the order path
        id = "tilts"

        def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
            return {"side": targets[:, 0]}

        def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
            return ctx.feature("side"), "", {}

    limits = dict.fromkeys(("BTC", "SPY"), 0.4)
    config = BacktestConfig(liquidate_at_end=False)
    backtest = BacktestEngine(None, config, _record=False).run(Tilts(), out, allocation=limits)
    replayed = ReplayRunner(runtime(tmp_path).service, config=config).run(Tilts(), out, allocation=limits)
    assert [(f.symbol, float(f.price)) for f in replayed.fills] == [(f.symbol, f.price) for f in backtest.fills]
    np.testing.assert_allclose(replayed.equity, backtest.equity, rtol=1e-9)


def test_an_order_that_waits_gives_way_to_a_newer_decision() -> None:
    """And what a limit order that never trades falls back to is what stood before both."""
    flat = {"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 0.0}
    frame = pd.DataFrame([{**flat, "volume": 5.0}] * 6, index=pd.date_range("2024-01-01", periods=6, tz="UTC"))
    frame.iloc[2:4] = pd.DataFrame([flat] * 2).to_numpy()  # nothing trades on two days
    assert untraded({c: frame[c].to_numpy() for c in frame}).tolist() == [False, False, True, True, False, False]
    targets = np.array([0.0, 1.0, 0.5, 0.5, 0.5, 0.5])
    result = BacktestEngine(CostModel.zero(), BacktestConfig(liquidate_at_end=False), _record=False)
    [only] = result.run_targets(targets, frame).fills
    assert (only.t, only.target) == (4, 0.5)


def test_markets_whose_days_overlap_are_not_put_together() -> None:
    """R3r8-01: Amsterdam's day ends an hour before London's, so a row's open was older than the close above it."""
    amsterdam, london = share(), share()
    london.index = london.index + pd.Timedelta(hours=1)
    with pytest.raises(ValueError, match="one market at a time"):
        align({"SHEL.AS": amsterdam, "SHEL.L": london})
    summer = share()  # an hour less, or more, once a year is no other market
    summer.index = pd.DatetimeIndex([t - pd.Timedelta(hours=1) if t.month > 1 else t for t in summer.index])
    assert len(align({"A": summer, "B": summer.iloc[3:]})["A"]) == len(summer) - 3
