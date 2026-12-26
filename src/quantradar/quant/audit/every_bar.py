"""The look-ahead audit at every bar (R3r7-01): what ``prepare`` may hand to ``on_bar``, checked without sampling.

The cuts in ``audit.lookahead`` change the bars after a few chosen points. A leak that shows at few bars falls
between them: a take-profit at the next bar's high, read only when a trade opens, changes a decision only when
the cut is that very bar. Two checks here cover every bar a decision is taken at.

**Nothing hidden.** ``prepare`` sees the whole history, so everything ``on_bar`` uses of it must come through the
arrays ``prepare`` returns, where it can be checked. The strategy runs in the backtest engine, fills and
protective exits included. Then it runs again with ``prepare`` shown other bars (``audit.decoys``), while the
features come from another instance prepared on the real ones and the context holds nothing true after the bar
being decided. Decisions that stay the same, order prices included, came from the features and the context. One
that changes used something else: an attribute set in ``prepare``, a module global, the frame it kept, the
arrays behind the context past the bar. A choice made from the whole history may come out the same on every
decoy, so what ``prepare`` leaves behind is watched as well (``audit.kept``), and the strategy is run with
whatever the bars up to some t would have left there instead.

**Nothing early.** For each decision bar t, ``prepare`` on the bars up to t, which is all a live run has, must
return what it returned from all of the bars, at t and at every bar before it.

So a decision at t follows from the bars up to t, at every bar, for this strategy on these bars. The vectorised
path is held to the event path at every bar by the parity check.

Two things are outside all of this. A strategy that loads data of its own (a file, an API): the audit can only change
what it hands over. And the frame itself: its bars and every extra column are taken as known at their own bar,
whatever they were worked out from (``audit.columns`` asks for each extra column a strategy reads where it comes from).
"""

from __future__ import annotations

import math
import warnings
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import numpy as np
import pandas as pd

from quantradar.core.events import RadarSignalEvent
from quantradar.quant.audit.decoys import DECOYS, decoy_bars, shown
from quantradar.quant.audit.kept import Kept, kept_state
from quantradar.quant.audit.perturb import Finding, as_arrays, fresh_names, renamed_bars
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.backtest.engine import BacktestEngine
from quantradar.quant.strategies.base import Strategy, StrategyIntent, own_copy, with_symbol
from quantradar.quant.workers import worker_pool

REL_TOL, ABS_TOL = 1e-9, 1e-12  # rounding: a sum taken over an array of another length may round differently
MIN_ROWS_PER_WORKER = 50
MAX_TRIES = 60  # runs spent on what prepare kept, before saying that it keeps too much to check
DECOY_ROUNDS = 2  # each kind of decoy, this many times

Factory = Callable[[], Strategy]
Rebuild = tuple[str, Mapping[str, Any], str]  # a registered strategy's id, parameters and version, for a worker
Decisions = list[tuple[int, StrategyIntent]]  # (bar, intent), in the order the engine took them
Bars = Mapping[str, pd.DataFrame]
Prepared = tuple[list[dict[str, np.ndarray]], dict[str, str]]  # features per symbol, and what was kept elsewhere
DECIDED = (
    ("target", "target_weight"),
    ("order type", "order_type"),
    ("limit price", "limit_price"),
    ("stop price", "stop_price"),
    ("stop-loss", "stop_loss"),
    ("take-profit", "take_profit"),
)


def audit_every_bar(
    name: str,
    factory: Factory,
    frames: Bars,
    *,
    radar: Sequence[RadarSignalEvent] = (),
    costs: CostModel | None = None,
    limit: int = 0,
    seed: int = 0,
    workers: int = 1,
    rebuild: Rebuild | None = None,
) -> list[Finding]:
    """Both checks, on the universe as the engine runs it: one instance for every symbol. ``limit`` caps the bars
    at which ``prepare`` is run again on the bars up to them (0: every decision bar); ``workers`` processes share
    those when ``rebuild`` says how to build the strategy in one (its code there must be ``rebuild``'s version). The
    decoys always cover every bar."""
    universe = {str(sym): with_symbol(f, str(sym)) for sym, f in frames.items()}
    runs = _Runs(name, factory, universe, list(radar), BacktestEngine(costs, _record=False))
    for i, decoy in enumerate(DECOYS * DECOY_ROUNDS):
        runs.high = (i + i // len(DECOYS)) % 2 == 0  # each kind of decoy once with high stand-ins, once with low
        bars = {
            sym: decoy_bars(f, decoy, np.random.default_rng([seed, i, k]))
            for k, (sym, f) in enumerate(universe.items())
        }
        hidden = runs.hidden_input(bars, decoy.name, f"is shown other bars ({decoy.name})")
        if hidden is not None:
            return [hidden]
    decided = sorted({t for t, _ in runs.own})
    rows = decision_rows(len(next(iter(universe.values()))), factory().warmup_bars, decided, limit, seed)
    found, kept = audit_as_of(name, factory, universe, rows, renames=runs.renames, workers=workers, rebuild=rebuild)
    if found:
        return found
    tries = kept.bars_to_try()
    for i, (t, places) in enumerate(tries[:MAX_TRIES]):
        runs.high = i % 2 == 0
        bars = {sym: f.iloc[: t + 1] for sym, f in universe.items()}
        hidden = runs.hidden_input(bars, "as-of", f"has only the bars up to {t} (which set {places} differently)")
        if hidden is not None:
            return [hidden]
    if len(tries) > MAX_TRIES:
        text = f"prepare keeps too much outside the features it returns to check ({tries[-1][1]}, ...): return it"
        return [Finding(name, "strategy:event", tries[-1][0], "as-of", -1, text)]
    return []


# ---------------------------------------------------------------------- nothing hidden
class _Runs:
    """Runs of one strategy in the engine on the real bars, ``prepare`` shown others."""

    def __init__(
        self,
        name: str,
        factory: Factory,
        frames: dict[str, pd.DataFrame],
        radar: list[RadarSignalEvent],
        engine: BacktestEngine,
    ) -> None:
        self.name, self.factory, self.frames, self.radar, self.engine = name, factory, frames, radar, engine
        self.high = True  # what stands in for a whole number to come: the largest there is, or the smallest
        self.own = self.decisions(factory())
        source = factory()
        self.features = {sym: dict(source.prepare(own_copy(f))) for sym, f in frames.items()}
        self.renames = self._decides_the_same_under_other_names()

    def decisions(self, strategy: Strategy) -> Decisions:
        return self.engine.run(strategy, self.frames, mode="event", radar=self.radar).intents

    def _decides_the_same_under_other_names(self) -> bool:
        """If so, every run gets names no run has used, so a cache keyed by symbol cannot answer in it."""
        names = fresh_names(self.frames)
        try:
            other = self.decisions(shown(self.factory(), renamed_bars(self.frames, (), names)[0], None, names))
        except Exception:
            return False
        return first_change(self.own, other) is None

    def hidden_input(self, bars: Bars, how: str, story: str) -> Finding | None:
        """Does ``on_bar`` decide the same when ``prepare`` sees ``bars``, and only the features and the context
        carry the real ones?"""
        names = fresh_names(self.frames) if self.renames else {sym: sym for sym in self.frames}
        relabelled = {names[sym]: with_symbol(f, names[sym]) for sym, f in bars.items()}
        try:
            seen = self.decisions(shown(self.factory(), relabelled, self.features, names, high=self.high))
        except Exception as exc:
            text = f"raised {type(exc).__name__}: {str(exc)[:200]} when prepare {story} and the context holds nothing "
            return Finding(self.name, "strategy:event", -1, how, -1, text + "true after the bar being decided")
        change = first_change(self.own, seen)
        if change is None:
            return None
        t, sym, what = change
        if first_change(self.own, self.decisions(self.factory())) is not None:
            why = "changes from one run to the next on the same bars: the strategy is not reproducible"
        else:
            why = (
                f"changes when prepare {story} while the features and the context stay the same: on_bar used something "
                "prepare kept outside the features it returned, or read past the bar. Return it from prepare and "
                "read it through ctx.feature, where every bar can be checked"
            )
        return Finding(self.name, "strategy:event", t, how, t, f"{sym}: the {what} decided at bar {t} {why}")


def first_change(a: Decisions, b: Decisions) -> tuple[int, str, str] | None:
    """(bar, symbol, what) of the first decision two runs do not share, if any."""
    for (t, x), (s, y) in zip(a, b, strict=False):
        if t != s or x.symbol != y.symbol:
            return (t, x.symbol, "order") if t <= s else (s, y.symbol, "order")
        for what, attribute in DECIDED:
            if not _same(getattr(x, attribute), getattr(y, attribute)):
                return t, x.symbol, what
    if len(a) == len(b):
        return None
    t, extra = (a if len(a) > len(b) else b)[min(len(a), len(b))]
    return t, extra.symbol, "order"


def _same(x: Any, y: Any) -> bool:
    if isinstance(x, int | float) and isinstance(y, int | float):
        return x == y or math.isclose(x, y, rel_tol=REL_TOL, abs_tol=ABS_TOL)
    return bool(x == y)


# ---------------------------------------------------------------------- nothing early
def decision_rows(n: int, warmup: int, decided: Sequence[int], limit: int = 0, seed: int = 0) -> list[int]:
    """The bars a strategy may take a decision at: from the end of its warm-up to the bar before the last (the
    engine takes none at the last), and any earlier one it decided at anyway. With a ``limit``, that many of
    them, half where it did decide."""
    last = n - 2
    used = np.array([t for t in decided if t <= last], dtype=int)
    rows = np.union1d(np.arange(max(0, warmup - 1), last + 1), used).astype(int)
    if limit <= 0 or rows.size <= limit:
        return [int(t) for t in rows]
    rng = np.random.default_rng(seed)
    traded = rng.permutation(used)[: limit // 2]
    others = rng.permutation(np.setdiff1d(rows, traded))[: limit - traded.size]
    return sorted(int(t) for t in np.concatenate([traded, others]))


def audit_as_of(
    name: str,
    factory: Factory,
    frames: Bars,
    rows: Sequence[int],
    *,
    renames: bool = True,
    workers: int = 1,
    rebuild: Rebuild | None = None,
) -> tuple[list[Finding], Kept]:
    """Does ``prepare`` on the bars up to t return, for every t in ``rows``, what it returned from all of them? One
    instance prepares every symbol in turn, as in a run, so a symbol that reads another's future is caught too.
    Findings at the earliest bar that differs, one per feature that does there; and what else it kept."""
    if workers <= 1 or rebuild is None or len(rows) < workers * MIN_ROWS_PER_WORKER:
        return _as_of(name, factory, frames, rows, renames)
    shares = [list(rows[i::workers]) for i in range(workers)]  # interleaved: later bars cost more
    found, kept = [], Kept()
    with worker_pool(workers) as pool:
        jobs = [pool.submit(_as_of_share, name, rebuild, dict(frames), share, renames) for share in shares]
        for job in jobs:
            some, theirs = job.result()
            found += some
            kept.merge(theirs)
    first = min((f.cut for f in found), default=0)
    return [f for f in found if f.cut == first], kept


def _as_of_share(
    name: str, rebuild: Rebuild, frames: dict[str, pd.DataFrame], rows: list[int], renames: bool
) -> tuple[list[Finding], Kept]:
    from quantradar.quant.strategies import build_strategy, same_code

    strategy_id, params, version = rebuild
    same_code(build_strategy(strategy_id, **params), version)  # it is imported from disk here (R3r7-05)
    return _as_of(name, lambda: build_strategy(strategy_id, **params), frames, rows, renames)


def _as_of(name: str, factory: Factory, frames: Bars, rows: Sequence[int], renames: bool) -> tuple[list[Finding], Kept]:
    def prepared(bars: Bars, names: Mapping[str, str]) -> Prepared:
        one = factory()
        return [as_arrays(one.prepare(own_copy(f))) for f in bars.values()], kept_state(one, names)

    return features_as_of(name, prepared, frames, rows, renames=renames)


def features_as_of(
    name: str,
    prepared: Callable[[Bars, Mapping[str, str]], Prepared],
    frames: Bars,
    rows: Sequence[int],
    *,
    renames: bool = True,
) -> tuple[list[Finding], Kept]:
    """The check behind ``audit_as_of``, for anything that turns bars into features. ``prepared`` is given the bars
    and the names their symbols go by, and returns one dict of features per symbol, in order, and digests of what
    it kept. It must do so for the bars up to every one of ``rows``: raising there is a finding."""
    symbols, kept = list(frames), Kept()
    n = len(next(iter(frames.values())))

    def names() -> dict[str, str]:
        return fresh_names(frames) if renames else {sym: sym for sym in frames}

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # statistics of a handful of bars: the values are compared, not trusted
        first, own = names(), names()  # apart, so a cache keyed by symbol cannot serve the shorter histories
        whole, _ = prepared(renamed_bars(frames, (), first)[0], first)
        named = renamed_bars(frames, (), own)[0]
        _, left = prepared(named, own)
        for sym, features in zip(symbols, whole, strict=True):
            for col, values in features.items():
                if values.shape != (n,):
                    text = f"{sym}: feature {col!r} has shape {values.shape} for {n} bars: one value per bar is needed"
                    return [Finding(name, "features", n - 1, "as-of", -1, text)], kept
        for t in rows:
            try:
                now, state = prepared({sym: f.iloc[: t + 1] for sym, f in named.items()}, own)
            except Exception as exc:
                text = f"raised {type(exc).__name__}: {str(exc)[:200]} on the bars up to {t}, where it may be used"
                return [Finding(name, "features", t, "as-of", t, text)], kept
            found = [
                Finding(name, "features", t, "as-of", at, f"{sym}: {text}")
                for sym, full, seen in zip(symbols, whole, now, strict=True)
                for at, text in _early(full, seen, t)
            ]
            if found:
                return found, kept
            kept.note(t, state, left)
    return [], kept


def _early(full: Mapping[str, np.ndarray], now: Mapping[str, np.ndarray], t: int) -> list[tuple[int, str]]:
    """(index, what) for each feature that all the bars and the bars up to ``t`` do not agree on."""
    out = []
    for col in sorted(set(full) | set(now)):
        if col not in full or col not in now:
            which = "only from all the bars" if col in full else f"only from the bars up to {t}"
            out.append((t, f"feature {col!r} exists {which}"))
        elif now[col].shape != (t + 1,):
            out.append((t, f"feature {col!r} has shape {now[col].shape} for the {t + 1} bars up to {t}"))
        elif (at := first_gap(full[col][: t + 1], now[col])) is not None:
            values = f"{full[col][at]:.6g} from all the bars and {now[col][at]:.6g} from the bars up to {t}"
            why = "it depends on later bars, or on how many there are"
            out.append((at, f"feature {col!r} at bar {at} is {values}: {why}"))
    return out


def first_gap(full: np.ndarray, now: np.ndarray) -> int | None:
    """The first index where two arrays of one length differ by more than rounding, if any."""
    if np.array_equal(full, now, equal_nan=True):
        return None
    finite = np.abs(full[np.isfinite(full)])
    scale = float(finite.max()) if finite.size else 0.0
    with np.errstate(invalid="ignore", over="ignore"):
        near = np.abs(full - now) <= REL_TOL * np.maximum(np.abs(full), np.abs(now)) + ABS_TOL * scale
    same = near | (full == now) | (np.isnan(full) & np.isnan(now))
    gaps = np.flatnonzero(~same)
    return int(gaps[0]) if gaps.size else None
