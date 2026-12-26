"""Phase 3 cold review, round 1 (R3q-01..R3q-16 and the nits): each reviewer repro, now handled."""

from __future__ import annotations

import importlib
import math
import sys
from collections.abc import Sequence
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from quantradar.core.events import Provenance, RadarSignalEvent
from quantradar.core.types import AssetClass, Direction
from quantradar.data_hub.synthetic import gbm, planted_signal
from quantradar.quant import runner as runner_mod
from quantradar.quant.allocators import Constraints, MinCVaR, MinVariance
from quantradar.quant.allocators.base import cap_weights
from quantradar.quant.audit.certify import CertificationPolicy, CertificationStore, _or_floor, certify
from quantradar.quant.audit.cv import cpcv, walk_forward
from quantradar.quant.audit.lookahead import (
    audit_all,
    audit_strategy,
    default_cuts,
    perturb_after,
    strategy_factories,
)
from quantradar.quant.audit.regimes import regime_breakdown, regime_masks
from quantradar.quant.audit.trials import TrialRegistry, canonical_params
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.backtest.engine import BacktestEngine
from quantradar.quant.backtest.metrics import periods_per_year
from quantradar.quant.regime import trend_state
from quantradar.quant.runner import run_grid
from quantradar.quant.strategies import build_strategy
from quantradar.quant.strategies.base import (
    BarContext,
    BaseStrategy,
    StrategyIntent,
    StrategyParams,
    check_parity,
    known_at,
    micros,
    utc_micros,
    variant,
    with_symbol,
)
from quantradar.quant.strategies.radar_overlay import RadarOverlay

ZERO = CostModel.zero()
FAST = CertificationPolicy(lookahead_cuts=1)


def sig(
    ts: Any, direction: Direction, conviction: float = 0.95, *, as_of: Any = None, symbol: str = "ASSET"
) -> RadarSignalEvent:
    produced = pd.Timestamp(ts)
    produced = produced.tz_localize("UTC") if produced.tz is None else produced.tz_convert("UTC")
    inputs = produced if as_of is None else pd.Timestamp(as_of)
    inputs = inputs.tz_localize("UTC") if inputs.tz is None else inputs.tz_convert("UTC")
    return RadarSignalEvent(
        ts_event=produced.to_pydatetime(),
        source="test",
        symbol=symbol,
        asset_class=AssetClass.EQUITY,
        direction=direction,
        conviction=conviction,
        provenance=Provenance(synthesizer="rules"),
        as_of=inputs.to_pydatetime(),
    )


def opposing(frame: pd.DataFrame, base: Any, every: int = 9) -> list[RadarSignalEvent]:
    """Signals against the base strategy's current side, produced an hour before a bar."""
    targets = base.mask_warmup(base.target_positions(frame))
    out = []
    for i in range(30, len(frame), every):
        direction = Direction.SHORT if targets[i] >= 0 else Direction.LONG
        out.append(sig(frame.index[i] - pd.Timedelta(hours=1), direction))
    return out


def flat_bars(n: int = 12, price: float = 100.0) -> pd.DataFrame:
    idx = pd.date_range("2020-01-01", periods=n, freq="D", tz="UTC")
    return pd.DataFrame({"open": price, "high": price, "low": price, "close": price, "volume": 1e6}, index=idx)


class Script(BaseStrategy):
    """Emits scripted intents at given bars and records the target the engine reports at every bar."""

    id = "script"

    def __init__(self, script: dict[int, Sequence[StrategyIntent]]) -> None:
        super().__init__()
        self.script = script
        self.seen: dict[int, float] = {}

    def on_bar(self, ctx: BarContext) -> Sequence[StrategyIntent]:
        self.seen[ctx.t] = ctx.target
        return list(self.script.get(ctx.t, ()))


# ---------------------------------------------------------------------- R3q-01 / R3q-14: trials
GRID6 = [{"lookback": lb, "threshold": th} for lb in (10, 20, 40) for th in (0.0, 0.02)]


def test_a_search_without_a_registry_argument_is_still_counted(_research_data_dir: Path) -> None:
    data = gbm(1500, seed=1, mu=0.0)
    grid = [{"lookback": lb, "threshold": 0.0} for lb in range(10, 130, 5)]
    results = run_grid("momentum", grid, data)  # no registry: the data directory's
    best = max((r for r in results if r.sharpe is not None), key=lambda r: r.sharpe or -math.inf)
    rep = certify("momentum", data, params=best.params, policy=FAST)
    assert rep.n_trials == len(grid)  # the search is counted, not just the one certified set
    assert Path(rep.trial_registry).is_relative_to(_research_data_dir)


def test_a_pool_that_breaks_part_way_still_records_what_finished(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class BreakingPool:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> BreakingPool:
            return self

        def __exit__(self, *exc: object) -> bool:
            return False

        def submit(self, fn: Any, task: Any, *args: Any) -> Future[Any]:
            fut: Future[Any] = Future()
            if task.index == 2:
                fut.set_exception(BrokenProcessPool("a worker died"))
            else:
                fut.set_result(fn(task, *args))
            return fut

    monkeypatch.setattr(runner_mod, "worker_pool", BreakingPool)
    registry = TrialRegistry(tmp_path / "trials.db")
    with pytest.raises(BrokenProcessPool):
        run_grid("momentum", GRID6, gbm(300, seed=1), workers=3, registry=registry)
    assert registry.evaluations("momentum") == 6  # every evaluation that finished, and the one the failure took down


def test_the_registry_counts_datasets_and_certification_warns(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "trials.db")
    run_grid("feature_sign", [{"feature": "signal"}], planted_signal(600, seed=1), registry=registry)
    run_grid("feature_sign", [{"feature": "signal"}], planted_signal(600, seed=2), registry=registry)
    assert registry.count("feature_sign") == 1 and registry.datasets("feature_sign") == 2
    rep = certify("feature_sign", planted_signal(900, seed=3), params={}, registry=registry, policy=FAST)
    assert rep.n_datasets == 3 and "multiple_datasets" in rep.data_flags
    assert any("3 datasets" in r for r in rep.reasons) and rep.verdict != "PASS"


# ---------------------------------------------------------------------- R3q-02: costs
def test_certification_is_net_of_the_default_costs_or_costlier(tmp_path: Path) -> None:
    data = planted_signal(1000, seed=0)

    def run(**kw: Any) -> Any:
        return certify("feature_sign", data, params={}, registry=TrialRegistry(tmp_path / "t.db"), policy=FAST, **kw)

    cheap = CostModel(borrow_bps_annual=10.0)
    rep = run(costs=cheap)
    assert rep.verdict == "FAIL" and "costs_below_default" in rep.data_flags
    assert any("borrow_bps_annual" in r for r in rep.reasons)
    assert rep.costs == cheap.model_dump() and "borrow_bps_annual" in rep.to_html()
    dearer = run(costs=CostModel(commission_bps=2.0))
    assert not any("cost model" in r for r in dearer.reasons) and dearer.costs["commission_bps"] == 2.0
    assert run(asset_class="crypto").costs == CostModel.crypto().model_dump()
    with pytest.raises(ValueError, match="per-fill friction"):
        CostModel(commission_bps=0, half_spread_bps=0, slippage_bps=0, impact_coef=0)
    tiny = CostModel(commission_bps=1e-12, half_spread_bps=0, slippage_bps=0, impact_coef=0)  # passes the guard
    assert run(costs=tiny).verdict == "FAIL"


# ---------------------------------------------------------------------- R3q-03: regime timing
def test_regime_labels_are_known_before_the_return_they_label() -> None:
    close = gbm(800, seed=2)["close"]
    masks = regime_masks(close)
    raw_bull = np.asarray(trend_state(close)) > 0
    assert not masks["bull"][0] and np.array_equal(masks["bull"][1:], raw_bull[:-1])


def test_buy_and_hold_on_a_random_walk_has_no_regime_edge() -> None:
    by_regime: dict[str, list[float]] = {}
    for seed in range(30):
        close = gbm(2520, seed=seed, mu=0.0)["close"]
        r = close.pct_change().fillna(0.0).to_numpy()
        for g in regime_breakdown(r, close, 252.0):
            if g.sharpe is not None:
                by_regime.setdefault(g.regime, []).append(g.sharpe)
    means = {k: float(np.mean(v)) for k, v in by_regime.items()}
    assert all(abs(m) < 0.4 for m in means.values()), means  # same-bar labels gave bull +1.06, bear -0.89


# ---------------------------------------------------------------------- R3q-04: radar through the engine
def test_engine_radar_reaches_the_overlay_and_reruns_repeat(bars: pd.DataFrame) -> None:
    frame = with_symbol(bars, "ASSET")
    base = build_strategy("momentum", threshold=0.0)
    sigs = opposing(frame, base)
    engine = BacktestEngine()
    plain = engine.run(RadarOverlay(base_strategy=base), frame, mode="event")
    overlay = RadarOverlay(base_strategy=base)
    live = engine.run(overlay, frame, mode="event", radar=sigs)
    again = engine.run(overlay, frame, mode="event", radar=sigs)
    history = engine.run(RadarOverlay(base_strategy=base, signals=sigs), frame, mode="event")
    vector = engine.run(RadarOverlay(base_strategy=base), frame, mode="vectorized", radar=sigs)
    assert not np.array_equal(live.equity, plain.equity) and len(live.fills) != len(plain.fills)
    assert np.array_equal(live.equity, again.equity)  # the same instance gives the same run twice
    assert np.array_equal(live.equity, history.equity) and np.array_equal(live.equity, vector.equity)
    assert check_parity(RadarOverlay(base_strategy=base), frame, radar=sigs).ok


def test_intents_returned_by_on_radar_are_traded() -> None:
    class Reactor(BaseStrategy):
        id = "reactor"

        def on_radar(self, signal: RadarSignalEvent, ctx: BarContext) -> Sequence[StrategyIntent]:
            return [StrategyIntent(ctx.symbol, -1.0 if signal.direction == Direction.SHORT else 1.0)]

        def on_bar(self, ctx: BarContext) -> Sequence[StrategyIntent]:
            return []

    frame = flat_bars(20)
    res = BacktestEngine(ZERO).run(
        Reactor(), frame, radar=[sig(frame.index[5] - pd.Timedelta(hours=2), Direction.SHORT)]
    )
    first = res.fills[0]
    assert first.t == 6 and first.qty < 0  # delivered at bar 5, filled at the next open


class EventOnlyRadar(BaseStrategy):
    """A plugin that reads radar through on_radar and has a vectorised path that cannot see it."""

    id = "event_only_radar"

    def __init__(self) -> None:
        super().__init__()
        self.side = 1.0

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        self.side = 1.0
        return {}

    def on_radar(self, signal: RadarSignalEvent, ctx: BarContext) -> Sequence[StrategyIntent]:
        self.side = -1.0 if signal.direction == Direction.SHORT else 1.0
        return []

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        return self.side, "radar side", {}

    def target_positions(self, frame: pd.DataFrame) -> np.ndarray:
        return np.ones(len(frame))


def test_a_radar_reader_without_a_history_path_runs_on_the_event_path() -> None:
    frame = flat_bars(30)
    short = [sig(frame.index[10] - pd.Timedelta(hours=1), Direction.SHORT)]
    strategy = EventOnlyRadar()
    assert strategy.reads_radar  # it defines on_radar
    auto = BacktestEngine(ZERO).run(strategy, frame, radar=short)
    assert any(f.qty < 0 for f in auto.fills)  # the radar mattered: auto chose the event path
    with pytest.raises(TypeError, match="radar history"):
        BacktestEngine(ZERO).run(strategy, frame, radar=short, mode="vectorized")
    assert np.array_equal(
        BacktestEngine(ZERO).run(strategy, frame).weights,
        BacktestEngine(ZERO).run(strategy, frame, mode="vectorized").weights,
    )


def test_radar_strategies_need_a_radar_history(bars: pd.DataFrame, tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "trials.db")
    with pytest.raises(ValueError, match="reads radar"):
        run_grid("radar_overlay", [{}], bars, registry=registry)
    with pytest.raises(ValueError, match="reads radar"):
        certify("radar_overlay", bars, registry=registry)
    sigs = opposing(with_symbol(bars, "ASSET"), build_strategy("momentum"))
    with_radar = run_grid("radar_overlay", [{}], bars, radar=sigs, registry=registry)
    base_only = run_grid("momentum", [{}], bars, registry=registry)
    assert with_radar[0].error is None and not np.array_equal(with_radar[0].returns, base_only[0].returns)


# ---------------------------------------------------------------------- R3q-05: audit blind spots
class FirstWindowNorm(BaseStrategy):
    """Normalises by the mean of the first 250 closes: bars 0-249 read up to bar 249."""

    id = "first_window_norm"

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        c = frame["close"].astype(float)
        return {"z": (c / c.iloc[:250].mean()).to_numpy()}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        return (1.0 if ctx.feature("z") > 1 else -1.0), "z", {}


class NextSignalOverlay(RadarOverlay):
    """Aligns each bar to the next signal: the radar off-by-one."""

    def _latest(self, symbol: str | None, index: pd.DatetimeIndex) -> np.ndarray:
        hist = self._history.get(symbol, []) if symbol is not None else []
        if not hist or len(index) == 0:
            return np.full(len(index), -1, dtype=np.int64)
        known = np.array([micros(known_at(s)) for s in hist], dtype=np.int64)
        return np.minimum(np.searchsorted(known, utc_micros(index), side="right"), len(hist) - 1)


class AsOfOverlay(RadarOverlay):
    """Treats a signal as known at its as_of (when its inputs were), not when it was produced."""

    def _latest(self, symbol: str | None, index: pd.DatetimeIndex) -> np.ndarray:
        hist = sorted(self._history.get(symbol, []) if symbol is not None else [], key=lambda s: s.as_of)
        self._history = {symbol: hist} if symbol is not None else {}
        if not hist or len(index) == 0:
            return np.full(len(index), -1, dtype=np.int64)
        known = np.array([micros(s.as_of) for s in hist], dtype=np.int64)
        return np.searchsorted(known, utc_micros(index), side="right") - 1


class CentredParams(StrategyParams):
    centred: bool = False


class MaybeCentred(BaseStrategy):
    """Leaks only with a non-default parameter."""

    id = "maybe_centred"
    Params = CentredParams
    params: CentredParams
    param_variant = variant(centred=True)

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        c = frame["close"].astype(float)
        return {"gap": (c - c.rolling(21, center=self.params.centred, min_periods=1).mean()).to_numpy()}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        return (1.0 if ctx.feature("gap") > 0 else -1.0), "gap", {}


def test_the_audit_catches_a_leak_confined_to_the_first_bars() -> None:
    report = audit_all(strategies={"first_window_norm": FirstWindowNorm}, features={}, cuts=2)
    assert min(report.cuts) == 1 and {10, 100} <= set(report.cuts)
    assert any(f.subject == "first_window_norm" and f.cut < 250 for f in report.findings)


@pytest.mark.parametrize("leaky", [NextSignalOverlay, AsOfOverlay])
def test_the_audit_perturbs_radar_signals_and_catches_misalignment(bars: pd.DataFrame, leaky: type) -> None:
    frame = with_symbol(bars, "ASSET")
    cuts = default_cuts(len(frame), 30, 3, np.random.default_rng(0))
    findings = audit_strategy("leaky", leaky, frame, cuts)
    assert any(f.perturbation.startswith("radar") and f.kind == "strategy:vectorized" for f in findings)
    assert audit_strategy("radar_overlay", RadarOverlay, frame, cuts) == []  # the shipped overlay is clean


def test_the_audit_checks_each_strategy_with_its_parameter_variant() -> None:
    report = audit_all(strategies=strategy_factories({"maybe_centred": MaybeCentred}), features={}, cuts=2)
    assert {f.subject for f in report.findings} == {"maybe_centred[variant]"}


# ---------------------------------------------------------------------- R3q-06 / R3q-12: protective exits
def test_a_flip_drops_the_old_positions_levels() -> None:
    script = {0: [StrategyIntent("ASSET", 1.0, stop_loss=95.0, take_profit=110.0)], 3: [StrategyIntent("ASSET", -1.0)]}
    res = BacktestEngine(ZERO).run(Script(script), flat_bars(), mode="event")
    assert {f.reference for f in res.fills} == {100.0}  # never "stopped" at 95 on a bar that only traded 100
    assert {f.reason for f in res.fills} == {"signal", "liquidation"}


def test_a_level_already_through_at_entry_exits_at_the_entry_price() -> None:
    res = BacktestEngine(ZERO).run(Script({0: [StrategyIntent("ASSET", 1.0, stop_loss=120.0)]}), flat_bars())
    assert [f.reason for f in res.fills] == ["signal", "stop_loss"] and res.fills[1].reference == 100.0
    assert res.equity[-1] == pytest.approx(100_000.0)  # not 120,000 from a price the bar never traded


def test_every_fill_is_at_a_price_its_bar_traded() -> None:
    class RandomLevels(BaseStrategy):
        id = "random_levels"

        def __init__(self, seed: int) -> None:
            super().__init__()
            self.rng = np.random.default_rng(seed)

        def on_bar(self, ctx: BarContext) -> Sequence[StrategyIntent]:
            if self.rng.random() > 0.35:
                return []
            c, kind = ctx.close, str(self.rng.choice(["market", "limit", "stop"]))
            level = c * float(self.rng.uniform(0.95, 1.05))
            return [
                StrategyIntent(
                    ctx.symbol,
                    float(self.rng.choice([-1.0, -0.5, 0.0, 0.5, 1.0])),
                    order_type=kind,
                    limit_price=level if kind == "limit" else None,
                    stop_price=level if kind == "stop" else None,
                    stop_loss=c * float(self.rng.uniform(0.9, 1.1)) if self.rng.random() < 0.7 else None,
                    take_profit=c * float(self.rng.uniform(0.9, 1.1)) if self.rng.random() < 0.7 else None,
                )
            ]

    for seed in range(40):
        frame = gbm(80, seed=seed, sigma=0.03)
        res = BacktestEngine().run(RandomLevels(seed), frame, mode="event")
        lo, hi = frame["low"].to_numpy(), frame["high"].to_numpy()
        for f in res.fills:
            assert lo[f.t] - 1e-9 <= f.reference <= hi[f.t] + 1e-9, (seed, f)


def test_a_held_stop_still_fires_on_a_bar_where_a_limit_add_fills() -> None:
    frame = flat_bars(8)
    frame.iloc[3, frame.columns.get_loc("low")] = 80.0
    script = {
        0: [StrategyIntent("ASSET", 0.5, stop_loss=95.0)],
        2: [StrategyIntent("ASSET", 1.0, order_type="limit", limit_price=99.0)],
    }
    res = BacktestEngine(ZERO).run(Script(script), frame, mode="event")
    stops = [f for f in res.fills if f.reason == "stop_loss"]
    assert len(stops) == 1 and stops[0].t == 3 and stops[0].reference == 95.0


# ---------------------------------------------------------------------- R3q-07: dates past 2262
def test_dates_past_2262_work_end_to_end() -> None:
    frame = with_symbol(gbm(400, seed=1, start="2261-09-01"), "ASSET")
    assert frame.index[-1].year >= 2262
    sigs = [sig(frame.index[i] - pd.Timedelta(hours=2), Direction.SHORT) for i in range(60, 400, 25)]
    overlay = RadarOverlay(base_strategy=build_strategy("momentum", threshold=0.0))
    assert check_parity(overlay, frame, radar=sigs).ok
    res = BacktestEngine().run(overlay, frame, radar=sigs, mode="event")
    assert len(res.equity) == 400 and np.isfinite(res.equity).all()
    assert periods_per_year(frame.index) == 252.0


# ---------------------------------------------------------------------- R3q-08: identity
def test_parameters_are_identified_by_their_validated_form(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "trials.db")
    forms: list[dict[str, Any]] = [
        {},
        {"feature": "signal"},
        canonical_params("feature_sign", {}),
        {"feature": "signal", "threshold": 0},
    ]
    run_grid("feature_sign", forms, planted_signal(400, seed=1), registry=registry)
    assert registry.count("feature_sign") == 1
    store = CertificationStore(tmp_path / "certs.db")
    rep = certify(
        "feature_sign", planted_signal(900, seed=1), params={"feature": "signal"}, registry=registry, policy=FAST
    )
    store.save(rep)
    for asked in ({}, {"feature": "signal"}, canonical_params("feature_sign", {})):
        assert store.latest("feature_sign", rep.strategy_version, asked, policy_hash=FAST.policy_hash) == rep.verdict
    assert store.latest_for(build_strategy("feature_sign"), policy_hash=FAST.policy_hash) == rep.verdict
    assert store.latest("feature_sign", "1", {}) is None  # a bare "1" is not this code's version


PLUGIN_SRC = """
from quantradar.quant.strategies.base import BaseStrategy


class Plug(BaseStrategy):
    id = "plug"

    def rule(self, ctx):
        return 1.0, "always long", {}
"""


def test_a_strategy_version_follows_its_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pkg = tmp_path / "qr_fingerprint_plugin"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "strat.py").write_text(PLUGIN_SRC)
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        module = importlib.import_module("qr_fingerprint_plugin.strat")
        old_class = module.Plug
        before = module.Plug().version
        assert before.startswith("1+") and module.Plug().version == before
        (pkg / "strat.py").write_text(PLUGIN_SRC.replace("1.0", "-1.0"))
        # the loaded code is unchanged until the module is reloaded, and so is its version (R3r4-05)
        assert module.Plug().version == before
        importlib.reload(module)
        assert module.Plug().version != before and module.Plug().version.startswith("1+")
        # the class defined before the reload runs the old code, which no longer has a file: unverifiable,
        # so its version differs on every read and matches no certification, the old one's included
        assert len({old_class().version for _ in range(3)}) == 3 and before not in {old_class().version}
    finally:
        for name in ("qr_fingerprint_plugin.strat", "qr_fingerprint_plugin"):
            sys.modules.pop(name, None)
    # a composite's version carries its members'
    assert RadarOverlay(base="momentum").version != RadarOverlay(base="trend_following").version


# ---------------------------------------------------------------------- R3q-09 / R3q-10 / R3q-11
def test_integer_volume_is_audited_and_certified(tmp_path: Path) -> None:
    data = planted_signal(900, seed=2)
    data["volume"] = data["volume"].round().astype("int64")
    out = perturb_after(data, 100, "nan", np.random.default_rng(0))
    assert out["volume"].iloc[101:].isna().all()
    rep = certify("momentum", data, registry=TrialRegistry(tmp_path / "t.db"), policy=FAST)
    assert rep.lookahead == "passed"


def test_daily_equity_bars_stamped_at_their_close_are_not_24_7() -> None:
    sessions = pd.bdate_range("2021-01-04", periods=300)
    bar_end = (sessions + pd.Timedelta(days=1)).tz_localize("America/New_York").tz_convert("UTC")
    assert periods_per_year(pd.DatetimeIndex(bar_end)) == 252.0
    assert periods_per_year(pd.date_range("2021-01-01", periods=300, freq="D", tz="UTC")) == 365.0


def test_long_short_books_keep_their_net_target_and_gross_cap() -> None:
    rng = np.random.default_rng(0)
    a = rng.normal(0, 0.01, 500)
    r = pd.DataFrame({"A": a, "B": 2 * a + rng.normal(0, 0.002, 500), "C": rng.normal(0, 0.01, 500)})
    for alloc in (MinVariance(), MinCVaR()):
        w = alloc.weights(r, Constraints(target=1.0, long_only=False, max_weight=2.5))
        assert w.sum() == pytest.approx(1.0, abs=1e-6) and (w < -1e-3).any(), (alloc.id, w)  # a real hedge
        capped = alloc.weights(r, Constraints(target=1.0, long_only=False, max_weight=2.5, max_gross=1.2))
        assert capped.sum() == pytest.approx(1.0, abs=1e-6) and capped.abs().sum() <= 1.2 + 1e-6, (alloc.id, capped)
    out = cap_weights(np.array([1.5, -0.8, 0.6]), 1.0, 1.0, False)
    assert out.sum() == pytest.approx(1.0) and np.abs(out).max() <= 1.0 + 1e-12
    out = cap_weights(np.array([1.5, -0.8, 0.6]), 1.0, None, False, max_gross=1.5)
    assert out.sum() == pytest.approx(1.0) and np.abs(out).sum() == pytest.approx(1.5)
    with pytest.raises(ValueError):
        Constraints(target=1.0, max_gross=0.5)


# ---------------------------------------------------------------------- R3q-13 / R3q-15
def test_requested_parameters_that_fail_are_an_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="could not be evaluated"):
        certify(
            "feature_sign",
            planted_signal(800, seed=1),
            grid=[{"feature": "signal"}],
            params={"feature": "no_such_column"},
            registry=TrialRegistry(tmp_path / "t.db"),
        )


def test_overlay_edges_symbol_frames_and_staleness(bars: pd.DataFrame) -> None:
    long_only = build_strategy("momentum", threshold=0.0)
    s = sig(bars.index[200] - pd.Timedelta(hours=1), Direction.SHORT)
    with pytest.raises(ValueError, match="symbol"):
        RadarOverlay(base_strategy=long_only, signals=[s]).target_positions(bars)  # unlabelled: refused
    shared = bars.copy()
    BacktestEngine().run(long_only, {"AAA": shared, "BBB": shared})
    assert "symbol" not in shared.attrs  # the caller's frame is untouched
    frame = with_symbol(bars, "ASSET")
    base = long_only.mask_warmup(long_only.target_positions(frame))  # type: ignore[attr-defined]
    t = int(np.flatnonzero(base[150:] > 0)[0]) + 150
    late = sig(frame.index[t] - pd.Timedelta(hours=1), Direction.SHORT, as_of=frame.index[t] - pd.Timedelta(hours=100))
    fresh = sig(frame.index[t] - pd.Timedelta(hours=1), Direction.SHORT)
    assert RadarOverlay(base_strategy=long_only, signals=[late]).target_positions(frame)[t] == base[t]  # stale inputs
    assert RadarOverlay(base_strategy=long_only, signals=[fresh]).target_positions(frame)[t] == 0.0


# ---------------------------------------------------------------------- R3q-16: CV gaps; nits
def test_cpcv_purges_and_embargoes_around_every_test_block() -> None:
    n, h, pct = 600, 5, 0.02
    embargo = math.ceil(pct * n)
    splits, _ = cpcv(n, 6, 2, label_horizon=h, embargo_pct=pct)
    for sp in splits:
        breaks = np.flatnonzero(np.diff(sp.test) > 1)
        starts = np.concatenate([[sp.test[0]], sp.test[breaks + 1]])
        ends = np.concatenate([sp.test[breaks], [sp.test[-1]]])
        for lo, hi in zip(starts, ends, strict=True):
            assert not np.any((sp.train >= lo - h) & (sp.train <= hi + h + embargo))


def test_walk_forward_partial_last_block() -> None:
    splits = walk_forward(103, train=50, test=20, partial_last=True, label_horizon=2, embargo=1)
    assert [len(s.test) for s in splits] == [20, 20, 13] and splits[-1].test[-1] == 102
    assert splits[-1].train.max() < splits[-1].test[0] - 2  # purged before the partial block
    assert walk_forward(103, train=50, test=20)[-1].test[-1] == 89


def test_an_unfilled_order_reverts_to_the_target_standing_before_the_bar() -> None:
    script = {
        2: [StrategyIntent("ASSET", 1.0), StrategyIntent("ASSET", 0.5, order_type="limit", limit_price=50.0)],
    }
    strategy = Script(script)
    BacktestEngine(ZERO).run(strategy, flat_bars(), mode="event")
    assert strategy.seen[3] == 0.0  # the limit expired: back to flat, not the intermediate 1.0


def test_a_plugin_must_report_its_entry_point_name(monkeypatch: pytest.MonkeyPatch) -> None:
    import quantradar.quant.strategies as registry_mod

    class EntryPoint:
        def __init__(self, name: str, cls: type) -> None:
            self.name, self._cls = name, cls

        def load(self) -> type:
            return self._cls

    class Impostor(BaseStrategy):
        id = "momentum_v2"

    class Honest(BaseStrategy):
        id = "honest_plugin"

    found = (EntryPoint("impostor", Impostor), EntryPoint("honest_plugin", Honest))
    monkeypatch.setattr(registry_mod, "_plugins", lambda _state: found)
    classes = registry_mod.strategy_classes()
    assert "impostor" not in classes and classes["honest_plugin"] is Honest


def test_an_in_sample_sharpe_of_zero_is_not_minus_infinity() -> None:
    assert _or_floor(0.0) == 0.0 and _or_floor(None) == -math.inf
