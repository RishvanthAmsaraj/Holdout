"""P3-04 / QP1: on every run, trade P&L == change in equity == change in cash, all costs included."""

from __future__ import annotations

import numpy as np
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from quantradar.data_hub.synthetic import gbm
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.backtest.engine import BacktestConfig, BacktestEngine


@settings(max_examples=30, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    seed=st.integers(0, 10_000), crypto=st.booleans(), liquidate=st.booleans(), cash=st.sampled_from([1e3, 1e5, 1e8])
)
def test_pnl_cash_and_equity_agree(seed: int, crypto: bool, liquidate: bool, cash: float) -> None:
    rng = np.random.default_rng(seed)
    a, b = gbm(120, seed=seed), gbm(120, seed=seed + 1)
    targets = rng.choice([-1.0, -0.5, 0.0, 0.5, 1.0], size=(120, 2))
    costs = (
        CostModel.crypto(perpetual=bool(seed % 2))
        if crypto
        else CostModel(commission_min=1.0, commission_per_share=0.005)
    )
    res = BacktestEngine(costs, BacktestConfig(initial_cash=cash, liquidate_at_end=liquidate)).run_targets(
        targets, {"A": a, "B": b}
    )  # _check_accounting raises AccountingError on any mismatch
    closed = sum(t.pnl for t in res.trades)
    marks = float(res.positions[-1] @ np.array([a["close"].iloc[-1], b["close"].iloc[-1]]))
    tol = 1e-6 * cash
    if liquidate:
        assert (res.positions[-1] == 0).all()
        assert abs(res.equity[-1] - cash - closed) < tol
    flows = sum(-f.qty * f.price - f.commission for f in res.fills) - res.costs["borrow"] - res.costs["funding"]
    assert abs(res.cash[-1] - cash - flows) < tol
    open_pnl = res.equity[-1] - cash - closed - marks
    assert abs(open_pnl - (res.cash[-1] - cash - closed)) < tol
