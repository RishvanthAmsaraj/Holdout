"""P3-05: the cost model: commissions, spread, slippage, square-root impact, borrow and funding."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.backtest.engine import BacktestEngine


def test_defaults_are_not_free_and_zero_needs_an_override() -> None:
    cm = CostModel()
    assert not cm.is_zero and cm.commission_bps > 0 and cm.half_spread_bps > 0 and cm.impact_coef > 0
    zeros = {
        f: 0.0
        for f in (
            "commission_bps",
            "commission_per_share",
            "commission_min",
            "half_spread_bps",
            "slippage_bps",
            "impact_coef",
            "borrow_bps_annual",
            "funding_bps_daily",
        )
    }
    with pytest.raises(ValidationError, match="never free"):
        CostModel(**zeros)
    z = CostModel.zero()
    assert z.is_zero and z.research_override
    with pytest.raises(ValidationError):
        CostModel(commission_bps=-1.0)


def test_commission_bps_per_share_and_minimum() -> None:
    cm = CostModel(commission_bps=1.0, commission_per_share=0.005, commission_min=1.0)
    assert cm.commission(100, 10_000.0) == pytest.approx(max(1.0, 1.0 + 0.5))
    assert cm.commission(1, 50.0) == 1.0  # the minimum
    assert cm.commission(0, 0.0) == 0.0


def test_fill_price_spread_slippage_and_square_root_impact() -> None:
    cm = CostModel(half_spread_bps=2.0, slippage_bps=1.0, impact_coef=0.1)
    buy, spread_cost, impact_cost = cm.fill_price(1, 100.0, 1_000, 0.02, 1_000_000)
    sell, _, _ = cm.fill_price(-1, 100.0, 1_000, 0.02, 1_000_000)
    impact = 0.1 * 0.02 * math.sqrt(1_000 / 1_000_000)
    assert buy == pytest.approx(100.0 * (1 + 3e-4 + impact)) and sell == pytest.approx(100.0 * (1 - 3e-4 - impact))
    assert spread_cost == pytest.approx(1_000 * 100 * 3e-4) and impact_cost == pytest.approx(1_000 * 100 * impact)
    assert cm.impact_fraction(4_000, 0.02, 1e6) == pytest.approx(2 * cm.impact_fraction(1_000, 0.02, 1e6))
    assert cm.impact_fraction(10, math.nan, math.nan) > 0  # unknown vol/ADV: conservative fallback, not zero


def test_borrow_for_shorts_and_daily_funding() -> None:
    cm = CostModel(borrow_bps_annual=365.0, funding_bps_daily=0.0)
    assert cm.carry(-10, 100.0, 1.0) == pytest.approx((1_000 * 0.0365 / 365, 0.0))
    assert cm.carry(10, 100.0, 1.0) == (0.0, 0.0)
    perp = CostModel.crypto(perpetual=True)
    assert perp.carry(10, 100.0, 2.0)[1] == pytest.approx(1_000 * 1e-4 * 2)
    assert CostModel.crypto().commission_bps == 10.0


def test_round_trip_on_flat_prices_loses_exactly_the_costs() -> None:
    idx = pd.bdate_range("2024-01-02", periods=20, tz="UTC")
    flat = pd.DataFrame({"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1e6}, index=idx)
    targets = np.zeros(20)
    targets[2:8] = -1.0  # a short: borrow is charged too
    res = BacktestEngine(CostModel(commission_min=1.0)).run_targets(targets, flat)
    lost = res.initial_cash - res.equity[-1]
    assert lost > 0
    assert lost == pytest.approx(sum(res.costs.values()), rel=1e-9)
    assert res.costs["borrow"] > 0 and res.costs["impact"] > 0 and res.costs["commission"] > 0


@pytest.mark.parametrize("unit", ["s", "ms", "us", "ns"])
def test_carry_uses_calendar_days_whatever_the_index_resolution(unit: str) -> None:
    """pandas 3 indexes default to microseconds; carry must not shrink by 1000x (a silent cost bypass)."""
    idx = pd.DatetimeIndex(pd.bdate_range("2024-01-01", periods=12, tz="UTC")).as_unit(unit)
    flat = pd.DataFrame({"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1e6}, index=idx)
    targets = np.zeros(12)
    targets[:10] = -1.0
    res = BacktestEngine(CostModel(borrow_bps_annual=365.0)).run_targets(targets, flat)
    held_days = (idx[11] - idx[1]).days  # filled at bar 1 open; the 0 decided at bar 10 covers at bar 11 open
    notional = abs(res.positions[1, 0]) * 100.0
    assert res.costs["borrow"] == pytest.approx(notional * 0.0365 * held_days / 365.0, rel=1e-9)
