"""Mean reversion: long when oversold (RSI or %B), short when overbought; short wins a tie (legacy order)."""

from __future__ import annotations

import numpy as np
import pandas as pd
from pydantic import Field, model_validator

from quantradar.quant.explain import Condition, attribution, hypothesis
from quantradar.quant.features.indicators import bollinger, rsi
from quantradar.quant.strategies.base import BarContext, BaseStrategy, StrategyParams, variant


class MeanReversionParams(StrategyParams):
    rsi_period: int = Field(14, ge=2, le=500)
    oversold: float = Field(30.0, gt=0.0, lt=100.0)
    overbought: float = Field(70.0, gt=0.0, lt=100.0)
    bb_period: int = Field(20, ge=2, le=500)
    bb_std: float = Field(2.0, gt=0.0, le=10.0)
    bb_threshold: float = Field(0.05, ge=0.0, lt=0.5, description="%B below this is oversold, above 1-this overbought")

    @model_validator(mode="after")
    def _ordered(self) -> MeanReversionParams:
        if self.oversold >= self.overbought:
            raise ValueError("oversold must be below overbought")
        return self


class MeanReversion(BaseStrategy):
    id = "mean_reversion"
    Params = MeanReversionParams
    params: MeanReversionParams
    param_variant = variant(rsi_period=7, oversold=40.0, overbought=60.0, bb_period=30, bb_std=1.5, bb_threshold=0.2)

    @property
    def warmup_bars(self) -> int:
        return max(self.params.rsi_period + 1, self.params.bb_period)

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        close = frame["close"].astype(float)
        p = self.params
        return {
            "rsi": rsi(close, p.rsi_period).to_numpy(),
            "pct_b": bollinger(close, p.bb_period, p.bb_std)["bb_percent_b"].to_numpy(),
        }

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        p = self.params
        r, b = ctx.feature("rsi"), ctx.feature("pct_b")
        rsi_c = f"RSI({p.rsi_period})"
        short = [
            c
            for c in (
                Condition(rsi_c, r, ">", p.overbought, "{:.1f}"),
                Condition("%B", b, ">", 1.0 - p.bb_threshold, "{:.2f}"),
            )
            if c.holds()
        ]
        long = [
            c
            for c in (Condition(rsi_c, r, "<", p.oversold, "{:.1f}"), Condition("%B", b, "<", p.bb_threshold, "{:.2f}"))
            if c.holds()
        ]
        if short:
            return -1.0, hypothesis(-1.0, ctx.symbol, short, ctx.regime), attribution(short)
        if long:
            return 1.0, hypothesis(1.0, ctx.symbol, long, ctx.regime), attribution(long)
        flat = [Condition(rsi_c, r, ">=", p.oversold, "{:.1f}"), Condition("%B", b, ">=", p.bb_threshold, "{:.2f}")]
        return 0.0, hypothesis(0.0, ctx.symbol, flat, ctx.regime), attribution(flat)

    def target_positions(self, frame: pd.DataFrame) -> np.ndarray:
        f, p = self.prepare(frame), self.params
        with np.errstate(invalid="ignore"):
            long = (f["rsi"] < p.oversold) | (f["pct_b"] < p.bb_threshold)
            short = (f["rsi"] > p.overbought) | (f["pct_b"] > 1.0 - p.bb_threshold)
        return self.mask_warmup(np.where(short, -1.0, np.where(long, 1.0, 0.0)))
