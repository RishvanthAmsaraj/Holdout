"""One broker, and our orders there (SPEC 4.4): asking about them, cancelling them, comparing the books.

- **"No such order" settles an order only if** the broker never said it had it, it was sent more than
  ``ARRIVES_WITHIN`` ago, and this is the account it was sent to. An order the broker had acknowledged and does not
  know now stays open, by name, until an operator writes it off: it may be another account that answers (R4r1-13).
- A cancel is recorded only once the broker confirms it.
- ``reconcile`` books what the broker did since, and lists what differs: orders unknown on either side, and positions.
  What one order's report breaks never stops the next. While routing is halted, whatever it finds open is cancelled.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from quantradar.core.clock import Clock
from quantradar.core.events import FillEvent
from quantradar.core.types import ExecutionMode
from quantradar.execution.booking import OrderBook
from quantradar.execution.orders import OPEN, OrderRecord, S
from quantradar.execution.wire import BrokerAdapter, BrokerUpdate, OrderRef

ARRIVES_WITHIN = timedelta(seconds=60)  # longer than any call takes: what the broker lacks after this never got there
NEVER_SENT = "it was never sent"
ZERO = Decimal(0)


@dataclass
class ReconcileReport:
    broker: str
    updated: list[str] = field(default_factory=list)  # our orders the broker moved on, or filled more of
    missing_at_broker: list[str] = field(default_factory=list)  # ours, open, unknown to the broker
    unknown_to_us: list[str] = field(default_factory=list)  # open at the broker, not placed through the OMS
    unknown_symbols: list[str] = field(default_factory=list)  # what those are for, as far as the broker says
    unreachable: list[str] = field(default_factory=list)  # ours, open, and nobody could say what became of them
    positions: dict[str, str] = field(default_factory=dict)  # what the account holds
    position_drift: dict[str, list[str]] = field(default_factory=dict)  # symbol -> [by our fills, in the account]
    error: str = ""  # why the broker could not be asked at all
    mode: str = ""
    venue: str = ""


def why(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def ref(rec: OrderRecord) -> OrderRef:
    return OrderRef(rec.client_order_id, rec.broker_order_id, rec.symbol)


def looks_ours(client_order_id: str) -> bool:
    """Has it the form of the ids we give (``risk.approved.client_order_id``: a UUID's 32 digits, no dashes)?"""
    c = client_order_id
    return len(c) == 32 and all(x in "0123456789abcdef" for x in c) and c[12] == "4" and c[16] in "89ab"


class BrokerDesk:
    def __init__(
        self,
        book: OrderBook,
        adapter: BrokerAdapter,
        mode: ExecutionMode,
        clock: Clock,
        apply: Callable[[BrokerUpdate], list[FillEvent]],
    ) -> None:
        """``apply`` books a report and tells the listeners (``OMS.apply``)."""
        self.book, self.adapter, self.mode, self.clock, self._apply = book, adapter, mode, clock, apply
        self.name = adapter.name

    def ours(self) -> list[OrderRecord]:
        """Our open orders at this broker, in this mode."""
        return [r for r in self.book.open_orders() if r.broker == self.name and r.mode is self.mode]

    # ------------------------------------------------------------------ one order
    def ask(self, rec: OrderRecord) -> OrderRecord:
        """Ask what became of ``rec``, and book it. Raises when the broker cannot be asked, or cannot say."""
        return self.answered(rec, self.asked_here(rec, self.adapter.refresh))

    def cancel(self, rec: OrderRecord) -> OrderRecord:
        """Ask for a cancel, and book the answer: the order is closed only if the broker says so."""
        return self.answered(rec, self.asked_here(rec, self.adapter.cancel))

    def asked_here(self, rec: OrderRecord, call: Callable[[OrderRef], BrokerUpdate | None]) -> BrokerUpdate | None:
        """What this broker answers about ``rec``. Another venue may well have an order of the same number."""
        if rec.venue not in ("", self.adapter.venue):
            raise LookupError(f"it was sent to {rec.venue}, and this is {self.adapter.venue}")
        return call(ref(rec))

    def answered(self, rec: OrderRecord, update: BrokerUpdate | None) -> OrderRecord:
        """Book an answer about ``rec``; None: the broker says that it has no such order."""
        if update is not None:
            self._apply(update)
        elif rec.broker_order_id is None and not self.may_still_arrive(rec):
            if rec.account not in ("", self.adapter.account()):
                raise LookupError("it was sent to another account than the one these credentials open")
            return self.book.close(rec, S.REJECTED, "it never reached the broker")
        return self.book.current(rec)

    def may_still_arrive(self, rec: OrderRecord) -> bool:
        """Sent moments ago, and the broker has never said it has it."""
        since = datetime.fromisoformat(rec.sent_at or rec.created_at)
        return rec.broker_order_id is None and self.clock.now() - since < ARRIVES_WITHIN

    # ------------------------------------------------------------------ all of them
    def reconcile(self, *, halted: bool = False) -> ReconcileReport:
        report = ReconcileReport(self.name, mode=self.mode.value, venue=self.adapter.venue)
        theirs = {u.client_order_id: u for u in self.adapter.open_orders()}
        ours = self.ours()
        for rec in ours:
            try:
                self._compare(rec, theirs.get(rec.client_order_id), report)
            except Exception as exc:  # nothing is concluded from a broker that does not answer
                about = {"order_id": rec.order_id, "error": why(exc)}
                self.book.records.try_put("order.refresh_error", about)
                report.unreachable.append(rec.order_id)
        known = {r.client_order_id for r in ours}
        for cid in sorted(set(theirs) - known):
            closed = self.book.by_client_id(cid)
            if closed is None:
                report.unknown_to_us.append(cid)
                report.unknown_symbols += [theirs[cid].symbol] if theirs[cid].symbol else []
                continue
            try:  # we closed it: before the broker did, or since the list was made
                now = self.asked_here(closed, self.adapter.refresh)
                if now is not None and now.status in OPEN:
                    self._apply(now)
                    report.updated.append(closed.order_id)
            except Exception as exc:
                self.book.records.try_put("order.refresh_error", {"order_id": closed.order_id, "error": why(exc)})
                report.unreachable.append(closed.order_id)
        if halted:
            self._cancel_what_lives(report)
        self._positions(report)
        return report

    def _compare(self, rec: OrderRecord, listed: BrokerUpdate | None, report: ReconcileReport) -> None:
        if rec.status is S.NEW:  # approved, and not sent: whoever was to do that is gone, or still at it
            if not self.may_still_arrive(rec):
                self.book.close(rec, S.REJECTED, NEVER_SENT)
                report.updated.append(rec.order_id)
            return
        update = listed or self.asked_here(rec, self.adapter.refresh)
        after = self.answered(rec, update)
        if (after.status, after.filled_quantity, after.broker_order_id) != (
            rec.status,
            rec.filled_quantity,
            rec.broker_order_id,
        ):
            report.updated.append(rec.order_id)
        elif update is None:
            report.missing_at_broker.append(rec.order_id)

    def _cancel_what_lives(self, report: ReconcileReport) -> None:
        for rec in self.ours():
            if rec.purpose != "flatten" and rec.status is not S.NEW:
                try:
                    self.cancel(rec)
                except Exception as exc:
                    self.book.records.try_put("order.cancel_error", {"order_id": rec.order_id, "error": why(exc)})

    def _positions(self, report: ReconcileReport) -> None:
        held = self.adapter.positions()  # after our fills are booked
        report.positions = {s: str(q) for s, q in sorted(held.items())}
        book = self.book.holdings(self.mode, self.name)
        report.position_drift = {
            s: [str(book.get(s, ZERO)), str(held.get(s, ZERO))]
            for s in sorted({*book, *held})
            if book.get(s, ZERO) != held.get(s, ZERO)
        }
