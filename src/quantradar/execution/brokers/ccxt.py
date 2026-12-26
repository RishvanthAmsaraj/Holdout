"""Crypto exchanges through ``ccxt`` (the ``[brokers]`` extra). Sandbox/testnet unless LIVE.

- **Only exchanges listed in ``VENUES``** are traded: those that are known to take our own order id and to answer when
  asked for an order by it. Where that cannot be asked, an order whose answer was lost could be neither found again
  nor written off (R4r1-07). To add one, see CONTRIBUTING.
- PAPER switches the exchange to its sandbox (``set_sandbox_mode(True)``) with the ``CCXT_SANDBOX_*``
  credentials; an exchange without a sandbox is refused rather than silently trading live.
- LIVE uses the distinct ``CCXT_LIVE_*`` credentials and is only built once the gate allows it.
- Spot markets only: a contract's amount counts contracts, and the risk rules would read it as coins (R4r1-37).
- Quantities are truncated to the market's precision, limit prices rounded away from the market, so an order never
  asks for more, or pays more, than was approved. Both are checked against the market's minimum amount and cost.
- The time in force is sent. An exchange never closes, so an order "for the day" that may rest is refused.
- A network failure while sending leaves open whether the order got through (it is passed on as it is); any other
  exchange error is a refusal.
- A buy's fee is often taken out of the coin bought: it is reported as such (``fees_in_kind``), so the book never holds
  more than there is to sell.
- Exchanges share no way to ask which account the credentials open. ``account`` is a fingerprint of the API key, and
  for crypto the account id typed to confirm LIVE is only compared with the configuration.

``exchange`` can be injected (tests use a fake; nothing here touches the network on import).
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import replace
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any

from quantradar.core.types import OrderStatus, OrderType, Side, TimeInForce
from quantradar.execution.brokers.base import (
    TOO_SMALL,
    Balance,
    BrokerOrder,
    BrokerRejected,
    BrokerUpdate,
    NotConfigured,
    OrderRef,
)

# How each is asked for an order by our own id, as ccxt 4.5 does it (its source was read, and
# ``tests/execution/brokers/test_ccxt_venues.py`` holds the requests): "order", one order by id; "lists", the lists of
# open and of closed orders, which the exchange itself filters by the id.
VENUES = {
    "kraken": "lists",
    "binance": "order",
    "binanceus": "order",
    "okx": "order",
    "okxus": "order",
    "myokx": "order",
}
TIMEOUT_MS = 10_000
_STATUS = {
    "open": OrderStatus.ACCEPTED,
    "closed": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELED,
    "cancelled": OrderStatus.CANCELED,
    "expired": OrderStatus.EXPIRED,
    "rejected": OrderStatus.REJECTED,
}
_TYPES = {OrderType.MARKET: "market", OrderType.LIMIT: "limit"}
_TIF = {TimeInForce.GTC: "GTC", TimeInForce.IOC: "IOC"}
_TICK_SIZE, _DECIMALS = 4, 2  # ccxt's precision modes; the third counts significant digits


def _dec(x: Any) -> Decimal | None:
    return None if x is None or x == "" else Decimal(str(x))


def _fees(o: Any, price: Decimal | None) -> tuple[Decimal | None, Decimal]:
    """The order's fees so far: in its quote currency (a sale's fee in the coin sold is worth that much at ``price``),
    and what was taken out of the coin bought. The first is None when the exchange gives no fee, or one in a third
    currency, which this order says nothing about."""
    base, _, quote = str(o.get("symbol") or "").partition("/")
    given = [f for f in (o.get("fees") or [o.get("fee") or {}]) if f.get("cost") is not None]
    total = taken = Decimal(0)
    for fee in given:
        cost, currency = Decimal(str(fee["cost"])), fee.get("currency")
        if currency and currency == base and o.get("side") == "buy":
            taken += cost
        elif currency and currency == base and price is not None:
            total += cost * price
        elif currency and currency != quote.split(":")[0]:
            return None, taken
        else:
            total += cost
    return (total if given else None), taken


def _client_id(o: Any) -> str:
    return str(o.get("clientOrderId") or (o.get("info") or {}).get("clientOrderId") or "")


def _is(exc: Exception, *names: str) -> bool:
    """Is ``exc`` one of ccxt's error classes, by name (ccxt is optional, and slow to import)?"""
    return any(c.__name__ in names for c in type(exc).__mro__)


def _refused(exc: Exception) -> bool:
    """Did the exchange answer and refuse? A ``NetworkError`` (a timeout included) says nothing of the kind."""
    return _is(exc, "ExchangeError") and not _is(exc, "NetworkError")


class CCXTBroker:
    name = "ccxt"

    def __init__(
        self,
        exchange_id: str,
        *,
        live: bool,
        api_key: str | None,
        secret: str | None,
        password: str | None = None,
        exchange: Any | None = None,
        quote: str = "USD",
        account: str = "",
    ) -> None:
        """``password``: the API passphrase that some exchanges (OKX) give with a key. ``account``: what to call the
        account; without a name it goes by its key, which nobody but the exchange can tell the account by."""
        if exchange_id not in VENUES:
            known = ", ".join(VENUES)
            raise NotConfigured(f"{exchange_id}: an order there could not be asked for by our id; known: {known}")
        self.live, self.venue, self.quote = live, exchange_id, quote
        self._account = account or f"key {hashlib.sha256((api_key or 'injected').encode()).hexdigest()[:12]}"
        if exchange is None:
            if not api_key or not secret:
                raise NotConfigured(f"ccxt {'live' if live else 'sandbox'} credentials are missing")
            import ccxt

            keys = {"apiKey": api_key, "secret": secret, **({"password": password} if password else {})}
            exchange = getattr(ccxt, exchange_id)({**keys, "enableRateLimit": True, "timeout": TIMEOUT_MS})
        if not live:
            try:
                exchange.set_sandbox_mode(True)
            except Exception as exc:  # ccxt raises NotSupported when the exchange has no sandbox
                raise NotConfigured(f"{exchange_id} has no sandbox: refusing to run PAPER against it") from exc
        self._ex = exchange
        if isinstance(getattr(exchange, "options", None), dict):  # some raise when asked for every open order at once
            exchange.options["warnOnFetchOpenOrdersWithoutSymbol"] = False
        self._ex.load_markets()

    def account(self) -> str:
        return self._account

    def _pair(self, symbol: str) -> str:
        """Holdout's coins go by their own name (``BTC``); exchanges trade pairs (``BTC/USD``)."""
        return symbol if "/" in symbol else f"{symbol}/{self.quote}"

    def _coin(self, pair: Any) -> str:
        coin, _, against = str(pair or "").partition("/")
        return coin if against == self.quote else str(pair or "")

    def _update(self, o: Any, client_order_id: str) -> BrokerUpdate:
        """ccxt reports cumulative ``filled``, ``average`` and fee: the OMS books each increment once."""
        status = _STATUS.get(str(o.get("status") or "open"), OrderStatus.ACCEPTED)
        filled, avg, cost = _dec(o.get("filled")), _dec(o.get("average")), _dec(o.get("cost"))
        if not avg and filled and cost:  # some exchanges give what was paid, not the average
            avg = cost / filled
        if status is OrderStatus.ACCEPTED and filled:
            status = OrderStatus.PARTIALLY_FILLED
        fees, taken = _fees(o, avg)
        return BrokerUpdate(
            client_order_id,
            str(o["id"]),
            status,
            filled,
            avg,
            fees_total=fees,
            fees_in_kind=taken,
            symbol=self._coin(o.get("symbol")),
        )

    # ------------------------------------------------------------------ sending
    def submit(self, order: BrokerOrder) -> BrokerUpdate:
        pair = self._pair(order.symbol)
        if order.order_type not in _TYPES:
            raise BrokerRejected(f"{order.order_type.value} orders are not routed to ccxt")
        market = self._ex.markets.get(pair)
        if market is None:
            raise BrokerRejected(f"{pair} is not listed at {self.venue}")
        if market.get("spot") is not True or market.get("contract"):
            raise BrokerRejected(f"{pair} is not a spot market at {self.venue}")
        params = {"clientOrderId": order.client_order_id}
        if order.order_type is not OrderType.MARKET:  # a market order trades at once or not at all
            if order.tif not in _TIF:
                raise BrokerRejected(f"{self.venue} never closes, so no order lasts for the day: ask for gtc or ioc")
            params["timeInForce"] = _TIF[order.tif]
        try:
            amount = Decimal(str(self._ex.amount_to_precision(pair, float(order.quantity))))
        except Exception as exc:  # ccxt raises for less than the market's smallest step
            raise BrokerRejected(f"{TOO_SMALL}: {type(exc).__name__}: {exc}") from exc
        try:
            price = None if order.limit_price is None else self._price(pair, market, order)
        except Exception as exc:  # ccxt raises for what is finer than the market takes: nothing was sent (R4r1-32)
            raise BrokerRejected(f"{type(exc).__name__}: {exc}") from exc
        self._check_minimum(market, order, amount, price)
        side = "buy" if order.side is Side.BUY else "sell"
        try:
            o = self._ex.create_order(
                pair, _TYPES[order.order_type], side, float(amount), None if price is None else float(price), params
            )
        except Exception as exc:
            if _refused(exc):
                raise BrokerRejected(f"{type(exc).__name__}: {exc}") from exc
            raise
        return self._update(o, order.client_order_id)

    def _price(self, pair: str, market: Any, order: BrokerOrder) -> Decimal:
        """The limit price on the market's grid: never above it for a buy, nor below it for a sale."""
        assert order.limit_price is not None
        near = Decimal(str(self._ex.price_to_precision(pair, float(order.limit_price))))
        buy = order.side is Side.BUY
        if near == order.limit_price or (near < order.limit_price) is buy:
            return near
        mode, precision = getattr(self._ex, "precisionMode", _TICK_SIZE), (market.get("precision") or {}).get("price")
        if mode == _TICK_SIZE and precision:
            tick = Decimal(str(precision))
        elif mode == _DECIMALS and precision is not None:
            tick = Decimal(1).scaleb(-int(precision))
        elif precision:
            tick = Decimal(1).scaleb(math.floor(math.log10(float(near))) - int(precision) + 1)
        else:
            return near
        return (order.limit_price / tick).to_integral_value(ROUND_DOWN if buy else ROUND_UP) * tick

    @staticmethod
    def _check_minimum(market: Any, order: BrokerOrder, amount: Decimal, price: Decimal | None) -> None:
        limits = market.get("limits") or {}
        least = _dec((limits.get("amount") or {}).get("min"))
        if amount <= 0 or (least is not None and amount < least):
            raise BrokerRejected(f"{TOO_SMALL}: {order.quantity} rounds to {amount}, below the minimum {least}")
        cost, worth = _dec((limits.get("cost") or {}).get("min")), price or order.reference_price
        if cost is not None and worth is not None and amount * worth < cost:
            raise BrokerRejected(f"{TOO_SMALL}: {amount} at {worth} is below the minimum cost {cost}")

    # ------------------------------------------------------------------ asking
    def refresh(self, ref: OrderRef) -> BrokerUpdate | None:
        if ref.broker_order_id is None:
            return self._find(ref)
        try:
            o = self._ex.fetch_order(ref.broker_order_id, self._pair(ref.symbol))
        except Exception as exc:
            if _is(exc, "OrderNotFound"):
                return None
            raise
        return self._ours(o, ref)

    def _ours(self, o: Any, ref: OrderRef) -> BrokerUpdate:
        if _client_id(o) not in ("", ref.client_order_id):
            raise RuntimeError(f"{self.venue} answered with another order ({o.get('id')})")
        return self._update(o, ref.client_order_id)

    def _find(self, ref: OrderRef) -> BrokerUpdate | None:
        """An order known only by our id. The exchange looks for it: what is missing from a page of orders says
        nothing."""
        pair, params = self._pair(ref.symbol), {"clientOrderId": ref.client_order_id}
        if VENUES[self.venue] == "order":
            try:
                return self._ours(self._ex.fetch_order("", pair, params), ref)
            except Exception as exc:
                if _is(exc, "OrderNotFound"):
                    return None
                raise
        for fetch in (self._ex.fetch_open_orders, self._ex.fetch_closed_orders):
            for o in fetch(pair, None, None, params):  # an order that is not ours: the exchange did not look for it
                return self._ours(o, ref)
        return None

    def cancel(self, ref: OrderRef) -> BrokerUpdate | None:
        if ref.broker_order_id is None:
            found = self._find(ref)
            if found is None or found.broker_order_id is None:
                return None
            ref = replace(ref, broker_order_id=found.broker_order_id)
        try:
            self._ex.cancel_order(ref.broker_order_id, self._pair(ref.symbol))
        except Exception as exc:
            if not _is(exc, "OrderNotFound"):  # over already: the report says how
                raise
        return self.refresh(ref)

    def open_orders(self) -> list[BrokerUpdate]:
        return [self._update(o, _client_id(o)) for o in self._ex.fetch_open_orders()]

    # ------------------------------------------------------------------ the account
    def _totals(self) -> dict[str, Decimal]:
        totals = self._ex.fetch_balance().get("total") or {}
        return {str(k): Decimal(str(v)) for k, v in totals.items() if v}

    def positions(self) -> dict[str, Decimal]:
        """Spot holdings as positions (free + used balance per currency, the quote currency excluded)."""
        return {k: v for k, v in self._totals().items() if k != self.quote}

    def balance(self) -> Balance:
        """Its cash alone: what the coins are worth is for whoever has their prices."""
        return Balance(self._totals().get(self.quote, Decimal(0)))
