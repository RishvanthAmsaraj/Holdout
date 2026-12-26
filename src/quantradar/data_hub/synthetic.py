"""Deterministic synthetic market data for tests, the offline demo and the overfitting gate.

All generators take a ``seed`` and use numpy's PCG64 ``Generator``. ``planted_signal`` produces a
persistent AR(1) feature ``signal`` that genuinely predicts the next bar's return (plus decoy features
that do not); with ``beta=0`` it is a random walk carrying the same columns.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from quantradar.core.storage.lake import Lake
from quantradar.data_hub.pit_store import PITStore

_BUSINESS_DAY_CLOSE = timedelta(hours=21)  # 16:00 New York ~ 21:00 UTC (fixed, for synthetic data only)


def _index(n: int, start: str) -> pd.DatetimeIndex:
    days = pd.bdate_range(start=start, periods=n, tz="UTC")
    return pd.DatetimeIndex(days + _BUSINESS_DAY_CLOSE, name="bar_end")


def _ohlcv(close: np.ndarray, rng: np.random.Generator, idx: pd.DatetimeIndex) -> pd.DataFrame:
    n = len(close)
    prev = np.concatenate([[close[0]], close[:-1]])
    open_ = prev * (1 + rng.normal(0, 0.002, n))
    hi = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.004, n)))
    lo = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.004, n)))
    vol = rng.integers(500_000, 5_000_000, n).astype(float)
    return pd.DataFrame({"open": open_, "high": hi, "low": lo, "close": close, "volume": vol}, index=idx)


def _labelled(frame: pd.DataFrame, name: str) -> pd.DataFrame:
    """Say what the bars are (``attrs["dataset"]``): a certification made on them records it, and LIVE never
    trades on one made on synthetic data."""
    frame.attrs["dataset"] = f"synthetic:{name}"
    return frame


def gbm(
    n: int, *, seed: int, s0: float = 100.0, mu: float = 0.0003, sigma: float = 0.012, start: str = "2015-01-02"
) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    rets = rng.normal(mu - 0.5 * sigma**2, sigma, n)
    close = s0 * np.exp(np.cumsum(rets))
    return _labelled(_ohlcv(close, rng, _index(n, start)), "gbm")


def regime_switching(
    n: int,
    *,
    seed: int,
    regimes: tuple[tuple[float, float], ...] = ((0.0006, 0.008), (-0.0008, 0.025)),
    p_stay: float = 0.985,
    s0: float = 100.0,
    start: str = "2015-01-02",
) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    state = np.empty(n, dtype=int)
    state[0] = 0
    for t in range(1, n):
        state[t] = state[t - 1] if rng.random() < p_stay else rng.integers(0, len(regimes))
    mus = np.array([r[0] for r in regimes])[state]
    sigmas = np.array([r[1] for r in regimes])[state]
    close = s0 * np.exp(np.cumsum(rng.normal(mus, sigmas)))
    df = _ohlcv(close, rng, _index(n, start))
    df["regime"] = state
    return _labelled(df, "regime_switching")


def planted_signal(
    n: int,
    *,
    seed: int,
    beta: float = 0.0019,
    phi: float = 0.95,
    sigma: float = 0.01,
    n_decoys: int = 3,
    s0: float = 100.0,
    start: str = "2010-01-04",
) -> pd.DataFrame:
    """r[t+1] = beta * signal[t] + eps. ``signal`` is AR(1) with unit variance and is observable at t.

    Each open is the previous close plus noise, so the whole predicted return accrues after the next open:
    the most favourable case for next-open fills, which is the premise of the certification panel (a real
    edge that survives costs). At the default beta the net daily Sharpe of trading the sign is about 0.14."""
    rng = np.random.default_rng(seed)

    def ar1(size: int) -> np.ndarray:
        x = np.empty(size)
        x[0] = rng.normal()
        shock = rng.normal(0.0, np.sqrt(1 - phi**2), size)
        for t in range(1, size):
            x[t] = phi * x[t - 1] + shock[t]
        return x

    signal = ar1(n)
    decoys = [ar1(n) for _ in range(n_decoys)]
    eps = rng.normal(0.0, sigma, n)
    rets = np.empty(n)
    rets[0] = eps[0]
    rets[1:] = beta * signal[:-1] + eps[1:]
    close = s0 * np.exp(np.cumsum(rets))
    df = _ohlcv(close, rng, _index(n, start))
    df["signal"] = signal
    for i, d in enumerate(decoys, start=1):
        df[f"decoy_{i}"] = d
    return _labelled(df, "planted_signal")


def corporate_actions_example(symbol: str, frame: pd.DataFrame, *, split_at: int, ratio: float = 2.0) -> pd.DataFrame:
    """A split effective at bar ``split_at`` (prices before it should be divided by ``ratio`` when adjusted)."""
    ex = frame.index[split_at].normalize()
    return pd.DataFrame(
        {
            "symbol": [symbol],
            "action": ["split"],
            "ex_date": [ex],
            "ratio": [ratio],
            "amount": [0.0],
            "announced_at": [ex - pd.Timedelta(days=14)],
            "knowledge_ts": [ex],
            "source": ["synthetic"],
            "revision": [0],
        }
    )


def to_bar_records(
    frame: pd.DataFrame,
    symbol: str,
    *,
    timeframe: str = "1d",
    source: str = "synthetic",
    knowledge_lag: timedelta = timedelta(0),
    bar_length: timedelta = timedelta(hours=6, minutes=30),
) -> pd.DataFrame:
    """Convert an OHLCV frame indexed by ``bar_end`` into PIT store records."""
    bar_end = pd.DatetimeIndex(frame.index)
    out = pd.DataFrame(
        {
            "symbol": symbol,
            "timeframe": timeframe,
            "bar_start": bar_end - bar_length,
            "bar_end": bar_end,
            "open": frame["open"].to_numpy(),
            "high": frame["high"].to_numpy(),
            "low": frame["low"].to_numpy(),
            "close": frame["close"].to_numpy(),
            "volume": frame["volume"].to_numpy(),
            "knowledge_ts": bar_end + knowledge_lag,
            "source": source,
            "revision": 0,
        }
    )
    return out.reset_index(drop=True)


def frame_digest(frame: pd.DataFrame) -> str:
    """Stable digest of a frame's values (rounded to 10 dp) for golden-output tests."""
    import hashlib

    arr = np.round(frame.select_dtypes("number").to_numpy(dtype=float), 10)
    return hashlib.sha256(arr.tobytes()).hexdigest()[:16]


class FixtureProvider(PITStore):
    """A PIT store over a fixture lake directory (tests and the offline demo)."""

    id = "fixtures"

    def __init__(self, root: Path | str) -> None:
        super().__init__(Lake(root))
