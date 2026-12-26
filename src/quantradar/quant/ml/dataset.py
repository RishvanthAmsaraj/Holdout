"""Causal ML datasets: features known at t, labels that end after t (P3-07, audit QP7).

- ``lagged_features``: trailing log returns at several lags plus trailing volatility and momentum; the value
  at t uses closes up to t only.
- ``next_return``: the label for row t is the log return from t to t + horizon. It is only known at
  t + horizon, so training must purge rows whose label window overlaps the test block (``audit.cv``).
- ``windows``: sequences for recurrent models; the window for row t ends at t (never after it).
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
import pandas as pd


def lagged_features(frame: pd.DataFrame, lags: Sequence[int] = (1, 2, 5, 10, 20)) -> pd.DataFrame:
    close = frame["close"].astype(float)
    logret = np.log(close).diff()
    out = {f"ret_lag{lag}": logret.shift(lag - 1) for lag in lags}  # ret_lag1 is the return ending at t
    out["vol_20"] = logret.rolling(20, min_periods=20).std(ddof=1)
    out["mom_20"] = close.pct_change(20, fill_method=None)
    return pd.DataFrame(out, index=frame.index)


def next_return(frame: pd.DataFrame, horizon: int = 1) -> pd.Series:
    close = frame["close"].astype(float)
    return np.log(close.shift(-horizon) / close).rename(f"next_ret_{horizon}")


def windows(x: np.ndarray, lookback: int) -> np.ndarray:
    """(n - lookback + 1, lookback, features); window j covers rows j..j+lookback-1 and is the input for
    row j + lookback - 1 (its last row)."""
    arr = np.asarray(x, dtype=float)
    if arr.ndim == 1:
        arr = arr[:, None]
    if lookback < 1 or lookback > len(arr):
        raise ValueError("lookback must be between 1 and the number of rows")
    return np.lib.stride_tricks.sliding_window_view(arr, (lookback, arr.shape[1]))[:, 0]
