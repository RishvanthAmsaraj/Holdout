"""Baseline forecasters trained walk-forward with purging (P3-07).

``walk_forward_predict`` produces, for every row t, a forecast of the label at t (the return from t to
t + horizon) from a model that was fitted only on rows whose labels ended before t's test block began, with
a scaler fitted on those rows only. The forecast at t therefore uses nothing after t.

``ForecastSign`` is a strategy that trades the sign of those forecasts, or of the LSTM's (``ml.lstm_torch``, the
``[ml]`` extra).
"""

from __future__ import annotations

from typing import Literal

import numpy as np
import pandas as pd
from pydantic import Field

from quantradar.quant.audit.cv import walk_forward
from quantradar.quant.explain import Condition, attribution, hypothesis
from quantradar.quant.ml.dataset import lagged_features, next_return
from quantradar.quant.ml.lstm_torch import walk_forward_lstm
from quantradar.quant.ml.scalers import FoldScaler
from quantradar.quant.strategies.base import BarContext, BaseStrategy, StrategyParams, variant


def _model(kind: str) -> object:
    from sklearn.linear_model import LogisticRegression, Ridge

    return Ridge(alpha=1.0) if kind == "ridge" else LogisticRegression(C=1.0, max_iter=500)


def walk_forward_predict(
    x: pd.DataFrame,
    y: pd.Series,
    *,
    model: Literal["ridge", "logistic"] = "ridge",
    train: int = 252,
    test: int = 21,
    horizon: int = 1,
    embargo: int = 5,
    anchored: bool = True,
) -> np.ndarray:
    """Out-of-sample forecasts aligned to rows (NaN where no model existed yet). Logistic forecasts are the
    probability-weighted sign, in [-1, 1]. The forecast at a row is the one the rows up to it give, from the
    first row after the first training window on (R3r7-02): waiting for a whole test block there gave the
    backtest forecasts that a live run did not have yet."""
    xs, ys = x.to_numpy(dtype=float), y.to_numpy(dtype=float)
    n = len(xs)
    preds = np.full(n, np.nan)
    if n <= train:
        return preds
    finite_x = np.isfinite(xs).all(axis=1)
    for split in walk_forward(
        n, train=train, test=test, anchored=anchored, label_horizon=horizon, embargo=embargo, partial_last=True
    ):
        tr = split.train[finite_x[split.train] & np.isfinite(ys[split.train])]
        te = split.test[finite_x[split.test]]
        if tr.size < 20 or te.size == 0:
            continue
        scaler = FoldScaler().fit(xs[tr])
        m = _model(model)
        target = ys[tr] if model == "ridge" else (ys[tr] > 0).astype(int)
        if model == "logistic" and len(set(target.tolist())) < 2:
            continue
        m.fit(scaler.transform(xs[tr]), target)  # type: ignore[attr-defined]
        if model == "ridge":
            preds[te] = m.predict(scaler.transform(xs[te]))  # type: ignore[attr-defined]
        else:
            preds[te] = 2.0 * m.predict_proba(scaler.transform(xs[te]))[:, 1] - 1.0  # type: ignore[attr-defined]
    return preds


class ForecastSignParams(StrategyParams):
    model: Literal["ridge", "logistic", "lstm"] = "ridge"
    train: int = Field(252, ge=40, le=5000)
    test: int = Field(21, ge=1, le=500)
    threshold: float = Field(0.0, ge=0.0)


class ForecastSign(BaseStrategy):
    """Long when the walk-forward forecast is above +threshold, short below -threshold."""

    id = "forecast_sign"
    Params = ForecastSignParams
    params: ForecastSignParams
    param_variant = variant(model="logistic", train=300, test=42, threshold=0.002)

    @property
    def warmup_bars(self) -> int:
        return self.params.train + 1

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        p, x, y = self.params, lagged_features(frame), next_return(frame)
        if p.model == "lstm":  # trained again for each block of ``test`` bars: seconds, where the others take moments
            return {"forecast": walk_forward_lstm(x, y, train=p.train, test=p.test)}
        return {"forecast": walk_forward_predict(x, y, model=p.model, train=p.train, test=p.test)}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        f, thr = ctx.feature("forecast"), self.params.threshold
        if f != f:  # no model yet for this bar (e.g. a fold with one class): flat, and say so
            flat = [Condition(f"{self.params.model} model ready", 0.0, ">=", 1.0, "{:.0f}")]
            return 0.0, hypothesis(0.0, ctx.symbol, flat, ctx.regime), attribution(flat)
        if not abs(f) > thr:
            flat = [Condition(f"|{self.params.model} forecast|", abs(f), "<=", thr, "{:.4f}")]
            return 0.0, hypothesis(0.0, ctx.symbol, flat, ctx.regime), attribution(flat)
        target = 1.0 if f > 0 else -1.0
        cond = Condition(f"{self.params.model} forecast", f, ">" if f > 0 else "<", thr if f > 0 else -thr, "{:+.4f}")
        return target, hypothesis(target, ctx.symbol, [cond], ctx.regime), attribution([cond])

    def target_positions(self, frame: pd.DataFrame) -> np.ndarray:
        f, thr = self.prepare(frame)["forecast"], self.params.threshold
        with np.errstate(invalid="ignore"):
            return self.mask_warmup(np.where(f > thr, 1.0, np.where(f < -thr, -1.0, 0.0)))
