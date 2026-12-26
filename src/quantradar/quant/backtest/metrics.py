"""Performance metrics with calendar-aware annualisation and explicit edge cases (audit C4).

- Annualisation follows the data's calendar: 252 sessions a year for exchange data, 365 days for data that
  trades on weekends, times the bars per day; weekly or monthly data uses calendar time.
- A ratio whose denominator is zero is ``None``, never infinity or a fake number: Sharpe with zero
  variance, profit factor with no losing trades, Calmar with no drawdown.
- Exposure is measured from positions held, not from non-zero returns.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import numpy as np
import pandas as pd

SECONDS_PER_YEAR = 365.25 * 86400.0
WEEKDAY_MIN_SHARE = 0.05  # a weekday with fewer bars than this share is an odd session, not part of the calendar


def trades_24_7(index: pd.DatetimeIndex) -> bool:
    """Does the calendar run every day of the week? Six or seven weekdays that each carry a real share of the
    bars (at least ``WEEKDAY_MIN_SHARE``; every day of a 24/7 calendar carries about a seventh). A special
    session (an exchange's odd Saturday) is not a weekend calendar (N3), and exchange daily bars stamped at
    their bar_end (the data hub's local midnight after the session) fall on Tuesday to Saturday: five days, not
    24/7 (R3q-10)."""
    idx = pd.DatetimeIndex(index)
    if len(idx) == 0:
        return False
    shares = idx.day_of_week.value_counts(normalize=True)
    return int((shares >= WEEKDAY_MIN_SHARE).sum()) >= 6


def periods_per_year(index: pd.DatetimeIndex, calendar: str | None = None) -> float:
    idx = pd.DatetimeIndex(index)
    if len(idx) < 2:
        return 252.0
    # Unit-agnostic (pandas 3 defaults to microseconds; a nanosecond cast overflows past 2262, R3q-07)
    spacing_days = float(np.median((idx[1:] - idx[:-1]) / pd.Timedelta(days=1)))
    if spacing_days >= 1.5:  # weekly, monthly...: calendar time
        return 365.25 / spacing_days
    if calendar is None:
        calendar = "24/7" if trades_24_7(idx) else "XNYS"
    days = 365.0 if calendar == "24/7" else 252.0
    per_day = float(pd.Series(1, index=idx.normalize()).groupby(level=0).size().median())
    return days * per_day


def _finite(x: Sequence[float] | np.ndarray) -> np.ndarray:
    a = np.asarray(x, dtype=float)
    return a[np.isfinite(a)]


def sharpe(returns: Sequence[float] | np.ndarray, ppy: float, rf_annual: float = 0.0) -> float | None:
    r = _finite(returns) - rf_annual / ppy
    if r.size < 2:
        return None
    sd = float(r.std(ddof=1))
    if not sd > 0:
        return None
    return float(r.mean() / sd * math.sqrt(ppy))


def sortino(returns: Sequence[float] | np.ndarray, ppy: float, rf_annual: float = 0.0) -> float | None:
    r = _finite(returns) - rf_annual / ppy
    if r.size < 2:
        return None
    downside = math.sqrt(float(np.mean(np.minimum(r, 0.0) ** 2)))
    if not downside > 0:
        return None
    return float(r.mean() / downside * math.sqrt(ppy))


def max_drawdown(equity: Sequence[float] | np.ndarray) -> float:
    e = np.asarray(equity, dtype=float)
    if e.size == 0:
        return 0.0
    peak = np.maximum.accumulate(e)
    with np.errstate(divide="ignore", invalid="ignore"):
        dd = np.where(peak > 0, e / peak - 1.0, -1.0)
    return float(dd.min())


def cagr(equity: Sequence[float] | np.ndarray, index: pd.DatetimeIndex) -> float | None:
    e = np.asarray(equity, dtype=float)
    if e.size < 2 or not e[0] > 0:
        return None
    years = (index[-1] - index[0]).total_seconds() / SECONDS_PER_YEAR
    if years <= 0:
        return None
    if e[-1] <= 0:
        return -1.0
    return float((e[-1] / e[0]) ** (1.0 / years) - 1.0)


def trade_stats(pnls: Sequence[float]) -> dict[str, float | int | None]:
    p = np.asarray(pnls, dtype=float)
    wins, losses = p[p > 0], p[p < 0]
    return {
        "n_trades": int(p.size),
        "win_rate": float(wins.size / p.size) if p.size else None,
        "profit_factor": float(wins.sum() / -losses.sum()) if losses.size else None,
        "avg_trade": float(p.mean()) if p.size else None,
    }


def summarize(
    equity: np.ndarray,
    returns: np.ndarray,
    weights: np.ndarray,
    index: pd.DatetimeIndex,
    trade_pnls: Sequence[float],
    ppy: float,
    *,
    costs_total: float = 0.0,
    rf_annual: float = 0.0,
) -> dict[str, Any]:
    vol = float(_finite(returns).std(ddof=1) * math.sqrt(ppy)) if _finite(returns).size > 1 else None
    mdd = max_drawdown(equity)
    growth = cagr(equity, index)
    w = np.asarray(weights, dtype=float).reshape(len(index), -1)
    years = max((index[-1] - index[0]).total_seconds() / SECONDS_PER_YEAR, 1e-9) if len(index) > 1 else None
    turnover = float(np.abs(np.diff(w, axis=0)).sum() / years) if years else None
    return {
        "total_return": float(equity[-1] / equity[0] - 1.0) if equity[0] > 0 else None,
        "cagr": growth,
        "ann_vol": vol,
        "sharpe": sharpe(returns, ppy, rf_annual),
        "sortino": sortino(returns, ppy, rf_annual),
        "max_drawdown": mdd,
        "calmar": (growth / -mdd) if growth is not None and mdd < 0 else None,
        "exposure": float((np.abs(w) > 1e-12).any(axis=1).mean()) if len(w) else 0.0,
        "turnover": turnover,
        "costs_total": float(costs_total),
        "periods_per_year": float(ppy),
        **trade_stats(trade_pnls),
    }
