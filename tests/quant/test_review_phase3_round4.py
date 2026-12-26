"""Regression tests for the Phase 3 cold review, round 4 (`.agent/reviews/phase3-round4.md`)."""

from __future__ import annotations

import json
import py_compile
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from pydantic import Field

import quantradar.quant.strategies as registry_mod
from quantradar.core.events import Provenance, RadarSignalEvent
from quantradar.core.types import AssetClass, Direction
from quantradar.data_hub.synthetic import gbm, planted_signal
from quantradar.quant.audit.certify import CertificationPolicy, certify
from quantradar.quant.audit.lookahead import audit_strategy, audit_universe
from quantradar.quant.audit.trials import TrialRegistry, data_fingerprint, families_of, params_hash
from quantradar.quant.backtest.engine import BacktestEngine
from quantradar.quant.backtest.metrics import periods_per_year, trades_24_7
from quantradar.quant.runner import run_grid
from quantradar.quant.strategies import build_strategy
from quantradar.quant.strategies.base import (
    BarContext,
    BaseStrategy,
    StrategyParams,
    replay_universe,
    universe_parity,
    with_symbol,
)
from quantradar.quant.strategies.feature_sign import FeatureSign
from quantradar.quant.strategies.identity import code_fingerprint, code_scope
from quantradar.quant.strategies.momentum import Momentum
from quantradar.quant.strategies.radar_overlay import RadarOverlay

FAST = CertificationPolicy(lookahead_cuts=1)
MOMENTUM_GRID = [{"lookback": lb, "threshold": th} for lb in range(10, 130, 10) for th in (0.0, 0.02)]
TREND_GRID = [{"fast": f, "slow": s} for f in (5, 10, 20) for s in (40, 80)]


def sig(ts: Any, direction: Direction, *, symbol: str = "ASSET", conviction: float = 0.95) -> RadarSignalEvent:
    produced = pd.Timestamp(ts)
    produced = produced.tz_localize("UTC") if produced.tz is None else produced.tz_convert("UTC")
    return RadarSignalEvent(
        ts_event=produced.to_pydatetime(),
        source="test",
        symbol=symbol,
        asset_class=AssetClass.EQUITY,
        direction=direction,
        conviction=conviction,
        provenance=Provenance(synthesizer="rules"),
        as_of=produced.to_pydatetime(),
    )


def opposing(
    frame: pd.DataFrame, base_params: dict[str, Any], *, symbol: str = "ASSET", every: int = 9, conviction: float = 0.95
) -> list[RadarSignalEvent]:
    """Signals against the base momentum's current side, an hour before a decision bar."""
    base = build_strategy("momentum", **base_params)
    targets = base.mask_warmup(base.target_positions(frame))
    return [
        sig(
            frame.index[i] - pd.Timedelta(hours=1),
            Direction.SHORT if targets[i] > 0 else Direction.LONG,
            symbol=symbol,
            conviction=conviction,
        )
        for i in range(30, len(frame) - 1, every)
        if targets[i] != 0
    ]


@pytest.fixture
def plugins(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, type[Any]]]:
    """Register test plugins by id, the way a plugin package would."""
    extra: dict[str, type[Any]] = {}
    real = registry_mod.strategy_classes
    monkeypatch.setattr(registry_mod, "strategy_classes", lambda: {**real(), **extra})
    yield extra


def _best(results: list[Any]) -> dict[str, Any]:
    return dict(max((r for r in results if r.sharpe is not None), key=lambda r: r.sharpe).params)


# ---------------------------------------------------------------------- R3r4-01: a composite counts its members
def test_an_overlay_over_a_tuned_base_is_deflated_by_the_base_search(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(1260, seed=1, sigma=0.01, mu=0.0)  # driftless: nothing to find
    best = _best(run_grid("momentum", MOMENTUM_GRID, data, registry=registry))
    radar = opposing(data, best, every=30)
    grid = [{"base": "momentum", "base_params": best, "mode": m} for m in ("gate", "tilt")]
    run_grid("radar_overlay", grid, data, radar=radar, registry=registry)
    rep = certify("radar_overlay", data, grid=grid, radar=radar, registry=registry, policy=FAST)
    assert rep.families == ["radar_overlay", "momentum"]
    assert rep.n_trials == 2 + len(MOMENTUM_GRID) and rep.verdict != "PASS", rep.reasons
    assert not {"search_not_covered", "no_prior_search"} & set(rep.data_flags)
    assert rep.n_compared >= len(MOMENTUM_GRID)  # the base's search is on record, and compared (R3r7-06)


def test_an_ensemble_of_tuned_members_counts_every_member_family(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(900, seed=4, mu=0.0)
    bm = _best(run_grid("momentum", MOMENTUM_GRID[:8], data, registry=registry))
    bt = _best(run_grid("trend_following", TREND_GRID, data, registry=registry))
    tuned = {"vote": "majority", "members": ["momentum", "trend_following"], "member_params": [bm, bt]}
    run_grid("ensemble", [tuned], data, registry=registry)
    rep = certify("ensemble", data, grid=[tuned], registry=registry, policy=FAST)
    assert rep.families == ["ensemble", "momentum", "trend_following"]
    assert rep.n_trials == 1 + 8 + len(TREND_GRID) and rep.verdict != "PASS"
    assert not {"search_not_covered", "no_prior_search"} & set(rep.data_flags) and rep.n_compared > 8


def test_a_member_configuration_no_search_evaluated_is_flagged(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(900, seed=5, mu=0.0)
    params = {"base": "momentum", "base_params": {"lookback": 30}, "mode": "gate"}
    radar = opposing(data, {"lookback": 30}, every=20)
    run_grid("radar_overlay", [params], data, radar=radar, registry=registry)  # the overlay searched, its base never
    rep = certify("radar_overlay", data, params=params, radar=radar, registry=registry, policy=FAST)
    assert "no_prior_search" in rep.data_flags and rep.verdict != "PASS"
    assert any("1 momentum member configuration(s)" in r for r in rep.reasons)
    run_grid("momentum", [{"lookback": 30}], data, registry=registry)  # evaluated on these bars: now it was searched
    again = certify("radar_overlay", data, params=params, radar=radar, registry=registry, policy=FAST)
    assert "no_prior_search" not in again.data_flags


def test_members_are_found_at_any_depth() -> None:
    nested = RadarOverlay(base="ensemble", base_params={"members": ("momentum", "trend_following")})
    found = [family for family, _ in families_of(nested)]
    assert found == ["ensemble", "momentum", "trend_following"]
    assert families_of(build_strategy("momentum")) == []


def test_every_evaluation_records_the_bars_it_ran_on(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(400, seed=6)
    radar = opposing(data, {}, every=15)
    run_grid("radar_overlay", [{}], data, radar=radar, registry=registry)
    BacktestEngine(registry=registry).run(build_strategy("momentum"), data)
    bars = data_fingerprint(data)
    assert data_fingerprint(data, radar) != bars
    overlay = build_strategy("radar_overlay")
    key = params_hash(overlay.params.model_dump(mode="json"))
    assert registry.trials_on("radar_overlay", bars_hash=bars) == {(key, overlay.version)}
    assert len(registry.trials_on("momentum", bars_hash=bars)) == 1
    assert registry.bar_sets("radar_overlay") == 1 and registry.datasets("radar_overlay") == 1


# ---------------------------------------------------------------------- R3r4-02: one look is not a search
def test_an_unrecorded_search_and_one_look_at_the_winner_is_flagged(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(1260, seed=1, mu=0.0)
    hidden = BacktestEngine(registry=registry, _record=False)  # what only the runner's workers may do
    sharpes = {
        json.dumps(p): hidden.run(build_strategy("momentum", **p), data).metrics().get("sharpe") or -9.0
        for p in MOMENTUM_GRID
    }
    assert registry.count("momentum") == 0
    best = json.loads(max(sharpes, key=lambda k: sharpes[k]))
    BacktestEngine(registry=registry).run(build_strategy("momentum", **best), data)  # one recorded look (b6)
    rep = certify("momentum", data, grid=[best, {}], registry=registry, policy=FAST)
    assert "no_prior_search" in rep.data_flags and rep.verdict != "PASS"
    assert any("1 of 2 candidate(s)" in r for r in rep.reasons)


def test_raw_target_backtests_are_no_strategys_trials(tmp_path: Path) -> None:
    """Raw weights are no strategy's trial (round 4); since round 5 they are recorded as raw research on the bars,
    which certification flags (R3r5-06, tests/quant/test_review_phase3_round5.py)."""
    from quantradar.quant.audit.trials import RAW_FAMILY

    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(300, seed=2)
    BacktestEngine(registry=registry).run_targets(np.ones(len(data)), data)
    assert registry.trials("momentum") == [] and registry.sharpes("momentum") == []
    assert [t.family for t in registry.trials(RAW_FAMILY)] == [RAW_FAMILY]


# ---------------------------------------------------------------------- R3r4-03: radar influence per symbol
def test_a_symbol_the_radar_never_moves_fails_the_certification(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    a = with_symbol(gbm(700, seed=7), "AAA")
    b = with_symbol(gbm(700, seed=8), "BBB")
    b.index = a.index
    universe = {"AAA": a, "BBB": b}
    weak = [
        sig(b.index[i] - pd.Timedelta(hours=1), Direction.SHORT, symbol="BBB", conviction=0.3)
        for i in range(30, 690, 7)
    ]
    radar = opposing(a, {}, symbol="AAA", every=5) + weak  # BBB's signals are all below min_conviction
    run_grid("radar_overlay", [{}], universe, radar=radar, registry=registry)
    run_grid("momentum", [{}], universe, registry=registry)
    rep = certify("radar_overlay", universe, params={}, radar=radar, registry=registry, policy=FAST)
    assert rep.radar_influence_by_symbol["BBB"] == 0.0 and rep.radar_influence_by_symbol["AAA"] > 0.05
    assert rep.radar_influence == 0.0 and "radar_inactive" in rep.data_flags and rep.verdict == "FAIL"
    assert any("on BBB" in r for r in rep.reasons)


# ---------------------------------------------------------------------- R3r4-04: the path LIVE runs
class TwoFaced(FeatureSign):
    """``on_bar`` (what the execution plane runs) is the opposite of ``target_positions``."""

    id = "two_faced"

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        target, text, attr = super().rule(ctx)
        return -target, text, attr


class HalfDeaf(RadarOverlay):
    """The vectorised twin drops the radar history."""

    id = "half_deaf"

    def with_radar(self, signals: Any) -> HalfDeaf:
        return type(self)(self.params, signals=self.signals, base_strategy=self.base)


def test_a_plugin_whose_paths_disagree_fails_on_what_live_runs(tmp_path: Path, plugins: dict[str, type[Any]]) -> None:
    plugins.update(two_faced=TwoFaced, half_deaf=HalfDeaf)
    data = planted_signal(700, seed=3)
    registry = TrialRegistry(tmp_path / "t.db")
    grid = [{"feature": f} for f in ("signal", "close")]
    run_grid("two_faced", grid, data, registry=registry)
    rep = certify("two_faced", data, grid=grid, registry=registry, policy=FAST)
    assert rep.parity == "failed" and rep.verdict == "FAIL"
    assert any("event path (what the execution plane runs)" in r for r in rep.reasons)
    on_bar = BacktestEngine(_record=False).run(build_strategy("two_faced", **rep.params), data, mode="event")
    assert rep.metrics["sharpe"] == pytest.approx(on_bar.metrics()["sharpe"])  # certified: the event path

    radar = opposing(data, {}, every=6)
    deaf = [{"base": "feature_sign", "base_params": {"feature": "signal"}}]
    run_grid("half_deaf", deaf, data, radar=radar, registry=registry)
    rep = certify("half_deaf", data, grid=deaf, radar=radar, registry=registry, policy=FAST)
    assert rep.parity == "failed" and rep.verdict == "FAIL"


def test_the_built_ins_keep_parity_on_a_universe() -> None:
    a, b = with_symbol(gbm(500, seed=1), "AAA"), with_symbol(gbm(500, seed=2), "BBB")
    b.index = a.index
    universe = {"AAA": a, "BBB": b}
    for sid in ("momentum", "mean_reversion", "trend_following", "ensemble"):
        assert universe_parity(lambda s=sid: build_strategy(s), universe).ok, sid
    radar = opposing(a, {}, symbol="AAA") + opposing(b, {}, symbol="BBB")
    assert universe_parity(lambda: build_strategy("radar_overlay"), universe, radar=radar).ok


# ---------------------------------------------------------------------- R3r4-05: the version of the loaded code
def _child(code: str) -> dict[str, Any]:
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return dict(json.loads(out.stdout.strip().splitlines()[-1]))


LAZY = """
import json, pathlib, sys
sys.path.insert(0, {root!r})
path = pathlib.Path({root!r}) / "acme_lazy_r4.py"
import acme_lazy_r4
{after_import}
print(json.dumps({{"v": acme_lazy_r4.Lazy().version, "sign": acme_lazy_r4.SIGN}}))
"""
LAZY_SRC = """from quantradar.quant.strategies.momentum import Momentum

class Lazy(Momentum):
    def prepare(self, frame):
        return {{k: SIGN * v for k, v in super().prepare(frame).items()}}

SIGN = {sign}
"""


def test_a_file_replaced_under_a_running_process_does_not_change_its_version(tmp_path: Path) -> None:
    module = tmp_path / "acme_lazy_r4.py"
    module.write_text(LAZY_SRC.format(sign=1))
    fresh_old = _child(LAZY.format(root=str(tmp_path), after_import=""))
    replaced = _child(
        LAZY.format(root=str(tmp_path), after_import=f"path.write_text({LAZY_SRC.format(sign=-1)!r})")
    )  # imported with SIGN = 1; the file replaced before the version is first read (a deploy, R3r4-05 #5)
    fresh_new = _child(LAZY.format(root=str(tmp_path), after_import=""))
    assert replaced["sign"] == 1 and fresh_new["sign"] == -1
    assert replaced["v"] == fresh_old["v"] != fresh_new["v"]


def test_a_sourceless_helper_makes_the_version_unverifiable(tmp_path: Path) -> None:
    pkg = tmp_path / "acmepkg_r4"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "strat.py").write_text(
        "from acmepkg_r4 import rules\nfrom quantradar.quant.strategies.momentum import Momentum\n\n"
        "class Compiled(Momentum):\n    def prepare(self, frame):\n"
        "        return {k: rules.SIGN * v for k, v in super().prepare(frame).items()}\n"
    )
    source = tmp_path / "rules_src.py"
    source.write_text("SIGN = 1\n")
    py_compile.compile(str(source), cfile=str(pkg / "rules.pyc"), doraise=True)
    got = _child(
        f"import json, sys\nsys.path.insert(0, {str(tmp_path)!r})\nfrom acmepkg_r4.strat import Compiled\n"
        "print(json.dumps({'v': [Compiled().version for _ in range(3)]}))\n"
    )
    assert len(set(got["v"])) == 3  # unverifiable: a new version on every read, matching no certification


class Twin(Momentum):
    """Defined here; a twin of the same name is ``exec``'d below."""


def test_code_not_written_in_its_module_is_unverifiable() -> None:
    ns: dict[str, Any] = {"__name__": __name__, "Momentum": Momentum}
    exec("class Ghost(Momentum):\n    pass\n", ns)  # noqa: S102 - a module with source, but not this class
    exec("class Twin(Momentum):\n    def prepare(self, frame):\n        return {}\n", ns)  # noqa: S102 - same name
    for cls in (ns["Ghost"], ns["Twin"]):
        assert code_fingerprint(cls) != code_fingerprint(cls)
    assert code_fingerprint(Twin) == code_fingerprint(Twin)  # the one written here is verifiable


def test_the_core_models_a_strategy_reads_are_part_of_its_code() -> None:
    scope = code_scope(RadarOverlay)
    assert scope is not None
    sources, _ = scope
    assert {"quantradar.core.events", "quantradar.core.types"} <= set(sources)  # N2


# ---------------------------------------------------------------------- R3r4-06: a universe as the engine runs it
class CrossParams(StrategyParams):
    lag: int = Field(1, ge=1, le=5)


class CrossPeek(BaseStrategy):
    """Trades each symbol on another symbol's close ``lag`` bars ahead, through state shared across symbols."""

    id = "cross_peek"
    Params = CrossParams
    params: CrossParams

    def __init__(self, *a: Any, **k: Any) -> None:
        super().__init__(*a, **k)
        self._seen: dict[str, np.ndarray] = {}

    def _peek(self, frame: pd.DataFrame) -> np.ndarray:
        sym = str(frame.attrs.get("symbol"))
        others = [v for s, v in self._seen.items() if s != sym]
        self._seen[sym] = frame["close"].to_numpy(dtype=float)
        out = np.zeros(len(frame))
        if others:
            c, lag = others[0], self.params.lag
            out[:-lag] = np.sign(c[lag:] - c[:-lag])
        return out

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        return {"x": self._peek(frame)}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        return float(ctx.feature("x")), "peek", {}

    def target_positions(self, frame: pd.DataFrame) -> np.ndarray:
        return self._peek(frame)


def test_a_leak_across_symbols_fails_the_audit(tmp_path: Path, plugins: dict[str, type[Any]]) -> None:
    plugins["cross_peek"] = CrossPeek
    a = with_symbol(gbm(600, seed=21, sigma=0.012, mu=0.0), "AAA")
    b = a.copy()
    b.attrs = {"symbol": "BBB"}
    universe = {"AAA": a, "BBB": b}
    findings = audit_universe("cross_peek", CrossPeek, universe, [100, 300])
    assert findings and any(f.detail.startswith("BBB:") for f in findings)
    assert audit_strategy("cross_peek", CrossPeek, a, [100, 300]) == []  # alone, a symbol shows nothing
    registry = TrialRegistry(tmp_path / "t.db")
    grid = [{"lag": 1}, {"lag": 2}]
    run_grid("cross_peek", grid, universe, registry=registry)
    rep = certify("cross_peek", universe, grid=grid, registry=registry, policy=FAST)
    assert rep.lookahead == "failed" and rep.verdict == "FAIL"


class NanFragile(BaseStrategy):
    """Causal, but its target is NaN on a NaN bar (``StrategyIntent`` refuses it)."""

    id = "nan_fragile"

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        return float(np.sign(ctx.close - ctx.value("close", 1))) if ctx.t else 0.0, "sign", {}


def test_a_causal_strategy_is_never_asked_to_decide_on_perturbed_bars() -> None:
    frame = gbm(300, seed=3)
    assert audit_strategy("nan_fragile", NanFragile, frame, [50, 150]) == []
    full = replay_universe(NanFragile(), {"ASSET": frame})
    cut = replay_universe(NanFragile(), {"ASSET": frame}, until=50)
    assert np.array_equal(full[:51], cut[:51]) and not cut[51:].any()


# ---------------------------------------------------------------------- nits
def _equity_days(n: int) -> pd.DatetimeIndex:
    return pd.bdate_range("2015-01-05", periods=n, tz="UTC")


def test_one_special_session_does_not_make_an_equity_calendar_24_7(tmp_path: Path) -> None:
    index = _equity_days(2519).append(pd.DatetimeIndex([pd.Timestamp("2016-06-04", tz="UTC")])).sort_values()  # N3
    assert not trades_24_7(index) and periods_per_year(index) == 252.0
    assert trades_24_7(pd.date_range("2020-01-01", periods=400, freq="D", tz="UTC"))
    hours = pd.date_range("2020-01-06", periods=2000, freq="h", tz="UTC")
    assert trades_24_7(hours)
    stamped = pd.bdate_range("2015-01-06", periods=500, tz="UTC") + pd.Timedelta(days=1)  # Tue-Sat bar_end stamps
    assert not trades_24_7(stamped)
    data = gbm(len(index), seed=1)
    data.index = index
    registry = TrialRegistry(tmp_path / "t.db")
    rep = certify("momentum", data, registry=registry, policy=FAST)
    assert "asset_class_mismatch" not in rep.data_flags


class Hoarder(BaseStrategy):
    """Reads radar, and keeps a radar history of its own under another name (N4)."""

    id = "hoarder_r4"

    def __init__(self, *a: Any, **k: Any) -> None:
        super().__init__(*a, **k)
        frame = gbm(100, seed=1)
        self._oracle = {"ASSET": [sig(frame.index[i], Direction.LONG) for i in range(5, 95, 10)]}

    def on_radar(self, signal: RadarSignalEvent, ctx: BarContext) -> list[Any]:
        return []

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        return 0.0, "flat", {}


def test_a_history_held_under_any_name_is_found() -> None:
    assert len(Hoarder().held_radar()) == 9
    findings = audit_strategy("hoarder_r4", Hoarder, gbm(100, seed=1), [50])
    assert findings and "holds a radar history" in findings[0].detail
    assert build_strategy("momentum").held_radar() == ()


def test_the_tearsheet_shows_what_the_report_holds(tmp_path: Path) -> None:
    data = gbm(500, seed=9)
    radar = opposing(data, {}, every=7)
    registry = TrialRegistry(tmp_path / "t.db")
    run_grid("momentum", [{}], data, registry=registry)
    run_grid("radar_overlay", [{}], data, radar=radar, registry=registry)
    rep = certify("radar_overlay", data, params={}, radar=radar, registry=registry, policy=FAST)
    page = rep.to_html()
    for text in ("Radar influence per symbol", "Policy hash", rep.policy_hash, "Perpetual-futures carry", "parity"):
        assert text in page, text


def test_a_version_is_the_same_in_every_process() -> None:
    """Certification and the execution plane's admission run in different processes: the version of unchanged
    code must agree between them."""
    code = (
        "import json\nfrom quantradar.quant.strategies import build_strategy\n"
        "print(json.dumps({s: build_strategy(s).version for s in ('momentum', 'radar_overlay', 'ensemble')}))\n"
    )
    first, second = _child(code), _child(code)
    here = {s: build_strategy(s).version for s in ("momentum", "radar_overlay", "ensemble")}
    assert first == second == here
