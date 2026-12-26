"""Phase 3 cold review, round 2 (R3r2-01..R3r2-09 and the nits): each reviewer repro, now handled."""

from __future__ import annotations

import importlib.metadata
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner

from quantradar.app.cli import app
from quantradar.core.events import Provenance, RadarSignalEvent
from quantradar.core.storage.sqlite import migrate, session
from quantradar.core.types import AssetClass, Direction
from quantradar.data_hub.synthetic import gbm, planted_signal
from quantradar.quant.allocators.base import cap_weights
from quantradar.quant.audit.certificates import _MIGRATIONS
from quantradar.quant.audit.certify import CertificationPolicy, CertificationStore, certify
from quantradar.quant.audit.lookahead import audit_all, audit_strategy, perturb_radar_after
from quantradar.quant.audit.trials import TrialRegistry, canonical_params, data_fingerprint, params_hash
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.backtest.engine import as_universe
from quantradar.quant.runner import radar_coverage, returns_matrix, run_grid
from quantradar.quant.strategies import build_strategy, identity
from quantradar.quant.strategies.base import BarContext, known_at, micros, utc_micros, with_symbol
from quantradar.quant.strategies.ensemble import Ensemble
from quantradar.quant.strategies.radar_overlay import RadarOverlay

FAST = CertificationPolicy(lookahead_cuts=1)


def sig(ts: Any, direction: Direction, *, symbol: str = "ASSET") -> RadarSignalEvent:
    produced = pd.Timestamp(ts)
    produced = produced.tz_localize("UTC") if produced.tz is None else produced.tz_convert("UTC")
    return RadarSignalEvent(
        ts_event=produced.to_pydatetime(),
        source="test",
        symbol=symbol,
        asset_class=AssetClass.EQUITY,
        direction=direction,
        conviction=0.95,
        provenance=Provenance(synthesizer="rules"),
        as_of=produced.to_pydatetime(),
    )


def opposing(frame: pd.DataFrame, symbol: str, every: int = 9) -> list[RadarSignalEvent]:
    """Signals against momentum's current side, produced an hour before a bar."""
    base = build_strategy("momentum")
    targets = base.mask_warmup(base.target_positions(frame))
    return [
        sig(
            frame.index[i] - pd.Timedelta(hours=1),
            Direction.SHORT if targets[i] >= 0 else Direction.LONG,
            symbol=symbol,
        )
        for i in range(30, len(frame), every)
    ]


def first_cut_us(frame: pd.DataFrame, t: int) -> int:
    return int(utc_micros(pd.DatetimeIndex(frame.index[t : t + 1]))[0])


# ---------------------------------------------------------------------- R3r2-01: trials outside the runner
def test_a_lone_certification_is_flagged_and_pbo_not_computed_is_said(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    data = planted_signal(900, seed=3)
    rep = certify("feature_sign", data, params={"feature": "signal"}, registry=registry, policy=FAST)
    assert "no_prior_search" in rep.data_flags and any("no recorded search" in r for r in rep.reasons)
    assert rep.pbo is None and "pbo_not_computed" in rep.data_flags and any("PBO" in r for r in rep.reasons)
    assert rep.verdict != "PASS"
    again = certify("feature_sign", data, params={"feature": "signal"}, registry=registry, policy=FAST)
    assert "no_prior_search" in again.data_flags  # certification's own evaluations are not a search (R3r3-01)


def test_the_cli_backtest_is_recorded_as_a_trial(_research_data_dir: Path) -> None:
    result = CliRunner().invoke(app, ["backtest", "run", "-s", "momentum", "-p", "lookback=30", "--bars", "400"])
    assert result.exit_code == 0, result.output
    out = json.loads(result.stdout)
    registry = TrialRegistry.default()
    assert registry.evaluations("momentum") == 1 and out["trial_registry"] == str(registry.path)
    assert Path(out["trial_registry"]).is_relative_to(_research_data_dir) and out["params"]["lookback"] == 30
    bad = CliRunner().invoke(app, ["backtest", "run", "-s", "radar_overlay", "--bars", "300"])
    assert bad.exit_code != 0  # a radar reader without signals is refused, not run radar-blind


def test_a_relative_data_directory_gives_an_absolute_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("QR_DATA_DIR", "rel/data")
    registry = TrialRegistry.default()
    assert registry.path.is_absolute() and registry.path.is_relative_to(tmp_path.resolve())
    assert TrialRegistry.default_depends_on_cwd()
    assert CertificationStore("certs/c.db").path == (tmp_path / "certs" / "c.db").resolve()
    rep = certify("feature_sign", planted_signal(900, seed=3), grid=[{}, {"feature": "close"}], policy=FAST)
    assert "registry_depends_on_cwd" in rep.data_flags and rep.verdict != "PASS"
    assert any("QR_DATA_DIR" in r for r in rep.reasons) and rep.trial_registry == str(registry.path)
    monkeypatch.setenv("QR_DATA_DIR", str(tmp_path / "abs"))
    assert not TrialRegistry.default_depends_on_cwd()


# ---------------------------------------------------------------------- R3r2-02: composite identity
def test_composites_are_identified_with_their_members_parameters() -> None:
    plain = canonical_params("radar_overlay", {})
    tuned = canonical_params("radar_overlay", {"base_params": {"lookback": 35}})
    assert plain["base_params"]["lookback"] != 35 and params_hash(plain) != params_hash(tuned)
    assert (
        RadarOverlay(base_strategy=build_strategy("momentum", lookback=35)).params.base_params == tuned["base_params"]
    )
    with pytest.raises(ValueError, match="base_strategy"):
        RadarOverlay(params=None, base="trend_following", base_strategy=build_strategy("momentum"))
    two = ["momentum", "trend_following"]
    e1 = canonical_params("ensemble", {"members": two})
    e2 = canonical_params("ensemble", {"members": two, "member_params": [{"lookback": 35}, {}]})
    assert params_hash(e1) != params_hash(e2) and len(e2["member_params"]) == 2
    built = Ensemble(member_strategies=[build_strategy("momentum", lookback=35), build_strategy("trend_following")])
    assert built.params.model_dump(mode="json") == e2 | {"vote": built.params.vote}
    with pytest.raises(ValueError, match="one entry per member"):
        canonical_params("ensemble", {"members": ["momentum"], "member_params": [{}, {}]})


# ---------------------------------------------------------------------- R3r2-03: radar coverage
def test_radar_readers_need_signals_for_every_symbol(bars: pd.DataFrame, tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    spy = with_symbol(bars, "SPY")
    spy_signals = opposing(spy, "SPY")
    with pytest.raises(ValueError, match="ASSET"):  # an unlabelled frame is ASSET: SPY's signals miss it
        run_grid("radar_overlay", [{}], bars, radar=spy_signals, registry=registry)
    with pytest.raises(ValueError, match="QQQ"):
        run_grid("radar_overlay", [{}], {"SPY": bars, "QQQ": bars}, radar=spy_signals, registry=registry)
    mixed = [{"members": ["momentum", "trend_following"]}, {"members": ["momentum", "radar_overlay"]}]
    with pytest.raises(ValueError, match="reads radar"):  # every parameter set is checked, not the first
        run_grid("ensemble", mixed, spy, registry=registry)
    assert registry.evaluations("radar_overlay") == 0 and registry.evaluations("ensemble") == 0
    late = [sig(spy.index[-1] + pd.Timedelta(hours=1), Direction.SHORT, symbol="SPY")]
    with pytest.raises(ValueError, match="SPY"):  # signals only known after the last bar do not count
        run_grid("radar_overlay", [{}], spy, radar=late, registry=registry)
    ok = run_grid("radar_overlay", [{}], spy, radar=spy_signals, registry=registry)
    assert ok[0].error is None and radar_coverage(spy, spy_signals) == {"SPY": len(spy_signals)}
    rep = certify("radar_overlay", spy, params={}, radar=spy_signals, registry=registry, policy=FAST)
    assert rep.radar_signals == {"SPY": len(spy_signals)} and rep.symbols == ["SPY"]


# ---------------------------------------------------------------------- R3r2-04: a deterministic radar audit
class NextBarOverlay(RadarOverlay):
    """Reads at each bar the signals known before the next one: the radar one bar early."""

    def _latest(self, symbol: str | None, index: pd.DatetimeIndex) -> np.ndarray:
        hist = self._history.get(symbol, []) if symbol is not None else []
        if not hist or len(index) == 0:
            return np.full(len(index), -1, dtype=np.int64)
        known = np.array([micros(known_at(s)) for s in hist], dtype=np.int64)
        bar_us = utc_micros(index)
        return np.searchsorted(known, np.append(bar_us[1:], bar_us[-1] + 1), side="left") - 1


def test_the_ci_audit_configuration_catches_a_radar_read_one_bar_early() -> None:
    report = audit_all(strategies={"next_bar_overlay": NextBarOverlay}, features={}, cuts=5, seed=0)
    found = [f for f in report.findings if f.subject == "next_bar_overlay"]
    assert any(f.perturbation.startswith("radar") for f in found)
    assert all(f.perturbation.startswith("radar") or f.perturbation == "parity" for f in found)


def test_radar_perturbations_are_deterministic_and_bracket_the_next_bar(bars: pd.DataFrame) -> None:
    frame = with_symbol(bars, "ASSET")
    history = opposing(frame, "ASSET", every=5)
    t = 300
    cut, nxt = first_cut_us(frame, t), first_cut_us(frame, t + 1)
    longs = perturb_radar_after(history, frame, t, Direction.LONG)
    assert longs == perturb_radar_after(history, frame, t, Direction.LONG)  # no randomness left
    known_before = [s for s in history if micros(known_at(s)) <= cut]
    assert [s for s in longs if micros(known_at(s)) <= cut] == known_before  # the known past is untouched
    later = [s for s in longs if micros(known_at(s)) > cut]
    assert all(s.direction == Direction.LONG and s.conviction == 1.0 for s in later)
    injected = sorted(micros(known_at(s)) for s in longs if s.source == "lookahead-audit")
    assert injected[0] == cut + 1 and injected[-1] == nxt - 1 and len(injected) == 3
    stale = min((s for s in longs if s.source == "lookahead-audit"), key=lambda s: s.as_of)
    assert micros(stale.as_of) < cut  # inputs from before the cut, produced after it
    shorts = perturb_radar_after(history, frame, t, Direction.SHORT)
    assert all(s.direction == Direction.SHORT for s in shorts if micros(known_at(s)) > cut)


def test_a_strategy_holding_its_own_radar_history_is_reported(bars: pd.DataFrame) -> None:
    frame = with_symbol(bars, "ASSET")
    held = opposing(frame, "ASSET")
    findings = audit_strategy("held", lambda: RadarOverlay(signals=held), frame, [100])
    assert len(findings) == 1 and "with_radar" in findings[0].detail
    nested = audit_strategy(
        "nested",
        lambda: Ensemble(member_strategies=[RadarOverlay(signals=held), build_strategy("trend_following")]),
        frame,
        [100],
    )
    assert len(nested) == 1 and "with_radar" in nested[0].detail


# ---------------------------------------------------------------------- R3r2-05: asset class and costs
def test_bars_that_trade_every_day_cannot_be_certified_as_equity(tmp_path: Path) -> None:
    data = planted_signal(900, seed=1)
    data.index = pd.date_range("2020-01-01", periods=len(data), freq="D", tz="UTC")
    registry = TrialRegistry(tmp_path / "t.db")
    rep = certify("feature_sign", data, params={"feature": "signal"}, registry=registry, policy=FAST)
    assert rep.verdict == "FAIL" and "asset_class_mismatch" in rep.data_flags
    assert any("24/7" in r for r in rep.reasons)
    crypto = certify(
        "feature_sign", data, params={"feature": "signal"}, registry=registry, policy=FAST, asset_class="crypto"
    )
    assert "asset_class_mismatch" not in crypto.data_flags and not any("24/7" in r for r in crypto.reasons)


def test_the_impact_window_is_pinned_to_the_default() -> None:
    assert CostModel(impact_window=5).cheaper_than(CostModel()) == ["impact_window"]
    assert CostModel(impact_window=60).cheaper_than(CostModel()) == ["impact_window"]
    assert CostModel().cheaper_than(CostModel()) == []


# ---------------------------------------------------------------------- R3r2-07: what was certified
def test_reports_and_the_store_record_what_was_certified(tmp_path: Path) -> None:
    data = planted_signal(900, seed=3)
    rep = certify(
        "feature_sign",
        data,
        grid=[{"feature": "signal"}, {"feature": "close"}],
        registry=TrialRegistry(tmp_path / "t.db"),
        policy=FAST,
        dataset="planted:3",
    )
    assert rep.data_hash == data_fingerprint(data, ()) and rep.symbols == ["ASSET"]
    assert rep.dataset == "planted:3 + synthetic:planted_signal"  # the caller's name, and what the bars say they are
    assert rep.start == str(data.index[0]) and rep.end == str(data.index[-1])
    assert Path(rep.trial_registry).is_absolute()
    page = rep.to_html()
    assert "planted:3" in page and rep.data_hash in page and str(data.index[0]) in page
    store = CertificationStore(tmp_path / "certs.db")
    store.save(rep)
    strategy = build_strategy("feature_sign", **rep.params)
    fast = FAST.policy_hash
    assert store.latest_for(strategy) is None  # made under another policy than the default (R3r3-05)
    assert store.latest_for(strategy, policy_hash=fast) == rep.verdict
    assert store.latest_for(strategy, asset_class="equity", policy_hash=fast) == rep.verdict
    assert store.latest_for(strategy, asset_class="crypto", policy_hash=fast) is None  # equity is not crypto


def test_a_store_from_before_the_asset_class_column_still_reads(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    migrate(path, _MIGRATIONS[:1], namespace="certifications")
    strategy = build_strategy("momentum")
    with session(path) as conn:
        conn.execute(
            """INSERT INTO certifications (strategy_id, strategy_version, params_hash, verdict, created_at,
               report_json) VALUES (?,?,?,?,?,?)""",
            ("momentum", strategy.version, params_hash(canonical_params("momentum", {})), "PASS", "2026-01-01", "{}"),
        )
    store = CertificationStore(path)  # migrates to the current schema
    assert store.latest_for(strategy) is None  # unknown policy: never what LIVE reads (R3r3-05)
    assert store.latest_for(strategy, policy_hash=None) == "PASS"  # still readable when asked for any policy
    assert store.latest_for(strategy, asset_class="equity", policy_hash=None) is None  # unknown asset class


# ---------------------------------------------------------------------- R3r2-08 / R3r2-09
def test_bar_context_has_no_radar_field() -> None:
    assert "radar" not in BarContext.__slots__


def _fresh_versions() -> None:
    """Forget the library versions and fingerprints read so far, as a new process would."""
    identity._dist_version.cache_clear()
    identity._FINGERPRINTS.clear()


def test_a_library_upgrade_changes_the_strategy_version(monkeypatch: pytest.MonkeyPatch) -> None:
    before = build_strategy("momentum").version
    real = importlib.metadata.version
    monkeypatch.setattr(importlib.metadata, "version", lambda d: "999.0" if d == "numpy" else real(d))
    # within one process the version is the one first read: an upgrade under a running process changes nothing
    # until the process restarts (the loaded library is still the old one, R3r4-05)
    assert build_strategy("momentum").version == before
    _fresh_versions()  # a new process, which loads the upgraded library
    try:
        upgraded = build_strategy("momentum").version
    finally:
        monkeypatch.undo()
        _fresh_versions()
    assert upgraded != before and build_strategy("momentum").version == before


# ---------------------------------------------------------------------- nits
def test_duplicate_parameter_sets_are_one_candidate(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    default = canonical_params("momentum", {})
    other = {**default, "lookback": int(default["lookback"]) + 10}
    certify("momentum", gbm(1200, seed=2), grid=[{}, default, other], registry=registry, policy=FAST)
    assert registry.evaluations("momentum") == 2  # {} and its explicit defaults are one candidate
    results = run_grid("momentum", [{}, default], gbm(400, seed=1), registry=registry)
    assert returns_matrix(results).shape[1] == 1


def test_open_or_close_outside_the_bar_range_is_refused() -> None:
    frame = gbm(50, seed=0)
    for col, bound, factor in (("close", "high", 1.01), ("open", "low", 0.99)):
        bad = frame.copy()
        bad.loc[bad.index[10], col] = bad[bound].iloc[10] * factor
        with pytest.raises(ValueError, match=f"{col} must lie inside"):
            as_universe(bad)


def test_capping_a_long_short_book_never_flips_a_hedge() -> None:
    for raw, cap in (([2.0, -0.6, 0.1], 0.8), ([0.9, 0.9, -1.8, 1.0], 1.0)):
        w = np.array(raw)
        out = cap_weights(w, 1.0, cap, False)
        assert out.sum() == pytest.approx(1.0) and np.abs(out).max() <= cap + 1e-12, out
        assert (np.sign(out[w < 0]) < 0).all(), out  # the hedge stays a hedge
