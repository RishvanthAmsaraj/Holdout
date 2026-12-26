"""Closing positions, for a halt and for an operator (SPEC 4.4, layer 4).

Every close is a reduce-only market order that passes ``RiskEngine.evaluate_flatten`` and the gate. It is stored in the
transaction that sees which closes are on their way already, and that nothing of the symbol was filled since the book
and the account were read: what was is read again. So of several halts one closes a position (R4r1-05, R4r3-01).

- **A close that nobody confirmed is not a close** (R4r1-03). Earlier ones are settled with the broker first; what is
  not known of one, and what waits in an order that could not be cancelled, is left, by name: selling it again could
  open a position the other way.
- **The account has the last word** (R4r1-14). No more is closed than both it and our book hold, and whatever it holds
  at the end that is not on its way out is left, by name, also what was never ours.
- **A close that has not traded is not a close either** (R4r2-08). While the market is closed the broker keeps it for
  the next session: until then the position is held, and ``Place.waiting`` says so.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from quantradar.core.events import StrategyIntentEvent
from quantradar.core.types import AssetClass, ExecutionMode, OrderType, Origin, Side
from quantradar.execution.desk import NEVER_SENT, BrokerDesk, why
from quantradar.execution.killswitch import Place
from quantradar.execution.modes import broker_for
from quantradar.execution.orders import HELD, OPEN, OrderRecord, S
from quantradar.execution.risk import (
    ApprovedOrder,
    MarketSnapshot,
    PortfolioSnapshot,
    Position,
    Quote,
    RiskEngine,
    Working,
)
from quantradar.execution.symbols import known_as

if TYPE_CHECKING:
    from quantradar.execution.oms import OMS

Snapshots = Callable[[], tuple[PortfolioSnapshot, MarketSnapshot, datetime]]
POLL_S = 0.25  # then 0.5, 1 and 2: brokers limit how often they can be asked
FILL_WAIT_S = 5.0  # an open market trades within this; a closed one does not, and nobody waits for it
LOOKS = 5  # how often a position is looked at again because something of it was filled meanwhile
ZERO = Decimal(0)


def on_their_way(
    conn: sqlite3.Connection, mode: ExecutionMode, *, own: str = "", quote: str = "USD"
) -> dict[str, Working]:
    """The orders of ``mode`` that are approved or sent and not filled yet, by symbol. ``own``: the client order id of
    the intent at hand, which does not compete with itself."""
    out: dict[str, Working] = {}
    rows = conn.execute(
        """SELECT client_order_id, symbol, asset_class, side, order_type, quantity, filled_quantity, status,
           COALESCE(reference_price, limit_price, stop_price, avg_fill_price, '0') AS price
           FROM orders WHERE mode = ? AND status IN (?, ?, ?, ?)""",
        (mode.value, *sorted(st.value for st in OPEN)),
    ).fetchall()
    for r in rows:
        left = Decimal(r["quantity"]) - Decimal(r["filled_quantity"])
        if r["client_order_id"] == own or left <= 0:
            continue
        asset_class = AssetClass(r["asset_class"])
        symbol = known_as(r["symbol"], asset_class, quote)
        sure = OrderType(r["order_type"]) is OrderType.MARKET and S(r["status"]) in HELD
        before = out.get(symbol, Working(asset_class))
        out[symbol] = before.plus(Side(r["side"]), left, sure=sure, price=Decimal(r["price"]))
    return out


@dataclass(frozen=True)
class _Seen:
    """The book, the market and the account, and the last fill booked before they were read."""

    portfolio: PortfolioSnapshot
    market: MarketSnapshot
    now: datetime
    account: Mapping[str, Decimal] | None
    fills: int


class Closer:
    def __init__(self, engine: RiskEngine, oms: OMS, snapshots: Snapshots | None) -> None:
        """``snapshots``: the latest book and market, and their time."""
        self.engine, self.oms, self.snapshots = engine, oms, snapshots
        self.mode, self.book = oms.gate.mode, oms.book

    def close_out(
        self,
        desk: BrokerDesk | None,
        place: Place,
        reason: str,
        *,
        until: float,
        only: Collection[str] | None = None,
        by: str = "kill_switch",
    ) -> None:
        """Close the positions held at one broker (None: in the simulation), those named in ``only`` or all, and say in
        ``place`` what became of each. ``until`` (monotonic time) bounds how long brokers are waited for."""
        if self.snapshots is None:
            raise RuntimeError("there is no snapshot source, so nothing was closed")
        place.left = {}
        if desk is not None:
            self._settle_earlier(desk)
        seen, broker = self._look(desk, place), "simulated" if desk is None else desk.name
        for symbol, pos in sorted(seen.portfolio.positions.items()):
            wanted = only is None or symbol in only
            if not wanted or (desk is not None and self._broker(pos.asset_class) != broker):
                continue
            try:
                said = self._close(place, symbol, desk, seen, reason, by)
            except Exception as exc:  # the next position matters more than this one's error
                said = why(exc)
            if said:
                place.left = {**place.left, symbol: said}
        if desk is not None:
            self._watch(desk, place, until, only)
        else:
            place.waiting = self._untraded(self._closes(broker), "it trades with the next bar the simulation sees")

    def _broker(self, asset_class: AssetClass) -> str:
        return broker_for(asset_class, self.oms.gate.settings)

    def _look(self, desk: BrokerDesk | None, place: Place) -> _Seen:
        assert self.snapshots is not None
        with self.oms.store.read() as conn:
            fills = self.book.last_fill(conn, self.mode)
        portfolio, market, now = self.snapshots()
        fills = min(fills, portfolio.fills or fills)  # a book may say itself what it holds
        return _Seen(portfolio, market, now, None if desk is None else self._account(desk, place), fills)

    @staticmethod
    def _account(desk: BrokerDesk, place: Place) -> dict[str, Decimal] | None:
        try:
            return desk.adapter.positions()
        except Exception as exc:
            asked = f"the account cannot be asked what it holds ({why(exc)}): closed by our book alone"
            if asked not in place.problems:
                place.problems = [*place.problems, asked]
            return None

    def _closes(self, broker: str) -> list[OrderRecord]:
        """The closes on record that are not over."""
        orders = self.book.open_orders()
        return [r for r in orders if r.purpose == "flatten" and r.broker == broker and r.mode is self.mode]

    def _settle_earlier(self, desk: BrokerDesk) -> None:
        """What became of the closes of earlier halts? One that never got there must not pass for one on its way."""
        for rec in self._closes(desk.name):
            if rec.status is S.NEW:
                if not desk.may_still_arrive(rec):
                    self.book.close(rec, S.REJECTED, NEVER_SENT)
                continue
            try:
                desk.ask(rec)
            except Exception as exc:
                self.book.records.try_put("order.refresh_error", {"order_id": rec.order_id, "error": why(exc)})

    # ------------------------------------------------------------------ one position
    def _close(
        self,
        place: Place,
        symbol: str,
        desk: BrokerDesk | None,
        seen: _Seen,
        reason: str,
        by: str,
    ) -> str:
        """Send the close of what nothing closes yet. What is left of the position, and why ("" for nothing)."""
        for _ in range(LOOKS):
            if symbol not in seen.portfolio.positions:
                return ""  # it has been closed meanwhile
            said = self._close_as_seen(place, symbol, seen, reason, by)
            if said is not None:
                return said
            seen = self._look(desk, place)
        return "its orders fill faster than it can be asked what is held: try again"

    def _close_as_seen(self, place: Place, symbol: str, seen: _Seen, reason: str, by: str) -> str | None:
        """None when something of ``symbol`` was filled since ``seen``: then neither its book nor its account can be
        relied on, and the position could be closed twice."""
        portfolio, account = seen.portfolio, seen.account
        pos = portfolio.positions[symbol]
        with self.oms.store.write() as conn:
            if symbol in self.book.filled_since(conn, self.mode, seen.fills):
                return None
            working = on_their_way(conn, self.mode, quote=self.engine.quote)
            way = working.get(symbol, Working())
            coming, sure = (way.sells, way.sure_sells) if pos.quantity > 0 else (way.buys, way.sure_buys)
            held = abs(pos.quantity)
            if account is not None:
                theirs = account.get(symbol, ZERO)
                if theirs == 0 or (theirs > 0) != (pos.quantity > 0):
                    return f"the account holds {theirs}, our book {pos.quantity}"
                held = min(held, abs(theirs))
            wanted, order = held - coming, None
            if wanted > 0:
                order = self._approve(conn, symbol, pos, wanted, seen, working, reason, by)
        said = []
        if coming > sure:
            said.append(f"{coming - sure} wait in orders that are not confirmed, or could not be cancelled")
        if order is not None:
            sent = self.oms.submit(order)
            if S(sent.status) in (S.REJECTED, S.SUBMITTED, S.CANCELED, S.EXPIRED):
                said.append(f"{wanted}: {sent.reason or 'its close is not confirmed'}")
            else:
                place.closing = {**place.closing, symbol: sent.order_id}
        elif sure > 0:
            earlier = [r.order_id for r in self.book.open_orders() if r.symbol == symbol and r.purpose == "flatten"]
            place.closing = {**place.closing, symbol: ", ".join(earlier) or "a market order on its way"}
        return "; ".join(said)

    def _approve(
        self,
        conn: sqlite3.Connection,
        symbol: str,
        pos: Position,
        quantity: Decimal,
        seen: _Seen,
        working: Mapping[str, Working],
        reason: str,
        by: str,
    ) -> ApprovedOrder:
        """Evaluate the close and store it, in one transaction."""
        portfolio, market, now = seen.portfolio, seen.market, seen.now
        intent = StrategyIntentEvent(
            ts_event=now,
            source=by,
            strategy_id="kill_switch.flatten" if by == "kill_switch" else "operator.flatten",
            strategy_version="1",
            origin=Origin.HUMAN,
            mode=self.mode,
            symbol=symbol,
            asset_class=pos.asset_class,
            side=Side.SELL if pos.quantity > 0 else Side.BUY,
            quantity=quantity,
            order_type=OrderType.MARKET,
            hypothesis=reason,
        )
        marks = {s: Quote(p.price, now) for s, p in portfolio.positions.items()}  # a close needs no fresh quote
        priced = replace(market, quotes={**marks, **market.quotes})
        book = replace(portfolio, working=working)
        decision = self.engine.evaluate_flatten(intent, book, priced, self.mode, now)
        said = {"intent": intent.model_dump(mode="json"), "decision": decision.event.model_dump(mode="json")}
        self.book.records.add(conn, "risk.evaluation", {**said, "flatten": True, "by": by})
        if decision.approved is None:
            raise RuntimeError("; ".join(f"{r.rule}: {r.message or r.value}" for r in decision.failed))
        simulated = self.oms.gate.route == "simulated"
        self.book.insert(conn, decision.approved, "simulated" if simulated else self._broker(pos.asset_class))
        return decision.approved

    # ------------------------------------------------------------------ what is left
    @staticmethod
    def _untraded(closes: list[OrderRecord], why_not: str) -> dict[str, str]:
        return {r.symbol: f"its close {r.order_id} has not traded: {why_not}" for r in closes if r.status in HELD}

    def _watch(self, desk: BrokerDesk, place: Place, until: float, only: Collection[str] | None) -> None:
        """Follow the closes until everything is gone, nothing changes any more, or time is up. What is on its way out
        with nothing left behind is waited for only as long as an open market takes to trade it."""
        refused, pause, before, same = place.left, POLL_S, None, 0
        trades_by = min(until, time.monotonic() + FILL_WAIT_S)
        while True:
            left = self._left(desk, place, only)
            place.left = {s: f"{said}: {refused[s]}" if s in refused else said for s, said in left.items()}
            waiting = [r for r in self._closes(desk.name) if only is None or r.symbol in only]
            place.waiting = self._untraded(waiting, "the market may be closed")
            same = same + 1 if left == before and not waiting else 0
            if not (left or waiting) or same == 2 or not (waiting or place.closing):
                return
            if time.monotonic() + pause > (until if left else trades_by):
                return
            before = left
            time.sleep(pause)
            pause = min(2 * pause, 2.0)
            for rec in waiting:
                try:
                    desk.ask(rec)
                except Exception as exc:
                    self.book.records.try_put("order.refresh_error", {"order_id": rec.order_id, "error": why(exc)})

    def _left(self, desk: BrokerDesk, place: Place, only: Collection[str] | None) -> dict[str, str]:
        """What the account or our book holds that no confirmed close takes out."""
        assert self.snapshots is not None
        positions = self.snapshots()[0].positions
        ours = {s: p.quantity for s, p in positions.items() if self._broker(p.asset_class) == desk.name}
        way: dict[str, Decimal] = {}
        for rec in self._closes(desk.name):
            if rec.status in HELD:
                way[rec.symbol] = way.get(rec.symbol, ZERO) + rec.signed_left
        with self.oms.store.read() as conn:
            fills = self.book.last_fill(conn, self.mode)
        try:
            theirs: Mapping[str, Decimal] = desk.adapter.positions()
            place.there, place.fills = {s: str(q) for s, q in theirs.items() if q != 0}, fills
        except Exception:
            theirs = ours  # that it cannot be asked is said already
        out = {}
        for sym in sorted({*ours, *theirs}):
            here, there, coming = ours.get(sym, ZERO), theirs.get(sym, ZERO), way.get(sym, ZERO)
            if (only is not None and sym not in only) or (here + coming == 0 and there + coming == 0):
                continue
            out[sym] = f"{there + coming} of {there} still held" + (f", our book says {here}" if here != there else "")
        return out
