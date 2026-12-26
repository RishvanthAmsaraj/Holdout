"""What the book of today would have gone through: its weights held over the past year of daily prices.

History says nothing of tomorrow, and these are the holdings of now, not those of then. What it shows is which positions
move together, which one the book's swings come from, and how bad a day of the past year would be today.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any

import numpy as np
import pandas as pd

from quantradar.app.desk import Prices
from quantradar.data_hub.provider import Adjustment
from quantradar.execution.risk import PortfolioSnapshot

YEAR = 252
LEAST_DAYS = 40


def exposure(book: PortfolioSnapshot, prices: Prices, sectors: Mapping[str, str], now: datetime) -> dict[str, Any]:
    """Each position's share of equity, and, from stored prices, how the whole would have moved."""
    equity = float(book.equity)
    if equity <= 0:
        return {"equity": equity, "positions": [], "history": None}
    held: list[dict[str, Any]] = [
        {
            "symbol": s,
            "value": float(p.notional),
            "weight": float(p.notional) / equity,
            "asset_class": p.asset_class.value,
            "sector": sectors.get(s) or p.sector,
        }
        for s, p in sorted(book.positions.items(), key=lambda item: -abs(item[1].notional))
    ]
    return {
        "equity": equity,
        "cash": float(book.cash) / equity,
        "positions": held,
        "history": _history({h["symbol"]: h["weight"] for h in held}, prices, now),
    }


def _history(weights: Mapping[str, float], prices: Prices, now: datetime) -> dict[str, Any] | None:
    """What a year of these weights would have brought, day by day, dividends included. A position without enough prices
    of its own is left out, and named."""
    bars = prices.daily(list(weights), now, YEAR * 3 // 2, Adjustment.TOTAL_RETURN)
    known = [s for s in weights if len(bars.get(s, [])) > LEAST_DAYS]
    if not known:
        return None
    closes = pd.DataFrame({s: pd.Series({b["day"]: b["close"] for b in bars[s]}) for s in known})
    moves = closes.sort_index().ffill().pct_change().iloc[1:].dropna(how="any")
    a_year = 365 if any(date.fromisoformat(d).weekday() > 4 for d in moves.index) else YEAR  # coins have weekends
    moves = moves.tail(a_year)
    if len(moves) < LEAST_DAYS:
        return None
    w = np.array([weights[s] for s in known])
    each = moves[known].to_numpy() * w  # what each position would have added to the book, day by day
    whole = each.sum(axis=1)
    worst = np.argsort(whole)[:5]
    spread = float(whole.var())
    tail = np.sort(whole)[: max(1, round(len(whole) * 0.05))]
    return {
        "days": len(whole),
        "from": str(moves.index[0]),
        "to": str(moves.index[-1]),
        "without": sorted(set(weights) - set(known)),
        "var_95": max(0.0, -float(np.quantile(whole, 0.05))),
        "expected_shortfall": max(0.0, -float(tail.mean())),
        "swings_a_year": float(whole.std(ddof=1)) * float(np.sqrt(a_year)),
        "worst_days": [{"day": str(moves.index[i]), "loss": -float(whole[i])} for i in worst if whole[i] < 0],
        "share_of_swings": {
            s: float(np.mean((each[:, k] - each[:, k].mean()) * (whole - whole.mean()))) / spread if spread else 0.0
            for k, s in enumerate(known)
        },
        "together": _together(moves[known], known),
    }


def _together(moves: pd.DataFrame, symbols: Sequence[str]) -> dict[str, Any]:
    """How alike the daily moves of each pair were, from -1 to 1."""
    some = list(symbols)[:12]
    matrix = moves[some].corr().fillna(0.0).round(3)
    return {"symbols": some, "matrix": matrix.to_numpy().tolist()}
