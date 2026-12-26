"""P3-03: the indicator library is causal and uses single, SMA-seeded Wilder smoothing."""

from __future__ import annotations

import numpy as np
import pandas as pd
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from quantradar.quant.features import indicators as ind


def _frame(rets: np.ndarray, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rets))
    prev = np.concatenate([[close[0]], close[:-1]])
    o = prev * (1 + rng.normal(0, 0.002, len(close)))
    h = np.maximum(o, close) * (1 + np.abs(rng.normal(0, 0.004, len(close))))
    lo = np.minimum(o, close) * (1 - np.abs(rng.normal(0, 0.004, len(close))))
    idx = pd.bdate_range("2020-01-01", periods=len(close), tz="UTC")
    return pd.DataFrame(
        {
            "open": o,
            "high": h,
            "low": lo,
            "close": close,
            "volume": rng.integers(1_000, 9_000, len(close)).astype(float),
        },
        index=idx,
    )


def _all(df: pd.DataFrame) -> dict[str, np.ndarray]:
    c, h, lo, v = df["close"], df["high"], df["low"], df["volume"]
    out = {k: s.to_numpy(dtype=float) for k, s in ind.add_all(df).items()}
    out["wilder"] = ind.wilder(c, 10).to_numpy()
    out["realized_vol"] = ind.realized_vol(c).to_numpy()
    out["vwap"] = ind.vwap(h, lo, c, v).to_numpy()
    out["tr"] = ind.true_range(h, lo, c).to_numpy()
    return out


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(seed=st.integers(0, 10_000), cut=st.integers(30, 180), how=st.sampled_from(["scale", "nan", "shuffle"]))
def test_values_at_t_ignore_bars_after_t(seed: int, cut: int, how: str) -> None:
    rng = np.random.default_rng(seed)
    df = _frame(rng.normal(0, 0.02, 200), seed)
    changed = df.copy()
    tail = changed.index[cut + 1 :]
    if how == "scale":
        changed.loc[tail, ["open", "high", "low", "close"]] *= 1.7
    elif how == "nan":
        changed.loc[tail, :] = np.nan
    else:
        changed.loc[tail, :] = changed.loc[tail, :].to_numpy()[rng.permutation(len(tail))]
    a, b = _all(df), _all(changed)
    for k in a:
        x, y = a[k][: cut + 1], b[k][: cut + 1]
        assert np.array_equal(x, y, equal_nan=True), k


def test_rsi_is_100_without_losses_and_0_without_gains() -> None:
    up = pd.Series(np.linspace(100, 200, 60))
    assert (ind.rsi(up, 14).dropna() == 100.0).all()
    assert (ind.rsi(up[::-1].reset_index(drop=True), 14).dropna() == 0.0).all()
    flat = pd.Series(np.full(40, 50.0))
    assert np.isnan(ind.rsi(flat, 14).to_numpy()[20:]).all() or (ind.rsi(flat, 14).dropna() == 50.0).all()


def _reference_adx(h: np.ndarray, lo: np.ndarray, c: np.ndarray, n: int) -> tuple[np.ndarray, ...]:
    """Wilder (1978), by the book: smoothed sums seeded with the first n values, ADX seeded with the mean of
    the first n DX values, each smoothed exactly once."""
    size = len(c)
    tr, pdm, mdm = np.full(size, np.nan), np.full(size, np.nan), np.full(size, np.nan)
    for i in range(1, size):
        tr[i] = max(h[i] - lo[i], abs(h[i] - c[i - 1]), abs(lo[i] - c[i - 1]))
        up, down = h[i] - h[i - 1], lo[i - 1] - lo[i]
        pdm[i] = up if up > down and up > 0 else 0.0
        mdm[i] = down if down > up and down > 0 else 0.0
    s_tr, s_p, s_m = (np.full(size, np.nan) for _ in range(3))
    s_tr[n], s_p[n], s_m[n] = tr[1 : n + 1].sum(), pdm[1 : n + 1].sum(), mdm[1 : n + 1].sum()
    for i in range(n + 1, size):
        s_tr[i] = s_tr[i - 1] - s_tr[i - 1] / n + tr[i]
        s_p[i] = s_p[i - 1] - s_p[i - 1] / n + pdm[i]
        s_m[i] = s_m[i - 1] - s_m[i - 1] / n + mdm[i]
    pdi, mdi = 100 * s_p / s_tr, 100 * s_m / s_tr
    dx = 100 * np.abs(pdi - mdi) / (pdi + mdi)
    adx = np.full(size, np.nan)
    adx[2 * n - 1] = dx[n : 2 * n].mean()
    for i in range(2 * n, size):
        adx[i] = (adx[i - 1] * (n - 1) + dx[i]) / n
    return pdi, mdi, adx


def test_adx_matches_wilders_procedure() -> None:
    df = _frame(np.random.default_rng(7).normal(0, 0.015, 300), 7)
    got = ind.adx(df["high"], df["low"], df["close"], 14)
    pdi, mdi, adx = _reference_adx(*(df[k].to_numpy() for k in ("high", "low", "close")), 14)
    for col, ref in (("+DI", pdi), ("-DI", mdi), ("ADX", adx)):
        mine = got[col].to_numpy()
        assert np.array_equal(np.isnan(mine), np.isnan(ref)), col
        assert np.allclose(mine[~np.isnan(ref)], ref[~np.isnan(ref)], rtol=1e-10, atol=1e-10), col


def test_wilder_seed_and_nan_hold() -> None:
    x = np.array([np.nan, 1.0, 2.0, 3.0, 4.0, np.nan, 6.0])
    out = ind.wilder_array(x, 3)
    assert np.isnan(out[:3]).all()
    assert out[3] == 2.0  # SMA seed of the first 3 values
    assert out[4] == 2.0 + (4.0 - 2.0) / 3
    assert out[5] == out[4]  # a missing value holds the average
    assert np.isclose(out[6], out[5] + (6.0 - out[5]) / 3)


def test_bollinger_and_macd_shapes() -> None:
    df = _frame(np.random.default_rng(1).normal(0, 0.01, 120))
    b = ind.bollinger(df["close"], 20, 2.0)
    assert {"bb_upper", "bb_lower", "bb_percent_b"} <= set(b.columns)
    m = ind.macd(df["close"])
    assert np.allclose(m["hist"].dropna(), (m["macd"] - m["signal"]).dropna())
    snap = ind.snapshot(df)
    assert all(v is None or np.isfinite(v) for v in snap.values())
