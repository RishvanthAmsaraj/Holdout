"""Portfolio allocators (P3-12): equal weight, inverse volatility, HRP, Ledoit-Wolf minimum variance and
risk parity (with risk budgets), and minimum CVaR, all under the same ``Constraints``."""

from __future__ import annotations

from quantradar.quant.allocators.base import Allocator, Constraints
from quantradar.quant.allocators.cvar import MinCVaR
from quantradar.quant.allocators.hrp import HRP
from quantradar.quant.allocators.shrinkage import MinVariance, RiskParity
from quantradar.quant.allocators.simple import EqualWeight, InverseVolatility


def builtin_allocators() -> dict[str, Allocator]:
    return {a.id: a for a in (EqualWeight(), InverseVolatility(), HRP(), MinVariance(), RiskParity(), MinCVaR())}


__all__ = [
    "HRP",
    "Allocator",
    "Constraints",
    "EqualWeight",
    "InverseVolatility",
    "MinCVaR",
    "MinVariance",
    "RiskParity",
    "builtin_allocators",
]
