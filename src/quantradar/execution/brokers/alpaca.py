"""Alpaca (equities) through ``alpaca-py`` (the ``[brokers]`` extra). Paper by default.

The OMS builds this adapter only for the route the gate allows: PAPER with the ``ALPACA_PAPER_*``
credentials, LIVE with the distinct ``ALPACA_LIVE_*`` ones and only once every LIVE condition holds.
``client`` can be injected (tests use a fake; nothing here touches the network on import).

Alpaca answering with a 4xx is a refusal. Anything else that fails (a timeout, a lost connection, a 5xx) leaves
open whether the order got through, and is passed on as it is. The client library sets no timeout of its own, so
one is set here: a connection that hangs must not hold up the kill switch.

Alpaca refuses quantities finer than nine decimals and prices finer than a cent (a hundredth of a cent below $1).
Quantities are cut and limit prices rounded away from the market, so an order never asks for more, or pays more,
than was approved.

Answers are read as Alpaca sends them (``raw_data``): the library's own models refuse a word it does not know, and an
order in a new state must still be found and cancelled (R4r1-40).
"""

from __future__ import annotations

import functools
from collections.abc import Mapping
from dataclasses import replace
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from typing import Any

from quantradar.core.types import OrderStatus, OrderType, Side, TimeInForce
from quantradar.execution.brokers.base import (
    Balance,
    BrokerOrder,
    BrokerRejected,
    BrokerUpdate,
    NotConfigured,
    OrderRef,
)

TIMEOUT_S = 10.0
# https://docs.alpaca.markets/docs/orders-at-alpaca: "stopped" is an order whose trade is guaranteed and has not
# happened yet, and "suspended" one that is not trading now: both can still fill, so both are open. "replaced" is
# over (another order took its place; this adapter never replaces one). Unknown words are open too.
_STATUS = {
    "new": OrderStatus.ACCEPTED,
    "accepted": OrderStatus.ACCEPTED,
    "pending_new": OrderStatus.SUBMITTED,
    "accepted_for_bidding": OrderStatus.ACCEPTED,
    "held": OrderStatus.ACCEPTED,
    "pending_cancel": OrderStatus.ACCEPTED,
    "pending_replace": OrderStatus.ACCEPTED,
    "stopped": OrderStatus.ACCEPTED,
    "suspended": OrderStatus.ACCEPTED,
    "partially_filled": OrderStatus.PARTIALLY_FILLED,
    "filled": OrderStatus.FILLED,
    "expired": OrderStatus.EXPIRED,
    "canceled": OrderStatus.CANCELED,
    "replaced": OrderStatus.CANCELED,
    "rejected": OrderStatus.REJECTED,
}
_DAY_OVER = ("done_for_day", "calculated")  # nothing more today: the end of a day order, not of a GTC one


def _of(answer: Any, name: str) -> Any:
    """A field of an answer, which is a mapping (or, from an injected client, an object)."""
    return answer.get(name) if isinstance(answer, Mapping) else getattr(answer, name, None)


def _value(x: Any) -> str:
    return str(getattr(x, "value", x)).lower()


def _dec(x: Any) -> Decimal | None:
    return None if x is None or x == "" else Decimal(str(x))


def _tick(price: Decimal | None, rounding: str) -> float:
    """``price`` on the grid Alpaca accepts (https://docs.alpaca.markets/docs/orders-at-alpaca)."""
    if price is None:
        raise BrokerRejected("the order needs a price for its type")
    return float(price.quantize(Decimal("0.01") if price >= 1 else Decimal("0.0001"), rounding=rounding))


def _with_timeout(client: Any) -> Any:
    """Give every request of ``client`` a timeout (its HTTP session has none)."""
    session = getattr(client, "_session", None)
    if session is not None:
        session.request = functools.partial(session.request, timeout=TIMEOUT_S)
    return client


def _http_status(exc: Exception) -> int:
    """The HTTP status Alpaca answered with, 0 when the failure was not an answer."""
    status = getattr(exc, "status_code", None)
    return status if isinstance(status, int) else 0


class AlpacaBroker:
    name = "alpaca"
    venue = "alpaca"

    def __init__(
        self,
        *,
        live: bool,
        api_key: str | None,
        secret_key: str | None,
        client: Any | None = None,
        account_id: str | None = None,
    ) -> None:
        """``account_id``: the account that LIVE was confirmed for; the credentials must open that one."""
        self.live = live
        if client is None:
            if not api_key or not secret_key:
                raise NotConfigured(f"Alpaca {'live' if live else 'paper'} credentials are missing")
            from alpaca.trading.client import TradingClient

            client = _with_timeout(TradingClient(api_key, secret_key, paper=not live, raw_data=True))
        self._client = client
        self._account = ""
        if live and account_id is not None:
            account = client.get_account()
            if account_id not in (str(_of(account, "account_number")), str(_of(account, "id"))):
                raise NotConfigured("the live credentials open another account than the one confirmed")

    def account(self) -> str:
        """The account number, asked once."""
        if not self._account:
            self._account = str(_of(self._client.get_account(), "account_number") or "")
        return self._account

    @staticmethod
    def _update(o: Any) -> BrokerUpdate:
        """Alpaca reports cumulative quantities and the average price: the OMS books each increment once,
        whatever this process saw before (a restart included). Equities trade commission-free here."""
        cum = _dec(_of(o, "filled_qty")) or Decimal(0)
        avg = _dec(_of(o, "filled_avg_price"))
        said = _value(_of(o, "status"))
        status = _STATUS.get(said, OrderStatus.ACCEPTED)
        if said in _DAY_OVER:
            asked = _dec(_of(o, "qty"))
            if asked is not None and cum >= asked:
                status = OrderStatus.FILLED
            elif _value(_of(o, "time_in_force") or "day") == "day":
                status = OrderStatus.EXPIRED
        ours, theirs, symbol = str(_of(o, "client_order_id")), str(_of(o, "id")), str(_of(o, "symbol") or "")
        return BrokerUpdate(ours, theirs, status, cum, avg, fees_total=Decimal(0), symbol=symbol)

    def submit(self, order: BrokerOrder) -> BrokerUpdate:
        from alpaca.common.exceptions import APIError
        from alpaca.trading.enums import OrderSide
        from alpaca.trading.enums import TimeInForce as AlpacaTIF
        from alpaca.trading.requests import (
            LimitOrderRequest,
            MarketOrderRequest,
            StopLimitOrderRequest,
            StopOrderRequest,
        )

        quantity = order.quantity.quantize(Decimal("1e-9"), rounding=ROUND_DOWN)
        if quantity <= 0:
            raise BrokerRejected(f"{order.quantity} rounds to zero")
        away = ROUND_FLOOR if order.side is Side.BUY else ROUND_CEILING
        common: dict[str, Any] = {
            "symbol": order.symbol,
            "qty": float(quantity),
            "side": OrderSide.BUY if order.side is Side.BUY else OrderSide.SELL,
            "time_in_force": {
                TimeInForce.DAY: AlpacaTIF.DAY,
                TimeInForce.GTC: AlpacaTIF.GTC,
                TimeInForce.IOC: AlpacaTIF.IOC,
            }[order.tif],
            "client_order_id": order.client_order_id,
        }
        try:
            if order.order_type is OrderType.MARKET:
                req: Any = MarketOrderRequest(**common)
            elif order.order_type is OrderType.LIMIT:
                req = LimitOrderRequest(**common, limit_price=_tick(order.limit_price, away))
            elif order.order_type is OrderType.STOP:
                req = StopOrderRequest(**common, stop_price=_tick(order.stop_price, ROUND_HALF_EVEN))
            else:
                req = StopLimitOrderRequest(
                    **common,
                    limit_price=_tick(order.limit_price, away),
                    stop_price=_tick(order.stop_price, ROUND_HALF_EVEN),
                )
        except ValueError as exc:  # the library refuses the request: nothing is sent
            raise BrokerRejected(str(exc)) from exc
        try:
            return self._update(self._client.submit_order(order_data=req))
        except APIError as exc:
            if 400 <= _http_status(exc) < 500 and _http_status(exc) != 408:  # 408: it waited for us and gave up
                raise BrokerRejected(str(exc)) from exc
            raise

    def refresh(self, ref: OrderRef) -> BrokerUpdate | None:
        from alpaca.common.exceptions import APIError

        try:
            if ref.broker_order_id:
                return self._update(self._client.get_order_by_id(ref.broker_order_id))
            return self._update(self._client.get_order_by_client_id(ref.client_order_id))
        except APIError as exc:
            if _http_status(exc) == 404:  # it has no such order; any other failure is not an answer
                return None
            raise

    def cancel(self, ref: OrderRef) -> BrokerUpdate | None:
        from alpaca.common.exceptions import APIError

        if ref.broker_order_id is None:
            found = self.refresh(ref)
            if found is None or found.broker_order_id is None:
                return None
            ref = replace(ref, broker_order_id=found.broker_order_id)
        try:
            self._client.cancel_order_by_id(ref.broker_order_id)
        except APIError as exc:  # 422: it can no longer be cancelled (it filled, or is over); the report says which
            if _http_status(exc) not in (404, 422):
                raise
        return self.refresh(ref)

    def open_orders(self) -> list[BrokerUpdate]:
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        wanted = GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500)  # the most it gives; 50 unless asked
        return [self._update(o) for o in self._client.get_orders(filter=wanted)]

    def positions(self) -> dict[str, Decimal]:
        out: dict[str, Decimal] = {}
        positions: list[Any] = list(self._client.get_all_positions())
        for p in positions:
            qty = Decimal(str(_of(p, "qty")))
            if _value(_of(p, "side") or "long") == "short" and qty > 0:
                qty = -qty
            out[str(_of(p, "symbol"))] = qty
        return out

    def balance(self) -> Balance:
        """``last_equity`` is the equity at the last trading day's close: what this one began with."""
        a = self._client.get_account()
        cash, equity = _dec(_of(a, "cash")), _dec(_of(a, "equity"))
        if cash is None or equity is None:
            raise RuntimeError("Alpaca does not say what the account is worth")
        return Balance(cash, equity, _dec(_of(a, "last_equity")))
