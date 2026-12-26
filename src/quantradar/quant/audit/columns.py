"""What stands behind the extra columns of a frame (R3r7-09).

The look-ahead audit checks what a strategy does with its bars. It takes the bars themselves, and every other column
of the frame, as known at their own bar: a centred average worked out in a notebook and added as a column looks to it
like any other number. So features belong in ``prepare``, where every bar is checked. For a column a strategy reads
all the same, ``certify(columns=...)`` takes one statement each:

- ``computed(fn)``: ``fn`` works the column out from the OHLCV bars. It is run on the bars up to every decision bar,
  as ``prepare`` is, and must give the column's own values. It is also run on other bars, at other times: one that
  looks its values up somewhere, the notebook's own frame say, instead of working them out is told by that (R3r8-05).
- ``recorded(source, known_at)``: the values come from ``source`` (a filing date, a data vendor's timestamp), and each
  was known when ``known_at`` says, which must be at or before its bar.
- ``trusted(who)``: somebody's word that the column holds nothing from later. That is worth a WARN, and so is saying
  nothing: only a PASS trades LIVE.

Only the columns that change what the strategy does need one (``columns_read``).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from quantradar.core.events import RadarSignalEvent
from quantradar.quant.audit.every_bar import decision_rows, features_as_of, first_gap
from quantradar.quant.audit.perturb import Finding
from quantradar.quant.audit.state import mismatch, run_outputs
from quantradar.quant.strategies.base import BAR_FIELDS, Strategy, own_copy, utc_micros

Frames = Mapping[str, pd.DataFrame]
ColumnFn = Callable[[pd.DataFrame], Any]
STATEMENT = "say where it comes from (columns=, quant.audit.columns), or work it out in prepare"


@dataclass(frozen=True)
class Basis:
    """One statement about one column: exactly one of its fields is set (``source`` goes with ``known_at``)."""

    fn: ColumnFn | None = None
    source: str = ""
    known_at: Any = None
    who: str = ""


def computed(fn: ColumnFn) -> Basis:
    """``fn(bars)`` gives the column from one symbol's OHLCV bars, one value per bar."""
    return Basis(fn=fn)


def recorded(source: str, known_at: Any) -> Basis:
    """The values come from ``source``, and each was known at its time in ``known_at``: one time per bar, or, for a
    universe, a mapping of symbol to those."""
    if not source.strip():
        raise ValueError("recorded() needs the source of the column's values")
    return Basis(source=source.strip(), known_at=known_at)


def trusted(who: str) -> Basis:
    """``who`` says the column is point in time, and why."""
    if not who.strip():
        raise ValueError("trusted() needs to say who vouches for the column, and why")
    return Basis(who=who.strip())


def extra_columns(frames: Frames) -> list[str]:
    return sorted({str(c) for f in frames.values() for c in f.columns} - set(BAR_FIELDS))


def columns_read(factory: Callable[[], Strategy], frames: Frames, radar: Sequence[RadarSignalEvent]) -> list[str]:
    """The extra columns whose values change what the strategy does: a feature it returns, a decision, or whether it
    runs at all. Each is tried redrawn (other values, in another order) and blank."""
    names = extra_columns(frames)
    if not names:
        return []
    given = dict(frames)
    own = run_outputs(factory, given, radar)

    def changes(name: str, how: Callable[[pd.Series], Any]) -> bool:
        other = {s: f.assign(**{name: how(f[name])}) if name in f.columns else f for s, f in given.items()}
        for sym, frame in other.items():
            frame.attrs = dict(given[sym].attrs)
        try:
            return mismatch(own, run_outputs(factory, other, radar)) is not None
        except Exception:
            return True  # it cannot run without the column as it is

    return [name for name in names if changes(name, _redrawn) or changes(name, _blank)]


def _redrawn(column: pd.Series) -> Any:
    rng = np.random.default_rng(len(column))
    order = rng.permutation(len(column))
    if pd.api.types.is_numeric_dtype(column) and not pd.api.types.is_bool_dtype(column):
        x = column.to_numpy(dtype=float)[order]
        spread = float(np.nanstd(x)) if np.isfinite(x).any() else 0.0
        return x * rng.lognormal(0.0, 0.5, len(x)) + rng.normal(0.0, 0.5, len(x)) * (spread or 1.0)
    return column.to_numpy()[order]


def _blank(column: pd.Series) -> Any:
    if pd.api.types.is_bool_dtype(column):
        return np.zeros(len(column), dtype=bool)
    if pd.api.types.is_numeric_dtype(column):
        return np.full(len(column), np.nan)
    return pd.Series([None] * len(column), index=column.index, dtype=object)


def check_columns(
    name: str,
    factory: Callable[[], Strategy],
    frames: Frames,
    stated: Mapping[str, Basis],
    *,
    radar: Sequence[RadarSignalEvent] = (),
) -> tuple[list[dict[str, str]], list[Finding]]:
    """For every extra column the strategy reads, what the certificate can say about it (``basis``: ``computed``,
    ``recorded``, ``trusted`` or ``not stated``; ``by``: the source, or who), and what is wrong with the statements."""
    unknown = sorted(set(stated) - set(extra_columns(frames)))
    if unknown:
        raise ValueError(f"columns= names {unknown}, which no frame has beside its OHLCV bars")
    said, found = [], []
    for column in columns_read(factory, frames, radar):
        basis = stated.get(column)
        if basis is None:
            said.append({"column": column, "basis": "not stated", "by": ""})
        elif basis.fn is not None:
            said.append({"column": column, "basis": "computed", "by": "recomputed from the bars up to every bar"})
            found += _check_computed(name, column, basis.fn, frames, factory().warmup_bars)
        elif basis.source:
            said.append({"column": column, "basis": "recorded", "by": basis.source})
            found += _check_recorded(name, column, basis, frames)
        else:
            said.append({"column": column, "basis": "trusted", "by": basis.who})
    return said, found


def _check_computed(name: str, column: str, fn: ColumnFn, frames: Frames, warmup: int) -> list[Finding]:
    def work_out(frame: pd.DataFrame) -> np.ndarray:
        return np.asarray(fn(own_copy(frame[list(BAR_FIELDS)])), dtype=float)

    holding = {sym: f for sym, f in frames.items() if column in f.columns}
    for sym, frame in holding.items():
        try:
            values = work_out(frame)
            at = first_gap(frame[column].to_numpy(dtype=float), values) if values.shape == (len(frame),) else 0
        except Exception as exc:
            text = f"{sym}: the function given for column {column!r} raised {type(exc).__name__}: {str(exc)[:200]}"
            return [Finding(name, "column", -1, "computed", -1, text)]
        if at is not None:
            text = f"{sym}: the function given for column {column!r} does not give its values (first at bar {at})"
            return [Finding(name, "column", at, "computed", at, text)]
        if why := _looked_up(work_out, frame, values):
            text = f"{sym}: the function given for column {column!r} does not work it out from the bars: {why}"
            return [Finding(name, "column", -1, "computed", -1, text)]
    n = len(next(iter(frames.values())))
    rows = decision_rows(n, warmup, [])
    found, _ = features_as_of(
        name, lambda bars, _names: ([{column: work_out(f)} for f in bars.values()], {}), holding, rows, renames=False
    )
    return found


def _looked_up(work_out: Callable[[pd.DataFrame], np.ndarray], frame: pd.DataFrame, values: np.ndarray) -> str:
    """Why ``work_out`` seems to know its values from elsewhere than the bars it is given, or "". It gets bars that
    nobody has seen: other prices and volumes, ten years on (and on other days of the week)."""
    rng = np.random.default_rng(len(frame))
    other = frame[list(BAR_FIELDS)].astype(float)
    walk = np.exp(np.cumsum(rng.normal(0.0, 0.03, len(other))))
    for column in ("open", "high", "low", "close"):
        other[column] *= walk
    other["volume"] = other["volume"] * rng.lognormal(0.0, 0.5, len(other)) + 1.0
    other.index = pd.DatetimeIndex(other.index) + pd.Timedelta(days=3641)
    try:
        found = work_out(other)
    except Exception as exc:
        return f"on other bars it raises {type(exc).__name__}: {str(exc)[:200]}"
    if found.shape != values.shape or np.isfinite(found).sum() < 0.5 * np.isfinite(values).sum():
        return "on other bars it has no values"
    return "on other bars it gives the same values" if np.array_equal(found, values, equal_nan=True) else ""


def _check_recorded(name: str, column: str, basis: Basis, frames: Frames) -> list[Finding]:
    for sym, frame in frames.items():
        if column not in frame.columns:
            continue
        times = basis.known_at.get(sym) if isinstance(basis.known_at, Mapping) else basis.known_at
        if times is None or len(times) != len(frame):
            raise ValueError(f"recorded({basis.source!r}): column {column!r} of {sym} needs one knowledge time per bar")
        known = pd.to_datetime(pd.Series(list(times)), utc=True)
        unsaid = known.isna().to_numpy()
        after = utc_micros(known.fillna(pd.Timestamp(0, tz="UTC"))) > utc_micros(frame.index)
        late = np.flatnonzero(frame[column].notna().to_numpy() & (unsaid | after))
        if late.size:
            at = int(late[0])
            when = "never says when it was known" if unsaid[at] else f"was known only at {known[at]}"
            text = f"{sym}: the value of column {column!r} at bar {at} ({frame.index[at]}) {when} ({basis.source})"
            return [Finding(name, "column", at, "recorded", at, text)]
    return []
