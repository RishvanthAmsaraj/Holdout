"""P3-04: next-open fills, intrabar protective exits with gap rules, multi-asset accounting and
calendar-aware annualisation."""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
import pandas as pd
import pytest

from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.backtest.engine import AccountingError, BacktestConfig, BacktestEngine
from quantradar.quant.backtest.metrics import periods_per_year, sharpe, trade_stats
from quantradar.quant.strategies.base import BarContext, BaseStrategy, StrategyIntent

ZERO = CostModel.zero()


def flat_bars(n: int = 30, price: float = 100.0) -> pd.DataFrame:
    idx = pd.bdate_range("2024-01-02", periods=n, tz="UTC") + pd.Timedelta(hours=21)
    return pd.DataFrame({"open": price, "high": price, "low": price, "close": price, "volume": 1e6}, index=idx)


def test_market_orders_fill_at_the_next_open(bars: pd.DataFrame) -> None:
    targets = np.zeros(len(bars))
    targets[10:] = 1.0
    res = BacktestEngine(ZERO).run_targets(targets, bars)
    first = res.fills[0]
    assert first.t == 11 and first.reference == bars["open"].iloc[11] and first.price == bars["open"].iloc[11]
    assert res.positions[10, 0] == 0.0 and res.positions[11, 0] > 0


def test_exit_is_honoured_st1(bars: pd.DataFrame) -> None:
    targets = np.zeros(len(bars))
    targets[:5] = 1.0  # +1 decided at bars 0..4, then 0 from bar 5
    res = BacktestEngine(ZERO).run_targets(targets, bars)
    assert (res.positions[1:6, 0] > 0).all()
    assert (res.positions[6:, 0] == 0).all()  # flat by bar 6
    assert len(res.trades) == 1 and res.trades[0].exit_t == 6


class Scripted(BaseStrategy):
    """Emits the given intents at the given bars (the decision is taken at that bar's close)."""

    id = "scripted"

    def __init__(self, script: dict[int, StrategyIntent]) -> None:
        super().__init__()
        self.script = script

    def on_bar(self, ctx: BarContext) -> Sequence[StrategyIntent]:
        return [self.script[ctx.t]] if ctx.t in self.script else []


def _bars_with(rows: dict[int, tuple[float, float, float, float]], n: int = 12) -> pd.DataFrame:
    df = flat_bars(n)
    for t, (o, h, lo, c) in rows.items():
        df.iloc[t, :4] = [o, h, lo, c]
    return df


def test_stop_gapped_through_exits_at_the_open() -> None:
    df = _bars_with({3: (90.0, 91.0, 89.0, 90.0)})
    res = BacktestEngine(ZERO).run(Scripted({1: StrategyIntent("ASSET", 1.0, stop_loss=95.0)}), df, mode="event")
    exit_fill = res.fills[1]
    assert exit_fill.t == 3 and exit_fill.reason == "stop_loss" and exit_fill.price == 90.0  # not 95


def test_intrabar_stop_fills_at_the_level_and_beats_the_target() -> None:
    df = _bars_with({3: (100.0, 112.0, 94.0, 100.0)})  # both levels inside the bar: the stop is assumed first
    res = BacktestEngine(ZERO).run(
        Scripted({1: StrategyIntent("ASSET", 1.0, stop_loss=95.0, take_profit=110.0)}), df, mode="event"
    )
    assert [(f.t, f.reason, f.price) for f in res.fills[1:]] == [(3, "stop_loss", 95.0)]


def test_take_profit_and_short_side() -> None:
    df = _bars_with({4: (100.0, 101.0, 88.0, 90.0)})
    res = BacktestEngine(ZERO).run(
        Scripted({1: StrategyIntent("ASSET", -1.0, stop_loss=105.0, take_profit=90.0)}), df, mode="event"
    )
    assert [(f.t, f.reason, f.price) for f in res.fills[1:]] == [(4, "take_profit", 90.0)]
    assert res.trades[0].pnl > 0


def test_limit_orders_rest_one_bar_and_expire() -> None:
    df = _bars_with({2: (100.0, 100.5, 99.5, 100.0), 4: (100.0, 100.0, 97.0, 99.0)})
    s = Scripted(
        {
            1: StrategyIntent("ASSET", 1.0, order_type="limit", limit_price=98.0),
            3: StrategyIntent("ASSET", 1.0, order_type="limit", limit_price=98.0),
        }
    )
    res = BacktestEngine(ZERO).run(s, df, mode="event")
    assert [(f.t, f.price) for f in res.fills[:1]] == [(4, 98.0)]  # bar 2 never reached 98: expired


def test_multi_asset_allocation_and_accounting(bars: pd.DataFrame, regime_bars: pd.DataFrame) -> None:
    other = regime_bars.set_axis(bars.index)
    rng = np.random.default_rng(1)
    targets = rng.choice([-1.0, 0.0, 1.0], size=(len(bars), 2))
    eng = BacktestEngine(CostModel(), BacktestConfig(initial_cash=1e6))
    res = eng.run_targets(targets, {"A": bars, "B": other}, allocation={"A": 0.6, "B": 0.4})
    assert res.symbols == ["A", "B"]
    pnl = sum(t.pnl for t in res.trades)
    assert abs((res.equity[-1] - 1e6) - pnl) < 1e-6 * 1e6
    assert abs((res.cash[-1] - 1e6) - pnl) < 1e-6 * 1e6
    assert sum(res.costs.values()) > 0
    entry_w = np.abs(res.weights[1:][np.abs(res.positions[1:]) > 0])
    assert entry_w.max() < 0.75  # never far above the allocation (drift only)


def test_accounting_breaks_are_errors() -> None:
    eng = BacktestEngine(ZERO)
    with pytest.raises(AccountingError):
        eng._check_accounting(100_010.0, 100_010.0, 10.0, [], [None], [0.0], [100.0])


def test_no_shorts_when_disabled(bars: pd.DataFrame) -> None:
    res = BacktestEngine(config=BacktestConfig(allow_short=False)).run_targets(-np.ones(len(bars)), bars)
    assert (res.positions == 0).all() and not res.fills


def test_annualisation_follows_the_calendar() -> None:
    daily = pd.bdate_range("2024-01-01", periods=300, tz="UTC")
    assert periods_per_year(daily) == 252.0
    hourly = pd.date_range("2024-01-01", periods=24 * 30, freq="h", tz="UTC")
    assert periods_per_year(hourly) == 365.0 * 24
    assert periods_per_year(pd.date_range("2024-01-01", periods=60, freq="7D", tz="UTC")) == pytest.approx(365.25 / 7)
    assert periods_per_year(pd.bdate_range("2024-01-01", periods=300, tz="UTC"), "24/7") == 365.0


def test_metrics_edge_cases_are_explicit() -> None:
    assert sharpe(np.zeros(50), 252) is None
    assert trade_stats([1.0, 2.0])["profit_factor"] is None
    assert trade_stats([])["win_rate"] is None


def test_event_and_vectorised_backtests_agree(bars: pd.DataFrame) -> None:
    from quantradar.quant.strategies import build_strategy

    for sid in ("momentum", "mean_reversion", "trend_following", "ensemble"):
        s = build_strategy(sid)
        a = BacktestEngine().run(s, bars, mode="event")
        b = BacktestEngine().run(s, bars, mode="vectorized")
        assert np.allclose(a.equity, b.equity, rtol=0, atol=1e-6), sid
        assert [(f.t, f.qty) for f in a.fills] == [(f.t, f.qty) for f in b.fills], sid


@pytest.mark.parametrize("unit", ["us", "ns"])
def test_radar_signals_reach_the_event_path_whatever_the_resolution(unit: str, bars: pd.DataFrame) -> None:
    from datetime import timedelta

    from quantradar.core.events import AssetClass, Direction, Provenance, RadarSignalEvent

    frame = bars.set_axis(pd.DatetimeIndex(bars.index).as_unit(unit))
    seen: list[int] = []

    class Listener(BaseStrategy):
        id = "listener"

        def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
            return 0.0, "", {}

        def on_radar(self, signal: RadarSignalEvent, ctx: BarContext) -> Sequence[StrategyIntent]:
            seen.append(ctx.t)
            return []

    as_of = frame.index[50] + timedelta(minutes=1)
    sig = RadarSignalEvent(
        ts_event=as_of,
        source="t",
        symbol="ASSET",
        asset_class=AssetClass.EQUITY,
        direction=Direction.LONG,
        conviction=0.8,
        provenance=Provenance(synthesizer="rules"),
        as_of=as_of,
    )
    BacktestEngine(ZERO).run(Listener(), frame, mode="event", radar=[sig])
    assert seen == [51]  # delivered at the first bar whose time is at or after as_of, never earlier
