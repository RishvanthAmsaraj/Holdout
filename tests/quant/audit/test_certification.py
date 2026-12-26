"""P3-11: certification verdicts, the VR-2 seed panel, regimes, flags and the tearsheet."""

from __future__ import annotations

import json
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from quantradar.data_hub.synthetic import planted_signal
from quantradar.data_hub.universe import MissingDataReport, Universe
from quantradar.quant.audit.certify import CertificationPolicy, CertificationStore, certify
from quantradar.quant.audit.trials import TrialRegistry
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.runner import run_grid
from quantradar.quant.strategies.base import BarContext, BaseStrategy
from tests.quant.stated import observable

ROOT = Path(__file__).resolve().parents[3]
GRID = [{"feature": f} for f in ("signal", "decoy_1", "decoy_2", "decoy_3")]  # a four-feature search
TEN_YEARS = 2520


def _panel_case(args: tuple[int, float, str]) -> str:
    seed, beta, tmp = args
    registry = TrialRegistry(Path(tmp) / f"trials-{seed}-{beta}.db")
    data = planted_signal(TEN_YEARS, seed=seed, beta=beta)
    run_grid("feature_sign", GRID, data, registry=registry, seed=seed)  # the search, recorded, then certification
    return certify("feature_sign", data, grid=GRID, registry=registry, seed=seed, columns=observable(data)).verdict


def test_vr2_seed_panel(tmp_path: Path) -> None:
    """Planted signal (daily Sharpe ~0.12-0.15 net, 10 years): PASS on >= 19 of 20 seeds. The same search on a
    random walk (no predictive column): FAIL on >= 19 of 20 seeds. Default costs throughout."""
    cases = [(s, b, str(tmp_path)) for s in range(20) for b in (0.0019, 0.0)]
    with ProcessPoolExecutor(max_workers=4, mp_context=multiprocessing.get_context("spawn")) as pool:
        verdicts = list(pool.map(_panel_case, cases))
    planted = [v for (_, b, _), v in zip(cases, verdicts, strict=True) if b > 0]
    random_walk = [v for (_, b, _), v in zip(cases, verdicts, strict=True) if b == 0]
    assert planted.count("PASS") >= 19, planted
    assert random_walk.count("FAIL") >= 19, random_walk


@pytest.fixture(scope="module")
def planted() -> pd.DataFrame:
    return planted_signal(TEN_YEARS, seed=0)


def test_report_records_thresholds_trials_and_flags(planted: pd.DataFrame, tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "trials.db")
    for k in range(40):  # an earlier, wider search on this family: every parameter set ever tried counts
        registry.record("feature_sign", {"feature": "decoy_1", "threshold": k / 100})
    run_grid("feature_sign", GRID, planted, registry=registry)  # the search on this data
    stated = observable(planted)
    rep = certify("feature_sign", planted, grid=GRID, registry=registry, data_flags=["synthetic"], columns=stated)
    assert rep.n_trials == 44 and rep.n_evaluations == 48  # 40 earlier, 4 searched here, 4 certified
    assert rep.policy == CertificationPolicy.load(ROOT / "config" / "certification.yaml").model_dump()
    assert rep.policy == CertificationPolicy().model_dump()  # the shipped YAML is the built-in default
    assert rep.params == {"feature": "signal", "threshold": 0.0, "smoothing": 1, "direction": 1}  # validated, full
    assert rep.verdict == "PASS", rep.reasons
    assert "synthetic" in rep.data_flags and rep.lookahead == "passed"
    assert {g["regime"] for g in rep.regimes} == {"bull", "bear", "high-vol", "low-vol"}
    assert rep.pbo is not None and rep.pbo <= 0.2 and rep.median_oos_sharpe and rep.median_oos_sharpe > 0
    fewer = certify("feature_sign", planted, params={"feature": "signal"}, registry=TrialRegistry(tmp_path / "t2.db"))
    assert fewer.n_trials == 1 and fewer.dsr is not None and rep.dsr is not None and fewer.dsr >= rep.dsr


def test_survivorship_missing_data_and_zero_costs(planted: pd.DataFrame, tmp_path: Path) -> None:
    biased = Universe.from_current_constituents("today", ["ASSET"], datetime(2010, 1, 1, tzinfo=UTC))
    rep = certify("feature_sign", planted, params={"feature": "signal"}, universe=biased)
    assert rep.verdict == "WARN" and "survivorship_biased" in rep.data_flags
    missing = MissingDataReport()
    missing.add("ASSET", datetime(2012, 1, 1, tzinfo=UTC), datetime(2012, 2, 1, tzinfo=UTC), "vendor gap")
    assert certify("feature_sign", planted, params={"feature": "signal"}, missing=missing).verdict == "WARN"
    free = certify("feature_sign", planted, params={"feature": "signal"}, costs=CostModel.zero())
    assert free.verdict == "FAIL" and "zero_costs" in free.data_flags
    assert any("no per-fill friction" in r for r in free.reasons)


class PeekNext(BaseStrategy):
    """Trades tomorrow's return: an obvious look-ahead leak that backtests beautifully."""

    id = "peek_next"

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        return {"nxt": frame["close"].pct_change().shift(-1).to_numpy()}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        v = ctx.feature("nxt")
        return (1.0 if v > 0 else -1.0 if v < 0 else 0.0), "peek", {"nxt": 0.0}

    def target_positions(self, frame: pd.DataFrame) -> np.ndarray:
        v = self.prepare(frame)["nxt"]
        return np.where(v > 0, 1.0, np.where(v < 0, -1.0, 0.0))


def test_a_leaky_strategy_fails_however_good_it_looks(planted: pd.DataFrame, monkeypatch: pytest.MonkeyPatch) -> None:
    import quantradar.quant.strategies as registry_mod

    real = registry_mod.strategy_classes
    monkeypatch.setattr(registry_mod, "strategy_classes", lambda: {**real(), "peek_next": PeekNext})
    rep = certify("peek_next", planted.iloc[:800])
    assert rep.lookahead == "failed" and rep.verdict == "FAIL"
    assert rep.metrics["sharpe"] > 3  # the backtest alone would have said "wonderful"


def test_tearsheet_json_and_html(planted: pd.DataFrame, tmp_path: Path) -> None:
    rep = certify(
        "feature_sign", planted.iloc[:1500], params={"feature": "signal"}, data_flags=["<script>alert(1)</script>"]
    )
    j, h = rep.write(tmp_path)
    data = json.loads(j.read_text())
    assert data["verdict"] == rep.verdict and data["n_trials"] >= 1 and len(data["equity"]) == rep.n_bars
    page = h.read_text()
    assert page.startswith("<!DOCTYPE html>") and "<svg" in page and rep.verdict in page
    assert "<script>" not in page and "&lt;script&gt;" in page


def test_certifications_are_stored_per_version_and_parameters(planted: pd.DataFrame, tmp_path: Path) -> None:
    store = CertificationStore(tmp_path / "certifications.db")
    rep = certify("feature_sign", planted.iloc[:1500], params={"feature": "signal"})
    store.save(rep)
    assert rep.policy_hash == CertificationPolicy().policy_hash  # the default policy: the store honours it
    assert store.latest("feature_sign", rep.strategy_version, {"feature": "signal"}) == rep.verdict
    assert store.latest("feature_sign", rep.strategy_version, {"feature": "decoy_1"}) is None
    assert store.latest("feature_sign", "0.0.0-other", {"feature": "signal"}) is None


def test_policy_file_is_validated(tmp_path: Path) -> None:
    bad = tmp_path / "c.yaml"
    bad.write_text("dsr_fail_below: 2.0\n")
    with pytest.raises(ValueError):
        CertificationPolicy.load(bad)
    typo = tmp_path / "t.yaml"
    typo.write_text("dsr_fail_bellow: 0.9\n")
    with pytest.raises(ValueError):
        CertificationPolicy.load(typo)


def test_the_store_says_what_a_verdict_was_given_for(tmp_path: Path) -> None:
    """LIVE asks more than the verdict: on which symbols and data, up to when, and with whose trial count (N-f)."""
    store, registry = CertificationStore(tmp_path / "certifications.db"), TrialRegistry(tmp_path / "trials.db")
    bars = planted_signal(1200, seed=3)
    policy = CertificationPolicy(lookahead_cuts=0)
    report = certify("feature_sign", {"SPY": bars}, params={"feature": "signal"}, registry=registry, policy=policy)
    store.save(report)
    key = ("feature_sign", report.strategy_version, {"feature": "signal"})
    found = store.find(*key, policy_hash=policy.policy_hash)
    assert found is not None and found.verdict == report.verdict and found.symbols == ("SPY",)
    assert found.dataset == "synthetic:planted_signal" and found.synthetic
    assert found.last_bar == bars.index[-1].to_pydatetime()
    assert Path(found.trial_registry) == registry.path and found.asset_class == "equity"
    assert store.find(*key) is None  # not made under the default policy
    named = certify(
        "feature_sign", bars, params={"feature": "signal"}, registry=registry, policy=policy, dataset="my bars"
    )
    assert named.dataset == "my bars + synthetic:planted_signal"  # a name does not hide what the bars are
