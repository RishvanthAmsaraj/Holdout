"""Strategy certification (P3-11): PASS / WARN / FAIL, net of costs, with the evidence behind the verdict.

Policy (SPEC 4.8; the defaults are documented in ``config/certification.yaml``, read only when named):

* FAIL on any of: the look-ahead audit fails, including a run whose result depends on an earlier run in the
  same process (``state_outside_instance``: the audit cannot vouch for it); the vectorised and event paths
  disagree; the strategy's code cannot be verified, so its version matches nothing (``unverifiable_code``; the
  reason names the module, function or binding at fault);
  the cost model has no per-fill friction or is cheaper than the asset class's default on any field; bars that
  trade every day of the week certified as equity; a radar reader whose radar never changes its target on
  some symbol (``radar_inactive``); DSR < 0.90; PBO > 0.30; the median out-of-sample net Sharpe is <= 0; the
  sample is shorter than the minimum track record length (or no length would do, because the Sharpe ratio is
  not positive).
* WARN (if not FAIL) on any of: DSR in [0.90, 0.95); PBO in (0.20, 0.30]; a regime with an annualised net
  Sharpe below -0.5; fewer than 30 closed trades; a survivorship-biased universe; missing data; no recorded
  search behind every candidate (``no_prior_search``); trials on these bars whose returns are not on record under
  these costs (``search_not_covered``); an extra column nothing vouches for (``columns_on_trust``); raw-target
  backtests on these bars or bars overlapping them (``unattributed_research``); a trial registry
  found through a relative data directory (``registry_depends_on_cwd``); perpetual-futures carry
  (``perpetual``); a radar that changes some symbol's target too rarely (``radar_sparse``); PBO not computed
  (``pbo_not_computed``); the families evaluated on more than one dataset (``multiple_datasets``); a strategy
  no fresh process can rebuild, so state kept outside its instance went unchecked (``state_unchecked``); the
  look-ahead audit not run, or not at every decision bar (``lookahead_partial``); decisions that rest on the level
  of prices that are adjusted for later splits and dividends (``price_level``, ``audit.levels``).
* PASS otherwise.

The referee does not take the caller's word:

- **Trials.** Every parameter set evaluated here is recorded in the trial registry (the data directory's
  unless another is given; there is no way to run without one), and the trial count used for the DSR is
  read back from it: everything ever tried for the family, by any version of its code (R3r7-06), and, for a
  composite (a radar overlay, an ensemble), for every member family at any depth, so tuning a base strategy and
  then certifying an overlay of the winner is deflated by the base's search too (R3r4-01). The other way round too:
  every composite evaluation is also recorded as one of each member configuration, so a base tuned through an
  overlay and then certified alone is deflated by that search (R3r5-01); member rows inside a composite are
  not counted twice when it (or a composite around it) is certified (N3). Parameters are identified by their
  validated form (``canonical_params``), so ``{}`` and the explicit defaults are one trial and one certification
  key. The report records the registry, the trial count, the families behind it and the datasets they have seen.
- **The search.** Every candidate, and every member configuration of a composite candidate, must have been
  evaluated on these bars, with the code as it is now, by a recorded search before the certification (inside another
  composite counts; inside this family's own evaluations says no more than the candidate's own search); one look at
  a winner does not stand for the search that chose it (R3r4-02). Raw-target backtests (``run_targets``) on these
  bars, or on bars overlapping them (the same symbols at overlapping times), are research no strategy id stands
  behind: they are flagged, not counted (R3r5-06, R3r6-04).
- **What PBO and the selection compare.** The candidates, and again the chosen one with every other run on record
  for these bars that did not do better: other parameters and earlier versions of the code, whose returns the
  registry keeps. A run that did better was not what was chosen (it may have been a bug), and would hide the choice
  that was made. The worse of the two results counts.
- **The audit's premise.** The look-ahead audit runs every case in one process, so it vouches only for a
  strategy that keeps no state outside its instance; fresh processes check that (R3r5-02), every run under
  symbol names no run has used, so a cache on disk keyed by symbol cannot hand a run another's results
  (R3r6-02). It compares every order price an intent carries, not only targets (R3r6-01), at every bar a
  decision is taken at, in the engine, fills included (R3r7-01): a strategy may decide only from the features its
  ``prepare`` returned and the bar's context, and those features must be what the bars up to each bar give. The bars
  and the other columns of the frame are taken as known at their bar, so a column the strategy reads needs a
  statement of where it comes from (``columns``, R3r7-09).
- **One program.** Worker and helper processes import the strategy from disk; when that is not the code this process
  loaded, whose version the certificate carries, they stop the certification (``CodeChanged``, R3r7-05).
- **The path.** Candidates are evaluated on the event path, the one the execution plane runs, and a strategy
  with a vectorised twin must agree with it on the universe (R3r4-04); the look-ahead audit runs over the
  universe with one instance, as the engine does (R3r4-06).
- **Costs.** Everything is net of the asset class's default cost model (``CostModel.for_asset_class``). A
  costlier model may be given; a cheaper one fails, and the report records the full model used, and the capital.
- **Parameters.** A requested parameter set that cannot be evaluated is an error, never silently replaced
  by another one from the grid.
- **Radar.** A strategy that reads radar signals is certified on a radar history (``radar=``), and the
  look-ahead audit perturbs those signals too; without one, certification refuses. Its radar must change its
  target on every symbol of the universe, not on the universe pooled (R3r4-03).

The out-of-sample Sharpe comes from combinatorial purged cross-validation: in every split the best
in-sample parameter set is chosen on the training blocks and scored on the held-out ones, so the selection
itself is part of what is validated.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

import numpy as np
import pandas as pd

from quantradar.core.events import RadarSignalEvent
from quantradar.core.types import AssetClass
from quantradar.data_hub.universe import MissingDataReport, Universe
from quantradar.quant.audit.certificates import (
    DEFAULT_POLICY_HASH,
    DEFAULT_POLICY_PATH,
    CertificationPolicy,
    CertificationReport,
    CertificationStore,
    Certified,
    Verdict,
)
from quantradar.quant.audit.columns import STATEMENT, Basis, check_columns
from quantradar.quant.audit.cv import cpcv
from quantradar.quant.audit.levels import level_dependence
from quantradar.quant.audit.lookahead import (
    Finding,
    StateCheckUnavailable,
    audit_universe,
    default_cuts,
    state_carryover,
)
from quantradar.quant.audit.regimes import regime_breakdown
from quantradar.quant.audit.stats import dsr, min_track_record_length, moments, pbo_cscv, psr
from quantradar.quant.audit.trials import (
    RAW_FAMILY,
    TrialRegistry,
    bars_extent,
    canonical_params,
    data_fingerprint,
    overlaps,
    params_hash,
    terms_hash,
)
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.backtest.engine import BacktestConfig, as_universe
from quantradar.quant.backtest.metrics import periods_per_year, trades_24_7
from quantradar.quant.runner import RunResult, radar_coverage, returns_matrix, run_grid
from quantradar.quant.strategies.base import (
    RadarHistory,
    Strategy,
    VectorizedStrategy,
    reads_radar,
    replay_decisions,
    replay_universe,
    universe_parity,
    unverifiable_reason,
)

__all__ = [
    "DEFAULT_POLICY_HASH",
    "DEFAULT_POLICY_PATH",
    "CertificationPolicy",
    "CertificationReport",
    "CertificationStore",
    "Certified",
    "Verdict",
    "certify",
    "median_oos_sharpe",
    "radar_influence",
]

type Data = pd.DataFrame | Mapping[str, pd.DataFrame]
Parity = Literal["passed", "failed", "no vectorised path"]
Lookahead = Literal["passed", "failed", "not run"]


# ---------------------------------------------------------------------- the certification
@dataclass(frozen=True)
class _Case:
    """What is certified, and on what."""

    strategy_id: str
    chosen: RunResult
    frames: dict[str, pd.DataFrame]
    radar: Sequence[RadarSignalEvent]
    policy: CertificationPolicy
    costs: CostModel
    asset_class: AssetClass
    workers: int
    seed: int

    def build(self) -> Strategy:
        from quantradar.quant.strategies import build_strategy

        return build_strategy(self.strategy_id, **self.chosen.params)

    @property
    def index(self) -> pd.DatetimeIndex:
        return pd.DatetimeIndex(next(iter(self.frames.values())).index)


@dataclass
class _Judged:
    """The flags, and the reasons for a FAIL and for a WARN."""

    flags: set[str]
    fail: list[str] = field(default_factory=list)
    warn: list[str] = field(default_factory=list)

    def fails(self, reason: str, *flags: str) -> None:
        self.fail.append(reason)
        self.flags.update(flags)

    def warns(self, reason: str, *flags: str) -> None:
        self.warn.append(reason)
        self.flags.update(flags)

    @property
    def verdict(self) -> Verdict:
        return "FAIL" if self.fail else "WARN" if self.warn else "PASS"


def certify(
    strategy_id: str,
    data: Data,
    *,
    grid: Sequence[Mapping[str, Any]] | None = None,
    params: Mapping[str, Any] | None = None,
    registry: TrialRegistry | None = None,
    policy: CertificationPolicy | None = None,
    costs: CostModel | None = None,
    asset_class: AssetClass | str = AssetClass.EQUITY,
    perpetual: bool = False,
    universe: Universe | None = None,
    missing: MissingDataReport | None = None,
    data_flags: Sequence[str] = (),
    dataset: str = "",
    workers: int = 1,
    seed: int = 0,
    radar: Sequence[RadarSignalEvent] = (),
    columns: Mapping[str, Basis] | None = None,
    adjusted: bool = True,
) -> CertificationReport:
    """Certify ``strategy_id`` on ``data``: ``params`` (or, without them, the best Sharpe in ``grid``).

    ``registry`` defaults to the data directory's (``TrialRegistry.default()``); ``costs`` to the default
    model of ``asset_class`` (``perpetual`` for perpetual futures); ``radar`` is the signal history a
    radar-reading strategy is certified on; ``columns`` says where each extra column of the frames that the
    strategy reads comes from (``audit.columns``). ``adjusted=False`` says that the prices are what was paid on the
    day, with no split or dividend worked into them since; coins have neither."""
    pol = policy or CertificationPolicy.load()
    reg = registry if registry is not None else TrialRegistry.default()
    default_costs = CostModel.for_asset_class(asset_class, perpetual=perpetual)
    cost_model = costs if costs is not None else default_costs
    config = BacktestConfig()
    requested = None if params is None else canonical_params(strategy_id, params)  # invalid: raises
    label = _dataset_label(data, dataset)
    results = run_grid(
        strategy_id,
        _distinct(strategy_id, [*(grid or []), *([requested] if requested is not None else [])] or [{}]),
        data,
        workers=workers,
        seed=seed,
        costs=cost_model,
        config=config,
        registry=reg,
        dataset=label,
        mode="event",  # what the execution plane runs (R3r4-04)
        radar=radar,
        source="certify",
    )
    ok = [r for r in results if r.error is None and r.returns.size]
    chosen = _choose(results, ok, requested)
    case = _Case(strategy_id, chosen, as_universe(data), radar, pol, cost_model, AssetClass(asset_class), workers, seed)
    strategy, out = case.build(), _Judged(set(data_flags))

    parity = _judge_parity(case, strategy, out)
    lookahead, stated = _judge_lookahead(case, strategy, columns or {}, out)
    _judge_levels(case, columns or {}, adjusted, out)
    version = _judge_version(case, strategy, out)  # read last: what changed under the certification shows
    _judge_costs(case, default_costs, perpetual, out)
    radar_counts, by_symbol = _judge_radar(case, strategy, data, out)
    behind = _judge_search(case, reg, data, ok, terms_hash(cost_model, config), out)
    stats = _judge_returns(case, data, ok, behind, out)
    _judge_data(universe, missing, out)

    r = chosen.returns
    equity = np.cumprod(1.0 + np.nan_to_num(r))
    drawdown = equity / np.maximum.accumulate(equity) - 1.0
    return CertificationReport(
        strategy_id=strategy_id,
        strategy_version=version,
        params=chosen.params,
        verdict=out.verdict,
        reasons=out.fail + out.warn,
        trial_registry=str(reg.path),
        asset_class=str(case.asset_class),
        costs=cost_model.model_dump(),
        capital=config.initial_cash,
        data_hash=data_fingerprint(data, radar),
        dataset=label,
        symbols=list(case.frames),
        start=str(case.index[0]),
        end=str(case.index[-1]),
        radar_signals=radar_counts,
        radar_influence=min(by_symbol.values()) if by_symbol else None,
        radar_influence_by_symbol=by_symbol,
        perpetual=perpetual,
        families=behind.families,
        n_trials=behind.n_trials,
        n_versions=behind.n_versions,
        n_evaluations=behind.n_evaluations,
        n_datasets=behind.n_datasets,
        parity=parity,
        policy_hash=pol.policy_hash,
        n_trades=chosen.n_trades,
        lookahead=lookahead,
        columns=stated,
        orders=_orders(case),
        data_flags=sorted(out.flags),
        metrics=chosen.metrics,
        policy=pol.model_dump(),
        adjusted=adjusted and case.asset_class is not AssetClass.CRYPTO,
        equity=equity.tolist(),
        drawdown=drawdown.tolist(),
        **stats,
    )


# ---------------------------------------------------------------------- the candidates and the data
def _distinct(strategy_id: str, wanted: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The candidates, a parameter set given twice in any form being one."""
    out: dict[str, dict[str, Any]] = {}
    for p in wanted:
        try:
            key = params_hash(canonical_params(strategy_id, p))
        except ValueError:
            key = params_hash(dict(p))
        out.setdefault(key, dict(p))
    return list(out.values())


def _choose(results: Sequence[RunResult], ok: Sequence[RunResult], requested: dict[str, Any] | None) -> RunResult:
    if requested is not None:
        match = next((r for r in results if r.params_hash == params_hash(requested)), None)
        if match is None or match.error is not None or not match.returns.size:
            reason = match.error if match is not None and match.error else "no returns"
            raise ValueError(f"the requested parameters {requested} could not be evaluated: {reason}")
        return match
    if not ok:
        raise ValueError(f"no parameter set could be evaluated: {[r.error for r in results]}")
    return max(ok, key=lambda r: _or_floor(r.sharpe))


def _dataset_label(data: Data, given: str) -> str:
    """The caller's name for the data, and what the frames say of themselves (``attrs["dataset"]``): a name never
    hides that bars are synthetic."""
    frames = [data] if isinstance(data, pd.DataFrame) else list(data.values())
    own = sorted({str(f.attrs.get("dataset") or "") for f in frames} - {"", given})
    return " + ".join([given, *own] if given else own)


def _benchmark_close(data: Data) -> pd.Series:
    if isinstance(data, pd.DataFrame):
        return data["close"].astype(float)
    closes = pd.concat({k: v["close"].astype(float) for k, v in data.items()}, axis=1).sort_index().ffill()
    return (closes / closes.bfill().iloc[0]).mean(axis=1)  # equal-weight index of the universe


def _judge_data(universe: Universe | None, missing: MissingDataReport | None, out: _Judged) -> None:
    if (universe is not None and universe.survivorship_biased) or "survivorship_biased" in out.flags:
        out.warns("the universe is survivorship-biased (today's constituents): capped at WARN", "survivorship_biased")
    if (missing is not None and not missing.ok) or "missing_data" in out.flags:
        out.warns("bars are missing for part of the universe", "missing_data")
    if "old_prices" in out.flags:
        out.warns("the newest of these prices is more than a fortnight old: the verdict is not about now", "old_prices")


# ---------------------------------------------------------------------- the code
def _judge_version(case: _Case, strategy: Strategy, out: _Judged) -> str:
    from quantradar.quant.strategies import CodeChanged

    version, ran = str(strategy.version), case.chosen.version
    if (
        "unverifiable-" in version
    ):  # no lookup can ever match this version (N4): say so instead of a PASS nobody can use
        why = unverifiable_reason(strategy) or "no source for it, or code changed since it was loaded"
        out.fail.insert(
            0,
            f"the strategy's code cannot be verified ({why}), so its version matches nothing: keep the strategy in "
            "a module and certify it from a fresh process",
        )
        out.flags.add("unverifiable_code")
    elif "unverifiable-" not in ran and ran != version:
        raise CodeChanged(f"the code of {case.strategy_id} changed while it was being certified ({ran}, now {version})")
    return version


def _judge_parity(case: _Case, strategy: Strategy, out: _Judged) -> Parity:
    """The search ran the vectorised path, the execution plane runs the event path: they must agree (R3r4-04)."""
    radar = reads_radar(strategy)
    if not isinstance(strategy, VectorizedStrategy) or (radar and not isinstance(strategy, RadarHistory)):
        return "no vectorised path"
    seen = universe_parity(case.build, case.frames, radar=case.radar if radar else ())
    if seen.ok:
        return "passed"
    out.fails(
        f"the event path (what the execution plane runs) and the vectorised path (what research ran) disagree "
        f"on {seen.mismatches} bar(s), first at {seen.first_mismatch}: fix the strategy's parity"
    )
    return "failed"


def _judge_lookahead(
    case: _Case, strategy: Strategy, columns: Mapping[str, Basis], out: _Judged
) -> tuple[Lookahead, list[dict[str, str]]]:
    from quantradar.quant.strategies import loaded_version

    pol = case.policy
    if pol.lookahead_cuts <= 0:
        out.warns("the look-ahead audit was not run")
        return "not run", []
    radar = case.radar if reads_radar(strategy) else None
    n = len(case.index)
    code = loaded_version(strategy)
    findings = audit_universe(  # the universe as the engine runs it: one instance, every symbol (R3r4-06)
        case.strategy_id,
        case.build,
        case.frames,
        default_cuts(n, strategy.warmup_bars, pol.lookahead_cuts, np.random.default_rng(case.seed)),
        seed=case.seed,
        radar=radar,
        one_at_a_time=pol.audit_max_symbols,
        costs=case.costs,
        bar_limit=pol.audit_bars,
        workers=case.workers,
        rebuild=(case.strategy_id, case.chosen.params, code) if code is not None else None,
    )
    stated: list[dict[str, str]] = []
    if not any(f.perturbation == "none" for f in findings):  # it runs on these bars, so the rest can be asked
        findings += _state_findings(case, radar, out)
        stated, wrong = check_columns(case.strategy_id, case.build, case.frames, columns, radar=radar or ())
        findings += wrong
    if any(f.kind == "state" for f in findings):
        out.fails(
            "a run's result depends on an earlier run in the same process (state kept outside the strategy "
            "instance, such as a module-level cache or a cache on disk keyed by symbol), or on the symbols' "
            "names: the look-ahead audit cannot vouch for it",
            "state_outside_instance",
        )
    elif findings:
        leak = findings[0].detail
        out.fails(f"the look-ahead audit found values that depend on later bars, or that it cannot check: {leak}")
    elif 0 < pol.audit_bars < n - 1:  # the engine takes no decision at the last bar
        out.warns(
            f"the look-ahead audit recomputed the features at {pol.audit_bars} of up to {n - 1} decision bars "
            "(audit_bars): a leak at the others would not show",
            "lookahead_partial",
        )
    trusted = [c for c in stated if c["basis"] in ("trusted", "not stated")]
    if trusted:
        who = ", ".join(c["column"] + (f" (trusted: {c['by']})" if c["by"] else "") for c in trusted)
        out.warns(
            f"the strategy reads {who}, which the look-ahead audit takes as known at its own bar and cannot check: "
            + STATEMENT,
            "columns_on_trust",
        )
    return "failed" if findings else "passed", stated


def _judge_levels(case: _Case, columns: Mapping[str, Basis], adjusted: bool, out: _Judged) -> None:
    if not adjusted or case.asset_class is AssetClass.CRYPTO or out.fail:
        return
    share = level_dependence(case.build, case.frames, radar=case.radar, columns=columns)
    if share:
        out.warns(
            f"its decisions rest on the level of the prices ({share:.1%} of the bars are decided otherwise when each "
            "symbol's prices are multiplied by a number of its own), and adjusted prices know of splits and dividends "
            "that came later: build it on returns or ratios, or certify it on the prices of the day (adjusted=False)",
            "price_level",
        )


def _state_findings(case: _Case, radar: Sequence[RadarSignalEvent] | None, out: _Judged) -> list[Finding]:
    """The audit runs every case in one process: only valid for a strategy with no state outside the instance,
    which fresh processes check (R3r5-02)."""
    try:
        carried = state_carryover(case.strategy_id, case.build, case.frames, seed=case.seed, radar=radar)
    except StateCheckUnavailable as exc:
        out.warns(
            f"whether the strategy keeps state outside its instance could not be checked in a fresh process "
            f"({exc}): the look-ahead audit vouches only for a strategy that keeps none",
            "state_unchecked",
        )
        return []
    return [] if carried is None else [carried]


def _orders(case: _Case) -> list[str]:
    """The kinds of orders the strategy decided, on the bars the engine lets it decide at."""
    try:
        decided = replay_decisions(case.build(), case.frames, radar=case.radar, until=len(case.index) - 2)
    except Exception:
        return []
    kinds = {name for code, name in enumerate(("market", "limit", "stop")) if (decided[:, :, 1] == code).any()}
    kinds |= {name for i, name in ((4, "stop-loss"), (5, "take-profit")) if np.isfinite(decided[:, :, i]).any()}
    return sorted(kinds)


# ---------------------------------------------------------------------- costs and radar
def _judge_costs(case: _Case, default_costs: CostModel, perpetual: bool, out: _Judged) -> None:
    cheaper = case.costs.cheaper_than(default_costs)
    if case.costs.is_zero:
        out.fails(
            "the cost model has no per-fill friction (a research override): results are not net of costs", "zero_costs"
        )
    elif cheaper:
        out.fails(
            f"the cost model charges less than the {case.asset_class} default on {', '.join(cheaper)}",
            "costs_below_default",
        )
    # the calendar, not the bar size (R3r3-03); weekdays that carry a real share of the bars (N3)
    if trades_24_7(case.index) and case.asset_class == AssetClass.EQUITY:
        out.fails(
            "the bars trade every day of the week (24/7) but are certified as equity: certify crypto as crypto",
            "asset_class_mismatch",
        )
    if perpetual:
        out.warns("certified with perpetual-futures carry: not a certification for spot trading", "perpetual")


def _judge_radar(case: _Case, strategy: Strategy, data: Data, out: _Judged) -> tuple[dict[str, int], dict[str, float]]:
    if not reads_radar(strategy):
        return {}, {}
    by_symbol = radar_influence(case.strategy_id, case.chosen.params, case.frames, case.radar)
    least, enough = min(by_symbol.values()), case.policy.radar_min_influence
    if least == 0.0:  # on any symbol: per symbol, not pooled (R3r4-03)
        idle = sorted(sym for sym, share in by_symbol.items() if share == 0.0)
        out.fails(
            f"the radar history never changes the strategy's target on {', '.join(idle)}: this would certify the "
            "base strategy under the radar reader's name there",
            "radar_inactive",
        )
    elif least < enough:
        sparse = sorted(sym for sym, share in by_symbol.items() if share < enough)
        out.warns(
            f"the radar changes the target on {_f(least)} of the bars of {', '.join(sparse)} "
            f"(< {enough}): the result there is mostly the base strategy's",
            "radar_sparse",
        )
    return radar_coverage(data, case.radar), by_symbol


def radar_influence(
    strategy_id: str,
    params: Mapping[str, Any],
    frames: Mapping[str, pd.DataFrame],
    radar: Sequence[RadarSignalEvent],
) -> dict[str, float]:
    """Per symbol, the share of bars where the strategy's target with its radar history differs from its target
    without one, on the event path the certified returns come from and the execution plane runs (R3r4-04),
    over the universe with one instance as the engine runs it. Zero on a symbol means the certification would
    be the base strategy's there (R3r3-02, R3r4-03)."""
    from quantradar.quant.strategies import build_strategy

    n = len(next(iter(frames.values())))
    with_radar = replay_universe(build_strategy(strategy_id, **params), frames, radar=radar, until=n - 2)
    without = replay_universe(build_strategy(strategy_id, **params), frames, radar=(), until=n - 2)
    changed = ~np.isclose(with_radar, without, equal_nan=True)
    return {str(sym): float(changed[:, k].sum() / max(n, 1)) for k, sym in enumerate(frames)}


# ---------------------------------------------------------------------- the search behind the winner
@dataclass
class _Behind:
    """The search on record behind the candidates."""

    families: list[str]
    n_trials: int
    n_versions: int
    n_evaluations: int
    n_datasets: int
    tried: dict[str, np.ndarray]  # the returns of every distinct result on these bars


def _judge_search(
    case: _Case, reg: TrialRegistry, data: Data, ok: Sequence[RunResult], terms: str, out: _Judged
) -> _Behind:
    bars_hash = data_fingerprint(data)
    # what the candidates are: their own family's trials and, for a composite, its members'
    held: dict[str, set[tuple[str, str]]] = {case.strategy_id: set()}
    for r in ok:
        for key in r.trials:
            held.setdefault(key.family, set()).add((key.params_hash, key.code))
    families = list(held)
    # was each chosen by a recorded search? (on these bars, by this code, before this certification; R3r4-02) A
    # configuration evaluated inside another composite's search was searched too (R3r5-01); inside this family's
    # own evaluations it says no more than the candidate's own search does
    unsearched = {
        f: len(keys - reg.trials_on(f, bars_hash=bars_hash, exclude_source="certify", not_member_of=families))
        for f, keys in held.items()
    }
    if any(unsearched.values()):  # two hand-picked candidates, or one look at a winner, are not a search (R3r3-01)
        own = unsearched.pop(case.strategy_id)
        unseen = [f"{own} of {len(held[case.strategy_id])} candidate(s)"] if own else []
        unseen += [f"{n} {f} member configuration(s)" for f, n in sorted(unsearched.items()) if n]
        out.warns(
            f"no recorded search on this data evaluated {' and '.join(unseen)}, with the code as it is now, before "
            "this certification (its own earlier certifications do not count): run the search through the runner or "
            "the engine first, recorded in this registry; a search made elsewhere (another registry, raw targets) "
            "cannot be counted",
            "no_prior_search",
        )
    tried = reg.search_on(families, bars_hash, terms)
    if tried.unseen:
        beyond = ", ".join(f"{n} {f} trial(s)" for f, n in sorted(tried.unseen.items()))
        out.warns(
            f"PBO and the selection cannot compare {beyond} made on these bars: their returns are not on record under "
            "these costs (search with the costs and capital you certify with)",
            "search_not_covered",
        )
    if before := {f: n for f in families if (n := len(reg.tried_before(f, bars_hash)))}:
        beyond = ", ".join(f"{n} {f} parameter set(s)" for f, n in sorted(before.items()))
        out.warns(
            f"PBO and the selection cannot compare {beyond} tried on these bars as they were earlier, or on their "
            "beginning: certify with the whole grid, so that each is tried on them as they are now",
            "search_not_covered",
        )
    # raw target weights backtested on these bars, or on bars that overlap them (the same symbols at overlapping
    # times, whatever other columns the frames carried): research no strategy id stands behind (R3r5-06, R3r6-04).
    # A raw row recorded before extents were kept is matched by its bars' fingerprint
    extent = bars_extent(case.frames)
    raw_runs = sum(
        1
        for t in reg.trials(RAW_FAMILY)
        if (overlaps(t.params["bars"], extent) if isinstance(t.params.get("bars"), dict) else t.data_hash == bars_hash)
    )
    if raw_runs:
        out.warns(
            f"{raw_runs} backtest(s) of raw target weights (BacktestEngine.run_targets) were run on these bars or on "
            "bars overlapping them: no strategy id stands behind them, so the search they made cannot be counted "
            "in the DSR or PBO",
            "unattributed_research",
        )
    if TrialRegistry.default_depends_on_cwd() and reg.path == TrialRegistry.default_path():
        out.warns(  # passed explicitly or not (R3r3-01)
            "the trial registry was found through a relative data directory, so research run from another "
            "working directory is not counted: set QR_DATA_DIR to an absolute path (or pass a registry)",
            "registry_depends_on_cwd",
        )
    n_datasets = max(
        [
            reg.datasets(case.strategy_id, of=data_fingerprint(data, case.radar)),
            *(reg.bar_sets(f, of=bars_hash) for f in families),
        ]
    )
    if n_datasets > 1:
        out.warns(
            f"the family (or a member family) has been evaluated on {n_datasets} datasets: the DSR deflates the "
            "trials, not the choice among datasets (a search on the beginning of these bars is none, if they go on to "
            "the present)",
            "multiple_datasets",
        )
    return _Behind(
        families,
        reg.count_all(families),  # members searched inside other composites included, this family's own once (R3r5-01)
        reg.versions(families),
        sum(reg.evaluations(f, not_member_of=families) for f in families),
        n_datasets,
        tried.returns,
    )


# ---------------------------------------------------------------------- the returns
def _judge_returns(case: _Case, data: Data, ok: Sequence[RunResult], behind: _Behind, out: _Judged) -> dict[str, Any]:
    """The statistics of the chosen returns, as the report's fields."""
    pol, r = case.policy, case.chosen.returns
    ppy = periods_per_year(case.index[-len(r) :]) if len(case.index) >= 2 else 252.0
    m = moments(r)
    sr = m.sharpe
    deflated = dsr(r, max(behind.n_trials, 1))
    d = deflated.dsr if deflated is not None else None
    mintrl = None if sr is None else min_track_record_length(sr, 0.0, m.skew, m.kurtosis, 1 - pol.mintrl_confidence)
    matrices, n_compared = _compared(case.chosen, ok, behind.tried)
    usable = [x for x in matrices if x.shape[1] >= 2 and x.shape[0] >= pol.pbo_partitions * 2]
    pbo = max((pbo_cscv(x, pol.pbo_partitions).pbo for x in usable), default=None)
    scores = [median_oos_sharpe(x, pol) for x in matrices]
    oos = None if any(s is None for s in scores) else min(s for s in scores if s is not None)
    regimes = regime_breakdown(r, _benchmark_close(data), ppy, min_bars=pol.regime_min_bars)

    tries = f"{behind.n_trials} trial(s)"
    if behind.n_versions > 1:
        tries += f", among them {behind.n_versions} versions of the code"
    if d is None or d < pol.dsr_fail_below:
        out.fails(f"DSR {_f(d)} < {pol.dsr_fail_below} after {tries}")
    elif d < pol.dsr_pass_at:
        out.warns(f"DSR {_f(d)} is in [{pol.dsr_fail_below}, {pol.dsr_pass_at}) after {tries}")
    if pbo is None:
        out.warns(
            "PBO was not computed (one parameter set, or too few bars): selection overfitting is unchecked",
            "pbo_not_computed",
        )
    elif pbo > pol.pbo_fail_above:
        out.fails(f"PBO {pbo:.2f} > {pol.pbo_fail_above}")
    elif pbo > pol.pbo_pass_at:
        out.warns(f"PBO {pbo:.2f} is in ({pol.pbo_pass_at}, {pol.pbo_fail_above}]")
    if oos is None or oos <= 0:
        out.fails(f"median out-of-sample net Sharpe {_f(oos)} <= 0")
    if mintrl is None:
        out.fails("no track record is long enough: the net Sharpe ratio is not positive")
    elif mintrl > m.n:
        out.fails(f"{m.n} bars are fewer than the minimum track record length ({mintrl:.0f})")
    for g in regimes:
        if g.counted and g.sharpe is not None and g.sharpe < pol.regime_sharpe_warn_below:
            out.warns(f"{g.regime} regime net Sharpe {g.sharpe:.2f} < {pol.regime_sharpe_warn_below}")
    if case.chosen.n_trades < pol.min_trades_warn:
        out.warns(f"{case.chosen.n_trades} closed trades < {pol.min_trades_warn}")
    return {
        "n_bars": m.n,
        "n_compared": n_compared,
        "psr": None if sr is None else psr(sr, m.n, 0.0, m.skew, m.kurtosis),
        "dsr": d,
        "pbo": pbo,
        "median_oos_sharpe": None if oos is None else oos * math.sqrt(ppy),
        "min_track_record": mintrl,
        "regimes": [asdict(g) for g in regimes],
    }


def _compared(
    chosen: RunResult, ok: Sequence[RunResult], tried: Mapping[str, np.ndarray]
) -> tuple[list[np.ndarray], int]:
    """What PBO and the selection look at: the candidates; and the chosen one with everything else tried on these
    bars that did not do better (left out when the candidates hold all of it). And how many distinct results."""
    candidates = {r.outcome for r in ok}
    bar = _or_floor(_sharpe(chosen.returns))
    others = {
        outcome: x
        for outcome, x in tried.items()
        if outcome != chosen.outcome and len(x) == len(chosen.returns) and _or_floor(_sharpe(x)) <= bar
    }
    matrices = [returns_matrix(ok)]
    if not set(others) <= candidates:
        matrices.append(np.column_stack([chosen.returns, *others.values()]))
    return matrices, len(candidates | set(others))


def median_oos_sharpe(matrix: np.ndarray, policy: CertificationPolicy) -> float | None:
    """CPCV with the selection inside each split: choose the best in-sample column on the training indices
    (purged and embargoed), score that column on the test indices; the median over splits (per bar)."""
    n = matrix.shape[0]
    if n < policy.cpcv_groups * 10:
        return None
    splits, _ = cpcv(n, policy.cpcv_groups, policy.cpcv_test_groups, label_horizon=1, embargo_pct=policy.embargo_pct)
    scores = []
    for sp in splits:
        ins = [_or_floor(_sharpe(matrix[sp.train, j])) for j in range(matrix.shape[1])]
        best = int(np.argmax(ins))
        oos = _sharpe(matrix[sp.test, best])
        scores.append(oos if oos is not None else 0.0)
    return float(np.median(scores)) if scores else None


def _sharpe(r: np.ndarray) -> float | None:
    r = r[np.isfinite(r)]
    if r.size < 2:
        return None
    sd = float(r.std(ddof=1))
    return float(r.mean() / sd) if sd > 0 else None


def _or_floor(x: float | None) -> float:
    return -math.inf if x is None else x  # an undefined Sharpe ranks last; a Sharpe of exactly 0 is still 0


def _f(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.3f}"
