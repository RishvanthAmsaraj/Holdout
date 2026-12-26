"""Causal regime features (P3-08): a volatility percentile and a trend state, both from data up to t.

- ``vol_percentile``: where today's realised volatility (``window`` bars) ranks among the trailing
  ``lookback`` values (0..1).
- ``trend_state``: +1 when the close is above its ``window``-bar average and that average is rising over
  ``slope_window`` bars, -1 for the mirror image, 0 otherwise.
- ``labels``: "low-vol uptrend", "high-vol range"... used in intent hypotheses.

The look-ahead audit checks ``regime_features`` like any other feature pipeline.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

LOW, HIGH = 1.0 / 3.0, 2.0 / 3.0


def realized_vol(close: pd.Series, window: int = 20) -> pd.Series:
    return np.log(close.astype(float)).diff().rolling(window, min_periods=window).std(ddof=1)


def vol_percentile(close: pd.Series, window: int = 20, lookback: int = 252) -> np.ndarray:
    rv = realized_vol(close, window)
    return rv.rolling(lookback, min_periods=window).rank(pct=True).to_numpy()


def trend_state(close: pd.Series, window: int = 200, slope_window: int = 20) -> np.ndarray:
    c = close.astype(float)
    ma = c.rolling(window, min_periods=window).mean()
    rising, falling = ma > ma.shift(slope_window), ma < ma.shift(slope_window)
    out = np.where((c > ma) & rising, 1.0, np.where((c < ma) & falling, -1.0, 0.0))
    return np.where(ma.shift(slope_window).isna().to_numpy(), np.nan, out)


def regime_features(frame: pd.DataFrame) -> dict[str, np.ndarray]:
    close = frame["close"]
    return {"vol_pct": vol_percentile(close), "trend": trend_state(close)}


def labels(frame: pd.DataFrame) -> list[str | None]:
    f = regime_features(frame)
    out: list[str | None] = []
    for v, tr in zip(f["vol_pct"].tolist(), f["trend"].tolist(), strict=True):
        if v != v or tr != tr:  # NaN: not enough history yet
            out.append(None)
            continue
        vol = "low-vol" if v <= LOW else "high-vol" if v > HIGH else "mid-vol"
        trend = "uptrend" if tr > 0 else "downtrend" if tr < 0 else "range"
        out.append(f"{vol} {trend}")
    return out
