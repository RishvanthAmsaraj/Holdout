"""What the look-ahead audit changes, and what it reports (P3-06): the bars after a cut, the radar signals not yet
known at it, and the names the symbols go by."""

from __future__ import annotations

import itertools
import secrets
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from quantradar.core.events import Provenance, RadarSignalEvent
from quantradar.core.ids import ulid_for
from quantradar.core.types import AssetClass, Direction
from quantradar.quant.strategies.base import known_at, micros, utc_micros, with_symbol

PERTURBATIONS = ("perturb", "shuffle", "nan")
RADAR_PERTURBATIONS = {"radar-long": Direction.LONG, "radar-short": Direction.SHORT}
EARLY_CUTS = (1, 10, 100)


@dataclass(frozen=True)
class Finding:
    subject: str
    kind: str  # features | strategy:vectorized | strategy:event | scaler | radar | state | column
    cut: int
    perturbation: str  # a perturbation or decoy by name | none | as-of | parity | carryover | computed | recorded
    first_index: int  # the first index <= cut whose value changed (-1: a run that raised, or no one index)
    detail: str


def perturb_after(frame: pd.DataFrame, t: int, how: str, rng: np.random.Generator) -> pd.DataFrame:
    """A copy of ``frame`` with every row after position ``t`` changed (numeric columns only)."""
    out = frame.copy()
    n = len(out) - t - 1
    if n <= 0:
        return out
    numeric = [
        c for c in out.columns if pd.api.types.is_numeric_dtype(out[c]) and not pd.api.types.is_bool_dtype(out[c])
    ]
    out[numeric] = out[numeric].astype(float)  # integer volume (vendor data) cannot hold NaN or noise
    tail = out.iloc[t + 1 :]
    if how == "nan":
        out.loc[tail.index, numeric] = np.nan
    elif how == "shuffle":
        order = rng.permutation(n)
        out.loc[tail.index, numeric] = tail[numeric].to_numpy()[order]
    elif how == "perturb":
        factor = np.exp(rng.normal(0.0, 0.05, size=(n, 1)))
        vals = tail[numeric].to_numpy(dtype=float) * factor + rng.normal(0.0, 0.01, size=(n, len(numeric)))
        prices = [c for c in ("open", "high", "low", "close") if c in numeric]
        frame_vals = pd.DataFrame(vals, index=tail.index, columns=numeric)
        if prices:
            frame_vals[prices] = frame_vals[prices].abs() + 1e-6
            if {"high", "low"} <= set(prices):
                hi = frame_vals[prices].max(axis=1)
                lo = frame_vals[prices].min(axis=1)
                frame_vals["high"], frame_vals["low"] = hi, lo
        if "volume" in numeric:
            frame_vals["volume"] = frame_vals["volume"].abs()
        out.loc[tail.index, numeric] = frame_vals.to_numpy()
    else:
        raise ValueError(f"unknown perturbation {how!r}")
    return out


def first_diff(a: np.ndarray, b: np.ndarray, upto: int) -> int | None:
    x, y = np.asarray(a, dtype=float)[: upto + 1], np.asarray(b, dtype=float)[: upto + 1]
    same = (x == y) | (np.isnan(x) & np.isnan(y))
    bad = np.flatnonzero(~same)
    return int(bad[0]) if bad.size else None


def default_cuts(n: int, warmup: int, count: int, rng: np.random.Generator) -> list[int]:
    """``count`` random cuts in [lo, n-2] (lo = max(warmup, 1)), plus lo, the middle, n-2 and the early cuts
    (bars 1, 10 and 100), so a leak confined to the first bars is caught whatever the warm-up."""
    hi = n - 2
    if hi < 1:
        return [max(0, n // 2)]
    lo = min(max(warmup, 1), hi)
    picks = set(rng.integers(lo, hi + 1, size=count).tolist()) | {lo, (lo + hi) // 2, hi}
    picks |= {c for c in EARLY_CUTS if c <= hi}
    return sorted(int(c) for c in picks)


# ---------------------------------------------------------------------- radar histories
def synthetic_radar(frame: pd.DataFrame, rng: np.random.Generator, *, every: int = 7) -> list[RadarSignalEvent]:
    """A seeded radar history for ``frame``'s symbol: about one signal per ``every`` bars, produced between
    bars, with inputs up to three bars old, mixed directions and convictions around the defaults."""
    symbol = str(frame.attrs.get("symbol") or "ASSET")
    index = pd.DatetimeIndex(frame.index)
    bars = index.tz_localize("UTC") if index.tz is None else index.tz_convert("UTC")
    if len(bars) < 3:
        return []
    step = (bars[1:] - bars[:-1]).median()
    out = []
    for i in range(2, len(bars), every):
        produced = bars[i] - step * float(rng.uniform(0.05, 0.95))
        out.append(_radar_signal(symbol, produced, produced - step * float(rng.uniform(0.0, 3.0)), rng))
    return out


def _radar_signal(symbol: str, produced: Any, as_of: Any, rng: np.random.Generator) -> RadarSignalEvent:
    return RadarSignalEvent(
        ts_event=pd.Timestamp(produced).to_pydatetime(),
        source="lookahead-audit",
        symbol=symbol,
        asset_class=AssetClass.EQUITY,
        direction=[Direction.LONG, Direction.SHORT, Direction.NEUTRAL][int(rng.integers(0, 3))],
        conviction=float(rng.choice([0.3, 0.55, 0.8, 0.95])),
        provenance=Provenance(synthesizer="rules"),
        as_of=pd.Timestamp(as_of).to_pydatetime(),
    )


def perturb_radar_after(
    signals: Sequence[RadarSignalEvent], frame: pd.DataFrame, t: int, direction: Direction
) -> list[RadarSignalEvent]:
    """Deterministic, at every cut: the signals known at bar t stay as they are; every later one is turned to
    ``direction`` at full conviction; and new ``direction`` signals are injected just after bar t's stamp (from
    inputs that predate the cut), half-way to the next bar, and just before the next bar's stamp. Run once
    with each direction, so a strategy that reads any of them one bar early (or reads ``as_of`` instead of
    when a signal was known) changes its target at or before t, whichever side its base is on (R3r2-04)."""
    index = pd.DatetimeIndex(frame.index)
    bars = index.tz_localize("UTC") if index.tz is None else index.tz_convert("UTC")
    cut_us = int(utc_micros(bars[t : t + 1])[0])
    step = (bars[1:] - bars[:-1]).median() if len(bars) > 1 else pd.Timedelta(days=1)
    nxt = bars[t + 1] if t + 1 < len(bars) else bars[t] + step
    out: list[RadarSignalEvent] = []
    for s in signals:
        if micros(known_at(s)) <= cut_us:
            out.append(s)
        else:
            out.append(s.model_copy(update={"direction": direction, "conviction": 1.0}))
    symbol = str(frame.attrs.get("symbol") or "ASSET")
    tick = pd.Timedelta(microseconds=1)
    for produced, inputs in (
        (bars[t] + tick, bars[t] - 3 * step),  # produced after the cut from inputs before it
        (bars[t] + (nxt - bars[t]) / 2, bars[t] + (nxt - bars[t]) / 2),
        (nxt - tick, nxt - tick),
    ):
        out.append(_injected(symbol, produced, inputs, direction))
    return out


def _injected(symbol: str, produced: Any, as_of: Any, direction: Direction) -> RadarSignalEvent:
    """A signal the audit adds; its ids and ingest time follow from its content, so a cut's perturbation is
    the same every time it is made."""
    ts = pd.Timestamp(produced).to_pydatetime()
    key = f"lookahead-audit|{symbol}|{ts.isoformat()}|{pd.Timestamp(as_of).isoformat()}|{direction}"
    return RadarSignalEvent(
        event_id=ulid_for(ts, key),
        signal_id=ulid_for(ts, key + "|signal"),
        ts_ingest=ts,
        ts_event=ts,
        source="lookahead-audit",
        symbol=symbol,
        asset_class=AssetClass.EQUITY,
        direction=direction,
        conviction=1.0,
        provenance=Provenance(synthesizer="rules"),
        as_of=pd.Timestamp(as_of).to_pydatetime(),
    )


# ---------------------------------------------------------------------- features and symbol names
def as_arrays(out: Mapping[str, np.ndarray] | pd.DataFrame) -> dict[str, np.ndarray]:
    if isinstance(out, pd.DataFrame):
        return {str(c): out[c].to_numpy(dtype=float) for c in out.columns if pd.api.types.is_numeric_dtype(out[c])}
    return {k: np.asarray(v, dtype=float) for k, v in out.items()}


_RELABELS = itertools.count()


def fresh_names(symbols: Iterable[str]) -> dict[str, str]:
    """A name for each symbol that no run has used before (R3r6-02)."""
    tag = f"{secrets.token_hex(4)}{next(_RELABELS)}"
    return {sym: f"{sym}.qa{tag}" for sym in symbols}


def renamed_bars(
    frames: Mapping[str, pd.DataFrame], radar: Sequence[RadarSignalEvent], names: Mapping[str, str] | None
) -> tuple[dict[str, pd.DataFrame], list[RadarSignalEvent]]:
    """The bars and radar signals under other symbol names (the same order), or as they are when ``names`` is
    None."""
    if names is None:
        return dict(frames), list(radar)
    renamed = {names[sym]: with_symbol(f, names[sym]) for sym, f in frames.items()}
    sigs = [s.model_copy(update={"symbol": names[s.symbol]}) if s.symbol in names else s for s in radar]
    return renamed, sigs
