"""The order management system (SPEC 4.4): the only holder of broker adapters.

- ``submit(ApprovedOrder)`` is the only way an order reaches a broker. It verifies the capability's HMAC
  (``ForgedOrderError`` otherwise), is idempotent on ``client_order_id`` (submitting the same intent again
  returns the existing order and routes nothing), asks the execution-mode gate, and routes to the broker of
  the allowed route: the simulated broker in BACKTEST and SHADOW, a paper account in PAPER, live in LIVE.
- **Two steps to a broker.** An approved order is in the store already (NEW: the evaluation put it there). Whoever
  moves it to SUBMITTED may send it, and nobody else can. Then the last look, with nothing after it that can wait:
  it is not cancelled meanwhile, routing is not halted, and in LIVE its approval is fresh (R4r1-04).
- **A failed call is not a refusal.** When sending fails, the broker is asked for the order by our id. The order is
  rejected only if the broker refused it and does not have it; when nobody knows, it stays open, counts toward
  every limit, and ``reconcile`` settles it.
- Nothing is ordered that cannot be recorded: the records before an order are in the audit vault when it is sent.
  A kill-switch close does not wait for that.
- ``on_bar`` lets the simulated broker fill. What rests there is the store's to say, so an order sent or cancelled
  by another process counts, and a cancelled one never fills.
- ``desk(mode, broker)`` is one broker and our orders there (``execution.desk``): cancelling, reconciling and halting
  go through it. In PAPER and LIVE every broker is asked that has credentials or was ever used, also when the store
  knows of no open order (R4r1-08): it may be wrong.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path

from quantradar.core.audit import AuditVault
from quantradar.core.clock import Clock, SystemClock
from quantradar.core.events import FillEvent, OrderEvent
from quantradar.core.types import AssetClass, ExecutionMode
from quantradar.execution.booking import OrderBook
from quantradar.execution.brokers.alpaca import AlpacaBroker
from quantradar.execution.brokers.ccxt import CCXTBroker
from quantradar.execution.brokers.ibkr import IBKRBroker
from quantradar.execution.brokers.simulated import SimulatedPaperBroker
from quantradar.execution.desk import ARRIVES_WITHIN, NEVER_SENT, BrokerDesk, ReconcileReport, ref, why
from quantradar.execution.modes import LIVE_CREDENTIALS, PAPER_CREDENTIALS, ROUTES, ExecutionModeGate, Route
from quantradar.execution.orders import OPEN, IllegalTransition, OrderRecord, S
from quantradar.execution.records import RecordError, Records
from quantradar.execution.risk import ApprovedOrder, ForgedOrderError, verify
from quantradar.execution.snapshots import Account
from quantradar.execution.store import ExecutionStore
from quantradar.execution.wire import BrokerAdapter, BrokerOrder, BrokerRejected, BrokerUpdate
from quantradar.quant.backtest.costs import CostModel

__all__ = ["ARRIVES_WITHIN", "OMS", "AdapterLike", "FillListener", "ReconcileReport"]

FillListener = Callable[[FillEvent, OrderRecord], None]
AdapterLike = BrokerAdapter  # for callers that inject adapters (tests, wiring) without importing the brokers


class OMS:
    def __init__(
        self,
        store: ExecutionStore,
        gate: ExecutionModeGate,
        *,
        audit: Records | AuditVault | Path | None = None,
        clock: Clock | None = None,
        costs: CostModel | None = None,
        adapters: Mapping[str, BrokerAdapter] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.store = store
        self.gate = gate
        self.clock = clock or SystemClock()
        self.records = Records.over(store, audit, self.clock)
        self.book = OrderBook(store, self.records, self.clock, quote=gate.settings.execution.ccxt_quote)
        self.costs = costs if costs is not None else CostModel()
        self._adapters: dict[str, BrokerAdapter] = dict(adapters or {})
        self._env = env
        self._listeners: list[FillListener] = []

    # ------------------------------------------------------------------ adapters
    @property
    def env(self) -> Mapping[str, str]:
        return os.environ if self._env is None else self._env

    def _adapter(self, route: Route, broker: str) -> BrokerAdapter:
        key = "simulated" if route == "simulated" else f"{route}:{broker}"
        found = self._adapters.get(key)
        if found is None:  # two threads may both build one: the first stays
            found = self._adapters.setdefault(key, self._build(route, broker))
        return found

    def _build(self, route: Route, broker: str) -> BrokerAdapter:
        """The adapter for ``route``. Orders reach one only through the gate; asking about orders that were sent, and
        cancelling them, needs no more than the credentials, also for LIVE ones and in whatever mode."""
        if route == "simulated":
            return SimulatedPaperBroker(self.costs)
        creds = [self.env.get(n) for n in _credentials(route, broker)]
        live, ex = route == "live", self.gate.settings.execution
        if broker == "alpaca":
            return AlpacaBroker(live=live, api_key=creds[0], secret_key=creds[1], account_id=ex.live_account_id)
        if broker == "ccxt":
            password = self.env.get("CCXT_LIVE_PASSWORD" if live else "CCXT_SANDBOX_PASSWORD")
            return CCXTBroker(
                ex.ccxt_exchange,
                live=live,
                api_key=creds[0],
                secret=creds[1],
                password=password,
                quote=ex.ccxt_quote,
                account=ex.ccxt_account,
            )
        return IBKRBroker(live=live)

    def accounts(self) -> dict[str, Account]:
        """What each broker of this mode that can be asked says our account there is worth and holds."""
        out = {}
        for mode, broker in self.places():
            if mode is self.gate.mode:
                adapter = self._adapter(ROUTES[mode], broker)
                kind = AssetClass.CRYPTO if broker == "ccxt" else AssetClass.EQUITY
                name = f"{adapter.venue} {adapter.account()}".strip()
                out[broker] = Account(kind, adapter.balance(), adapter.positions(), name)
        return out

    def desk(self, mode: ExecutionMode, broker: str) -> BrokerDesk:
        """One real broker, and our orders there. Builds its adapter: it may log in, and it may fail."""
        return BrokerDesk(self.book, self._adapter(ROUTES[mode], broker), mode, self.clock, self.apply)

    def can_ask(self, mode: ExecutionMode, broker: str) -> bool:
        """Is there an adapter for it, or are its credentials here?"""
        names = _credentials(ROUTES[mode], broker)
        built = f"{ROUTES[mode]}:{broker}" in self._adapters
        return built or (bool(names) and all(self.env.get(n) for n in names))

    def places(self) -> list[tuple[ExecutionMode, str]]:
        """Every real broker that orders of ours may rest at: in this mode, those with credentials and those that the
        store has ever used; in another one, those it has used that can be asked or that hold open orders."""
        mode, found = self.gate.mode, set()
        with contextlib.suppress(sqlite3.Error):  # a store that cannot be read stops nobody from asking the others
            found = {(m, b) for m, b in self.book.places() if m is mode or self.can_ask(m, b)}
            found |= {(r.mode, r.broker) for r in self.open_orders() if r.broker != "simulated"}
        if self.gate.route != "simulated":
            equity = self.gate.settings.execution.equity_broker
            found |= {(mode, b) for b in (equity, "ccxt") if self.can_ask(mode, b)}
        return sorted(found)

    @property
    def simulated(self) -> SimulatedPaperBroker | None:
        a = self._adapters.get("simulated")
        return a if isinstance(a, SimulatedPaperBroker) else None

    # ------------------------------------------------------------------ queries
    def get(self, order_id: str) -> OrderRecord | None:
        return self.book.get(order_id)

    def open_orders(self) -> list[OrderRecord]:
        return self.book.open_orders()

    def ask(self, order_id: str) -> OrderRecord | None:
        """Our order as its broker says it stands, booked. Raises when the broker cannot be asked, or cannot say."""
        rec = self.get(order_id)
        if rec is None or rec.status not in OPEN or rec.broker == "simulated":
            return rec
        return self.desk(rec.mode, rec.broker).ask(rec)

    def on_fill(self, listener: FillListener) -> Callable[[], None]:
        """Call ``listener`` for every fill booked from now on, until the function returned is called."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    # ------------------------------------------------------------------ submit
    def submit(self, order: ApprovedOrder) -> OrderEvent:
        if not verify(order):
            about = {k: getattr(order, k, None) for k in ("client_order_id", "intent_id")}
            self.records.put("order.forged", about)
            self.records.try_flush()
            raise ForgedOrderError("refused: the order was not minted by the risk engine, or changed since")
        rec = self.book.by_client_id(order.client_order_id)
        if rec is not None and (rec.order_id != order.order_id or rec.status is not S.NEW):
            return rec.event(self.clock.now())  # the same intent again: nothing is routed twice
        decision = self.gate.check(order)
        if rec is None:  # evaluated without the service, which stores what it approves
            with self.store.write() as conn:
                self.book.insert(conn, order, decision.broker)
            rec = self.book.by_client_id(order.client_order_id)
            assert rec is not None
        if not decision.allowed:
            return self._refuse(rec, "; ".join(decision.reasons))
        try:
            adapter = self._adapter(decision.route, decision.broker)
            sent_to = (adapter.venue, adapter.account())
        except Exception as exc:  # nothing was sent
            return self._refuse(rec, f"no broker: {why(exc)}")
        closing = order.purpose == "flatten"
        try:
            if not closing:
                self.records.flush()
        except RecordError as exc:
            return self._refuse(rec, f"it cannot be recorded in the audit vault: {exc}")
        try:
            rec = self.book.move(rec, S.SUBMITTED, sent_to=sent_to)
        except IllegalTransition:  # cancelled, or sent by another, since it was stored
            return self.book.current(rec).event(self.clock.now())
        if held := self._last_look(order, rec):
            return self._refuse(rec, held)
        update: BrokerUpdate | None = None
        try:
            update = self._send(rec, adapter)
            if update is not None:
                self.apply(update)
        finally:  # whatever the store or a fill listener makes of it
            if not closing and self.gate.kill_switch.engaged():
                self._take_back(rec, update)
            self.records.try_flush()
        return self.book.current(rec).event(self.clock.now())

    def _refuse(self, rec: OrderRecord, reason: str) -> OrderEvent:
        """Close an order that did not leave."""
        closed = self.book.close(rec, S.REJECTED, reason)
        self.records.try_flush()
        return closed.event(self.clock.now())

    def _last_look(self, order: ApprovedOrder, rec: OrderRecord) -> str:
        """Why an order may not leave after all. It is asked directly before the call that sends it."""
        now = self.book.current(rec).status
        if now is not S.SUBMITTED:
            return f"it was {now.value} before it was sent"
        if order.purpose != "flatten" and self.gate.kill_switch.engaged():
            return "the kill switch engaged before it was sent"
        return self.gate.too_late(order)

    def _send(self, rec: OrderRecord, adapter: BrokerAdapter) -> BrokerUpdate | None:
        try:
            return adapter.submit(_sent(rec))
        except Exception as exc:
            return self._after_a_failed_send(rec, adapter, exc)

    def _after_a_failed_send(self, rec: OrderRecord, adapter: BrokerAdapter, exc: Exception) -> BrokerUpdate | None:
        """The call failed; the order may be there all the same (the answer was lost, or a retry was refused as a
        duplicate). Ask the broker by our id: its report when it has the order; None once the store says what is
        known otherwise."""
        about = {"order_id": rec.order_id, "client_order_id": rec.client_order_id, "error": why(exc)}
        try:
            found = adapter.refresh(ref(rec))
        except Exception as asked:
            self.book.outcome_unknown(rec, why(exc), asking=why(asked))
            return None
        if found is not None:
            self.records.try_put("order.sent_despite_error", {**about, "status": found.status.value})
            return found
        if isinstance(exc, BrokerRejected):
            self.book.close(rec, S.REJECTED, f"broker error: {why(exc)}")
        else:  # not there yet: it may still arrive
            self.book.outcome_unknown(rec, why(exc), asking="the broker does not have it (yet)")
        return None

    def _take_back(self, rec: OrderRecord, update: BrokerUpdate | None) -> None:
        """Routing was halted while an order was being sent. It is cancelled by what the broker says of it: the store
        may have given it up meanwhile (R4r1-15)."""
        if update is not None and update.status not in OPEN:
            return
        now = self.book.current(rec)
        if update is None and now.status not in OPEN:
            return
        try:
            self.desk(rec.mode, rec.broker).cancel(now)
        except Exception as exc:
            self.records.try_put("order.cancel_error", {"order_id": rec.order_id, "error": why(exc)})

    def apply(self, update: BrokerUpdate) -> list[FillEvent]:
        """Book a broker's report (``OrderBook.apply``) and tell the listeners of its fills. One that fails does not
        keep the others from hearing; the first error is raised once all have."""
        events = self.book.apply(update)
        self.records.try_flush()
        errors: list[Exception] = []
        for fill in events:
            rec = self.book.get(fill.order_id)
            assert rec is not None
            for listener in list(self._listeners):
                try:
                    listener(fill, rec)
                except Exception as exc:
                    errors.append(exc)
        if errors:
            raise errors[0]
        return events

    # ------------------------------------------------------------------ cancel, bars, reconcile
    def cancel(self, order_id: str, reason: str) -> OrderRecord | None:
        """Cancel an open order. One that a real broker holds is marked cancelled only when the broker confirms. If it
        cannot be asked, or does not know an order it once had, the order stays open: the caller sees it was not
        cancelled. A NEW order (never sent) and a simulated one are cancelled here. The adapter is built if needed
        (after a restart), since cancelling only ever reduces risk."""
        rec = self.get(order_id)
        if rec is None or rec.status not in OPEN:
            return rec
        if rec.broker == "simulated" or rec.status is S.NEW:
            rec = self.cancel_here(rec, reason)
        else:
            try:
                rec = self.desk(rec.mode, rec.broker).cancel(rec)
            except Exception as exc:
                self.records.try_put("order.cancel_error", {"order_id": order_id, "error": why(exc)})
                rec = self.book.current(rec)  # still open at the broker as far as anyone knows
        self.records.try_flush()
        return rec

    def cancel_here(self, rec: OrderRecord, reason: str) -> OrderRecord:
        """An order that no real broker has."""
        if self.simulated is not None:
            self.simulated.cancel(ref(rec))
        return self.book.close(rec, S.CANCELED, reason)

    def write_off(self, order_id: str, operator: str, reason: str) -> OrderRecord:
        """Close an order that its broker once had and does not know any more, because an operator says it is gone (a
        reset paper account, an exchange that forgets old orders). ``ValueError`` when the broker has it, or cannot be
        asked. If a broker reports it again, it is open again."""
        rec = self.get(order_id)
        if rec is None or rec.status not in OPEN:
            raise ValueError(f"no open order {order_id}")
        if not operator.strip() or not reason.strip():
            raise ValueError("writing an order off needs an operator and a reason")
        if rec.broker != "simulated" and rec.status is not S.NEW:
            try:
                rec = self.desk(rec.mode, rec.broker).ask(rec)
                there = {u.client_order_id for u in self.desk(rec.mode, rec.broker).adapter.open_orders()}
            except Exception as exc:
                raise ValueError(f"its broker cannot be asked: {why(exc)}") from exc
            if rec.status not in OPEN:
                return rec
            if rec.client_order_id in there or self.desk(rec.mode, rec.broker).adapter.refresh(ref(rec)) is not None:
                raise ValueError("its broker has it: cancel it")
        closed = self.book.close(rec, S.CANCELED, f"written off by {operator.strip()}: {reason.strip()}")
        self.records.try_flush()
        return closed

    def on_bar(
        self, symbol: str, ts: datetime, o: float, h: float, low: float, sigma: float, adv: float
    ) -> list[FillEvent]:
        """Let the simulated broker fill the orders resting on ``symbol`` with this bar (nothing in PAPER and LIVE)."""
        if self.gate.route != "simulated":
            return []
        with self.store.read() as conn:  # SUBMITTED: its process died before it heard the simulated answer
            rows = conn.execute(
                """SELECT * FROM orders WHERE broker = 'simulated' AND mode = ? AND symbol = ? AND status IN (?, ?)
                   ORDER BY created_at, rowid""",
                (self.gate.mode.value, symbol, S.ACCEPTED.value, S.SUBMITTED.value),
            ).fetchall()
        if not rows:
            return []
        sim = self._adapter("simulated", "simulated")
        assert isinstance(sim, SimulatedPaperBroker)
        sim.hold(symbol, [_sent(OrderRecord.from_row(r)) for r in rows])
        out: list[FillEvent] = []
        for update in sim.on_bar(symbol, ts, o, h, low, sigma, adv):
            out += self.apply(update)
        return out

    def reconcile(self) -> list[ReconcileReport]:
        """Compare our open orders and positions with the brokers', applying whatever a broker moved on, or filled more
        of, since; one report per broker (``places``). An order that was never sent, or never got there, is rejected
        here once it is too old to still arrive. The simulated broker has nothing of its own to compare."""
        for rec in self.open_orders():
            waited = self.clock.now() - datetime.fromisoformat(rec.created_at)
            if rec.broker == "simulated" and rec.status is S.NEW and waited >= ARRIVES_WITHIN:
                self.book.close(rec, S.REJECTED, NEVER_SENT)
        reports, halted = [], self.gate.kill_switch.engaged()
        for mode, broker in self.places():
            try:
                report = self.desk(mode, broker).reconcile(halted=halted)
            except Exception as exc:
                report = ReconcileReport(broker, error=why(exc), mode=mode.value)
            self.records.try_put("oms.reconcile", report.__dict__)
            reports.append(report)
        self.records.try_flush()
        return reports


def _credentials(route: Route, broker: str) -> tuple[str, ...]:
    return (LIVE_CREDENTIALS if route == "live" else PAPER_CREDENTIALS).get(broker, ())


def _sent(rec: OrderRecord) -> BrokerOrder:
    return BrokerOrder(
        rec.client_order_id,
        rec.symbol,
        rec.asset_class,
        rec.side,
        rec.quantity,
        rec.order_type,
        rec.limit_price,
        rec.stop_price,
        rec.tif,
        rec.reference_price,
    )
