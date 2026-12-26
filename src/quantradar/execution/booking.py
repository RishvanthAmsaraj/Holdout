"""The orders and their fills, as ``execution.db`` keeps them (SPEC 4.4).

- Every order follows the state machine of ``execution.orders``; an illegal transition raises ``IllegalTransition``.
  Each transition and each fill is stored together with its record for the audit vault, in one transaction.
- **Fills are facts.** They are booked whatever the order's status says by then (it filled before the cancel arrived),
  each once, and only when the broker says how much and at what price: until then the order stays open.
- A report that says less than is booked is late, or a contradiction: it changes nothing and is recorded.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import datetime
from decimal import Decimal
from typing import Any

from quantradar.core.clock import Clock
from quantradar.core.events import FillEvent
from quantradar.core.types import AssetClass, ExecutionMode, OrderStatus, Side
from quantradar.execution.orders import (
    OPEN,
    TRANSITIONS,
    UNKNOWN,
    IllegalTransition,
    OrderRecord,
    S,
    check_transition,
    status_after,
)
from quantradar.execution.records import Records
from quantradar.execution.risk import ApprovedOrder
from quantradar.execution.store import ExecutionStore
from quantradar.execution.symbols import known_as
from quantradar.execution.wire import BrokerFill, BrokerUpdate

ZERO = Decimal(0)
_OPEN = tuple(sorted(st.value for st in OPEN))


class OrderBook:
    def __init__(self, store: ExecutionStore, records: Records, clock: Clock, *, quote: str = "USD") -> None:
        self.store, self.records, self.clock, self.quote = store, records, clock, quote

    # ------------------------------------------------------------------ queries
    def _one(self, column: str, value: str) -> OrderRecord | None:
        with self.store.read() as conn:
            row = conn.execute(f"SELECT * FROM orders WHERE {column} = ?", (value,)).fetchone()  # noqa: S608
        return OrderRecord.from_row(row) if row else None

    def get(self, order_id: str) -> OrderRecord | None:
        return self._one("order_id", order_id)

    def by_client_id(self, client_order_id: str) -> OrderRecord | None:
        return self._one("client_order_id", client_order_id)

    def current(self, rec: OrderRecord) -> OrderRecord:
        latest = self.get(rec.order_id)
        assert latest is not None
        return latest

    def open_orders(self) -> list[OrderRecord]:
        with self.store.read() as conn:
            rows = conn.execute(
                "SELECT * FROM orders WHERE status IN (?, ?, ?, ?) ORDER BY created_at, rowid", _OPEN
            ).fetchall()
        return [OrderRecord.from_row(r) for r in rows]

    def places(self) -> set[tuple[ExecutionMode, str]]:
        """Every broker that an order was ever meant for, with the mode it was in; the simulated one aside."""
        with self.store.read() as conn:
            rows = conn.execute("SELECT DISTINCT mode, broker FROM orders WHERE broker != 'simulated'").fetchall()
        return {(ExecutionMode(r["mode"]), str(r["broker"])) for r in rows}

    def holdings(self, mode: ExecutionMode, broker: str | None = None) -> dict[str, Decimal]:
        """The positions that our fills in ``mode`` leave, at ``broker`` alone when it is given."""
        with self.store.read() as conn:
            rows = conn.execute(
                """SELECT f.symbol, f.side, f.quantity, o.asset_class FROM fills f
                   JOIN orders o ON o.order_id = f.order_id WHERE f.mode = ? AND (? IS NULL OR o.broker = ?)""",
                (mode.value, broker, broker),
            ).fetchall()
        out: dict[str, Decimal] = {}
        for r in rows:  # an account holds the coin, whatever it was called when it was bought
            symbol = known_as(r["symbol"], AssetClass(r["asset_class"]), self.quote)
            out[symbol] = out.get(symbol, ZERO) + Decimal(r["quantity"]) * (1 if r["side"] == "buy" else -1)
        return {s: q for s, q in out.items() if q != 0}

    @staticmethod
    def last_fill(conn: sqlite3.Connection, mode: ExecutionMode) -> int:
        """The row of the last fill booked in ``mode`` (0: none): two books with the same one hold the same."""
        return int(
            conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM fills WHERE mode = ?", (mode.value,)).fetchone()[0]
        )

    def filled_since(self, conn: sqlite3.Connection, mode: ExecutionMode, fill: int) -> set[str]:
        """The symbols that something was booked of after the fill ``fill`` (``last_fill``)."""
        rows = conn.execute(
            """SELECT DISTINCT f.symbol, o.asset_class FROM fills f JOIN orders o ON o.order_id = f.order_id
               WHERE f.mode = ? AND f.rowid > ?""",
            (mode.value, fill),
        ).fetchall()
        return {known_as(r["symbol"], AssetClass(r["asset_class"]), self.quote) for r in rows}

    # ------------------------------------------------------------------ orders
    def insert(self, conn: sqlite3.Connection, order: ApprovedOrder, broker: str) -> bool:
        """Store an approved order, on its way from now on, in the transaction that approved it (R4r1-05). False when
        the same intent has an order already: that one stands."""
        if conn.execute("SELECT 1 FROM orders WHERE client_order_id = ?", (order.client_order_id,)).fetchone():
            return False
        now = self.clock.now().isoformat()
        given = {
            "order_id": order.order_id,
            "client_order_id": order.client_order_id,
            "intent_id": order.intent_id,
            "decision_id": order.decision_id,
            "strategy_id": order.strategy_id,
            "strategy_version": order.strategy_version,
            "strategy_params_hash": order.strategy_params_hash,
            "origin": order.origin.value,
            "broker": broker,
            "mode": order.mode.value,
            "symbol": order.symbol,
            "asset_class": order.asset_class.value,
            "side": order.side.value,
            "quantity": str(order.quantity),
            "order_type": order.order_type.value,
            "limit_price": None if order.limit_price is None else str(order.limit_price),
            "stop_price": None if order.stop_price is None else str(order.stop_price),
            "reference_price": str(order.reference_price),
            "tif": order.tif.value,
            "purpose": order.purpose,
            "approved_at": order.approved_at.isoformat(),
            "status": S.NEW.value,
            "created_at": now,
            "updated_at": now,
        }
        conn.execute(
            f"INSERT INTO orders ({', '.join(given)}) VALUES ({', '.join('?' * len(given))})",  # noqa: S608
            tuple(given.values()),
        )
        rec = self._row(conn, order.order_id)
        about = {k: given[k] for k in ("symbol", "side", "quantity", "order_type", "limit_price", "stop_price", "tif")}
        self._moved(conn, rec, None, S.NEW, order.purpose, now, decision_id=order.decision_id, **about)
        return True

    @staticmethod
    def _row(conn: sqlite3.Connection, order_id: str) -> OrderRecord:
        return OrderRecord.from_row(conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone())

    def _moved(
        self,
        conn: sqlite3.Connection,
        rec: OrderRecord,
        before: OrderStatus | None,
        after: OrderStatus,
        reason: str,
        now: str,
        **more: Any,
    ) -> None:
        """Note a transition, and its record."""
        row = conn.execute(
            "INSERT INTO order_transitions (order_id, from_status, to_status, reason, ts) VALUES (?,?,?,?,?)",
            (rec.order_id, None if before is None else before.value, after.value, reason, now),
        ).lastrowid
        legal = before is None or after in TRANSITIONS[before]
        self.records.add(
            conn,
            "order.transition" if legal else "order.corrected",
            {
                "transition": row,
                "order_id": rec.order_id,
                "client_order_id": rec.client_order_id,
                "intent_id": rec.intent_id,
                "from": None if before is None else before.value,
                "to": after.value,
                "reason": reason,
                "broker": rec.broker,
                "mode": rec.mode.value,
                **more,
            },
        )

    def move(
        self, rec: OrderRecord, new: OrderStatus, reason: str = "", *, sent_to: tuple[str, str] | None = None
    ) -> OrderRecord:
        """One legal transition of ours, or ``IllegalTransition``: of several processes that try, one succeeds.
        ``sent_to`` (venue, account) goes with the one to SUBMITTED."""
        now = self.clock.now().isoformat()
        with self.store.write() as conn:
            current = self._row(conn, rec.order_id).status
            check_transition(current, new)
            conn.execute(
                """UPDATE orders SET status = ?, reason = CASE WHEN ? = '' THEN reason ELSE ? END, updated_at = ?
                   WHERE order_id = ?""",
                (new.value, reason, reason, now, rec.order_id),
            )
            more = {}
            if sent_to is not None:
                more = {"venue": sent_to[0], "account": sent_to[1]}
                conn.execute(
                    "UPDATE orders SET venue = ?, account = ?, sent_at = ? WHERE order_id = ?",
                    (*sent_to, now, rec.order_id),
                )
            self._moved(conn, rec, current, new, reason, now, **more)
        return self.current(rec)

    def close(self, rec: OrderRecord, new: OrderStatus, reason: str) -> OrderRecord:
        """Close an order for a reason of ours, unless it has moved on meanwhile."""
        try:
            return self.move(rec, new, reason)
        except IllegalTransition:
            return self.current(rec)

    def outcome_unknown(self, rec: OrderRecord, why: str, **more: Any) -> None:
        """Nobody can say whether an order just sent got through: it stays open."""
        with self.store.write() as conn:
            conn.execute(
                "UPDATE orders SET reason = ?, updated_at = ? WHERE order_id = ? AND status = ?",
                (f"{UNKNOWN}: {why}", self.clock.now().isoformat(), rec.order_id, S.SUBMITTED.value),
            )
            about = {"order_id": rec.order_id, "client_order_id": rec.client_order_id, "error": why}
            self.records.add(conn, "order.outcome_unknown", {**about, **more})

    # ------------------------------------------------------------------ what a broker reports
    def apply(self, update: BrokerUpdate) -> list[FillEvent]:
        """Book a broker's report in one transaction: its fills, then its status.

        A broker that reports fills one by one (the simulated broker) gives them with their own ids. A broker
        that reports cumulative quantities (Alpaca, ccxt) gives none: the fill is the increment over what is
        already booked for the order, at what it paid for that, with an id derived from the cumulative
        quantity, so a report seen twice, or again after a restart, never books a fill twice.

        The simulated broker is no authority of its own: an order the store has closed stays closed."""
        known = self.by_client_id(update.client_order_id)
        if known is None:
            about = {"client_order_id": update.client_order_id, "status": update.status.value}
            self.records.put("order.unknown_update", about)
            return []
        now = self.clock.now()
        with self.store.write() as conn:
            rec = self._row(conn, known.order_id)
            if rec.broker == "simulated" and rec.status not in OPEN:
                return []
            if self._says_less(conn, rec, update):
                return []
            have, total = rec.filled_quantity, update.filled_quantity
            average = update.avg_fill_price if update.avg_fill_price else None  # some brokers say 0 for "not known"
            fills = list(update.fills)
            if not fills and total is not None and total > have and average is not None:
                fills = [self._increment(conn, rec, total, average, update.fees_total, now)]
            unpriced = not fills and total is not None and total > have
            events = [e for f in fills if (e := self._book(conn, rec, rec.side, f)) is not None]
            booked = have + sum((e.quantity for e in events), ZERO)
            events += self._fees(conn, rec, update, average or rec.avg_fill_price, now)
            nothing_said = update.status not in OPEN and (total is None or (update.status is S.FILLED and booked == 0))
            new = status_after(rec.status, update.status, filled=booked > 0, unsettled=unpriced or nothing_said)
            self._settle(conn, rec, update, new, booked, average, now.isoformat())
            said = {"order_id": rec.order_id, "status": update.status.value, "filled": str(total)}
            if unpriced or nothing_said:
                self.records.add(conn, "order.fill_without_price", said)
            if booked > rec.quantity >= have:
                self.records.add(conn, "order.overfilled", {**said, "asked": str(rec.quantity)})
        return events

    def _says_less(self, conn: sqlite3.Connection, rec: OrderRecord, update: BrokerUpdate) -> bool:
        """A report of less than is booked: it is older than one we have, or the broker contradicts itself. Either
        way nothing in it can be used, its average least of all (R4r1-17)."""
        total = update.filled_quantity
        less = total is not None and total < rec.filled_quantity
        undone = rec.status is S.FILLED and update.status is not S.FILLED
        if less or undone:
            said = {"status": update.status.value, "filled": str(total)}
            recorded = {"status": rec.status.value, "filled": str(rec.filled_quantity)}
            about = {"order_id": rec.order_id, "broker": said, "recorded": recorded}
            self.records.add(conn, "order.contradicted", about)
        return less

    @staticmethod
    def _increment(
        conn: sqlite3.Connection,
        rec: OrderRecord,
        total: Decimal,
        average: Decimal,
        fees: Decimal | None,
        now: datetime,
    ) -> BrokerFill:
        """What is new in a cumulative report: all of it cost ``total * average``, less what is booked already."""
        rows = conn.execute(
            "SELECT quantity, price, fees FROM fills WHERE order_id = ? AND side = ?", (rec.order_id, rec.side.value)
        ).fetchall()
        paid = sum((Decimal(r["quantity"]) * Decimal(r["price"]) for r in rows), ZERO)
        quantity = total - rec.filled_quantity
        price = (total * average - paid) / quantity
        if price <= 0:  # the averages are rounded: a small increment over a large fill can come out below zero
            price = average
        fee = ZERO if fees is None else max(fees - sum((Decimal(r["fees"]) for r in rows), ZERO), ZERO)
        return BrokerFill(f"{rec.order_id}:{total}", quantity, price, fee, now)

    def _book(self, conn: sqlite3.Connection, rec: OrderRecord, side: Side, fill: BrokerFill) -> FillEvent | None:
        """One fill, unless it is booked already."""
        inserted = conn.execute(
            """INSERT OR IGNORE INTO fills (fill_id, order_id, symbol, side, quantity, price, fees, ts, mode)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                fill.fill_id,
                rec.order_id,
                rec.symbol,
                side.value,
                str(fill.quantity),
                str(fill.price),
                str(fill.fees),
                fill.ts.isoformat(),
                rec.mode.value,
            ),
        ).rowcount
        if not inserted:
            return None
        event = FillEvent(
            ts_event=fill.ts,
            source=rec.broker,
            correlation_id=rec.intent_id,
            fill_id=fill.fill_id,
            order_id=rec.order_id,
            symbol=rec.symbol,
            side=side,
            quantity=fill.quantity,
            price=fill.price,
            fees=fill.fees,
            liquidity="simulated" if rec.broker == "simulated" else "taker",
        )
        self.records.add(conn, "order.fill", event.model_dump(mode="json"))
        return event

    def _fees(
        self, conn: sqlite3.Connection, rec: OrderRecord, update: BrokerUpdate, price: Decimal | None, now: datetime
    ) -> Iterator[FillEvent]:
        """Fees that were not known with a fill (R4r1-33). Money goes on the last one. A fee taken out of what was
        bought, whenever it is told, is a sale of that much for the fee: the book then holds what the account holds."""
        rows = conn.execute("SELECT rowid, * FROM fills WHERE order_id = ? ORDER BY rowid", (rec.order_id,)).fetchall()
        ours = [r for r in rows if r["side"] == rec.side.value]
        if not ours:
            return
        if update.fees_total is not None:
            more = update.fees_total - sum((Decimal(r["fees"]) for r in ours), ZERO)
            if more > 0:
                last = ours[-1]
                fees = str(Decimal(last["fees"]) + more)
                conn.execute("UPDATE fills SET fees = ? WHERE rowid = ?", (fees, last["rowid"]))
                self.records.add(
                    conn, "order.fee", {"order_id": rec.order_id, "fill_id": last["fill_id"], "fees": fees}
                )
        taken = update.fees_in_kind - sum((Decimal(r["quantity"]) for r in rows if r["side"] != rec.side.value), ZERO)
        if taken > 0 and price is not None:
            other = Side.SELL if rec.side is Side.BUY else Side.BUY
            fee = BrokerFill(f"{rec.order_id}:fee:{update.fees_in_kind}", taken, price, taken * price, now)
            if (event := self._book(conn, rec, other, fee)) is not None:
                yield event

    def _settle(
        self,
        conn: sqlite3.Connection,
        rec: OrderRecord,
        update: BrokerUpdate,
        new: OrderStatus,
        booked: Decimal,
        average: Decimal | None,
        now: str,
    ) -> None:
        reason = update.reason or ("" if rec.reason.startswith(UNKNOWN) else rec.reason)  # it is known now
        conn.execute(
            """UPDATE orders SET status = ?, reason = ?, broker_order_id = COALESCE(?, broker_order_id),
               filled_quantity = ?, avg_fill_price = COALESCE(?, avg_fill_price), updated_at = ? WHERE order_id = ?""",
            (
                new.value,
                reason,
                update.broker_order_id,
                str(booked),
                None if average is None else str(average),
                now,
                rec.order_id,
            ),
        )
        if new != rec.status:
            self._moved(conn, rec, rec.status, new, update.reason, now)
