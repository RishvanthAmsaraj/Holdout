"""The second half of the seventh Phase 3 review: its minor findings and nits. The larger ones have files of their own:
``test_fills_inside_a_bar`` (R3r7-04), ``test_code_on_disk`` (R3r7-05, 11), ``audit/test_trials`` (R3r7-06, 08),
``audit/test_columns`` (R3r7-09), ``test_align`` (R3r7-12) and the ``HIDDEN`` cases of round 7 (R3r7-10)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from sklearn.linear_model import Ridge

import quantradar.quant.strategies as strategies
from quantradar.data_hub.synthetic import gbm
from quantradar.quant.audit.certificates import RULES, CertificationPolicy
from quantradar.quant.audit.certify import certify
from quantradar.quant.audit.decoys import _nothing_true
from quantradar.quant.audit.lookahead import audit_features, audit_strategy
from quantradar.quant.audit.trials import TrialRegistry
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.backtest.engine import BacktestEngine
from quantradar.quant.strategies.base import BarContext, BaseStrategy, StrategyIntent

DATA = gbm(260, seed=3)
CUTS = [40, 130, 200]


# ---------------------------------------------------------------------- R3r7-07: code may refuse bars without prices
class RefittedModel(BaseStrategy):
    """A model that cannot take NaN, refitted on what is known at each block and returning its forecasts."""

    id = "refitted_model"
    warmup_bars = 60

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        r = frame["close"].pct_change().to_numpy(copy=True)
        r[0] = 0.0
        x = np.column_stack([np.roll(r, k) for k in range(3)])
        x[:3] = 0.0
        out = np.full(len(r), np.nan)
        for start in range(50, len(r), 50):
            model = Ridge().fit(x[: start - 1], r[1:start])
            out[start : start + 50] = model.predict(x[start : start + 50])
        return {"forecast": out}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        return (1.0 if ctx.feature("forecast") > 0 else -1.0), "", {}


class RoundLots(BaseStrategy):
    """``astype(int)`` refuses NaN."""

    id = "round_lots"
    warmup_bars = 5

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        lots = (frame["volume"] / 100).astype(int)
        return {"lots": lots.to_numpy(), "mean": lots.rolling(5).mean().to_numpy()}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        return (1.0 if ctx.feature("lots") > ctx.feature("mean") else 0.0), "", {}


class LeakyLots(RoundLots):
    id = "leaky_lots"

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        out = super().prepare(frame)
        return {**out, "lots": np.append(out["lots"][1:], 0)}


@pytest.mark.parametrize("cls", [RefittedModel, RoundLots])
def test_causal_code_may_refuse_bars_without_prices(cls: type[BaseStrategy]) -> None:
    assert audit_strategy(cls.id, cls, DATA, CUTS) == []
    refused = audit_strategy(cls.id, cls, DATA, CUTS, every_bar=False)  # nothing else would look at every bar then
    assert refused and {f.perturbation for f in refused} == {"nan"}


def test_refusing_them_hides_no_leak() -> None:
    found = audit_strategy("leaky_lots", LeakyLots, DATA, CUTS)
    assert found and all(f.perturbation != "nan" for f in found)


# ---------------------------------------------------------------------- N1, N3, N6
def test_a_run_that_compounds_far_still_balances() -> None:
    """The books are held to a tolerance for the sizes in them: 1e-6 of 100,000 is less than one rounding of 1e15."""
    close = 100.0 * np.exp(np.linspace(0.0, 24.0, 600))
    frame = pd.DataFrame(
        {"open": close, "high": close * 1.001, "low": close * 0.999, "close": close, "volume": 1e12},
        index=pd.bdate_range("2010-01-04", periods=600, tz="UTC"),
    )
    targets = np.where(np.arange(600) % 2 == 0, 1.0, 0.9)
    result = BacktestEngine(CostModel(), _record=False).run_targets(targets, frame)
    assert result.equity[-1] > 1e13


def test_a_pipeline_is_not_run_on_fewer_bars_than_it_needs() -> None:
    def needs_twenty(frame: pd.DataFrame) -> dict[str, np.ndarray]:
        if len(frame) < 20:
            raise ValueError("20 bars at least")
        return {"mean": frame["close"].rolling(20).mean().to_numpy()}

    assert audit_features("mean", needs_twenty, DATA, [100], warmup=20) == []
    (found,) = audit_features("mean", needs_twenty, DATA, [100])
    assert "20 bars at least" in found.detail


class ReadsPastTheEnd(BaseStrategy):
    """Reads the next bar, and has none at the last one."""

    id = "past_the_end"

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        return {"close": frame["close"].to_numpy()}

    def on_bar(self, ctx: BarContext) -> list[StrategyIntent]:
        ahead = ctx._features["close"][ctx.t + 1]
        return [StrategyIntent(ctx.symbol, 1.0 if ahead > ctx.close else -1.0)]


def test_a_strategy_that_runs_off_the_bars_gets_a_verdict(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(strategies, "strategy_classes", lambda: {"past_the_end": ReadsPastTheEnd})
    report = certify("past_the_end", DATA, registry=TrialRegistry(tmp_path / "t.db"))
    assert report.verdict == "FAIL" and report.lookahead == "failed"
    assert any("raised IndexError" in r and "does it read past its bar?" in r for r in report.reasons)


# ---------------------------------------------------------------------- what a certificate says of itself
class Bracketed(BaseStrategy):
    id = "bracketed"

    def on_bar(self, ctx: BarContext) -> list[StrategyIntent]:
        if ctx.target or ctx.t % 7:
            return []
        level = ctx.close * 0.99
        return [StrategyIntent(ctx.symbol, 1.0, order_type="limit", limit_price=level, stop_loss=level * 0.98)]


def test_a_certificate_says_what_it_rests_on(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(strategies, "strategy_classes", lambda: {"bracketed": Bracketed})
    report = certify("bracketed", DATA, registry=TrialRegistry(tmp_path / "t.db"))
    assert report.orders == ["limit", "stop-loss"] and report.capital == 100_000.0 and report.columns == []
    page = report.to_html()
    assert "limit, stop-loss" in page and "Versions of the code among them" in page and "Capital" in page


def test_verdicts_made_under_older_rules_are_not_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stricter engine or audit makes an old PASS worth nothing: the hash LIVE asks for moves with the rules."""
    import quantradar.quant.audit.certificates as certificates

    now = CertificationPolicy().policy_hash
    monkeypatch.setattr(certificates, "RULES", RULES - 1)
    assert CertificationPolicy().policy_hash != now


def test_what_stands_in_for_whole_numbers_to_come_is_wrong_both_ways() -> None:
    """R3r7-10: the largest number in the runs that are ``high``, the smallest in the others."""
    for kind in (np.int64, np.int8, np.uint8):
        limits, truth = np.iinfo(kind), np.array([1, 2, 3], dtype=kind)
        assert (_nothing_true(truth, True) == limits.max).all() and (_nothing_true(truth, False) == limits.min).all()
    flags = np.array([True, False])
    assert (_nothing_true(flags, True) == ~flags).all() and np.isnan(_nothing_true(np.ones(2), False)).all()
