"""Time-series momentum: long when the trailing return beats +threshold, short below -threshold."""

from __future__ import annotations

import numpy as np
import pandas as pd
from pydantic import Field

from quantradar.quant.explain import Condition, attribution, hypothesis
from quantradar.quant.strategies.base import BarContext, BaseStrategy, StrategyParams, variant


class MomentumParams(StrategyParams):
    lookback: int = Field(20, ge=1, le=5000, description="bars in the trailing return")
    threshold: float = Field(0.02, ge=0.0, le=10.0, description="|return| needed to take a side")


class Momentum(BaseStrategy):
    id = "momentum"
    Params = MomentumParams
    params: MomentumParams
    param_variant = variant(lookback=35, threshold=0.06)

    @property
    def warmup_bars(self) -> int:
        return self.params.lookback + 1

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        close = frame["close"].astype(float)
        return {"momentum": close.pct_change(self.params.lookback, fill_method=None).to_numpy()}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        m, thr = ctx.feature("momentum"), self.params.threshold
        label = f"{self.params.lookback}-bar momentum"
        if m > thr:
            target, cond = 1.0, Condition(label, m, ">", thr, "{:+.1%}")
        elif m < -thr:
            target, cond = -1.0, Condition(label, m, "<", -thr, "{:+.1%}")
        else:
            flat = [Condition(label, m, "<=", thr, "{:+.1%}")]  # |momentum| within the band
            return 0.0, hypothesis(0.0, ctx.symbol, flat, ctx.regime), attribution(flat)
        return target, hypothesis(target, ctx.symbol, [cond], ctx.regime), attribution([cond])

    def target_positions(self, frame: pd.DataFrame) -> np.ndarray:
        m = self.prepare(frame)["momentum"]
        thr = self.params.threshold
        with np.errstate(invalid="ignore"):
            return self.mask_warmup(np.where(m > thr, 1.0, np.where(m < -thr, -1.0, 0.0)))
