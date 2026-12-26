"""The order path, and the only one (SPEC 4.4): intent -> risk engine -> (human approval) -> gate -> OMS.

``submit_intent`` evaluates an intent synchronously with the risk engine inside one write transaction on the order
store. In that transaction it reads the stored ``RiskHistory`` and the orders on their way, which count toward every
limit, and stores what it decides: the next history, the approved order and the record of both. So rate limits,
lockouts, duplicates and exposure hold across processes, and an order counts from the moment it is approved, whatever
becomes of the process that approved it (R4r1-05). Then:

- APPROVE: hands the ``ApprovedOrder`` to the OMS (which checks the capability and the gate);
- REQUIRE_CONFIRMATION: files a pending approval with its ``ContextBundle``;
- REJECT: nothing is ordered. If the drawdown breaker tripped, the kill switch engages. If the daily loss limit did,
  the entries that still rest are cancelled.

``approve`` re-evaluates on a fresh snapshot before anything is ordered: the approval satisfies the soft rules
the operator was shown, for the order they were shown. Hard rules still bind, and an order that grew, whose price
moved or that trips another soft rule by then goes back for a new approval. An approval that cannot become an order
here (LIVE without its confirmation, a halt) is refused before it is used up.

The service is also the kill switch's ``Halter`` (``execution.halting``), and closes positions for an operator.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from quantradar.core.audit import AuditVault
from quantradar.core.events import OrderEvent, StrategyIntentEvent
from quantradar.core.types import AssetClass, Decision, Origin, Side
from quantradar.execution.closing import Closer, Snapshots, on_their_way
from quantradar.execution.halting import HALT_WAIT_S, Halting
from quantradar.execution.hitl import APPROVED_BUT, Approval, ApprovalBook, ApprovalError
from quantradar.execution.killswitch import HaltReport, KillSwitch, KillSwitchError, Place
from quantradar.execution.modes import broker_for
from quantradar.execution.oms import OMS
from quantradar.execution.orders import OrderRecord
from quantradar.execution.records import Records, later
from quantradar.execution.risk import (
    Attempt,
    Confirmation,
    MarketSnapshot,
    PortfolioSnapshot,
    RiskDecision,
    RiskEngine,
    RiskHistory,
    client_order_id,
)
from quantradar.execution.risk.snapshots import session_day
from quantradar.execution.store import ExecutionStore
from quantradar.execution.symbols import known_as, plain

HOLD_EVERY_S = 60.0


@dataclass(frozen=True)
class Outcome:
    decision: RiskDecision
    order: OrderEvent | None = None
    approval_id: str | None = None


# ---------------------------------------------------------------------- risk history persistence
def history_to_json(h: RiskHistory) -> str:
    return json.dumps(
        {
            "attempts": [
                [a.at.isoformat(), a.origin.value, a.intent_id, a.intent_hash, a.who, a.out] for a in h.attempts
            ],
            "rejects": dict(h.consecutive_rejects),
            "lockouts": {who: t.isoformat() for who, t in h.lockout_until.items()},
            "reduce_only": h.reduce_only_session.isoformat() if h.reduce_only_session else None,
        }
    )


def history_from_json(text: str) -> RiskHistory:
    d = json.loads(text)
    return RiskHistory(
        attempts=tuple(Attempt(datetime.fromisoformat(a[0]), Origin(a[1]), *a[2:]) for a in d["attempts"]),
        consecutive_rejects={who: int(n) for who, n in d["rejects"].items()},
        lockout_until={who: datetime.fromisoformat(t) for who, t in d["lockouts"].items()},
        reduce_only_session=date.fromisoformat(d["reduce_only"]) if d["reduce_only"] else None,
    )


class ExecutionService:
    def __init__(
        self,
        engine: RiskEngine,
        oms: OMS,
        approvals: ApprovalBook,
        kill_switch: KillSwitch,
        store: ExecutionStore,
        *,
        audit: Records | AuditVault | Path | None = None,
        flatten_on_halt: bool = False,
        snapshots: Snapshots | None = None,
    ) -> None:
        """``snapshots``: for closing positions: the latest portfolio and market, and their time."""
        self.engine = engine
        self.oms = oms
        self.approvals = approvals
        self.kill_switch = kill_switch
        self.store = store
        self.records = Records.over(store, audit, oms.clock)
        self.flatten_on_halt = flatten_on_halt
        self.mode = oms.gate.mode
        self.closer = Closer(engine, oms, snapshots)
        self.halting = Halting(oms, self.closer)
        self._held_at = -HOLD_EVERY_S

    # ------------------------------------------------------------------ what evaluations read and leave
    def history(self) -> RiskHistory:
        with self.store.read() as conn:
            return self._load(conn)

    def last_fill(self) -> int:
        """The last fill booked in this mode: read it before the positions, and give both to the same snapshot
        (``PortfolioSnapshot.fills``)."""
        with self.store.read() as conn:
            return self.oms.book.last_fill(conn, self.mode)

    def _with_orders(self, conn: sqlite3.Connection, portfolio: PortfolioSnapshot, own: str = "") -> PortfolioSnapshot:
        return replace(
            portfolio,
            working=on_their_way(conn, self.mode, own=own, quote=self.engine.quote),
            last_fill=self.oms.book.last_fill(conn, self.mode),
        )

    def with_orders(self, portfolio: PortfolioSnapshot) -> PortfolioSnapshot:
        """The snapshot as the risk engine is given it: with the orders on their way."""
        with self.store.read() as conn:
            return self._with_orders(conn, portfolio)

    @staticmethod
    def _load(conn: sqlite3.Connection) -> RiskHistory:
        row = conn.execute("SELECT history_json FROM risk_history WHERE id = 1").fetchone()
        return history_from_json(row["history_json"]) if row else RiskHistory()

    @staticmethod
    def _save(conn: sqlite3.Connection, history: RiskHistory, now: datetime) -> None:
        conn.execute(
            """INSERT INTO risk_history (id, history_json, updated_at) VALUES (1, ?, ?) ON CONFLICT(id) DO UPDATE
               SET history_json = excluded.history_json, updated_at = excluded.updated_at""",
            (history_to_json(history), now.isoformat()),
        )

    def _named(self, intent: StrategyIntentEvent) -> StrategyIntentEvent:
        """The intent under its market's one name, its numbers written one way (R4r1-30)."""
        numbers = {k: getattr(intent, k) for k in ("quantity", "target_weight", "limit_price", "stop_price")}
        return intent.model_copy(
            update={
                "symbol": known_as(intent.symbol, intent.asset_class, self.engine.quote),
                **{k: None if x is None else plain(x) for k, x in numbers.items()},
            }
        )

    def _broker(self, asset_class: AssetClass) -> str:
        """Where an order for ``asset_class`` goes."""
        simulated = self.oms.gate.route == "simulated"
        return "simulated" if simulated else broker_for(asset_class, self.oms.gate.settings)

    def _venue(self, asset_class: AssetClass) -> str:
        broker = self._broker(asset_class)
        name = self.oms.gate.settings.execution.ccxt_exchange if broker == "ccxt" else broker
        return name if broker == "simulated" else f"{name} ({self.oms.gate.route})"

    def _evaluate(
        self,
        intent: StrategyIntentEvent,
        portfolio: PortfolioSnapshot,
        market: MarketSnapshot,
        now: datetime,
        *,
        confirmed: Confirmation | None = None,
        approving: tuple[Approval, str] | None = None,
        alone: bool = False,
    ) -> RiskDecision:
        """Load, evaluate and store in one transaction. ``approving``: a pending approval, and who approves it. It is
        used up only together with storing the order it becomes; if the gate would not let that go, neither happens."""
        intent, cid = self._named(intent), client_order_id(intent.intent_id)
        with self.store.write() as conn:
            hist = self._load(conn)
            book = self._with_orders(conn, portfolio, own=cid)
            venue = self._venue(intent.asset_class)
            decision = self.engine.evaluate(
                intent, book, market, self.mode, now, hist, confirmed=confirmed, venue=venue, alone=alone
            )
            self._save(conn, decision.history, now)
            self.records.add(
                conn,
                "risk.evaluation",
                {
                    "intent": intent.model_dump(mode="json"),
                    "decision": decision.event.model_dump(mode="json"),
                    "confirmed": sorted(confirmed.rules) if confirmed is not None else None,
                    "portfolio_equity": str(portfolio.equity),
                },
            )
            order = decision.approved
            if order is not None:
                if approving is not None:
                    pending, operator = approving
                    if reasons := self.oms.gate.check(order).reasons:
                        raise ApprovalError(f"it cannot be ordered here, and still waits: {'; '.join(reasons)}")
                    why = "approved on a fresh snapshot"
                    self.approvals.resolve_in(
                        conn, pending.approval_id, "approved", operator, why, now, order_id=order.order_id
                    )
                self.oms.book.insert(conn, order, self._broker(intent.asset_class))
        self._limits_tripped(decision, portfolio, now)
        return decision

    def _limits_tripped(self, decision: RiskDecision, portfolio: PortfolioSnapshot, now: datetime) -> None:
        if decision.engage_kill_switch and not self.kill_switch.engaged():
            self.engage("drawdown_breaker", "the rolling drawdown limit was breached")
        elif decision.history.reduce_only_session == session_day(now):
            self._cancel_entries(portfolio)
        else:
            self.hold()

    def _cancel_entries(self, portfolio: PortfolioSnapshot) -> None:
        """Reduce-only for the rest of the session: an entry that rests goes too, or it would still fill (R4r1-36)."""
        for rec in self.oms.open_orders():
            if rec.mode is self.mode and rec.purpose == "trade" and self._opens(rec, portfolio):
                self.oms.cancel(rec.order_id, "the daily loss limit tripped: reduce-only for the rest of the session")

    @staticmethod
    def _opens(rec: OrderRecord, portfolio: PortfolioSnapshot) -> bool:
        held = portfolio.quantity(rec.symbol)
        return held >= 0 if rec.side is Side.BUY else held <= 0

    # ------------------------------------------------------------------ the order path
    def submit_intent(
        self,
        intent: StrategyIntentEvent,
        portfolio: PortfolioSnapshot,
        market: MarketSnapshot,
        now: datetime,
        *,
        alone: bool = False,
    ) -> Outcome:
        """``alone``: the order was worked out from what ``portfolio`` holds, so it is refused when another one in its
        symbol is on its way by the time it is stored."""
        decision = self._evaluate(intent, portfolio, market, now, alone=alone)
        if decision.decision is Decision.APPROVE and decision.approved is not None:
            return Outcome(decision, order=self.oms.submit(decision.approved))
        if decision.decision is Decision.REQUIRE_CONFIRMATION:
            waits = self.approvals.request(self._named(intent), decision.event, now)
            return Outcome(decision, approval_id=waits.approval_id)
        self.records.try_flush()
        return Outcome(decision)

    def approve(
        self,
        approval_id: str,
        operator: str,
        portfolio: PortfolioSnapshot,
        market: MarketSnapshot,
        now: datetime,
    ) -> Outcome:
        """Re-evaluate on this fresh snapshot; order only if no hard rule fails now, and only what was shown: an
        order that grew, whose price moved, or that trips a soft rule the operator did not see is filed for a new
        approval (the outcome's ``approval_id``). ``ApprovalError`` when it is not pending any more, and when it could
        not be ordered from here: then it still waits."""
        pending = self.approvals.open_for_decision(approval_id, now)
        if self.kill_switch.engaged():
            raise ApprovalError("it cannot be ordered while the kill switch is engaged, and still waits")
        shown = _shown(pending)
        decision = self._evaluate(
            pending.intent, portfolio, market, now, confirmed=shown, approving=(pending, operator)
        )
        if decision.decision is Decision.APPROVE and decision.approved is not None:
            return Outcome(decision, order=self.oms.submit(decision.approved))
        if decision.decision is Decision.REQUIRE_CONFIRMATION:
            changed = [r for r in decision.failed if not shown.covers(r)]
            new = "; ".join(f"{r.rule}: {r.message or r.value}" for r in changed)
            why = f"{APPROVED_BUT}changed since it was shown: {new}"
            self.approvals.resolve(approval_id, "rejected", operator, why, now)
            again = self.approvals.request(pending.intent, decision.event, now)
            return Outcome(decision, approval_id=again.approval_id)
        failed = "; ".join(f"{r.rule}: {r.message or r.value}" for r in decision.failed if r.hard)
        self.approvals.resolve(
            approval_id,
            "rejected",
            operator,
            f"{APPROVED_BUT}hard rules fail on the fresh snapshot: {failed}",
            now,
            details={"decision_id": decision.event.event_id},
        )
        return Outcome(decision)

    def reject(self, approval_id: str, operator: str, reason: str, now: datetime) -> None:
        self.approvals.open_for_decision(approval_id, now)
        said = reason.removeprefix(APPROVED_BUT) or "rejected by the operator"
        self.approvals.resolve(approval_id, "rejected", operator, said, now)

    # ------------------------------------------------------------------ halting and closing
    def stop(self, reason: str, *, flatten: bool) -> list[Place]:
        """The kill switch's ``Halter``."""
        return self.halting.stop(reason, flatten=flatten)

    def engage(self, actor: str, reason: str) -> HaltReport:
        """Engage the kill switch with this service as its halter, flattening if that is configured."""
        return self.kill_switch.engage(actor, reason, halter=self, flatten=self.flatten_on_halt, mode=self.mode.value)

    def hold(self) -> list[Place]:
        """While routing is halted and flattening is configured: close what this process can and nothing closes yet. A
        halt engaged elsewhere may not have been able to: in LIVE only a confirmed process can (R4r1-21). For whoever
        trades to call at every step; the order path does. It tries at most every ``HOLD_EVERY_S``."""
        if not self.flatten_on_halt or not self.kill_switch.engaged():
            return []
        if time.monotonic() - self._held_at < HOLD_EVERY_S or not self.oms.book.holdings(self.mode):
            return []
        self._held_at = time.monotonic()
        return self.close_positions("kill switch: positions left open by a halt", by="kill_switch")

    def close_positions(self, reason: str, *, only: Collection[str] | None = None, by: str = "operator") -> list[Place]:
        """Close the positions of this mode, or those named in ``only``, with reduce-only market orders, also while
        routing is halted. Each ``Place`` says what is on its way out and what is left, and why."""
        until, out, simulated = time.monotonic() + HALT_WAIT_S, [], self.oms.gate.route == "simulated"
        brokers = ["simulated"] if simulated else [b for m, b in self.oms.places() if m is self.mode]
        if not brokers:
            return [Place(self.mode.value, "no broker", problems=["there are no credentials for one"])]
        for broker in brokers:
            place = Place(self.mode.value, broker)
            try:
                with later():
                    desk = None if simulated else self.oms.desk(self.mode, broker)
                    place.venue = "" if desk is None else desk.adapter.venue
                    self.closer.close_out(desk, place, reason, until=until, only=only, by=by)
            except Exception as exc:
                place.problems.append(f"{type(exc).__name__}: {exc}"[:300])
            out.append(place)
        named = ("closing", "waiting", "left", "problems")
        said = [{"broker": p.name, **{k: getattr(p, k) for k in named}} for p in out]
        self.records.try_put("positions.close", {"by": by, "reason": reason, "only": only and sorted(only), "at": said})
        self.records.try_flush()
        return out


def _shown(pending: Approval) -> Confirmation:
    """What the operator saw when they approved: the soft rules in the bundle, how far each was broken, and the order,
    sized and priced."""
    bundle = pending.bundle
    assert bundle is not None  # ``ApprovalBook.request`` files nothing without one
    return Confirmation(
        {r.rule: r.value for r in bundle.tripped_rules if not r.hard},
        Side(bundle.proposed_order["side"]),
        Decimal(bundle.proposed_order["quantity"]),
        Decimal(bundle.proposed_order["reference_price"]),
    )


__all__ = [
    "ApprovalError",
    "ExecutionService",
    "KillSwitchError",
    "Outcome",
    "Snapshots",
    "history_from_json",
    "history_to_json",
]
