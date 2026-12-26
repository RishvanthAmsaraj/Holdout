"""Pure, deterministic pre-trade risk engine. Never imports LLM or radar code.

``RiskEngine.evaluate`` is the only producer of ``ApprovedOrder``, the capability the OMS requires."""

from quantradar.execution.risk.approved import ApprovedOrder, ForgedOrderError, client_order_id, limits_hash, verify
from quantradar.execution.risk.engine import Confirmation, RiskDecision, RiskEngine, worst_case_loss
from quantradar.execution.risk.snapshots import (
    Attempt,
    MarketSnapshot,
    PortfolioSnapshot,
    Position,
    Quote,
    RiskHistory,
    Working,
    who,
)

__all__ = [
    "ApprovedOrder",
    "Attempt",
    "Confirmation",
    "ForgedOrderError",
    "MarketSnapshot",
    "PortfolioSnapshot",
    "Position",
    "Quote",
    "RiskDecision",
    "RiskEngine",
    "RiskHistory",
    "Working",
    "client_order_id",
    "limits_hash",
    "verify",
    "who",
    "worst_case_loss",
]
