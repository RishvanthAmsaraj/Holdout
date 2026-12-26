"""A transparent market-regime read from the radar's own price snapshots (no model, no LLM).

Trend is the 24h and 7d change of the asset class's benchmarks; volatility is the realised volatility of
hourly returns relative to its own 30-day history; breadth is the share of watchlist symbols up on the
day. Each input is reported next to the label so a reader (human or agent) can check the call.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from quantradar.radar.store import RadarStore

BENCHMARKS = {"crypto": ("BTC", "ETH"), "equity": ("SPY", "QQQ")}


@dataclass
class RegimeRead:
    asset_class: str
    label: str
    as_of: datetime
    inputs: dict[str, float | None] = field(default_factory=dict)
    explanation: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_class": self.asset_class,
            "label": self.label,
            "as_of": self.as_of.isoformat(),
            "inputs": self.inputs,
            "explanation": self.explanation,
            "sources": self.sources,
        }


def raw_series(
    store: RadarStore, symbol: str, now: datetime, days: int = 30, *, asset_class: str | None = None
) -> pd.Series:
    """Price snapshots observed in the ``days`` before ``now`` (never after it), indexed by observation time."""
    pts = store.price_series(symbol, now - timedelta(days=days), until=now, asset_class=asset_class)
    if not pts:
        return pd.Series(dtype=float)
    s = pd.Series([p for _, p in pts], index=pd.DatetimeIndex([t for t, _ in pts]))
    return s[~s.index.duplicated(keep="last")]


def hourly_series(store: RadarStore, symbol: str, now: datetime, days: int = 30) -> pd.Series:
    """Hourly closes. Buckets are labelled by their END ((14:00, 15:00] -> 15:00), so a label never precedes
    the data it summarises; the last bucket is clipped to ``now``."""
    s = raw_series(store, symbol, now, days)
    if s.empty:
        return s
    out = s.resample("1h", label="right", closed="right").last().dropna()
    stamp = pd.Timestamp(now)
    return out.set_axis(out.index.where(out.index <= stamp, stamp))


def daily_bars(
    store: RadarStore, symbol: str, now: datetime, days: int = 400, *, asset_class: str | None = None
) -> pd.DataFrame:
    """Daily OHLC (UTC days) built from the snapshots observed up to ``now``; today's bar is partial."""
    s = raw_series(store, symbol, now, days, asset_class=asset_class)
    if s.empty:
        return pd.DataFrame(columns=["open", "high", "low", "close"])
    g = s.groupby(s.index.floor("1D"))
    return pd.DataFrame({"open": g.first(), "high": g.max(), "low": g.min(), "close": g.last()})


def _change(s: pd.Series, now: datetime, delta: timedelta) -> float | None:
    if s.empty:
        return None
    past = s[s.index <= pd.Timestamp(now - delta)]
    if past.empty:
        return None
    return float(s.iloc[-1] / past.iloc[-1] - 1.0)


def market_regime(store: RadarStore, asset_class: str, now: datetime) -> RegimeRead:
    read = RegimeRead(asset_class=asset_class, label="unknown", as_of=now, sources=["radar.price_snapshots"])
    trends, vol_ratio = [], None
    for sym in BENCHMARKS.get(asset_class, ()):
        s = hourly_series(store, sym, now)
        d1, d7 = _change(s, now, timedelta(hours=24)), _change(s, now, timedelta(days=7))
        read.inputs[f"{sym}_change_24h"] = d1
        read.inputs[f"{sym}_change_7d"] = d7
        if d1 is not None:
            trends.append(d1 if d7 is None else 0.5 * d1 + 0.5 * d7 / 3.0)
        rets = np.log(s).diff().dropna()
        if len(rets) >= 48 and vol_ratio is None:
            recent, base = float(rets.iloc[-24:].std()), float(rets.std())
            vol_ratio = recent / base if base > 0 else None
            read.inputs[f"{sym}_vol_ratio_24h_vs_30d"] = vol_ratio
    ups, total = 0, 0
    for ac, sym in store.watchlist():
        if ac != asset_class:
            continue
        chg = _change(hourly_series(store, sym, now, days=2), now, timedelta(hours=24))
        if chg is not None:
            total += 1
            ups += chg > 0
    breadth = ups / total if total else None
    read.inputs["breadth_up_24h"] = breadth
    if not trends:
        read.explanation.append("not enough price history yet; run a few sweeps first")
        return read
    trend = sum(trends) / len(trends)
    read.inputs["trend_score"] = trend
    if vol_ratio is not None and vol_ratio > 1.8:
        read.label = "high_volatility"
        read.explanation.append(f"recent hourly volatility is {vol_ratio:.1f}x its 30-day norm")
    elif trend > 0.01 and (breadth is None or breadth >= 0.5):
        read.label = "risk_on"
    elif trend < -0.01 and (breadth is None or breadth <= 0.5):
        read.label = "risk_off"
    else:
        read.label = "neutral"
    read.explanation.append(
        f"benchmark trend score {trend:+.2%}"
        + (f", {breadth:.0%} of the watchlist up on the day" if breadth is not None else "")
    )
    read.inputs = {
        k: (None if v is None or not math.isfinite(v) else round(float(v), 6)) for k, v in read.inputs.items()
    }
    return read
