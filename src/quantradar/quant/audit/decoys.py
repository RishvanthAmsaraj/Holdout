"""Decoy bars, and a strategy that is shown them (R3r7-01).

``audit.every_bar`` shows a strategy's ``prepare`` bars other than the ones it decides on, to see whether anything
but the features it returned reaches its decisions. A decoy has the real bars' first date and columns and
nothing else worth reading: every price is on another level, and the returns, the days between bars, the length
and the end date are others too.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, cast

import numpy as np
import pandas as pd

from quantradar.core.events import RadarSignalEvent
from quantradar.quant.strategies.base import BarContext, Strategy, StrategyIntent, own_copy

LEVEL = 1.07  # a decoy starts this far from the real first close
EXTRA_BARS = 40  # and runs on after the last real bar, so knowing where the data ends shows


@dataclass(frozen=True)
class Decoy:
    """How to turn the real bars into others."""

    name: str
    direction: float  # +1: a rise stays a rise; -1: it becomes a fall
    size: float  # how large its returns are, next to the real ones
    reorder: bool  # the bars, and the days between them, in another order (else the real dates)
    trend: bool  # keep the average return (scaled and turned like the rest), or take it out
    upper: bool  # draw every other column mostly from its upper half, or mostly from its lower half


# Different enough that a level, a direction, a mean, a volatility, a length, a date, or a choice made from any of
# them comes out differently on at least one.
DECOYS = (
    Decoy("mirrored", -1.0, 1.4, reorder=False, trend=True, upper=True),
    Decoy("resampled", 1.0, 0.7, reorder=True, trend=True, upper=False),
    Decoy("wild", -1.0, 4.0, reorder=True, trend=False, upper=True),
    Decoy("calm", 1.0, 0.15, reorder=True, trend=False, upper=False),
)


def decoy_bars(frame: pd.DataFrame, decoy: Decoy, rng: np.random.Generator) -> pd.DataFrame:
    """``frame`` turned into other bars. Valid bars stay valid (the high the highest, the low the lowest), missing
    values stay missing, and columns other than prices hold values they held before."""
    n = len(frame)
    rows = rng.permutation(n) if decoy.reorder else np.arange(n)
    rows = np.concatenate([rows, rng.integers(0, n, EXTRA_BARS)])
    size = decoy.direction * decoy.size * rng.lognormal(0.0, 0.3, size=len(rows))
    out: dict[str, Any] = {}
    prices = [c for c in ("open", "high", "low", "close") if c in frame.columns]
    if "close" in prices:
        raw = {c: frame[c].to_numpy(dtype=float) for c in prices}
        positive = all(bool((v[np.isfinite(v)] > 0).all()) for v in raw.values())
        level = {c: np.log(v) if positive else v for c, v in raw.items()}  # changes, not returns, where one is <= 0
        close = pd.Series(level["close"]).ffill().bfill().fillna(0.0).to_numpy()
        start = close[0] + (math.log(LEVEL) if positive else (LEVEL - 1.0) * (1.0 + abs(close[0])))
        steps = np.diff(close, prepend=close[0])
        path = start + np.cumsum(size * (steps if decoy.trend else steps - steps.mean())[rows])
        turned = {"high": "low", "low": "high"} if decoy.direction < 0 and {"high", "low"} <= set(prices) else {}
        for c in prices:  # around its close as the real bar is around its own, turned over with a turned return
            values = path + size * (level[turned.get(c, c)] - close)[rows]
            out[c] = np.exp(values) if positive else values
    for c in frame.columns:
        if c not in out:
            out[c] = _redrawn(frame[c], rows, decoy.upper, rng)
    result = pd.DataFrame(out, index=_dates(frame.index, decoy.reorder, rng))[list(frame.columns)]
    result.attrs = dict(frame.attrs)
    return result


def _dates(index: pd.Index, reorder: bool, rng: np.random.Generator) -> pd.DatetimeIndex:
    """The bars' dates, or the same first date with the times between bars in another order; then more bars."""
    real = pd.DatetimeIndex(index)
    gaps = real[1:] - real[:-1]
    more = pd.TimedeltaIndex([gaps.sort_values()[len(gaps) // 2] if len(gaps) else pd.Timedelta(days=1)] * EXTRA_BARS)
    kept = real[:1] if reorder else real
    after = gaps[rng.permutation(len(gaps))].append(more) if reorder else more
    later = pd.DatetimeIndex([kept[-1] + gap for gap in pd.Series(after).cumsum()])
    return kept.append(later).rename(index.name)


def _redrawn(column: pd.Series, rows: np.ndarray, upper: bool, rng: np.random.Generator) -> Any:
    """Values of ``column`` drawn again, missing where ``rows`` are: numbers four times in five from its upper (or
    lower) half, so their mean and their extremes move."""
    picks = rng.integers(0, len(column), len(rows))
    if pd.api.types.is_numeric_dtype(column) and not pd.api.types.is_bool_dtype(column):
        x = column.to_numpy(dtype=float)
        ranked = np.flatnonzero(np.isfinite(x))
        ranked = ranked[np.argsort(x[ranked], kind="stable")]
        if ranked.size:
            half = ranked[ranked.size // 2 :] if upper else ranked[: (ranked.size + 1) // 2]
            from_half = half[rng.integers(0, half.size, len(rows))]
            picks = np.where(rng.random(len(rows)) < 0.8, from_half, rng.choice(ranked, len(rows)))
            picks = np.where(np.isfinite(x[rows]), picks, rows)
    return column.take(picks).array  # the values alone: a decoy has its own dates


class _Known:
    """One symbol's arrays as they are known at a bar: up to it what they hold, after it nothing true (see
    ``_nothing_true``). They are arrays of their own, not views of the real ones: a slice of those leads back to
    all of it (``.base``)."""

    def __init__(self, high: bool, *groups: Mapping[str, np.ndarray]) -> None:
        self._real = groups
        self._known = tuple({c: _nothing_true(np.asarray(a), high) for c, a in g.items()} for g in groups)
        self._next = 0

    def at(self, t: int) -> tuple[dict[str, np.ndarray], ...]:
        if t >= self._next:
            for real, known in zip(self._real, self._known, strict=True):
                for c, a in known.items():
                    a[self._next : t + 1] = real[c][self._next : t + 1]
            self._next = t + 1
        return self._known


def _nothing_true(a: np.ndarray, high: bool) -> np.ndarray:
    """What stands in for values to come, so that asking about one (its sign, whether it is larger than another, the
    same as another, or zero) is answered wrongly in some run: NaN; the opposite of a flag; and for a whole number,
    which has no NaN, the largest its type holds in the runs that are ``high`` and the smallest in the others. (One
    more than the truth would leave the sign of a +1/-1 signal as it was, R3r7-10.)"""
    if np.issubdtype(a.dtype, np.bool_):
        return ~a
    if np.issubdtype(a.dtype, np.integer):
        limits = np.iinfo(a.dtype)
        return np.full(a.shape, limits.max if high else limits.min, dtype=a.dtype)
    return np.full(a.shape, np.nan if np.issubdtype(a.dtype, np.floating) else None, dtype=a.dtype)


class _Shown:
    """``inner`` as the engine runs it, but its ``prepare`` is shown ``bars``, its features are ``features`` (its
    own when None), its symbols go by ``names``, and its contexts hold nothing true after the bar being decided."""

    def __init__(
        self,
        inner: Strategy,
        bars: Mapping[str, pd.DataFrame],
        features: Mapping[str, Mapping[str, np.ndarray]] | None,
        names: Mapping[str, str],
        high: bool,
    ) -> None:
        self._inner, self._bars, self._names, self._features, self._high = inner, bars, names, features, high
        self._real = {shown: sym for sym, shown in names.items()}
        self._known: dict[str, _Known] = {}
        self.on_radar: Any = self._on_radar if callable(getattr(inner, "on_radar", None)) else None

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        sym = str(frame.attrs["symbol"])
        own = self._inner.prepare(own_copy(self._bars[self._names[sym]]))
        self._known.pop(sym, None)  # a new run
        return own if self._features is None else dict(self._features[sym])

    def _context(self, ctx: BarContext) -> BarContext:
        if ctx.symbol not in self._known:
            self._known[ctx.symbol] = _Known(self._high, ctx._cols, ctx._features)
        cols, features = self._known[ctx.symbol].at(ctx.t)
        name = self._names[ctx.symbol]
        return BarContext(
            name, ctx.t, ctx.ts, cols, features, position=ctx.position, target=ctx.target, regime=ctx.regime
        )

    def _under_real_names(self, intents: Sequence[StrategyIntent]) -> list[StrategyIntent]:
        return [replace(i, symbol=self._real[i.symbol]) if i.symbol in self._real else i for i in intents]

    def _on_radar(self, signal: RadarSignalEvent, ctx: BarContext) -> list[StrategyIntent]:
        renamed = signal.model_copy(update={"symbol": self._names[signal.symbol]})
        return self._under_real_names(cast(Any, self._inner).on_radar(renamed, self._context(ctx)))

    def on_bar(self, ctx: BarContext) -> list[StrategyIntent]:
        return self._under_real_names(self._inner.on_bar(self._context(ctx)))


def shown(
    inner: Strategy,
    bars: Mapping[str, pd.DataFrame],
    features: Mapping[str, Mapping[str, np.ndarray]] | None,
    names: Mapping[str, str],
    *,
    high: bool = True,
) -> Strategy:
    """``inner``, to be run by the engine on the real bars, with ``prepare`` shown ``bars`` (keyed by the names in
    ``names``: symbol to the name it goes by) and ``features`` in place of what it returns. ``high``: which way
    whole numbers to come are wrong."""
    return cast(Strategy, _Shown(inner, bars, features, names, high))
