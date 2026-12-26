"""Taking in the orders that agents proposed (SPEC 4.4, D8).

Each proposal becomes an intent with ``Origin.AGENT`` and goes the way of every order: the risk engine refuses it, or
files it for a human, since an agent's intent always needs one. At most as many are taken as an agent may ask for in
a minute, and none while agents are locked out: the rest wait in the inbox, where they expire (R4r1-22).

What a symbol is, a share or a coin, decides the rules and prices it is checked by. ``class_of`` gives the operator's
word for it, and a proposal that says otherwise, or of a symbol the operator did not add, is refused here, whatever
the process that filed it checked (R4r1-24).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from quantradar.core.events import StrategyIntentEvent
from quantradar.core.proposals import ProposalInbox, ProposedOrder
from quantradar.core.types import AssetClass, OrderType, Origin, TimeInForce
from quantradar.execution.risk import MarketSnapshot, PortfolioSnapshot, who
from quantradar.execution.risk.rules import DAY, MINUTE
from quantradar.execution.service import ExecutionService

Look = Callable[[str], tuple[PortfolioSnapshot, MarketSnapshot]]  # the book and the market, for a symbol
ClassOf = Callable[[str], AssetClass | None]


@dataclass(frozen=True)
class Taken:
    proposal: ProposedOrder
    approval_id: str | None  # where it waits for a human
    refused: tuple[str, ...] = ()  # or the rules that refused it


def take_in(
    service: ExecutionService, inbox: ProposalInbox, look: Look, now: datetime, *, class_of: ClassOf
) -> list[Taken]:
    out: list[Taken] = []
    for _ in range(_may_ask(service, now)):
        found = inbox.take(now, 1)  # one at a time: what stops one of them does not lose the others
        if not found:
            break
        [p] = found
        by_operator = class_of(p.symbol)
        if by_operator is not p.asset_class:
            said = "not a symbol the operator added" if by_operator is None else f"{by_operator.value} by the operator"
            why = f"asset_class: {p.symbol} is {said}, and the proposal takes it for {p.asset_class.value}"
            inbox.settle(p.proposal_id, "refused", why)
            out.append(Taken(p, None, (why,)))
            continue
        portfolio, market = look(p.symbol)
        outcome = service.submit_intent(_intent(p, service, now), portfolio, market, now)
        refused = tuple(f"{r.rule}: {r.message or r.value}" for r in outcome.decision.failed if r.hard)
        if outcome.approval_id is not None:
            inbox.settle(p.proposal_id, "with_human", outcome.approval_id)
        else:
            inbox.settle(p.proposal_id, "refused", "; ".join(refused))
        out.append(Taken(p, outcome.approval_id, refused))
        if service.history().locked_out(who(Origin.AGENT, ""), now):
            break
    return out


def _may_ask(service: ExecutionService, now: datetime) -> int:
    """How many more orders agents may ask for now."""
    history, limits = service.history(), service.engine.limits
    if history.locked_out(who(Origin.AGENT, ""), now):
        return 0
    minute = limits.agent_orders_per_min - len(history.since(now, MINUTE, Origin.AGENT.value))
    day = limits.agent_orders_per_day - len(history.since(now, DAY, Origin.AGENT.value))
    return max(min(minute, day), 0)


def _intent(p: ProposedOrder, service: ExecutionService, now: datetime) -> StrategyIntentEvent:
    coin = p.asset_class is AssetClass.CRYPTO  # its market has no closing time, so no order lasts for the day
    return StrategyIntentEvent(
        ts_event=now,
        source=f"agent:{p.proposed_by}",
        intent_id=p.proposal_id,
        strategy_id="agent",
        origin=Origin.AGENT,
        mode=service.mode,
        symbol=p.symbol,
        asset_class=p.asset_class,
        side=p.side,
        quantity=p.quantity,
        target_weight=p.target_weight,
        order_type=OrderType.MARKET if p.limit_price is None else OrderType.LIMIT,
        limit_price=p.limit_price,
        tif=TimeInForce.GTC if coin and p.limit_price is not None else TimeInForce.DAY,
        hypothesis=p.why,
    )
