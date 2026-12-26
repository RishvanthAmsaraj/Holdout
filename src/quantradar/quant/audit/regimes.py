"""Regime-segmented performance (P3-11): bull/bear by the benchmark's 200-bar trend, high/low volatility by
the tercile of its realised volatility within the trailing year.

Timing: the return of bar t accrues from close t-1 to close t, so it is labelled with the regime known at
close t-1. A label computed from close t would already contain that return (a long book would score well in
"bull" bars by construction), so every mask is shifted by one bar."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

from quantradar.quant.regime import HIGH, LOW, trend_state, vol_percentile


@dataclass(frozen=True)
class RegimeStats:
    regime: str
    bars: int
    share: float  # of all bars
    ann_return: float | None
    sharpe: float | None  # annualised, net of costs
    counted: bool  # enough bars to judge (min_bars)


def regime_masks(benchmark_close: pd.Series) -> dict[str, np.ndarray]:
    """Per bar, the regime known at the previous close (the first bar has none)."""
    trend = np.asarray(trend_state(benchmark_close), dtype=float)
    vol = np.asarray(vol_percentile(benchmark_close), dtype=float)
    with np.errstate(invalid="ignore"):
        known = {"bull": trend > 0, "bear": trend < 0, "high-vol": vol > HIGH, "low-vol": vol <= LOW}
    return {name: np.concatenate([[False], mask[:-1]]) if mask.size else mask for name, mask in known.items()}


def regime_breakdown(
    returns: np.ndarray, benchmark_close: pd.Series, periods_per_year: float, *, min_bars: int = 126
) -> list[RegimeStats]:
    r = np.asarray(returns, dtype=float)
    masks = regime_masks(benchmark_close)  # on the whole history, so the 200-bar trend is known early
    out = []
    for name, mask in masks.items():
        m = np.asarray(mask, dtype=bool)[-len(r) :] if len(r) else np.zeros(0, dtype=bool)
        m = np.concatenate([np.zeros(len(r) - m.size, dtype=bool), m])  # bars before the benchmark: unlabelled
        seg = r[m]
        seg = seg[np.isfinite(seg)]
        n = int(seg.size)
        sd = float(seg.std(ddof=1)) if n > 1 else 0.0
        sharpe = float(seg.mean() / sd * math.sqrt(periods_per_year)) if n > 1 and sd > 0 else None
        ann = float(seg.mean() * periods_per_year) if n else None
        out.append(RegimeStats(name, n, n / len(r) if len(r) else 0.0, ann, sharpe, n >= min_bars))
    return out
