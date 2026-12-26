"""P3-06: the look-ahead audit passes for everything registered and catches a leak."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner

from quantradar.app.cli import app
from quantradar.data_hub.synthetic import planted_signal
from quantradar.quant.audit.lookahead import (
    audit_all,
    audit_features,
    audit_scaler,
    audit_strategy,
    default_cuts,
    perturb_after,
)
from quantradar.quant.ml.scalers import FoldScaler
from quantradar.quant.strategies.base import BarContext, BaseStrategy


class LeakyCentered(BaseStrategy):
    """A centred moving average: the value at t averages bars t-2..t+2 (the classic smoothing leak)."""

    id = "leaky_centered"

    @property
    def warmup_bars(self) -> int:
        return 5

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        c = frame["close"].astype(float)
        return {"ma": c.rolling(5, center=True).mean().to_numpy(), "close": c.to_numpy()}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        return (1.0 if ctx.feature("close") > ctx.feature("ma") else -1.0), "leaky", {}

    def target_positions(self, frame: pd.DataFrame) -> np.ndarray:
        f = self.prepare(frame)
        return self.mask_warmup(np.where(f["close"] > f["ma"], 1.0, -1.0))


class LeakyNextReturn(BaseStrategy):
    """Trades on tomorrow's return through ``shift(-1)``; its features look harmless."""

    id = "leaky_next"

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        return {"nxt": frame["close"].pct_change().shift(-1).to_numpy()}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        v = ctx.feature("nxt")
        return (1.0 if v > 0 else -1.0 if v < 0 else 0.0), "leaky", {}


@pytest.fixture(scope="module")
def frame() -> pd.DataFrame:
    return planted_signal(700, seed=4)


def test_every_registered_subject_passes() -> None:
    report = audit_all(cuts=3, seed=1)
    assert report.passed, report.summary()
    assert {
        "strategy:momentum",
        "strategy:forecast_sign",
        "strategy:radar_overlay",
        "features:indicators",
        "features:regime",
        "features:ml_lags",
        "scaler:fold_scaler",
    } <= set(report.subjects)


@pytest.mark.parametrize("leaky", [LeakyCentered, LeakyNextReturn])
def test_leaky_strategies_are_caught_on_both_paths(leaky: type[BaseStrategy], frame: pd.DataFrame) -> None:
    findings = audit_strategy(leaky.id, leaky, frame, default_cuts(len(frame), 50, 3, np.random.default_rng(0)))
    kinds = {f.kind for f in findings}
    assert "strategy:event" in kinds and "features" in kinds
    if leaky is LeakyCentered:
        assert "strategy:vectorized" in kinds
    assert all(f.first_index <= f.cut for f in findings)


def test_audit_all_reports_a_leaky_registration(frame: pd.DataFrame) -> None:
    report = audit_all(frame, strategies={"leaky_centered": LeakyCentered}, features={}, cuts=2)
    assert not report.passed and report.findings


def test_leaky_feature_pipeline_and_global_scaler_are_caught(frame: pd.DataFrame) -> None:
    cuts = [200, 400]
    assert audit_features(
        "centred", lambda f: {"ma": f["close"].rolling(9, center=True).mean().to_numpy()}, frame, cuts
    )

    def global_fit(x: np.ndarray, t: int) -> bytes:  # the legacy LSTM bug (QP7): fit on everything, then split
        return FoldScaler().fit(x).state_bytes()

    x = frame[["close", "volume"]].to_numpy()
    assert audit_scaler("global", global_fit, x, cuts)


def test_perturbations_change_only_rows_after_the_cut(frame: pd.DataFrame) -> None:
    rng = np.random.default_rng(3)
    for how in ("perturb", "shuffle", "nan"):
        out = perturb_after(frame, 300, how, rng)
        assert out.iloc[:301].equals(frame.iloc[:301]), how
        assert not out.iloc[301:].equals(frame.iloc[301:]), how
        if how == "perturb":
            assert (out["high"].iloc[301:] >= out[["open", "close"]].iloc[301:].max(axis=1) - 1e-12).all()


def test_cli_runs_the_audit() -> None:
    result = CliRunner().invoke(app, ["backtest", "audit", "--lookahead", "--cuts", "1", "-s", "momentum"])
    assert result.exit_code == 0, result.output
    assert '"passed": true' in result.output
    assert CliRunner().invoke(app, ["backtest", "audit"]).exit_code != 0  # an audit must be chosen
