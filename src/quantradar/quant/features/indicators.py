"""Causal technical indicators (the value at t uses data up to and including t only).

Ported from the legacy bot with fixes (audit L11): RSI is 100 (not 50) when there are no losses and stays
NaN during its warm-up (the legacy filled it with 50); ADX smooths the true range once. Wilder smoothing is
the textbook form, as in TA-Lib: seeded with the simple mean of the first ``period`` values, then
``avg_t = avg_{t-1} + (x_t - avg_{t-1}) / period``. The true range and directional movement need the
previous bar, so they are undefined (NaN) on the first bar.

Every function is causal; ``tests/quant/test_indicators.py`` checks that perturbing bars after t leaves the
values at t bit-identical, and the look-ahead audit checks the full panel.
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def sma(series: pd.Series, period: int) -> pd.Series:
    return series.rolling(window=period, min_periods=period).mean()


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False, min_periods=period).mean()


def wilder_array(x: np.ndarray, period: int) -> np.ndarray:
    """Wilder smoothing of a 1-D array. NaN until ``period`` consecutive values exist; after the seed a NaN
    input holds the previous average."""
    if period < 1:
        raise ValueError("period must be >= 1")
    values = np.asarray(x, dtype=float)
    out = np.full(values.shape, np.nan)
    run, seed_end = 0, -1
    for i, v in enumerate(values.tolist()):
        run = run + 1 if v == v else 0  # v == v is False only for NaN
        if run == period:
            seed_end = i
            break
    if seed_end < 0:
        return out
    avg = float(np.mean(values[seed_end - period + 1 : seed_end + 1]))
    out[seed_end] = avg
    inv = 1.0 / period
    for i in range(seed_end + 1, len(values)):
        v = float(values[i])
        if v == v:
            avg = avg + (v - avg) * inv
        out[i] = avg
    return out


def wilder(series: pd.Series, period: int) -> pd.Series:
    return pd.Series(wilder_array(series.to_numpy(dtype=float), period), index=series.index)


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    avg_gain = wilder(delta.clip(lower=0.0), period)
    avg_loss = wilder(-delta.clip(upper=0.0), period)
    rs = avg_gain / avg_loss
    out = 100.0 - 100.0 / (1.0 + rs)
    out = out.where(avg_loss != 0, 100.0)  # only gains: RSI is 100 by definition
    out = out.where(~((avg_loss == 0) & (avg_gain == 0)), 50.0)  # flat: neutral
    return out.where(avg_gain.notna() & avg_loss.notna())


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    line = ema(close, fast) - ema(close, slow)
    sig = ema(line, signal)
    return pd.DataFrame({"macd": line, "signal": sig, "hist": line - sig})


def bollinger(close: pd.Series, period: int = 20, num_std: float = 2.0) -> pd.DataFrame:
    mid = sma(close, period)
    std = close.rolling(window=period, min_periods=period).std(ddof=0)
    upper, lower = mid + num_std * std, mid - num_std * std
    width = upper - lower
    return pd.DataFrame(
        {
            "bb_middle": mid,
            "bb_upper": upper,
            "bb_lower": lower,
            "bb_bandwidth": width / mid,
            "bb_percent_b": (close - lower) / width.replace(0.0, np.nan),
        }
    )


def true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    """Wilder's true range; undefined on the first bar (it needs the previous close)."""
    prev = close.shift(1)
    tr = pd.concat([high - low, (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
    return tr.where(prev.notna())


def atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    return wilder(true_range(high, low, close), period)


def adx(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.DataFrame:
    up, down = high.diff(), -low.diff()
    plus_dm = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=high.index).where(up.notna())
    minus_dm = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=high.index).where(down.notna())
    tr = wilder(true_range(high, low, close), period)  # smoothed once
    plus_di = 100.0 * wilder(plus_dm, period) / tr
    minus_di = 100.0 * wilder(minus_dm, period) / tr
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    return pd.DataFrame({"+DI": plus_di, "-DI": minus_di, "ADX": wilder(dx, period)})


def realized_vol(close: pd.Series, period: int = 20, periods_per_year: int = 252) -> pd.Series:
    return np.log(close).diff().rolling(period, min_periods=period).std(ddof=1) * np.sqrt(periods_per_year)


def vwap(high: pd.Series, low: pd.Series, close: pd.Series, volume: pd.Series) -> pd.Series:
    """Cumulative VWAP over the given window (pass one session of intraday bars)."""
    typical = (high + low + close) / 3.0
    return (typical * volume).cumsum() / volume.cumsum().replace(0.0, np.nan)


def add_all(
    df: pd.DataFrame,
    *,
    sma_fast: int = 20,
    sma_slow: int = 50,
    ema_fast: int = 12,
    ema_slow: int = 26,
    rsi_period: int = 14,
    macd_signal: int = 9,
    bb_period: int = 20,
    bb_std: float = 2.0,
    atr_period: int = 14,
    adx_period: int = 14,
) -> pd.DataFrame:
    """Attach the standard indicator panel to an OHLCV frame with lower-case columns."""
    close, high, low = df["close"], df["high"], df["low"]
    out = df.copy()
    out["sma_fast"], out["sma_slow"] = sma(close, sma_fast), sma(close, sma_slow)
    out["ema_fast"], out["ema_slow"] = ema(close, ema_fast), ema(close, ema_slow)
    out["rsi"] = rsi(close, rsi_period)
    m = macd(close, ema_fast, ema_slow, macd_signal)
    out["macd"], out["macd_signal"], out["macd_hist"] = m["macd"], m["signal"], m["hist"]
    b = bollinger(close, bb_period, bb_std)
    for col in b:
        out[col] = b[col]
    out["atr"] = atr(high, low, close, atr_period)
    a = adx(high, low, close, adx_period)
    out["adx"], out["plus_di"], out["minus_di"] = a["ADX"], a["+DI"], a["-DI"]
    return out


def snapshot(df: pd.DataFrame) -> dict[str, float | None]:
    """Precomputed technicals at the last bar, for dossiers (an LLM is never asked to compute these)."""
    if df.empty:
        return {}
    close = df["close"].astype(float)
    last = float(close.iloc[-1])

    def ret(n: int) -> float | None:
        return float(close.iloc[-1] / close.iloc[-1 - n] - 1.0) if len(close) > n else None

    def last_of(series: pd.Series) -> float | None:
        v = series.iloc[-1]
        return None if pd.isna(v) else float(v)

    s20, s50 = sma(close, 20), sma(close, 50)
    window = close.iloc[-252:]
    out: dict[str, float | None] = {
        "last": last,
        "ret_1d": ret(1),
        "ret_5d": ret(5),
        "ret_20d": ret(20),
        "rsi_14": last_of(rsi(close, 14)),
        "realized_vol_20d": last_of(realized_vol(close, 20)),
        "dist_sma20": (last / float(s20.iloc[-1]) - 1.0) if not pd.isna(s20.iloc[-1]) else None,
        "dist_sma50": (last / float(s50.iloc[-1]) - 1.0) if not pd.isna(s50.iloc[-1]) else None,
        "high_52w": float(window.max()),
        "low_52w": float(window.min()),
    }
    if {"high", "low"} <= set(df.columns):
        a = last_of(atr(df["high"].astype(float), df["low"].astype(float), close, 14))
        out["atr_14_pct"] = a / last if a is not None and last else None
    return out
