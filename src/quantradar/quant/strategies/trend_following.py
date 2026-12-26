"""Trend following: fast MA above slow MA (long) or below (short), only when ADX shows a trend."""

from __future__ import annotations

from typing import Literal

import numpy as np
import pandas as pd
from pydantic import Field, model_validator

from quantradar.quant.explain import Condition, attribution, hypothesis
from quantradar.quant.features.indicators import adx, ema, sma
from quantradar.quant.strategies.base import BarContext, BaseStrategy, StrategyParams, variant


class TrendFollowingParams(StrategyParams):
    fast: int = Field(20, ge=1, le=1000)
    slow: int = Field(50, ge=2, le=2000)
    adx_period: int = Field(14, ge=2, le=500)
    adx_threshold: float = Field(25.0, ge=0.0, lt=100.0)
    ma: Literal["sma", "ema"] = "sma"

    @model_validator(mode="after")
    def _ordered(self) -> TrendFollowingParams:
        if self.fast >= self.slow:
            raise ValueError("fast must be shorter than slow")
        return self


class TrendFollowing(BaseStrategy):
    id = "trend_following"
    Params = TrendFollowingParams
    params: TrendFollowingParams
    param_variant = variant(fast=10, slow=100, adx_period=20, adx_threshold=15.0, ma="ema")

    @property
    def warmup_bars(self) -> int:
        return max(self.params.slow, 2 * self.params.adx_period) + 1

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        p = self.params
        close = frame["close"].astype(float)
        avg = sma if p.ma == "sma" else ema
        return {
            "ma_fast": avg(close, p.fast).to_numpy(),
            "ma_slow": avg(close, p.slow).to_numpy(),
            "adx": adx(frame["high"].astype(float), frame["low"].astype(float), close, p.adx_period)["ADX"].to_numpy(),
        }

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        p = self.params
        fast, slow, a = ctx.feature("ma_fast"), ctx.feature("ma_slow"), ctx.feature("adx")
        trend = Condition(f"ADX({p.adx_period})", a, ">", p.adx_threshold, "{:.1f}")
        spread = fast / slow - 1.0 if slow else float("nan")
        label = f"{p.ma.upper()}{p.fast}/{p.ma.upper()}{p.slow} spread"
        if trend.holds() and fast > slow:
            conds = [Condition(label, spread, ">", 0.0, "{:+.2%}"), trend]
            return 1.0, hypothesis(1.0, ctx.symbol, conds, ctx.regime), attribution(conds)
        if trend.holds() and fast < slow:
            conds = [Condition(label, spread, "<", 0.0, "{:+.2%}"), trend]
            return -1.0, hypothesis(-1.0, ctx.symbol, conds, ctx.regime), attribution(conds)
        flat = [  # no trend strong enough (or no spread): the state that keeps the strategy flat
            Condition(f"ADX({p.adx_period})", a, "<=", p.adx_threshold, "{:.1f}"),
            Condition(label, spread, ">=" if spread >= 0 else "<", 0.0, "{:+.2%}"),
        ]
        return 0.0, hypothesis(0.0, ctx.symbol, flat, ctx.regime), attribution(flat)

    def target_positions(self, frame: pd.DataFrame) -> np.ndarray:
        f, p = self.prepare(frame), self.params
        with np.errstate(invalid="ignore"):
            trend = f["adx"] > p.adx_threshold
            out = np.where(
                trend & (f["ma_fast"] > f["ma_slow"]), 1.0, np.where(trend & (f["ma_fast"] < f["ma_slow"]), -1.0, 0.0)
            )
        return self.mask_warmup(out)
