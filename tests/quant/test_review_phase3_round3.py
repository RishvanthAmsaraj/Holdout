"""Regression tests for the Phase 3 cold review, round 3 (`.agent/reviews/phase3-round3.md`)."""

from __future__ import annotations

import importlib.metadata
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
import yaml

from quantradar.core.events import Provenance, RadarSignalEvent
from quantradar.core.types import AssetClass, Direction
from quantradar.data_hub.synthetic import gbm, planted_signal
from quantradar.quant.allocators.base import cap_weights
from quantradar.quant.audit.certify import CertificationPolicy, CertificationStore, certify
from quantradar.quant.audit.lookahead import audit_strategy
from quantradar.quant.audit.trials import TrialRegistry, canonical_params, data_fingerprint
from quantradar.quant.backtest.engine import BacktestEngine
from quantradar.quant.runner import radar_coverage, run_grid
from quantradar.quant.strategies import build_strategy, identity
from quantradar.quant.strategies.base import BarContext, BaseStrategy, with_symbol
from quantradar.quant.strategies.radar_overlay import RadarOverlay

ROOT = Path(__file__).resolve().parents[2]
FAST = CertificationPolicy(lookahead_cuts=1)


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


def opposing(frame: pd.DataFrame, symbol: str = "ASSET", every: int = 9, **kw: Any) -> list[RadarSignalEvent]:
    """Signals against momentum's current side (bars where it holds one), an hour before a decision bar."""
    base = build_strategy("momentum")
    targets = base.mask_warmup(base.target_positions(frame))
    return [
        sig(
            frame.index[i] - pd.Timedelta(hours=1),
            Direction.SHORT if targets[i] > 0 else Direction.LONG,
            symbol=symbol,
            **kw,
        )
        for i in range(30, len(frame) - 1, every)
        if targets[i] != 0
    ]


# ---------------------------------------------------------------------- R3r3-01: the search behind a certification
MOMENTUM_GRID = [{"lookback": lb, "threshold": th} for lb in range(20, 140, 10) for th in (0.0, 0.05)]


def test_an_engine_search_then_best_against_the_default_does_not_pass(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(2520, seed=1, mu=0.0)  # driftless: nothing to find
    engine = BacktestEngine(registry=registry)
    sharpes = {}
    for p in MOMENTUM_GRID:  # a notebook loop through the engine: every run is a trial now
        sharpes[json.dumps(p)] = engine.run(build_strategy("momentum", **p), data).metrics().get("sharpe") or -9.0
    assert registry.count("momentum") == len(MOMENTUM_GRID)
    assert registry.evaluations("momentum", data_hash=data_fingerprint(data, ()), exclude_source="certify") == 24
    best = json.loads(max(sharpes, key=lambda k: sharpes[k]))
    rep = certify("momentum", data, grid=[best, {}], registry=registry, policy=FAST)
    assert rep.n_trials == len(MOMENTUM_GRID) + 1 and rep.verdict != "PASS", rep.reasons  # + the default
    # what the search earned is on record, so PBO and the selection see all of it (R3r7-06)
    assert "search_not_covered" not in rep.data_flags and rep.n_compared == len(MOMENTUM_GRID) + 1
    # the default was never part of the search: a candidate no recorded search evaluated (R3r4-02)
    assert "no_prior_search" in rep.data_flags and any("1 of 2 candidate(s)" in r for r in rep.reasons)


def test_engine_runs_are_recorded_with_their_source_and_can_be_left_out(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(300, seed=2)
    BacktestEngine(registry=registry).run(build_strategy("momentum", lookback=30), data)
    # only the runner's workers leave a run out (their parent records it); the opt-out is private (R3r4-02)
    BacktestEngine(registry=registry, _record=False).run(build_strategy("momentum", lookback=40), data)
    assert registry.count("momentum") == 1
    with pytest.raises(TypeError):
        BacktestEngine(registry=registry, record=False)  # type: ignore[call-arg]
    assert registry.evaluations("momentum", exclude_source="engine") == 0
    with pytest.raises(ValueError, match="source"):
        registry.record("momentum", {}, source="notebook")


def test_a_hand_picked_pair_without_a_recorded_search_is_flagged(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    data = planted_signal(900, seed=3)
    grid = [{"feature": "signal"}, {"feature": "close"}]
    rep = certify("feature_sign", data, grid=grid, registry=registry, policy=FAST)
    assert "no_prior_search" in rep.data_flags and rep.verdict != "PASS"  # two candidates are not a search
    again = certify("feature_sign", data, grid=grid, registry=registry, policy=FAST)
    assert "no_prior_search" in again.data_flags  # nor does certifying twice make one
    run_grid("feature_sign", grid, planted_signal(900, seed=4), registry=registry)
    other = certify("feature_sign", data, grid=grid, registry=registry, policy=FAST)
    assert "no_prior_search" in other.data_flags  # a search on other data says nothing about this data
    run_grid("feature_sign", grid, data, registry=registry)
    searched = certify("feature_sign", data, grid=grid, registry=registry, policy=FAST)
    assert "no_prior_search" not in searched.data_flags and "search_not_covered" not in searched.data_flags


def test_an_explicit_default_registry_behind_a_relative_data_dir_is_flagged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("QR_DATA_DIR", "rel/data")
    data = planted_signal(900, seed=3)
    rep = certify("feature_sign", data, grid=[{}, {"feature": "close"}], registry=TrialRegistry.default(), policy=FAST)
    assert "registry_depends_on_cwd" in rep.data_flags and rep.verdict != "PASS"
    own = certify("feature_sign", data, grid=[{}], registry=TrialRegistry(tmp_path / "own.db"), policy=FAST)
    assert "registry_depends_on_cwd" not in own.data_flags  # a registry the caller placed is its own business


# ---------------------------------------------------------------------- R3r3-02: radar coverage and influence
def test_a_signal_known_only_at_the_last_bar_does_not_count(tmp_path: Path) -> None:
    frame = planted_signal(300, seed=4)
    registry = TrialRegistry(tmp_path / "t.db")
    at_last = [sig(frame.index[-1], Direction.SHORT)]
    assert radar_coverage(frame, at_last) == {"ASSET": 0}  # no decision is taken at the last bar
    with pytest.raises(ValueError, match="ASSET"):
        run_grid("radar_overlay", [{}], frame, radar=at_last, registry=registry)
    before_last = [sig(frame.index[-2], Direction.SHORT)]
    assert radar_coverage(frame, before_last) == {"ASSET": 1}
    universe = {"AAA": frame, "BBB": frame}
    mixed = [*opposing(frame, "AAA"), sig(frame.index[-1], Direction.SHORT, symbol="BBB")]
    with pytest.raises(ValueError, match="BBB"):
        run_grid("radar_overlay", [{}], universe, radar=mixed, registry=registry)


def test_a_radar_that_never_changes_the_target_fails(tmp_path: Path) -> None:
    data = planted_signal(900, seed=4)
    signals = opposing(data, conviction=0.6)
    registry = TrialRegistry(tmp_path / "t.db")
    deaf = {"min_conviction": 0.9}  # every signal is below the overlay's bar: it is the base strategy
    run_grid("radar_overlay", [deaf], data, radar=signals, registry=registry)
    rep = certify("radar_overlay", data, params=deaf, radar=signals, registry=registry, policy=FAST)
    assert rep.radar_influence == 0.0 and "radar_inactive" in rep.data_flags and rep.verdict == "FAIL"
    assert any("base strategy" in r for r in rep.reasons)


def test_a_radar_that_barely_changes_the_target_is_capped_at_warn(tmp_path: Path) -> None:
    data = planted_signal(900, seed=4)
    one = opposing(data, every=1)[:1]  # one signal in 900 bars
    assert len(one) == 1
    registry = TrialRegistry(tmp_path / "t.db")
    run_grid("radar_overlay", [{}], data, radar=one, registry=registry)
    rep = certify("radar_overlay", data, params={}, radar=one, registry=registry, policy=FAST)
    assert rep.radar_influence is not None and 0.0 < rep.radar_influence < FAST.radar_min_influence
    assert "radar_sparse" in rep.data_flags and rep.verdict != "PASS"
    dense = opposing(data, every=3)
    run_grid("radar_overlay", [{}], data, radar=dense, registry=registry)
    rich = certify("radar_overlay", data, params={}, radar=dense, registry=registry, policy=FAST)
    assert rich.radar_influence is not None and rich.radar_influence >= FAST.radar_min_influence
    assert not {"radar_sparse", "radar_inactive"} & set(rich.data_flags)


# ---------------------------------------------------------------------- R3r3-03: the 24/7 rule is about weekdays
def _hourly_equity(days: int, seed: int) -> pd.DataFrame:
    sessions = pd.bdate_range("2021-01-04", periods=days, tz="UTC")
    stamps = [d + pd.Timedelta(hours=14 + h) for d in sessions for h in range(7)]  # 7 bars a session, Mon-Fri
    data = planted_signal(len(stamps), seed=seed)
    data.index = pd.DatetimeIndex(stamps)
    return data


def test_intraday_equity_bars_are_not_taken_for_24_7(tmp_path: Path) -> None:
    data = _hourly_equity(160, seed=1)
    rep = certify(
        "feature_sign", data, params={"feature": "signal"}, registry=TrialRegistry(tmp_path / "t.db"), policy=FAST
    )
    assert "asset_class_mismatch" not in rep.data_flags and not any("24/7" in r for r in rep.reasons)


# ---------------------------------------------------------------------- R3r3-04: code identity fails closed
SCRIPT = """
import json
from quantradar.quant.strategies import build_strategy
from quantradar.quant.strategies.momentum import Momentum

class LibraryMomentum(Momentum):
    def prepare(self, frame):
        return {k: -v for k, v in super().prepare(frame).items()}

ns = {"__name__": "ghost", "Momentum": Momentum}
exec("class Ghost(Momentum):\\n    pass\\n", ns)
print(json.dumps({
    "parent": build_strategy("momentum").version,
    "script": [LibraryMomentum().version, LibraryMomentum().version],
    "ghost": [ns["Ghost"]().version, ns["Ghost"]().version],
}))
"""

PLUGIN = """
import acme_rules_qr
from quantradar.quant.strategies.momentum import Momentum

class Plug(Momentum):
    def prepare(self, frame):
        return {k: acme_rules_qr.SIGN * v for k, v in super().prepare(frame).items()}
"""


def _child(script: Path, *args: str) -> dict[str, Any]:
    out = subprocess.run([sys.executable, "-I", str(script), *args], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return dict(json.loads(out.stdout.strip().splitlines()[-1]))


def test_a_subclass_in_a_script_or_without_source_has_its_own_version(tmp_path: Path) -> None:
    script = tmp_path / "research.py"
    script.write_text(SCRIPT)
    got = _child(script)
    first, second = got["script"]
    assert first == second and first != got["parent"]  # hashed through the script's own file
    g1, g2 = got["ghost"]
    assert g1 != g2 and got["parent"] not in (g1, g2)  # no source at all: matches nothing, not even itself


def test_a_helper_package_that_no_distribution_provides_is_hashed(tmp_path: Path) -> None:
    helpers = tmp_path / "helpers"
    (helpers / "acme_rules_qr").mkdir(parents=True)
    (helpers / "acme_plug_qr.py").write_text(PLUGIN)
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import json, sys\nsys.path.insert(0, sys.argv[1])\nfrom acme_plug_qr import Plug\n"
        "print(json.dumps({'v': Plug().version}))\n"
    )
    versions = []
    for sign in (1, -1):
        (helpers / "acme_rules_qr" / "__init__.py").write_text(f"SIGN = {sign}\n")
        versions.append(_child(probe, str(helpers))["v"])
    assert versions[0] != versions[1]


class _Dist:
    def __init__(self, direct: str | None) -> None:
        self.direct = direct

    def read_text(self, name: str) -> str | None:
        return self.direct if name == "direct_url.json" else None


def test_an_editable_install_is_hashed_by_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pkg = tmp_path / "acme_editable_qr"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("X = 1\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(identity, "_distributions", lambda: {"acme_editable_qr": ["acme-editable"]})
    editable = json.dumps({"url": "file:///src/acme", "dir_info": {"editable": True}})
    for direct, expected in ((editable, True), (json.dumps({"url": "file:///w.whl", "archive_info": {}}), False)):
        monkeypatch.setattr(importlib.metadata, "distribution", lambda name, d=direct: _Dist(d))
        identity._untracked.cache_clear()
        try:
            assert identity._untracked("acme_editable_qr") is expected
        finally:
            identity._untracked.cache_clear()
    identity._untracked.cache_clear()
    monkeypatch.undo()
    assert identity._untracked("numpy") is False  # a pinned wheel: its version speaks for it


# ---------------------------------------------------------------------- R3r3-05: the policy is the code's
def test_a_policy_file_in_the_working_directory_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "certification.yaml").write_text("dsr_fail_below: 0.0\ndsr_pass_at: 0.0\n")
    monkeypatch.chdir(tmp_path)
    assert CertificationPolicy.load() == CertificationPolicy()
    lax = CertificationPolicy.load(tmp_path / "config" / "certification.yaml")  # named: read
    assert lax.dsr_pass_at == 0.0 and lax.policy_hash != CertificationPolicy().policy_hash
    data = planted_signal(900, seed=2)
    registry = TrialRegistry(tmp_path / "t.db")
    run_grid("feature_sign", [{"feature": "signal"}], data, registry=registry)
    rep = certify("feature_sign", data, params={"feature": "signal"}, registry=registry, policy=lax)
    assert rep.policy_hash == lax.policy_hash
    store = CertificationStore(tmp_path / "c.db")
    store.save(rep)
    strategy = build_strategy("feature_sign", feature="signal")
    assert store.latest_for(strategy) is None  # a laxer policy's verdict is not what LIVE reads
    assert store.latest_for(strategy, policy_hash=lax.policy_hash) == rep.verdict


def test_the_shipped_policy_file_documents_every_default() -> None:
    shipped = yaml.safe_load((ROOT / "config" / "certification.yaml").read_text())
    assert set(shipped) == set(CertificationPolicy.model_fields)
    assert CertificationPolicy.model_validate(shipped) == CertificationPolicy()


# ---------------------------------------------------------------------- nits
class HoarderOverlay(RadarOverlay):
    """Builds its own radar history at construction and ignores the one it is given (N-a)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.pop("signals", None)
        super().__init__(*args, **kwargs)
        frame = planted_signal(200, seed=9)
        for s in opposing(frame):
            self._history.setdefault(s.symbol, []).append(s)


class Mute(BaseStrategy):
    """Reads radar through ``on_radar`` but has no ``held_radar`` (a plugin written against an older API)."""

    id = "mute"

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        return 0.0, "flat", {}

    def on_radar(self, signal: RadarSignalEvent, ctx: BarContext) -> list[Any]:
        return []


def test_a_radar_history_under_any_name_or_none_is_reported() -> None:
    frame = planted_signal(200, seed=9)
    findings = audit_strategy("hoarder", lambda: HoarderOverlay(), frame, [80], radar=opposing(frame))
    assert findings and "holds a radar history" in findings[0].detail
    mute = Mute()
    mute.held_radar = None  # type: ignore[assignment,method-assign]  # cannot answer
    findings = audit_strategy("mute", lambda: mute, frame, [80], radar=opposing(frame))
    assert findings and "cannot say" in findings[0].detail
    honest = audit_strategy("overlay", lambda: RadarOverlay(), frame, [80], radar=opposing(frame))
    assert honest == []


def test_a_capped_book_at_its_gross_limit_never_turns_a_short_long() -> None:
    rng = np.random.default_rng(7)
    for _ in range(3000):
        w = rng.normal(size=rng.integers(2, 8))
        if w.sum() <= 0.05:  # a book that is not net long is replaced by equal weights, by design
            continue
        out = cap_weights(w.copy(), 1.0, None, False, max_gross=1.0)  # gross limit == target: no room for shorts
        assert (out[w < 0] <= 0.0).all() and (out[w > 0] >= 0.0).all(), (w, out)


def test_perpetual_carry_is_flagged(tmp_path: Path) -> None:
    data = planted_signal(900, seed=1)
    data.index = pd.date_range("2020-01-01", periods=len(data), freq="D", tz="UTC")
    rep = certify(
        "feature_sign",
        data,
        params={"feature": "signal"},
        registry=TrialRegistry(tmp_path / "t.db"),
        policy=FAST,
        asset_class="crypto",
        perpetual=True,
    )
    assert rep.perpetual and "perpetual" in rep.data_flags and rep.verdict != "PASS"


class PeekOnB(BaseStrategy):
    """Leaks tomorrow's return, but only for the second symbol of a universe (N-d)."""

    id = "peek_on_b"

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        close = frame["close"]
        leak = close.pct_change().shift(-1) if frame.attrs.get("symbol") == "BBB" else close * 0
        return {"x": leak.fillna(0.0).to_numpy()}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        v = ctx.feature("x")
        return (1.0 if v > 0 else -1.0 if v < 0 else 0.0), "x", {}


def test_the_certification_audit_replays_every_symbol(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import quantradar.quant.strategies as registry_mod

    real = registry_mod.strategy_classes
    monkeypatch.setattr(registry_mod, "strategy_classes", lambda: {**real(), "peek_on_b": PeekOnB})
    frame = gbm(600, seed=3)
    assert with_symbol(frame, "BBB").attrs.get("symbol") == "BBB"
    rep = certify("peek_on_b", {"AAA": frame, "BBB": frame}, registry=TrialRegistry(tmp_path / "t.db"), policy=FAST)
    assert rep.lookahead == "failed" and rep.verdict == "FAIL"


def test_run_grid_evaluates_each_distinct_set_once(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    default = canonical_params("momentum", {})
    results = run_grid("momentum", [{}, default, {}, {"lookback": 30}], gbm(400, seed=1), registry=registry)
    assert registry.evaluations("momentum") == 2 and [r.index for r in results] == [0, 1, 2, 3]
    assert np.array_equal(results[0].returns, results[2].returns) and results[0].params == results[1].params
