"""P4-05: the simulated paper broker (BACKTEST and SHADOW).

It shares the backtester's ``CostModel`` and fill rules, and replaying a backtest through SHADOW (strategy ->
intent -> risk engine -> gate -> OMS -> simulated broker) reproduces the backtester's fills and equity exactly.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from quantradar.core.types import AssetClass, OrderStatus, OrderType, Side, TimeInForce
from quantradar.data_hub.synthetic import gbm, planted_signal
from quantradar.execution.brokers.base import BrokerAdapter, BrokerOrder, OrderRef
from quantradar.execution.brokers.simulated import SimulatedPaperBroker
from quantradar.execution.runner import ReplayRunner
from quantradar.quant.audit.trials import TrialRegistry
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.backtest.engine import BacktestConfig, BacktestEngine
from quantradar.quant.backtest.fills import entry_reference
from quantradar.quant.strategies import build_strategy
from tests.execution.helpers import runtime

TS = datetime(2026, 3, 3, 14, 30, tzinfo=UTC)


def order(
    side: Side = Side.BUY,
    kind: OrderType = OrderType.MARKET,
    tif: TimeInForce = TimeInForce.DAY,
    limit: float | None = None,
    stop: float | None = None,
    cid: str = "c1",
) -> BrokerOrder:
    return BrokerOrder(
        cid,
        "AAPL",
        AssetClass.EQUITY,
        side,
        Decimal(100),
        kind,
        None if limit is None else Decimal(str(limit)),
        None if stop is None else Decimal(str(stop)),
        tif,
    )


def test_it_is_a_broker_adapter_that_never_goes_live() -> None:
    sim = SimulatedPaperBroker()
    assert isinstance(sim, BrokerAdapter) and sim.live is False and sim.name == "simulated"


@pytest.mark.parametrize(
    ("kind", "side", "limit", "stop"),
    [
        (OrderType.MARKET, Side.BUY, None, None),
        (OrderType.MARKET, Side.SELL, None, None),
        (OrderType.LIMIT, Side.BUY, 99.0, None),
        (OrderType.LIMIT, Side.SELL, 103.0, None),
        (OrderType.STOP, Side.BUY, 102.5, None),
        (OrderType.STOP, Side.SELL, None, 98.0),
    ],
)
def test_fills_use_the_backtesters_rules_and_costs(
    kind: OrderType, side: Side, limit: float | None, stop: float | None
) -> None:
    costs = CostModel(half_spread_bps=3.0, slippage_bps=2.0, commission_bps=1.0, commission_min=0.5)
    sim = SimulatedPaperBroker(costs)
    stop_level = stop if stop is not None else (limit if kind is OrderType.STOP else None)
    o = order(side, kind, limit=None if kind is OrderType.STOP else limit, stop=stop_level)
    assert sim.submit(o).status is OrderStatus.ACCEPTED
    bar = (100.0, 104.0, 97.0)  # open, high, low
    [update] = sim.on_bar("AAPL", TS, *bar, 0.02, 2_000_000.0)
    sign = 1 if side is Side.BUY else -1
    ref = entry_reference(
        kind.value,
        sign,
        *bar,
        None if o.limit_price is None else float(o.limit_price),
        None if o.stop_price is None else float(o.stop_price),
    )
    assert ref is not None
    price, _, _ = costs.fill_price(sign, ref, 100.0, 0.02, 2_000_000.0)
    [fill] = update.fills
    assert update.status is OrderStatus.FILLED and float(fill.price) == price
    assert float(fill.fees) == costs.commission(100.0, 100.0 * price)
    assert sim.positions() == {"AAPL": Decimal(100) * sign}


def test_a_day_order_that_cannot_trade_expires_and_a_gtc_one_rests() -> None:
    sim = SimulatedPaperBroker()
    sim.submit(order(kind=OrderType.LIMIT, limit=90.0, cid="day"))
    sim.submit(order(kind=OrderType.LIMIT, limit=90.0, tif=TimeInForce.GTC, cid="gtc"))
    updates = {u.client_order_id: u for u in sim.on_bar("AAPL", TS, 100.0, 101.0, 95.0, 0.02, 1e6)}
    assert updates["day"].status is OrderStatus.EXPIRED and "gtc" not in updates
    assert [u.client_order_id for u in sim.open_orders()] == ["gtc"]
    [filled] = sim.on_bar("AAPL", TS, 92.0, 93.0, 89.0, 0.02, 1e6)
    assert filled.client_order_id == "gtc" and filled.status is OrderStatus.FILLED


def test_unsupported_order_types_are_rejected_not_approximated() -> None:
    assert SimulatedPaperBroker().submit(order(kind=OrderType.STOP_LIMIT, limit=1.0, stop=1.0)).status is (
        OrderStatus.REJECTED
    )


def test_a_cancel_removes_a_resting_order_and_is_idempotent() -> None:
    sim = SimulatedPaperBroker()
    sim.submit(order())
    first = sim.cancel(OrderRef("c1", None, "AAPL"))
    assert first is not None and first.status is OrderStatus.CANCELED
    assert sim.cancel(OrderRef("c1", None, "AAPL")) is None and sim.on_bar("AAPL", TS, 100, 101, 99, 0.02, 1e6) == []


# ---------------------------------------------------------------------- SHADOW parity with the backtester
PARITY = [
    ("momentum", {}, lambda: gbm(500, seed=3)),
    ("mean_reversion", {}, lambda: gbm(500, seed=4)),
    ("trend_following", {}, lambda: gbm(600, seed=5)),
    ("feature_sign", {"feature": "signal"}, lambda: planted_signal(400, seed=1)),
]


@pytest.mark.parametrize(("strategy_id", "params", "make"), PARITY, ids=[p[0] for p in PARITY])
def test_a_shadow_replay_reproduces_the_backtest(
    strategy_id: str, params: dict[str, Any], make: Callable[[], pd.DataFrame], tmp_path: Path
) -> None:
    data = make()
    cfg = BacktestConfig(liquidate_at_end=False)
    trials = TrialRegistry(tmp_path / "trials.db")  # the backtest is recorded, in this test's own registry
    bt = BacktestEngine(config=cfg, registry=trials).run(build_strategy(strategy_id, **params), data, mode="event")
    rt = runtime(tmp_path, audit=None)
    replay = ReplayRunner(rt.service, config=cfg).run(build_strategy(strategy_id, **params), data)
    utc = pd.DatetimeIndex(replay.index)
    utc = utc.tz_localize("UTC") if utc.tz is None else utc.tz_convert("UTC")
    bar = {ts: i for i, ts in enumerate(utc)}
    theirs = [(f.t, f.qty, f.price, f.commission) for f in bt.fills]
    ours = [
        (
            bar[pd.Timestamp(f.ts_event)],
            float(f.quantity) * (1 if f.side is Side.BUY else -1),
            float(f.price),
            float(f.fees),
        )
        for f in replay.fills
    ]
    assert len(theirs) > 20 and ours == theirs  # same bars, quantities, prices and commissions
    np.testing.assert_array_equal(replay.equity, np.asarray(bt.equity, dtype=float))
    assert replay.decisions == {"APPROVE": len(theirs)}
