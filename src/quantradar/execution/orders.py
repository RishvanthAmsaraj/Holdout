"""Orders as the store keeps them, and the state machine they follow (SPEC 4.4)."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from quantradar.core.events import OrderEvent
from quantradar.core.types import AssetClass, ExecutionMode, OrderStatus, OrderType, Side, TimeInForce

S = OrderStatus
TRANSITIONS: Mapping[OrderStatus | None, frozenset[OrderStatus]] = {
    None: frozenset({S.NEW}),
    S.NEW: frozenset({S.SUBMITTED, S.REJECTED, S.CANCELED}),
    S.SUBMITTED: frozenset({S.ACCEPTED, S.PARTIALLY_FILLED, S.FILLED, S.REJECTED, S.CANCELED, S.EXPIRED}),
    S.ACCEPTED: frozenset({S.PARTIALLY_FILLED, S.FILLED, S.CANCELED, S.EXPIRED}),
    S.PARTIALLY_FILLED: frozenset({S.PARTIALLY_FILLED, S.FILLED, S.CANCELED, S.EXPIRED}),
    S.FILLED: frozenset(),
    S.CANCELED: frozenset(),
    S.REJECTED: frozenset(),
    S.EXPIRED: frozenset(),
}
OPEN = frozenset({S.NEW, S.SUBMITTED, S.ACCEPTED, S.PARTIALLY_FILLED})  # four: the queries bind each
HELD = frozenset({S.ACCEPTED, S.PARTIALLY_FILLED})  # the broker has it: a market order among them will trade
# What only a broker's own report may change: the store closed the order, and the broker knows better (it filled
# before the cancel arrived, or got through after all). Whatever says that the order lives reopens it, a first
# "pending" included (R4r1-15).
_REOPENED = frozenset({S.SUBMITTED, S.ACCEPTED, S.PARTIALLY_FILLED, S.FILLED, S.CANCELED, S.EXPIRED})
CORRECTIONS: Mapping[OrderStatus, frozenset[OrderStatus]] = {
    S.CANCELED: _REOPENED - {S.CANCELED},
    S.EXPIRED: _REOPENED - {S.EXPIRED},
    S.REJECTED: _REOPENED,
}
UNKNOWN = "outcome unknown"  # how the reason of an order begins that nobody could confirm


class IllegalTransition(RuntimeError):
    """An order status change the state machine does not allow."""


def check_transition(current: OrderStatus | None, new: OrderStatus) -> None:
    if new not in TRANSITIONS[current]:
        raise IllegalTransition(
            f"{current.value if current else 'none'} -> {new.value} is not a legal order transition"
        )


def status_after(current: OrderStatus, reported: OrderStatus, *, filled: bool, unsettled: bool) -> OrderStatus:
    """The status a broker's report leaves an order in. ``filled``: some of it has been booked. ``unsettled``: the
    broker says it traded, or is over, but not yet how much or at what price, so what is left cannot be booked: the
    order stays open, and is asked about, until it can."""
    if current is S.FILLED:  # nothing more can happen to it
        return current
    if unsettled and reported not in OPEN:
        reported = S.ACCEPTED
    if filled and reported in (S.SUBMITTED, S.ACCEPTED):  # "waiting to cancel" and the like, on a partly filled order
        reported = S.PARTIALLY_FILLED
    if reported is S.SUBMITTED and current in OPEN:  # never backwards
        return current
    if reported != current and reported not in CORRECTIONS.get(current, frozenset()):
        check_transition(current, reported)
    return reported


@dataclass(frozen=True)
class OrderRecord:
    order_id: str
    client_order_id: str
    intent_id: str
    decision_id: str
    strategy_id: str
    strategy_version: str
    strategy_params_hash: str
    origin: str
    broker: str
    broker_order_id: str | None
    mode: ExecutionMode
    symbol: str
    asset_class: AssetClass
    side: Side
    quantity: Decimal
    order_type: OrderType
    limit_price: Decimal | None
    stop_price: Decimal | None
    tif: TimeInForce
    status: OrderStatus
    filled_quantity: Decimal
    avg_fill_price: Decimal | None
    reason: str
    created_at: str
    updated_at: str
    purpose: str = "trade"  # or "flatten": a close that skips the limits
    reference_price: Decimal | None = None  # what the risk rules checked it at
    venue: str = ""  # where it was sent: an exchange's id, "alpaca" ("": it was not, or before this was kept)
    account: str = ""  # and to which account there
    sent_at: str | None = None  # when it was handed to the broker

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> OrderRecord:
        def dec(x: Any) -> Decimal | None:
            return None if x is None else Decimal(x)

        return cls(
            row["order_id"],
            row["client_order_id"],
            row["intent_id"],
            row["decision_id"],
            row["strategy_id"],
            row["strategy_version"],
            row["strategy_params_hash"],
            row["origin"],
            row["broker"],
            row["broker_order_id"],
            ExecutionMode(row["mode"]),
            row["symbol"],
            AssetClass(row["asset_class"]),
            Side(row["side"]),
            Decimal(row["quantity"]),
            OrderType(row["order_type"]),
            dec(row["limit_price"]),
            dec(row["stop_price"]),
            TimeInForce(row["tif"]),
            OrderStatus(row["status"]),
            Decimal(row["filled_quantity"]),
            dec(row["avg_fill_price"]),
            row["reason"],
            row["created_at"],
            row["updated_at"],
            row["purpose"],
            dec(row["reference_price"]),
            row["venue"],
            row["account"],
            row["sent_at"],
        )

    @property
    def left(self) -> Decimal:
        """What has not filled yet."""
        return max(self.quantity - self.filled_quantity, Decimal(0))

    @property
    def signed_left(self) -> Decimal:
        return self.left if self.side is Side.BUY else -self.left

    def event(self, now: datetime) -> OrderEvent:
        return OrderEvent(
            ts_event=now,
            source="oms",
            correlation_id=self.intent_id,
            order_id=self.order_id,
            client_order_id=self.client_order_id,
            intent_id=self.intent_id,
            broker=self.broker,
            symbol=self.symbol,
            side=self.side,
            quantity=self.quantity,
            order_type=self.order_type,
            limit_price=self.limit_price,
            stop_price=self.stop_price,
            status=self.status,
            filled_quantity=self.filled_quantity,
            avg_fill_price=self.avg_fill_price,
            reason=self.reason,
        )
