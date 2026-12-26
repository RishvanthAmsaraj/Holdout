"""The look-ahead audit (P3-06): change the future, and nothing at or before the cut may change.

For a cut point t and a perturbation of every row after t (``perturb``: random multiplicative noise that
keeps OHLC consistent; ``shuffle``: rows after t permuted; ``nan``: rows after t blanked), it recomputes:

- every feature array a feature pipeline produces,
- a strategy's target path on both the vectorised and the event-driven route, and on the event route every
  price its orders carry (limit, stop, stop-loss, take-profit) and their type (R3r6-01: the engine fills at
  those prices, so a take-profit at the next bar's high is look-ahead as much as a target is), and
- a fitted scaler's state when fitted on data up to t,

and requires the values at indexes <= t to be bit-identical (NaN equal to NaN). Any difference is a leak:
a value at t depends on data after t. So is a run that raises on changed bars, except on blank ones when every bar
is checked anyway: the engine hands out no bar without a price, and code may refuse one (R3r7-07).

A few cuts test a few bars. ``audit.every_bar`` tests every bar a decision is taken at (R3r7-01): a strategy
decides only from the features ``prepare`` returned and the bar's context, and each of those features is what
the bars up to its own give. ``audit_universe`` runs it once the cuts find nothing.

A strategy that reads radar is also given a radar history (seeded and synthetic unless one is supplied),
and two more perturbations, ``radar-long`` and ``radar-short``, rewrite every signal not yet known at the
cut to that direction at full conviction and inject new ones just after the cut (from inputs that predate
it), half-way to the next bar and just before the next bar. This is deterministic at every cut, so a strategy
that aligns a signal one bar early, or reads ``as_of`` instead of when the signal was known, changes its past
and is caught whenever its base holds a position at the cut. A strategy instance that holds a radar history
of its own cannot be perturbed and is reported (give it the history through ``with_radar``).

Cuts include bars 1, 10 and 100 as well as random ones, so leaks confined to the first bars are caught
whatever the warm-up. The audit runs over every registered strategy, with its default parameters and with
its ``param_variant`` (a non-default value for every parameter), and every registered feature pipeline;
``quantradar backtest audit --lookahead`` is the CLI.

A universe is audited the way the engine runs it (``audit_universe``, R3r4-06): one instance prepared on, and
deciding for, every symbol, on both paths. Every symbol's bars (or radar signals) after the cut are changed
together, and the first few symbols' one at a time, and no symbol's features or targets at or before the cut
may change, so a leak from one symbol's future into another's past (through state the instance keeps) is
caught as well as a leak within one symbol.

Every case runs in one process, so the audit can vouch only for a strategy that keeps no state outside its
instance; ``audit.state`` checks that in fresh processes (R3r5-02), and certification and ``audit_all`` run it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

import numpy as np
import pandas as pd

from quantradar.core.events import RadarSignalEvent
from quantradar.quant.audit.every_bar import Rebuild, audit_every_bar, features_as_of
from quantradar.quant.audit.perturb import (
    PERTURBATIONS,
    RADAR_PERTURBATIONS,
    Finding,
    as_arrays,
    default_cuts,
    first_diff,
    fresh_names,
    perturb_after,
    perturb_radar_after,
    renamed_bars,
    synthetic_radar,
)
from quantradar.quant.audit.state import StateCheckUnavailable, mismatch, state_carryover
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.strategies.base import (
    DECISION_FIELDS,
    RadarHistory,
    Strategy,
    VectorizedStrategy,
    held_radar_of,
    own_copy,
    reads_radar,
    replay_decisions,
    universe_parity,
    universe_targets,
    with_symbol,
)

__all__ = [
    "PERTURBATIONS",
    "AuditReport",
    "Finding",
    "StateCheckUnavailable",
    "audit_all",
    "audit_features",
    "audit_scaler",
    "audit_strategy",
    "audit_universe",
    "default_cuts",
    "feature_pipelines",
    "perturb_after",
    "perturb_radar_after",
    "state_carryover",
    "strategy_factories",
    "synthetic_radar",
]


@dataclass
class AuditReport:
    subjects: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    cuts: list[int] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.findings and not self.errors

    def summary(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "subjects": self.subjects,
            "cuts": self.cuts,
            "findings": [f.__dict__ for f in self.findings],
            "errors": self.errors,
        }


FeatureFn = Callable[[pd.DataFrame], Mapping[str, np.ndarray] | pd.DataFrame]


def audit_features(
    name: str,
    fn: FeatureFn,
    frame: pd.DataFrame,
    cuts: Iterable[int],
    *,
    seed: int = 0,
    every_bar: bool = True,
    warmup: int = 1,
) -> list[Finding]:
    """A feature pipeline: no value at or before a cut may change with the bars after it, and (``every_bar``) the
    bars up to each bar must give the same values as all of them do. ``warmup``: how many bars it needs to run at
    all; it is never given fewer."""
    rng = np.random.default_rng(seed)
    base = as_arrays(fn(frame))
    out = []
    for t in cuts:
        for how in PERTURBATIONS:
            try:
                changed = as_arrays(fn(perturb_after(frame, t, how, rng)))
            except Exception as exc:
                if how != "nan" or not every_bar:
                    out.append(Finding(name, "features", t, how, -1, _raised(exc, "every symbol")))
                continue
            for col, arr in base.items():
                i = first_diff(arr, changed.get(col, np.full(len(arr), np.nan)), t)
                if i is None:
                    continue
                out.append(Finding(name, "features", t, how, i, f"feature {col!r} changed at index {i}"))
                break
    if every_bar and not out:
        universe = {str(with_symbol(frame).attrs["symbol"]): with_symbol(frame)}
        rows = range(max(0, warmup - 1), len(frame) - 1)
        out, _ = features_as_of(name, lambda fs, _names: ([as_arrays(fn(f)) for f in fs.values()], {}), universe, rows)
    return out


def audit_strategy(
    name: str,
    factory: Callable[[], Strategy],
    frame: pd.DataFrame,
    cuts: Iterable[int],
    *,
    seed: int = 0,
    radar: Sequence[RadarSignalEvent] | None = None,
    every_bar: bool = True,
) -> list[Finding]:
    """Perturb the bars (and, for a strategy that reads radar, the signals) after each cut; the prepared
    features and both target paths must not change at or before the cut. Then the checks at every bar. One
    frame: ``audit_universe`` of one symbol."""
    frame = with_symbol(frame)
    universe = {str(frame.attrs["symbol"]): frame}
    return audit_universe(name, factory, universe, cuts, seed=seed, radar=radar, every_bar=every_bar)


UniversePath = Callable[[dict[str, pd.DataFrame], Sequence[RadarSignalEvent], int | None], np.ndarray]


def _decision_change(before: np.ndarray, after: np.ndarray, t: int, fields: Sequence[str]) -> tuple[str, int] | None:
    """The first decision field (in ``fields``' order at the earliest index) that changed at or before ``t``."""
    hits = [(at, f) for i, f in enumerate(fields) if (at := first_diff(before[:, i], after[:, i], t)) is not None]
    if not hits:
        return None
    at, f = min(hits, key=lambda h: (h[0], fields.index(h[1])))
    return f, at


def audit_universe(
    name: str,
    factory: Callable[[], Strategy],
    frames: Mapping[str, pd.DataFrame],
    cuts: Iterable[int],
    *,
    seed: int = 0,
    radar: Sequence[RadarSignalEvent] | None = None,
    one_at_a_time: int = 4,
    every_bar: bool = True,
    costs: CostModel | None = None,
    bar_limit: int = 0,
    workers: int = 1,
    rebuild: Rebuild | None = None,
) -> list[Finding]:
    """The audit of a universe as the engine runs it (R3r4-06): one instance for every symbol, both paths.

    For each cut and perturbation, every symbol's bars (or, for a radar reader, radar signals) after the cut
    are changed together; with ``perturb``, each of the first ``one_at_a_time`` symbols is also changed alone.
    No symbol's prepared features, targets or order prices at or before the cut may change. A radar reader is
    audited on ``radar`` (a seeded synthetic history per symbol when None). Every run is made under symbol
    names no run has used (R3r6-02), unless the strategy decides differently under other names.

    When no cut finds anything and ``every_bar`` is on, ``every_bar.audit_every_bar`` checks every bar a decision
    is taken at, in the engine with ``costs``, fills included (R3r7-01); ``bar_limit``, ``workers`` and ``rebuild``
    are its own."""
    rng = np.random.default_rng(seed)
    universe = {str(sym): with_symbol(f, str(sym)) for sym, f in frames.items()}
    symbols = list(universe)
    strategy = factory()
    uses_radar = reads_radar(strategy)
    blind_spot = _radar_blind_spot(strategy) if uses_radar else None
    if blind_spot is not None:
        return [Finding(name, "radar", -1, "radar", -1, blind_spot)]
    own: dict[str, list[RadarSignalEvent]] = {sym: [] for sym in symbols}
    if uses_radar:
        for i, (sym, frame) in enumerate(universe.items()):
            given = [s for s in radar if s.symbol == sym] if radar is not None else None
            own[sym] = given if given is not None else synthetic_radar(frame, np.random.default_rng(seed + 1 + i))
    history = [s for sym in symbols for s in own[sym]]

    def event(fs: dict[str, pd.DataFrame], sigs: Sequence[RadarSignalEvent], until: int | None) -> np.ndarray:
        return replay_decisions(factory(), fs, radar=sigs, until=until)  # never asked to decide on a changed bar

    def vector(fs: dict[str, pd.DataFrame], sigs: Sequence[RadarSignalEvent], _until: int | None) -> np.ndarray:
        return universe_targets(factory(), fs, radar=sigs if uses_radar else ())[:, :, None]

    def prepared(fs: dict[str, pd.DataFrame]) -> list[dict[str, np.ndarray]]:
        one = factory()  # one instance prepared on every symbol in turn, as the event path does
        return [one.prepare(own_copy(f)) for f in fs.values()]

    paths: dict[str, UniversePath] = {"strategy:event": event}
    fields: dict[str, Sequence[str]] = {"strategy:event": DECISION_FIELDS, "strategy:vectorized": ("target",)}
    if isinstance(strategy, VectorizedStrategy) and (not uses_radar or isinstance(strategy, RadarHistory)):
        paths["strategy:vectorized"] = vector

    def run_all(
        fs: Mapping[str, pd.DataFrame], sigs: Sequence[RadarSignalEvent], until: int | None, fresh: bool
    ) -> tuple[dict[str, np.ndarray], list[dict[str, np.ndarray]]]:
        renamed, renamed_sigs = renamed_bars(fs, sigs, fresh_names(symbols) if fresh else None)
        return {kind: fn(renamed, renamed_sigs, until) for kind, fn in paths.items()}, prepared(renamed)

    try:
        base, feats = run_all(universe, history, None, False)
    except Exception as exc:  # the engine takes no decision at the last bar; reading past it raises there
        text = f"raised {type(exc).__name__}: {str(exc)[:200]} when run at every bar: does it read past its bar?"
        return [Finding(name, "strategy:event", -1, "none", -1, text)]
    try:  # under names no run has used, can a cache keyed by symbol serve the runs below? Only if the strategy
        # decides the same under other names (R3r6-02)
        fresh_base, fresh_feats = run_all(universe, history, None, True)
        fresh = all(mismatch({"x": base[k]}, {"x": fresh_base[k]}) is None for k in base) and all(
            mismatch(a, b) is None for a, b in zip(feats, fresh_feats, strict=True)
        )
    except Exception:
        fresh = False
    cases = [(t, how) for t in cuts for how in (*PERTURBATIONS, *(RADAR_PERTURBATIONS if uses_radar else ()))]
    out: list[Finding] = []
    for t, how in cases:
        groups = [symbols]
        if how == "perturb" and len(symbols) > 1:
            groups += [[sym] for sym in symbols[:one_at_a_time]]
        for group in groups:
            label = "every symbol" if group is symbols else group[0]
            if how in RADAR_PERTURBATIONS:
                direction = RADAR_PERTURBATIONS[how]
                changed, sigs = (
                    universe,
                    [
                        s
                        for sym in symbols
                        for s in (
                            perturb_radar_after(own[sym], universe[sym], t, direction) if sym in group else own[sym]
                        )
                    ],
                )
            else:
                changed = {sym: perturb_after(f, t, how, rng) if sym in group else f for sym, f in universe.items()}
                sigs = history
                try:
                    after_all = prepared(renamed_bars(changed, (), fresh_names(symbols) if fresh else None)[0])
                except Exception as exc:
                    if how == "nan" and every_bar:  # it refuses bars without prices, as the engine does (R3r7-07)
                        continue
                    out.append(Finding(name, "features", t, how, -1, _raised(exc, label)))  # nothing can vouch
                    after_all = feats
                for k, after in enumerate(after_all):
                    hit = _feature_change(feats[k], after, t)
                    if hit is not None:
                        col, at = hit
                        detail = f"{symbols[k]}: prepared feature {col!r} changed at {at} ({label} perturbed)"
                        out.append(Finding(name, "features", t, how, at, detail))
            renamed, renamed_sigs = renamed_bars(changed, sigs, fresh_names(symbols) if fresh else None)
            for kind, fn in paths.items():
                try:
                    new = fn(renamed, renamed_sigs, t)
                except Exception as exc:
                    if how != "nan" or not every_bar:
                        out.append(Finding(name, kind, t, how, -1, _raised(exc, label)))
                    continue
                for k, sym in enumerate(symbols):
                    hit = _decision_change(base[kind][:, k, :], new[:, k, :], t, fields[kind])
                    if hit is not None:
                        what, first = hit
                        detail = f"{sym}: {what} at index {first} changed ({label} perturbed)"
                        out.append(Finding(name, kind, t, how, first, detail))
    if every_bar and not out:
        out = audit_every_bar(
            name,
            factory,
            universe,
            radar=history,
            costs=costs,
            limit=bar_limit,
            seed=seed,
            workers=workers,
            rebuild=rebuild,
        )
    return out


def _raised(exc: Exception, label: str) -> str:
    return f"raised {type(exc).__name__}: {str(exc)[:200]} with {label}'s data after the cut changed"


def _feature_change(
    before: Mapping[str, np.ndarray], after: Mapping[str, np.ndarray], t: int
) -> tuple[str, int] | None:
    """The first prepared feature that changed at or before ``t``, and where."""
    for col, arr in before.items():
        at = first_diff(arr, after.get(col, np.full(len(arr), np.nan)), t)
        if at is not None:
            return col, at
    return None


def _radar_blind_spot(strategy: Any) -> str | None:
    """Why the audit cannot vouch for a radar reader, if it cannot: the strategy, or a member at any depth,
    was built holding radar signals of its own (its ``held_radar()``, whatever attribute keeps them), which no
    perturbation reaches; or it reads radar but cannot answer ``held_radar()`` at all (N-a)."""
    if reads_radar(strategy) and not callable(getattr(strategy, "held_radar", None)):
        return "reads radar but cannot say what radar history it holds (no held_radar()): the audit cannot vouch"
    if held_radar_of(strategy):
        return "holds a radar history the audit cannot perturb: give it the history through with_radar instead"
    for member in getattr(strategy, "components", lambda: ())():
        reason = _radar_blind_spot(member)
        if reason is not None:
            return reason
    return None


ScalerFit = Callable[[np.ndarray, int], bytes]


def audit_scaler(
    name: str, fit_state: ScalerFit, x: np.ndarray, cuts: Iterable[int], *, seed: int = 0
) -> list[Finding]:
    """``fit_state(X, t)`` fits on data up to row t and returns the fitted state as bytes."""
    rng = np.random.default_rng(seed)
    out = []
    for t in cuts:
        base = fit_state(x, t)
        for how in PERTURBATIONS:
            y = np.array(x, dtype=float, copy=True)
            if how == "nan":
                y[t + 1 :] = np.nan
            elif how == "shuffle":
                y[t + 1 :] = y[t + 1 :][rng.permutation(len(y) - t - 1)]
            else:
                y[t + 1 :] = y[t + 1 :] * np.exp(rng.normal(0, 0.05, size=y[t + 1 :].shape)) + 1.0
            if fit_state(y, t) != base:
                out.append(Finding(name, "scaler", t, how, t, "fitted state depends on rows after the cut"))
    return out


def feature_pipelines() -> dict[str, FeatureFn]:
    """Every registered feature pipeline: the indicator panel, regime features and ML lag features."""
    from quantradar.quant.features.indicators import add_all
    from quantradar.quant.ml.dataset import lagged_features
    from quantradar.quant.regime import regime_features

    return {
        "indicators": lambda f: add_all(f),
        "regime": regime_features,
        "ml_lags": lambda f: lagged_features(f),
    }


def _factory(cls: type[Any], params: Mapping[str, Any] | None = None) -> Callable[[], Strategy]:
    overrides = dict(params or {})
    return lambda: cast("Strategy", cls(**overrides))


def strategy_factories(classes: Mapping[str, type[Any]]) -> dict[str, Callable[[], Strategy]]:
    """Every strategy with its defaults, and with its ``param_variant`` (as ``id[variant]``) when it has one."""
    out: dict[str, Callable[[], Strategy]] = {}
    for name, cls in classes.items():
        out[name] = _factory(cls)
        variant = getattr(cls, "param_variant", None)
        if variant:
            out[f"{name}[variant]"] = _factory(cls, variant)
    return out


def _parity(name: str, factory: Callable[[], Strategy], frame: pd.DataFrame, seed: int) -> list[Finding]:
    """The vectorised path's targets against the event path's, at every bar, for a strategy that has both."""
    strategy, frame = factory(), with_symbol(frame)
    if not isinstance(strategy, VectorizedStrategy):
        return []
    radar: Sequence[RadarSignalEvent] = ()
    if reads_radar(strategy):
        if not isinstance(strategy, RadarHistory):
            return []
        radar = synthetic_radar(frame, np.random.default_rng(seed + 1))
    seen = universe_parity(factory, {str(frame.attrs["symbol"]): frame}, radar=radar)
    if seen.ok:
        return []
    at = seen.first_mismatch if seen.first_mismatch is not None else -1
    text = f"the vectorised path's target differs from the event path's at {seen.mismatches} bar(s), first at {at}"
    return [Finding(name, "strategy:vectorized", at, "parity", at, text)]


def audit_all(
    frame: pd.DataFrame | None = None,
    *,
    strategies: Mapping[str, Callable[[], Strategy]] | None = None,
    features: Mapping[str, FeatureFn] | None = None,
    cuts: int = 5,
    seed: int = 0,
) -> AuditReport:
    """Audit every registered strategy (defaults and ``param_variant``) and feature pipeline on ``frame``
    (default: a seeded synthetic series with a planted signal column), at the cuts and at every bar. A strategy
    with a vectorised path must give the event path's target at every bar too: the every-bar checks run the
    event path, and hold for the other one only if the two agree."""
    from quantradar.data_hub.synthetic import planted_signal
    from quantradar.quant.ml.scalers import fold_scaler_state
    from quantradar.quant.strategies import strategy_classes

    data = frame if frame is not None else planted_signal(900, seed=seed)
    rng = np.random.default_rng(seed)
    report = AuditReport()
    report.cuts = default_cuts(len(data), 1, cuts, rng)
    if strategies is None:
        strategies = strategy_factories(strategy_classes())
    for name, factory in sorted(strategies.items()):
        report.subjects.append(f"strategy:{name}")
        try:
            report.findings += audit_strategy(name, factory, data, report.cuts, seed=seed)
            report.findings += _parity(name, factory, data, seed)
            carried = state_carryover(name, factory, {str(data.attrs.get("symbol") or "ASSET"): data}, seed=seed)
            if carried is not None:
                report.findings.append(carried)
        except StateCheckUnavailable as exc:
            report.errors[f"strategy:{name}"] = f"state kept outside the instance unchecked: {exc}"
        except Exception as exc:  # a strategy that crashes on perturbed data is reported, not hidden
            report.errors[f"strategy:{name}"] = f"{type(exc).__name__}: {exc}"
    for name, fn in sorted((features if features is not None else feature_pipelines()).items()):
        report.subjects.append(f"features:{name}")
        try:
            report.findings += audit_features(name, fn, data, report.cuts, seed=seed)
        except Exception as exc:
            report.errors[f"features:{name}"] = f"{type(exc).__name__}: {exc}"
    report.subjects.append("scaler:fold_scaler")
    x = data[["close", "volume"]].to_numpy(dtype=float)
    report.findings += audit_scaler("fold_scaler", fold_scaler_state, x, report.cuts, seed=seed)
    return report
