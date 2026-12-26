"""What goes between the OMS and a broker: plain values, and the contract an adapter keeps (SPEC 4.4).

Nothing here can reach a broker. The adapters themselves live in the ``brokers`` package, which only ``oms`` may
import (an import contract enforces it), so every order a broker sees has passed the risk engine and the gate.

Adapters are synchronous: a ``BrokerOrder`` in, ``BrokerUpdate`` objects out. Prices and quantities are ``Decimal``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable

from quantradar.core.types import AssetClass, OrderStatus, OrderType, Side, TimeInForce


class NotConfigured(RuntimeError):
    """The adapter has no credentials or no implementation for this account."""


TOO_SMALL = "too small to trade there"  # what such a refusal says: what is left of a coin can be


class BrokerRejected(RuntimeError):
    """The broker answered and refused the order, or it was never sent. Any other exception from ``submit`` (a
    timeout, a lost connection, a server error) leaves open whether the order got through."""


@dataclass(frozen=True)
class BrokerOrder:
    client_order_id: str
    symbol: str
    asset_class: AssetClass
    side: Side
    quantity: Decimal
    order_type: OrderType
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    tif: TimeInForce = TimeInForce.DAY
    reference_price: Decimal | None = None  # what it was checked at, for a venue's minimum cost; never sent


@dataclass(frozen=True)
class OrderRef:
    """Which order to ask a broker about: our id, the broker's when it has told us, and the symbol (many exchanges
    want it with the id). An adapter keeps nothing about orders itself, so it works after a restart."""

    client_order_id: str
    broker_order_id: str | None
    symbol: str


@dataclass(frozen=True)
class BrokerFill:
    fill_id: str
    quantity: Decimal
    price: Decimal
    fees: Decimal
    ts: datetime


@dataclass(frozen=True)
class BrokerUpdate:
    """A broker's report on one order. ``filled_quantity`` and ``avg_fill_price`` are cumulative; a quantity of None
    says that the broker does not tell. A broker that reports fills one by one lists them in ``fills``; one that only
    reports cumulative state leaves ``fills`` empty (and gives its cumulative fees in ``fees_total``): the OMS books
    the increment. ``fees_in_kind`` are fees taken out of what was bought, in its own units, also cumulative."""

    client_order_id: str
    broker_order_id: str | None
    status: OrderStatus
    filled_quantity: Decimal | None = Decimal(0)
    avg_fill_price: Decimal | None = None
    fills: tuple[BrokerFill, ...] = ()
    reason: str = ""
    fees_total: Decimal | None = None
    fees_in_kind: Decimal = Decimal(0)
    symbol: str = ""  # what it trades, where the broker says so (``open_orders``)


@dataclass(frozen=True)
class Balance:
    """What an account is worth. ``equity`` is None where the venue only tells what it holds, and ``day_start`` (the
    equity the day began with) where it does not say."""

    cash: Decimal
    equity: Decimal | None = None
    day_start: Decimal | None = None


@runtime_checkable
class BrokerAdapter(Protocol):
    """- ``submit`` raises ``BrokerRejected`` for a definite refusal and anything else when the outcome is unknown.
    - ``refresh`` and ``cancel`` return None only when the broker says it has no such order, asked for its id; when
      it cannot be asked, or cannot say, they raise.
    - ``open_orders`` lists every open order of the account, placed by us or not.
    - ``venue`` names where orders go ("alpaca", an exchange's id). ``account`` names which account there: an order
      is never settled by what another account says.
    - Every call is over within a time limit of its own."""

    name: str
    live: bool
    venue: str

    def account(self) -> str: ...

    def submit(self, order: BrokerOrder) -> BrokerUpdate: ...

    def cancel(self, ref: OrderRef) -> BrokerUpdate | None: ...

    def refresh(self, ref: OrderRef) -> BrokerUpdate | None: ...

    def open_orders(self) -> list[BrokerUpdate]: ...

    def positions(self) -> dict[str, Decimal]: ...

    def balance(self) -> Balance: ...
