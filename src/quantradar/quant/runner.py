"""The parallel research runner (P3-13): evaluate many parameter sets, deterministically.

- Parameter sets are validated and completed with their defaults first (``canonical_params``), so ``{}``
  and the explicit defaults are one trial, and a result's ``params`` are the full set that ran.
- Each task's seed is derived from the run seed and the parameter set itself, so a parameter set gets the
  same seed in any grid, at any position, with 1 or N worker processes and in any completion order.
- Every evaluated parameter set is recorded in the trial registry by the parent process (workers never
  write it) once the grid finishes or fails: a pool that breaks part-way still records every evaluation
  that finished, and the ones the failure took down as errors, so the trial count behind a selection is never
  under-counted. Without an explicit registry the data directory's one is used. A composite's evaluation is
  recorded for each of its member configurations too, under the member's family (R3r5-01). A direct
  ``BacktestEngine.run`` (a notebook search) is recorded too (source ``engine``, R3r3-01);
  ``BacktestEngine.run_targets``, which backtests raw weights no strategy id stands behind, is recorded as raw
  research no trial count can attribute, and certification warns about it (R3r5-06).
- A strategy that reads radar signals needs a radar history (``radar=``) with signals for every symbol in the
  data: without them it would be evaluated as its base strategy, so the runner refuses (every parameter set is
  checked, so a grid that mixes radar readers and others is refused too).
- Workers only compute: a strategy is built from its registry id and plain parameters in the worker, and
  each result carries the net returns needed for PBO and walk-forward selection. A worker imports the strategy
  from disk, so it first checks that its code is the one this process loaded (``CodeChanged`` stops the grid
  otherwise, R3r7-05); code that cannot be verified is evaluated in this process, whatever ``workers`` says.
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Mapping, Sequence
from concurrent.futures import Future, as_completed
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from quantradar.core.events import RadarSignalEvent
from quantradar.quant.audit.trials import (
    TrialKey,
    TrialRegistry,
    canonical_params,
    course,
    data_fingerprint,
    members_of,
    params_hash,
    terms_hash,
)
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.backtest.engine import BacktestConfig, BacktestEngine, as_universe
from quantradar.quant.strategies.base import known_at, micros, reads_radar, utc_micros
from quantradar.quant.workers import worker_pool


@dataclass(frozen=True)
class Task:
    index: int
    strategy_id: str
    params: dict[str, Any]
    seed: int
    version: str | None = None  # for a worker process: the code it must run


@dataclass
class RunResult:
    index: int
    strategy_id: str
    params: dict[str, Any]  # canonical (validated, defaults included) when the set is valid, else as given
    seed: int
    returns: np.ndarray
    metrics: dict[str, Any] = field(default_factory=dict)
    n_trades: int = 0
    error: str | None = None
    version: str = ""  # the code that ran
    outcome: str | None = None  # what it did (``BacktestResult.outcome``); None when it raised
    trials: tuple[TrialKey, ...] = ()  # what the registry filed it under: its own trial, then its members'

    @property
    def sharpe(self) -> float | None:
        value = self.metrics.get("sharpe")
        return float(value) if isinstance(value, int | float) and math.isfinite(value) else None

    @property
    def params_hash(self) -> str:
        return params_hash(self.params)


def task_seed(seed: int, params: Mapping[str, Any]) -> int:
    """The seed of one parameter set's evaluation: a function of the run seed and the parameters only."""
    digest = int(params_hash(params)[:16], 16)
    return int(np.random.SeedSequence([seed, digest >> 32, digest & 0xFFFFFFFF]).generate_state(1)[0])


def _canonical_or_given(strategy_id: str, params: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """(the canonical parameter set, True), or (the set as given, False) when it is invalid: an invalid set
    is still evaluated and recorded, so the failure is a counted trial."""
    try:
        return canonical_params(strategy_id, params), True
    except (ValueError, TypeError):
        return dict(params), False


def radar_coverage(
    data: pd.DataFrame | Mapping[str, pd.DataFrame], radar: Sequence[RadarSignalEvent]
) -> dict[str, int]:
    """Per symbol of the data (as the engine labels it), how many radar signals are delivered by the last bar a
    decision is taken at (the one before the last: a signal known only at the last bar never reaches a strategy,
    R3r3-02)."""
    frames = as_universe(data)
    index = next(iter(frames.values())).index
    if len(index) < 2:
        return dict.fromkeys(frames, 0)
    last = int(utc_micros(index[-2:-1])[0])
    counts = dict.fromkeys(frames, 0)
    for s in radar:
        if s.symbol in counts and micros(known_at(s)) <= last:
            counts[s.symbol] += 1
    return counts


def require_radar(
    strategy_id: str, data: pd.DataFrame | Mapping[str, pd.DataFrame], radar: Sequence[RadarSignalEvent]
) -> dict[str, int]:
    """Refuse to evaluate a radar reader on data whose symbols have no radar signal (it would run radar-blind)."""
    counts = radar_coverage(data, radar)
    missing = sorted(sym for sym, n in counts.items() if n == 0)
    if missing:
        raise ValueError(
            f"{strategy_id} reads radar signals, and none are known for {missing} before the last bar: pass radar= "
            "with signals for every symbol (a frame without attrs['symbol'] is labelled 'ASSET')"
        )
    return counts


def _evaluate(
    task: Task,
    data: pd.DataFrame | Mapping[str, pd.DataFrame],
    costs: CostModel,
    config: BacktestConfig,
    mode: str,
    radar: Sequence[RadarSignalEvent],
) -> RunResult:
    from quantradar.quant.strategies import CodeChanged, build_strategy, same_code

    np.random.seed(task.seed % 2**32)  # any legacy global-RNG use inside a strategy is seeded per task too
    out = RunResult(task.index, task.strategy_id, task.params, task.seed, np.array([]))
    try:
        strategy = build_strategy(task.strategy_id, **task.params)
        if task.version is not None:
            same_code(strategy, task.version)
        out.version = strategy.version
        engine = BacktestEngine(costs, config, _record=False)  # the parent records (one row per task)
        result = engine.run(strategy, data, mode=mode, radar=radar)  # type: ignore[arg-type]
        out.returns, out.metrics, out.outcome = result.returns, result.metrics(), result.outcome
        out.n_trades = sum(t.exit_t is not None for t in result.trades)
    except CodeChanged:
        raise  # not this parameter set's fault: no result of this grid can be trusted
    except Exception as exc:  # reported per task; one bad parameter set never sinks the grid
        return dataclasses.replace(out, returns=np.array([]), outcome=None, error=repr(exc)[:500])
    return out


def run_grid(
    strategy_id: str,
    grid: Sequence[Mapping[str, Any]],
    data: pd.DataFrame | Mapping[str, pd.DataFrame],
    *,
    workers: int = 1,
    seed: int = 0,
    costs: CostModel | None = None,
    config: BacktestConfig | None = None,
    registry: TrialRegistry | None = None,
    dataset: str = "",
    mode: str = "auto",
    radar: Sequence[RadarSignalEvent] = (),
    source: str = "search",
) -> list[RunResult]:
    """Evaluate every parameter set in ``grid`` (results in grid order) and record each one as a trial in
    ``registry`` (default: ``TrialRegistry.default()``, the data directory's), tagged ``source`` (``certify``
    for a certification's own candidates). A parameter set given twice (in any spelling) is evaluated and
    recorded once and its result returned at each position. ``mode="auto"`` takes the vectorised path whenever
    the strategy has one that can take the radar history, else the event path."""
    from quantradar.quant.strategies import CodeChanged, build_strategy, loaded_version

    reg = registry if registry is not None else TrialRegistry.default()
    checked = [_canonical_or_given(strategy_id, p) for p in grid]
    params = [p for p, _ in checked]
    if any(reads_radar(build_strategy(strategy_id, **p)) for p, ok in checked if ok):
        require_radar(strategy_id, data, radar)
    first_of: dict[str, int] = {}
    tasks: list[Task] = []
    spread = workers > 1  # only code that a worker can prove it shares may run in one
    for i, (p, ok) in enumerate(checked):
        if params_hash(p) in first_of:  # canonical duplicates: one evaluation (N-e)
            continue
        first_of[params_hash(p)] = i
        code = loaded_version(build_strategy(strategy_id, **p)) if spread and ok else None
        spread = spread and (code is not None or not ok)
        tasks.append(Task(i, strategy_id, p, task_seed(seed, p), code))
    positions = [first_of[params_hash(p)] for p in params]
    cost_model, cfg = costs or CostModel(), config or BacktestConfig()
    radar = list(radar)
    data_hash, bars_hash, moved = data_fingerprint(data, radar), data_fingerprint(data), course(data, radar)
    terms = terms_hash(cost_model, cfg)
    done: dict[int, RunResult] = {}
    try:
        if not spread or len(tasks) <= 1:
            for t in tasks:
                done[t.index] = _evaluate(t, data, cost_model, cfg, mode, radar)
        else:
            with worker_pool(workers) as pool:
                futures: dict[Future[RunResult], int] = {
                    pool.submit(_evaluate, t, data, cost_model, cfg, mode, radar): t.index for t in tasks
                }
                try:
                    for fut in as_completed(futures):
                        result = fut.result()
                        done[result.index] = result
                finally:  # a pool that breaks part-way: keep whatever finished, and count what it took down
                    for fut, i in futures.items():
                        if i in done or not fut.done() or fut.cancelled():
                            continue
                        exc = fut.exception()
                        if exc is None:
                            done[i] = fut.result()
                        elif not isinstance(exc, CodeChanged):  # that one never ran
                            t = next(task for task in tasks if task.index == i)
                            done[i] = RunResult(i, strategy_id, t.params, t.seed, np.array([]), error=repr(exc)[:500])
    finally:
        for i in sorted(done):
            r = done[i]
            r.trials = tuple(
                reg.record(
                    strategy_id,
                    r.params,
                    dataset=dataset,
                    seed=r.seed,
                    n_bars=int(r.returns.size),
                    sharpe=r.sharpe,
                    data_hash=data_hash,
                    source=source,
                    bars_hash=bars_hash,
                    members=members_of(strategy_id, r.params),
                    version=r.version,
                    outcome=r.outcome,
                    terms=terms,
                    returns=r.returns if r.returns.size else None,
                    course=moved,
                )
            )
    return [dataclasses.replace(done[first], index=k) for k, first in enumerate(positions)]


def returns_matrix(results: Sequence[RunResult]) -> np.ndarray:
    """(bars x trials) net returns of the successful runs, one column per distinct parameter set, for PBO and
    walk-forward selection."""
    seen: set[str] = set()
    ok = []
    for r in results:
        if r.error is None and r.returns.size and r.params_hash not in seen:
            seen.add(r.params_hash)
            ok.append(r.returns)
    if not ok:
        return np.empty((0, 0))
    n = min(len(r) for r in ok)
    return np.column_stack([r[-n:] for r in ok])
