"""What the risk engine would say of an order, before anybody proposes it.

It is asked with the book, the prices and the limits of now, as a step of a strategy asks: beside another order in its
symbol it is refused. Nothing is stored or sent: no limit counts the question, no order comes of it, and an approval the
engine gives is dropped here. What only that strategy would meet is left out: a lockout after its losses.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from itertools import pairwise
from typing import Any

from quantradar.core.config import RiskLimitsSettings
from quantradar.core.events import StrategyIntentEvent
from quantradar.core.types import AssetClass, ExecutionMode, OrderType, Origin, Side
from quantradar.execution.risk import MarketSnapshot, PortfolioSnapshot, Position
from quantradar.execution.risk.engine import RiskDecision, worst_case
from quantradar.execution.risk.rules import Sizing, in_use
from quantradar.execution.runtime import ExecutionRuntime

NAME = "rehearsal"


def order(
    symbol: str,
    side: Side,
    quantity: Decimal,
    limit: Decimal | None,
    kind: AssetClass,
    mode: ExecutionMode,
    now: datetime,
) -> StrategyIntentEvent:
    """The order in question, as a strategy would propose it."""
    return StrategyIntentEvent(
        ts_event=now, source=NAME, strategy_id=NAME, origin=Origin.STRATEGY, symbol=symbol, asset_class=kind, side=side,
        quantity=quantity, order_type=OrderType.MARKET if limit is None else OrderType.LIMIT, limit_price=limit,
        mode=mode,
    )  # fmt: skip


def with_history(market: MarketSnapshot, symbol: str, bars: Sequence[Mapping[str, Any]]) -> MarketSnapshot:
    """The market with what the stored daily ``bars`` say of ``symbol``: what trades of it in a day, as a step of a
    strategy knows it, and how it has moved."""
    volumes = [float(b["volume"]) for b in bars[-20:] if b.get("volume")]
    closes = [float(b["close"]) for b in bars]
    moves = tuple(after / before - 1 for before, after in pairwise(closes) if before > 0)
    return replace(
        market,
        adv={**market.adv, **({symbol: sum(volumes) / len(volumes)} if volumes else {})},
        daily_returns={**market.daily_returns, **({symbol: moves} if len(moves) >= 20 else {})},
    )


def rehearse(
    rt: ExecutionRuntime,
    intent: StrategyIntentEvent,
    book: PortfolioSnapshot,
    market: MarketSnapshot,
    limits: RiskLimitsSettings,
    now: datetime,
) -> dict[str, Any]:
    """The engine's answer rule by rule, the order's size and worth, and each standing limit before and after it.
    ``halted``: nothing goes out at all, whatever the engine says. Without a fresh price the engine leaves out the rules
    that need one, so those are asked of the last price there was: a size is never vouched for unasked (R5f-06)."""

    def ask(of: MarketSnapshot) -> RiskDecision:
        return rt.service.engine.evaluate(intent, book, of, rt.gate.mode, now, rt.service.history(), alone=True)

    said = ask(market)
    rules = list(said.event.rule_results)
    fresh = replace(market, quotes={s: replace(q, ts=now) for s, q in market.quotes.items()})
    rules += [r for r in ask(fresh).event.rule_results if r.rule not in {x.rule for x in rules}]
    sizing = said.sizing
    out: dict[str, Any] = {
        "decision": said.decision.value,
        "halted": rt.kill_switch.state().engaged,
        "rules": [r.model_dump(mode="json") for r in rules],
        "order": None,
        "could_lose": None,
        "room": [],
    }
    if sizing is None:
        return out
    loss, how = worst_case(sizing, intent.symbol, market)
    before, after = in_use(book, market, limits), in_use(_with(book, intent, sizing), market, limits)
    return {
        **out,
        "order": {
            "symbol": intent.symbol,
            "side": intent.side.value,
            "quantity": float(sizing.quantity),
            "price": float(sizing.price),
            "worth": float(sizing.notional),
            "share": float(sizing.notional / book.equity) if book.equity > 0 else None,
        },
        "could_lose": {"amount": loss, "how": how},
        "room": [
            {"rule": rule, "before": value, "after": after.get(rule, (value, limit))[0], "limit": limit}
            for rule, (value, limit) in before.items()
        ],
    }


def _with(book: PortfolioSnapshot, intent: StrategyIntentEvent, sizing: Sizing) -> PortfolioSnapshot:
    """The book as it would be with the order filled at its reference price."""
    held = book.positions.get(intent.symbol)
    traded = sizing.quantity if sizing.side is Side.BUY else -sizing.quantity
    after = Position(
        intent.symbol,
        book.quantity(intent.symbol) + traded,
        sizing.price,
        intent.asset_class,
        held.sector if held is not None else None,
    )
    positions = {**book.positions, intent.symbol: after}
    if after.quantity == 0:
        del positions[intent.symbol]
    return replace(book, positions=positions, cash=book.cash - traded * sizing.price)
