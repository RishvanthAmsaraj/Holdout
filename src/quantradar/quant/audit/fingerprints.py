"""What identifies a parameter set, a dataset and the terms of a backtest, as the trial registry and certifications
file them."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

from quantradar.core.events import RadarSignalEvent
from quantradar.quant.strategies.base import BAR_FIELDS, utc_micros

if TYPE_CHECKING:
    from quantradar.quant.backtest.costs import CostModel
    from quantradar.quant.backtest.engine import BacktestConfig

type Bars = pd.DataFrame | Mapping[str, pd.DataFrame]
WEEK_S = 7 * 86_400
FORTNIGHT_S = 2 * WEEK_S  # data whose newest bar is no older than this is up to date: holidays, a week's pause
_RADAR_FIELDS = {"symbol", "direction", "conviction", "as_of", "ts_event", "horizon", "levels"}


def _digest(value: Any) -> str:
    blob = json.dumps(value, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:24]


def params_hash(params: Mapping[str, Any]) -> str:
    """Stable across runs and dict order (JSON with sorted keys; tuples and lists alike)."""
    return _digest(params)


def canonical_params(strategy_id: str, params: Mapping[str, Any]) -> dict[str, Any]:
    """The validated parameter set, defaults included, as JSON values: what identifies a trial and a
    certification. Raises ``ValueError`` for an unknown strategy or invalid parameters."""
    from quantradar.quant.strategies import build_strategy

    try:
        strategy = build_strategy(strategy_id, **dict(params))
    except KeyError as exc:
        raise ValueError(str(exc)) from exc
    model = strategy.params
    return model.model_dump(mode="json") if hasattr(model, "model_dump") else dict(params)


def terms_hash(costs: CostModel, config: BacktestConfig, allocation: Mapping[str, float] | None = None) -> str:
    """What a run was charged and allowed: the returns of two runs can be compared only when this is the same."""
    split = None if allocation is None else {str(k): float(v) for k, v in allocation.items()}
    return _digest({"costs": costs.model_dump(mode="json"), "config": asdict(config), "allocation": split})


def _frames(data: Bars) -> dict[str, pd.DataFrame]:
    return {str(data.attrs.get("symbol") or "ASSET"): data} if isinstance(data, pd.DataFrame) else dict(data)


def data_fingerprint(data: Bars, radar: Sequence[RadarSignalEvent] = ()) -> str:
    """A stable identity for a dataset: symbols, timestamps, every column's values and the radar history
    (the fields a strategy can read, not ids or ingest times). Without ``radar`` it is the bars' identity
    (``bars_hash``)."""
    frames = _frames(data)
    h = hashlib.sha256()
    for sym in sorted(frames):
        f = frames[sym]
        h.update(f"\x00symbol={sym}".encode())
        h.update(utc_micros(f.index).tobytes())
        for col in sorted(f.columns, key=str):
            h.update(f"\x00col={col}".encode())
            series = f[col]
            if pd.api.types.is_numeric_dtype(series) and not pd.api.types.is_bool_dtype(series):
                h.update(np.ascontiguousarray(series.to_numpy(dtype=float)).tobytes())
            else:
                h.update(pd.util.hash_pandas_object(series, index=False).to_numpy().tobytes())
    for sig in sorted(radar, key=lambda s: s.model_dump_json(include=_RADAR_FIELDS)):
        h.update(sig.model_dump_json(include=_RADAR_FIELDS).encode())
    return h.hexdigest()[:24]


def bars_extent(data: Bars) -> dict[str, list[int]]:
    """Each symbol's first and last bar (UTC microseconds): where research on these bars was done, whatever
    other columns the frames carry (R3r6-04)."""
    out: dict[str, list[int]] = {}
    for sym, frame in _frames(data).items():
        if len(frame):
            stamps = utc_micros(frame.index)
            out[str(sym)] = [int(stamps.min()), int(stamps.max())]
    return out


def course(data: Bars, radar: Sequence[RadarSignalEvent] = ()) -> dict[str, Any]:
    """What tells whether other data is this some time later (``continues``): the symbols and columns, the first and
    the last bar (UTC seconds), for each calendar quarter that lies between a weighted sum of every column, and for each
    week what the radar said in it. Each bar of each symbol has a weight of its own (``_weights``), so no two columns,
    and no two symbols, that hold something else come to the same sums (R3r9-01). Empty where nothing can tell."""
    frames = {s: f for s, f in _frames(data).items() if len(f) > 1}
    if not frames:
        return {}
    more = sorted({str(c) for f in frames.values() for c in f.columns} - set(BAR_FIELDS))
    sums: dict[int, np.ndarray] = {}
    for symbol, frame in frames.items():
        if any(c in frame.columns and not pd.api.types.is_numeric_dtype(frame[c]) for c in more):
            return {}
        stamps, index = utc_micros(frame.index), pd.DatetimeIndex(frame.index)
        with np.errstate(all="ignore"):
            log = {c: np.log(frame[c].to_numpy(dtype=float)) for c in ("open", "high", "low", "close")}
            volume = np.log1p(frame["volume"].to_numpy(dtype=float))
        wicks = [log[c][1:] - log["close"][1:] for c in ("open", "high", "low")]
        told = [np.diff(log["close"]), *wicks, np.diff(volume)]
        for c in more:
            held = (
                _in_proportion(frame[c].to_numpy(dtype=float)[1:])
                if c in frame.columns
                else np.full(len(frame) - 1, np.nan)
            )
            told += [held, ~np.isfinite(held)]
        quarter = np.asarray(index.year * 4 + index.quarter - 1)[1:]
        nth, weights = quarter - quarter[0], _weights(stamps[1:], symbol)
        if (nth < 0).any():
            return {}
        each = np.column_stack([np.bincount(nth, weights * np.where(np.isfinite(x), x, 0.0)) for x in told])
        for k in range(1, len(each) - 1):  # the first and the last quarter are cut off
            sums[int(quarter[0]) + k] = sums.get(int(quarter[0]) + k, 0.0) + each[k]
    ends = [int(t) // 1_000_000 for f in frames.values() for t in utc_micros(f.index)[[0, -1]]]
    heard: dict[int, list[str]] = {}
    for signal in radar:
        week = int(signal.ts_event.timestamp()) // WEEK_S
        heard.setdefault(week, []).append(signal.model_dump_json(include=_RADAR_FIELDS))
    return {
        "symbols": sorted(frames),
        "columns": more,
        "from": min(ends),
        "to": max(ends),
        "quarters": {str(q): [float(f"{x:.12g}") for x in row] for q, row in sorted(sums.items())},
        "radar": {str(week): _digest(sorted(said))[:10] for week, said in sorted(heard.items())},
    }


def _in_proportion(x: np.ndarray) -> np.ndarray:
    """``x`` with whatever is over a billion times its median taken for the infinity or the gap that it stands for
    (``np.nan_to_num``, a fill value): in a sum nothing else would be left of the column (R3r11-01)."""
    some = np.abs(x[np.isfinite(x) & (x != 0)])
    return np.where(np.abs(x) > 1e9 * np.median(some), np.inf, x) if len(some) else x


def _weights(stamps: np.ndarray, symbol: str) -> np.ndarray:
    """A fixed number for each bar of ``symbol``, from 0.5 to 1.5 in size and of either sign (splitmix64)."""
    seed = int.from_bytes(hashlib.sha256(symbol.encode()).digest()[:8], "little")
    x = stamps.astype(np.uint64) + np.uint64(seed)
    x = (x ^ (x >> np.uint64(30))) * np.uint64(0xBF58476D1CE4E5B9)
    x = (x ^ (x >> np.uint64(27))) * np.uint64(0x94D049BB133111EB)
    x ^= x >> np.uint64(31)
    size = 0.5 + (x >> np.uint64(12)).astype(float) / 2.0**52
    return np.where(x & np.uint64(1), size, -size)


def continues(later: Mapping[str, Any], at: float, first: Mapping[str, Any], first_at: float) -> bool:
    """Is ``later``, used at ``at`` (UTC seconds), the data that ``first`` was at ``first_at``? A certificate is made
    again as time passes, and that is no choice among datasets. So ``later`` has to be up to date, its end moved on no
    further than the clock did, its beginning alike or along with it, and what both hold has to be the same, quarter by
    quarter (two at least), up to what an adjustment for one dividend more rounds otherwise. Where there is no newer bar
    only the last, unfinished quarter may differ: a vendor corrects yesterday's volume.

    ``first`` is the first of its kind, never one that continued it: small steps would add up to any window."""
    if not later or not first or any(later[k] != first[k] for k in ("symbols", "columns")):
        return False
    start, end = later["from"] - first["from"], later["to"] - first["to"]
    current = 0 <= at - later["to"] <= FORTNIGHT_S
    if not (current and 0 <= end <= at - first_at + FORTNIGHT_S and 0 <= start <= end + FORTNIGHT_S):
        return False
    return _alike(later, first, moved_along=start > 0, newer=end > 0)


def begins(part: Mapping[str, Any], part_at: float, whole: Mapping[str, Any], at: float) -> bool:
    """Is ``part``, used at ``part_at``, the beginning of ``whole``, used at ``at``? Whoever searches on it with the
    rest kept back, and then certifies on all of it, has not chosen among datasets (R5f-03). So they start alike, up to
    the time that went by, what both hold is the same, and ``whole`` goes on to the present: a search that stopped
    widening where it looked good did choose."""
    if not part or not whole or any(part[k] != whole[k] for k in ("symbols", "columns")):
        return False
    start = whole["from"] - part["from"]
    if not (0 <= at - whole["to"] <= FORTNIGHT_S and part["to"] < whole["to"]):
        return False
    alike_from_the_start = 0 <= start <= max(0.0, at - part_at) + FORTNIGHT_S
    return alike_from_the_start and _alike(whole, part, moved_along=start > 0, newer=True)


def _alike(later: Mapping[str, Any], first: Mapping[str, Any], *, moved_along: bool, newer: bool) -> bool:
    """Is what both hold the same, quarter by quarter (two at least), and what the radar said in each week?"""
    whole = range(later["from"] // WEEK_S + 1, first["to"] // WEEK_S)  # the weeks that both have to the end
    if any(later["radar"].get(str(w)) != first["radar"].get(str(w)) for w in whole):
        return False
    both = sorted(later["quarters"].keys() & first["quarters"].keys(), key=int)
    if moved_along:  # a window that did can hold the warm-up of a column in its first quarter
        both = both[1:]
    if len(both) < 2:
        return False
    a, b = (np.array([side["quarters"][q] for q in both], dtype=float) for side in (later, first))
    # against the size of each column, some being counted in billionths (R3r10-01), in its median quarter: one that is
    # out of proportion says nothing of the others (R3r11-01). A factor of prices in four digits moves by 3e-4 of that
    # when they are adjusted, one over 61 days instead of 60 by a fifth. What is missing has to be missing in both
    slack = 1e-6 * np.abs(b)
    slack[:, :5] += 1e-9 * np.median(np.abs(b[:, :5]), axis=0)
    slack[:, 5::2] += 5e-4 * np.median(np.abs(b[:, 5::2]), axis=0)
    if newer:
        slack[:, :5] = 0.05 * np.sqrt(np.mean(b[:, :5] ** 2, axis=0))
    return bool((np.abs(a - b) <= slack).all())


def overlaps(extent: Mapping[str, Sequence[int]], other: Mapping[str, Sequence[int]]) -> bool:
    """Do two sets of bars share a symbol at overlapping times?"""
    return any(sym in other and extent[sym][0] <= other[sym][1] and other[sym][0] <= extent[sym][1] for sym in extent)
