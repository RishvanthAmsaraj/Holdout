"""The deterministic risk engine (SPEC 4.4): every order passes here, synchronously, before the OMS.

``RiskEngine.evaluate(intent, portfolio, market, mode, now, history)`` is a pure function: no I/O, no
network, no LLM, no clock of its own and no hidden state. The same arguments give the same decision, ids
included (they are derived from the inputs). It returns a ``RiskDecision``:

- **REJECT** if any hard rule fails (the order never exists),
- **REQUIRE_CONFIRMATION** if only soft rules fail (a human sees the ``ContextBundle``; approving re-runs
  this on a fresh snapshot with a ``Confirmation``: the soft rules they were shown are satisfied, for the order
  they were shown and as far as they were broken then; a hard rule never is, and a soft one that trips since, or is
  broken further, asks again),
- **APPROVE** otherwise, with an ``ApprovedOrder``: the capability the OMS requires.

Limits hold for what the book can still become: positions, plus the orders on their way
(``PortfolioSnapshot.working``), plus this order. How often an origin may ask (rates, lockouts, duplicates) is
decided once, when it asks: a human approving that same intent later is not another request.

The decision carries the next ``RiskHistory`` (rate limits, consecutive rejects and lockouts, duplicates,
the session's reduce-only flag) and whether the drawdown breaker asks for the kill switch.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from quantradar.core.config import RiskLimitsSettings
from quantradar.core.events import ContextBundle, RiskDecisionEvent, RuleResult, StrategyIntentEvent
from quantradar.core.types import Decision, ExecutionMode, Side
from quantradar.execution.risk import rules
from quantradar.execution.risk.approved import ApprovedOrder, _mint, client_order_id, limits_hash
from quantradar.execution.risk.snapshots import (
    Attempt,
    MarketSnapshot,
    PortfolioSnapshot,
    RiskHistory,
    session_day,
    who,
)

WORST_CASE_ATR_MULT = 3.0
FALLBACK_MOVE = 0.10  # without ATR or return history, assume a 10% move against the position
HISTORY_KEEP = timedelta(days=2)


@dataclass(frozen=True)
class Confirmation:
    """What a human approved: the soft rules they were shown, each with how far it was broken (None: that was not
    known), and the order as they saw it."""

    rules: Mapping[str, float | None]
    side: Side
    quantity: Decimal
    price: Decimal  # the reference price it was sized and checked at

    def covers(self, r: RuleResult) -> bool:
        """Was this what they accepted? A rule broken by more than it was then (5% aside) was not, nor one whose
        measure was not known then and is now, or the other way round."""
        if r.hard or r.rule == "as_shown" or r.rule not in self.rules:
            return False
        then = self.rules[r.rule]
        if r.value is None or then is None:
            return r.value is then
        return r.value <= then * (1 + float(rules.SHOWN_TOLERANCE))


@dataclass(frozen=True)
class RiskDecision:
    event: RiskDecisionEvent
    approved: ApprovedOrder | None
    history: RiskHistory
    engage_kill_switch: bool = False
    sizing: rules.Sizing | None = None

    @property
    def decision(self) -> Decision:
        return self.event.decision

    @property
    def failed(self) -> list[RuleResult]:
        return [r for r in self.event.rule_results if not r.passed]


def _digest(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:24]


def worst_case(sizing: rules.Sizing | None, symbol: str, market: MarketSnapshot) -> tuple[float, str]:
    """The largest of a k x ATR move and the 99% one-day historical VaR of the largest position this order and
    those on their way can leave, and which it is. A 10% move when neither is known, and then it says so."""
    if sizing is None:
        return 0.0, "the order has no size"
    qty, notional = abs(float(sizing.worst)), abs(float(sizing.worst * sizing.price))
    candidates = []
    atr = market.atr.get(symbol)
    if atr is not None and math.isfinite(atr) and atr > 0:
        candidates.append((WORST_CASE_ATR_MULT * atr * qty, f"{WORST_CASE_ATR_MULT:g} x ATR"))
    rets = [r for r in market.daily_returns.get(symbol, ()) if math.isfinite(r)]
    if len(rets) >= 20:
        ordered = sorted(rets)
        lo, hi = (
            ordered[max(0, math.floor(0.01 * (len(ordered) - 1)))],
            ordered[-1 - max(0, math.floor(0.01 * (len(ordered) - 1)))],
        )
        side_move = -lo if sizing.worst > 0 else hi  # a long loses on the worst down day, a short on the worst up day
        candidates.append((max(side_move, 0.0) * notional, f"the worst day in 100 of the last {len(rets)}"))
    if not candidates:
        return FALLBACK_MOVE * notional, f"a guess: a move of {FALLBACK_MOVE:.0%}, for want of an ATR or past returns"
    return max(candidates)


def worst_case_loss(sizing: rules.Sizing | None, symbol: str, market: MarketSnapshot) -> float:
    return worst_case(sizing, symbol, market)[0]


class RiskEngine:
    def __init__(
        self,
        limits: RiskLimitsSettings,
        *,
        confirm_required: bool = False,
        approval_ttl_s: int = 300,
        quote: str = "USD",
    ) -> None:
        """``quote``: the currency coins are traded against, and all limits count in."""
        self.limits = limits
        self.limits_hash = limits_hash(limits)
        self.quote = quote
        self.confirm_required = confirm_required
        self.approval_ttl = timedelta(seconds=approval_ttl_s)

    def evaluate(
        self,
        intent: StrategyIntentEvent,
        portfolio: PortfolioSnapshot,
        market: MarketSnapshot,
        mode: ExecutionMode,
        now: datetime,
        history: RiskHistory | None = None,
        *,
        confirmed: Confirmation | None = None,
        venue: str = "",
        alone: bool = False,
    ) -> RiskDecision:
        """``venue``: where the order would go, to show whoever has to approve it. ``alone``: refuse it while another
        order in its symbol is on its way."""
        hist = history if history is not None else RiskHistory()
        lim = self.limits
        digest = rules.intent_hash(intent)
        sized = rules.size(intent, portfolio, market)
        sizing = sized if isinstance(sized, rules.Sizing) else None
        results: list[RuleResult] = [
            rules.mode_match(intent, mode),
            rules.positive_equity(sizing, portfolio),
            rules.fresh_portfolio(portfolio),
            rules.fresh_marks(sizing, portfolio, market, now, lim),
            rules.symbol_name(intent, self.quote),
            rules.symbol_lists(intent, lim, self.quote),
            rules.session(intent, market),
            rules.drawdown(sizing, portfolio, lim),
            rules.agent_origin(intent),
            rules.confirm_required(self.confirm_required),
        ]
        if alone:
            results.append(rules.nothing_on_its_way(intent, portfolio))
        if confirmed is None:
            results += rules.rate_and_lockout(intent, sizing, hist, now, lim)
            results.append(rules.duplicate(intent, sizing, digest, hist, now, lim, alone=alone))
        if sizing is None:
            results.append(rules.hard("sizing", False, message=str(sized)))
        else:
            results += [
                rules.shorting(sizing, lim),
                rules.order_notional(sizing, portfolio, lim),
                rules.position_weight(sizing, portfolio, lim),
                *rules.gross_net(sizing, intent.symbol, portfolio, lim),
                *rules.sector_and_crypto(intent, sizing, portfolio, market, lim),
                rules.open_positions(sizing, intent.symbol, portfolio, lim),
                rules.daily_loss(sizing, portfolio, hist, now, lim),
                *rules.price_collar(intent, sizing, portfolio, market, now, lim),
                rules.participation(sizing, intent.symbol, market, lim),
            ]
            if confirmed is not None:
                results.append(rules.as_shown(sizing, confirmed.side, confirmed.quantity, confirmed.price))
        hard_fail = any(not r.passed and r.hard for r in results)
        soft_fail = any(not r.passed and not (confirmed is not None and confirmed.covers(r)) for r in results)
        if hard_fail:
            decision = Decision.REJECT
        elif soft_fail:
            decision = Decision.REQUIRE_CONFIRMATION
        else:
            decision = Decision.APPROVE

        shown = ""
        if confirmed is not None:
            shown = f"{sorted(confirmed.rules)} {confirmed.side.value} {confirmed.quantity} {confirmed.price}"
        decision_id = "rd-" + _digest(intent.intent_id, now.isoformat(), mode.value, shown, digest)
        approved = (
            self._approve(intent, sizing, mode, now, decision_id, "trade") if decision is Decision.APPROVE else None
        )
        bundle = None
        if decision is not Decision.APPROVE:
            bundle = self._bundle(intent, sizing, results, portfolio, market, mode, venue, now)
        event = self._event(intent, now, decision_id, decision, results, bundle, approved)
        breaker = any(r.rule == "drawdown_breaker" and not r.passed for r in results)
        out = sizing is not None and sizing.reduces
        following = self._next(hist, intent, None if confirmed is not None else digest, results, now, out=out)
        return RiskDecision(event, approved, following, breaker, sizing)

    def evaluate_flatten(
        self,
        intent: StrategyIntentEvent,
        portfolio: PortfolioSnapshot,
        market: MarketSnapshot,
        mode: ExecutionMode,
        now: datetime,
        history: RiskHistory | None = None,
    ) -> RiskDecision:
        """A close made while the kill switch engages, or by an operator. Only what keeps it safe is checked: the mode,
        that it can be sized, and that it closes a position and never takes it past flat, whatever orders that could
        not be cancelled still do. Rate limits, collars, sessions and confirmations do not apply: an emergency close
        must not be refused for being urgent."""
        hist = history if history is not None else RiskHistory()
        sized = rules.size(intent, portfolio, market)
        sizing = sized if isinstance(sized, rules.Sizing) else None
        results = [rules.mode_match(intent, mode)]
        if sizing is None:
            results.append(rules.hard("sizing", False, message=str(sized)))
        else:
            message = "" if sizing.reduces else "a kill-switch close only closes a position, never past flat"
            results.append(rules.hard("flatten_only", sizing.reduces, message=message))
        decision = Decision.APPROVE if all(r.passed for r in results) else Decision.REJECT
        decision_id = "rd-" + _digest(intent.intent_id, now.isoformat(), mode.value, "flatten")
        approved = (
            self._approve(intent, sizing, mode, now, decision_id, "flatten") if decision is Decision.APPROVE else None
        )
        bundle = None if approved else self._bundle(intent, sizing, results, portfolio, market, mode, "", now)
        event = self._event(intent, now, decision_id, decision, results, bundle, approved)
        return RiskDecision(event, approved, hist.pruned(now, HISTORY_KEEP), False, sizing)

    def _approve(
        self,
        intent: StrategyIntentEvent,
        sizing: rules.Sizing | None,
        mode: ExecutionMode,
        now: datetime,
        decision_id: str,
        purpose: str,
    ) -> ApprovedOrder | None:
        if sizing is None:
            return None
        return _mint(
            order_id="ord-" + _digest(decision_id),
            client_order_id=client_order_id(intent.intent_id),
            intent_id=intent.intent_id,
            decision_id=decision_id,
            strategy_id=intent.strategy_id,
            strategy_version=intent.strategy_version,
            strategy_params_hash=intent.strategy_params_hash,
            origin=intent.origin,
            symbol=intent.symbol,
            asset_class=intent.asset_class,
            side=sizing.side,
            quantity=sizing.quantity,
            order_type=intent.order_type,
            limit_price=intent.limit_price,
            stop_price=intent.stop_price,
            tif=intent.tif,
            mode=mode,
            approved_at=now,
            reference_price=sizing.price,
            purpose=purpose,
            limits=self.limits_hash,
        )

    @staticmethod
    def _event(
        intent: StrategyIntentEvent,
        now: datetime,
        decision_id: str,
        decision: Decision,
        results: list[RuleResult],
        bundle: ContextBundle | None,
        approved: ApprovedOrder | None,
    ) -> RiskDecisionEvent:
        return RiskDecisionEvent(
            event_id=decision_id,
            ts_event=now,
            ts_ingest=now,
            source="risk",
            causation_id=intent.event_id,
            correlation_id=intent.intent_id,
            intent_id=intent.intent_id,
            decision=decision,
            rule_results=results,
            context_bundle=bundle,
            approved_order_id=approved.order_id if approved else None,
        )

    # ------------------------------------------------------------------ helpers
    def _next(
        self,
        hist: RiskHistory,
        intent: StrategyIntentEvent,
        asked: str | None,
        results: list[RuleResult],
        now: datetime,
        *,
        out: bool,
    ) -> RiskHistory:
        """The history after this evaluation. ``asked``: the intent's hash, or None when a human's approval was
        evaluated: that counts neither as a request of the intent's origin nor, if a hard rule fails by now, as one of
        its rejects. A refusal for asking too often is no reject either: it would start the next lockout (R4r1-22)."""
        lim = self.limits
        attempts = hist.attempts
        rejects = dict(hist.consecutive_rejects)
        lockouts = dict(hist.lockout_until)
        if asked is not None:
            whose = who(intent.origin, intent.strategy_id)
            attempts = (*attempts, Attempt(now, intent.origin, intent.intent_id, asked, whose, out))
            broken = {r.rule for r in results if not r.passed and r.hard}
            in_a_row = rejects.get(whose, 0)
            if not broken:
                in_a_row = 0
            elif "lockout" not in broken and broken - rules.ASKING:
                in_a_row += 1
            if in_a_row >= lim.reject_lockout_after:
                lockouts[whose] = now + timedelta(seconds=lim.reject_lockout_s)
                in_a_row = 0
            rejects[whose] = in_a_row
        reduce_only = hist.reduce_only_session
        loss = next((r for r in results if r.rule == "daily_loss"), None)
        if loss is not None and loss.value is not None and loss.limit is not None and loss.value >= loss.limit:
            reduce_only = session_day(now)
        return replace(
            hist,
            attempts=attempts,
            consecutive_rejects=rejects,
            lockout_until=lockouts,
            reduce_only_session=reduce_only,
        ).pruned(now, HISTORY_KEEP)

    def _bundle(
        self,
        intent: StrategyIntentEvent,
        sizing: rules.Sizing | None,
        results: list[RuleResult],
        portfolio: PortfolioSnapshot,
        market: MarketSnapshot,
        mode: ExecutionMode,
        venue: str,
        now: datetime,
    ) -> ContextBundle:
        """Everything the broker would be told, and where it would go: what is not shown was not approved (R4r1-25)."""

        def text(x: Any) -> str | None:
            return None if x is None else str(x)

        proposed: dict[str, Any] = {
            "intent_id": intent.intent_id,
            "strategy_id": intent.strategy_id,
            "strategy_version": intent.strategy_version,
            "strategy_params_hash": intent.strategy_params_hash,
            "origin": intent.origin.value,
            "mode": mode.value,
            "venue": venue,
            "symbol": intent.symbol,
            "asset_class": intent.asset_class.value,
            "side": (sizing.side if sizing else intent.side).value,
            "quantity": text(sizing.quantity if sizing else intent.quantity),
            "target_weight": text(intent.target_weight),
            "order_type": intent.order_type.value,
            "limit_price": text(intent.limit_price),
            "stop_price": text(intent.stop_price),
            "time_in_force": intent.tif.value,
            "reference_price": text(sizing.price if sizing else None),
            "notional": text(round(sizing.notional, 2)) if sizing else None,
            "hypothesis": intent.hypothesis,
        }
        held = portfolio.positions.get(intent.symbol)
        low, high = portfolio.reach(intent.symbol)
        current: dict[str, float] = {
            "position_qty": float(held.quantity) if held else 0.0,
            "position_qty_low": float(low),  # with the orders on their way
            "position_qty_high": float(high),
        }
        if sizing is not None:
            before = rules.reachable(intent.symbol, None, portfolio)
            current.update(rules.exposure(before, portfolio.equity))
            current.update(rules.by_sector(before, portfolio, market, self.limits))
            current["position_weight"] = (
                float(abs(sizing.current * sizing.price) / portfolio.equity) if portfolio.equity > 0 else 0.0
            )
        loss, basis = worst_case(sizing, intent.symbol, market)
        return ContextBundle(
            proposed_order=proposed,
            tripped_rules=[r for r in results if not r.passed],
            current_exposure={k: round(v, 6) for k, v in current.items()},
            radar_sentiment_summary=[dict(s) for s in market.radar.get(intent.symbol, ())],
            worst_case_loss_estimate=round(loss, 2),
            worst_case_basis=basis,
            regime=market.regime.get(intent.symbol),
            expires_at=now + self.approval_ttl,
        )
