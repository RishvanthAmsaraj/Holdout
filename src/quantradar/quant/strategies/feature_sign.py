"""Trade the sign of one feature column of the input frame (a research building block).

Used, among others, by the certification panel: a planted predictive ``signal`` column next to decoy
columns, where only the real one should survive deflation and overfitting checks.
"""

from __future__ import annotations

from typing import Literal

import numpy as np
import pandas as pd
from pydantic import Field

from quantradar.quant.explain import Condition, attribution, hypothesis
from quantradar.quant.strategies.base import BarContext, BaseStrategy, StrategyParams, variant


class FeatureSignParams(StrategyParams):
    feature: str = Field("signal", min_length=1, description="column of the bar frame to trade")
    threshold: float = Field(0.0, ge=0.0, description="|smoothed feature| needed to take a side")
    smoothing: int = Field(1, ge=1, le=500, description="trailing mean window applied to the feature")
    direction: Literal[1, -1] = 1


class FeatureSign(BaseStrategy):
    id = "feature_sign"
    Params = FeatureSignParams
    params: FeatureSignParams
    param_variant = variant(feature="decoy_1", threshold=0.5, smoothing=5, direction=-1)

    @property
    def warmup_bars(self) -> int:
        return self.params.smoothing

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        if self.params.feature not in frame.columns:
            raise KeyError(f"feature column {self.params.feature!r} is not in the frame")
        raw = frame[self.params.feature].astype(float)
        s = self.params.smoothing
        return {"value": (raw if s == 1 else raw.rolling(s, min_periods=s).mean()).to_numpy()}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        p, v = self.params, ctx.feature("value")
        if not abs(v) > p.threshold:  # NaN falls through to flat
            flat = [Condition(f"|{p.feature}|", abs(v), "<=", p.threshold, "{:.3f}")]
            return 0.0, hypothesis(0.0, ctx.symbol, flat, ctx.regime), attribution(flat)
        target = float(p.direction) * (1.0 if v > 0 else -1.0)
        cond = Condition(p.feature, v, ">" if v > 0 else "<", p.threshold if v > 0 else -p.threshold, "{:+.3f}")
        return target, hypothesis(target, ctx.symbol, [cond], ctx.regime), attribution([cond])

    def target_positions(self, frame: pd.DataFrame) -> np.ndarray:
        v, p = self.prepare(frame)["value"], self.params
        with np.errstate(invalid="ignore"):
            side = np.where(v > p.threshold, 1.0, np.where(v < -p.threshold, -1.0, 0.0))
        return self.mask_warmup(side * float(p.direction))
