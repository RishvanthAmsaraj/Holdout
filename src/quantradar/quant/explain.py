"""Human-readable hypotheses and feature attribution for intents (P3-08).

Every ``StrategyIntent`` carries a one-line hypothesis built from the conditions that produced it, for
example ``Long AAPL: 20-d momentum +4.1% (> 2.0%), ADX 31.0 (> 25.0), low-vol uptrend regime``, and an
attribution mapping each feature to its value at the decision bar.
"""

from __future__ import annotations

import math
import operator
from collections.abc import Callable, Sequence
from dataclasses import dataclass

_OPS: dict[str, Callable[[float, float], bool]] = {
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
}


@dataclass(frozen=True, slots=True)
class Condition:
    """One feature compared with its threshold, e.g. ``Condition("ADX", 31.0, ">", 25.0, "{:.1f}")``."""

    label: str
    value: float
    op: str
    threshold: float
    fmt: str = "{:.2f}"

    def __post_init__(self) -> None:
        if self.op not in _OPS:
            raise ValueError(f"op must be one of {sorted(_OPS)}")

    def holds(self) -> bool:
        return math.isfinite(self.value) and _OPS[self.op](self.value, self.threshold)

    def render(self) -> str:
        value = self.fmt.format(self.value) if math.isfinite(self.value) else "n/a"
        return f"{self.label} {value} ({self.op} {self.fmt.format(self.threshold)})"


def side_word(direction: float) -> str:
    return "Long" if direction > 0 else "Short" if direction < 0 else "Flat"


def hypothesis(direction: float, symbol: str, conditions: Sequence[Condition], regime: str | None = None) -> str:
    """One line: side, symbol, the conditions behind the decision and the regime it was taken in."""
    parts = [c.render() for c in conditions]
    if regime:
        parts.append(f"{regime} regime")
    head = f"{side_word(direction)} {symbol}"
    return f"{head}: {', '.join(parts)}" if parts else head


def attribution(conditions: Sequence[Condition]) -> dict[str, float]:
    """Feature -> value at the decision bar (non-finite values are dropped)."""
    return {c.label: float(c.value) for c in conditions if math.isfinite(c.value)}
