"""What the exchanges in ``VENUES`` are really asked (R4r1-07): the installed ccxt's own classes build every request;
only the last step, sending it, is answered in memory. If a ccxt release changes how an exchange takes our order id or
is asked for an order by it, this fails before an order is lost."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from quantradar.core.types import AssetClass, OrderStatus, OrderType, Side, TimeInForce
from quantradar.execution.brokers.base import BrokerOrder, OrderRef
from quantradar.execution.brokers.ccxt import VENUES, CCXTBroker
from quantradar.execution.risk import client_order_id

ccxt = pytest.importorskip("ccxt")
OURS = client_order_id("01J9ZZZ")
# Per exchange: its name for the market, where an order goes, and how the fields we depend on are called there.
SHAPES: dict[str, dict[str, Any]] = {
    "kraken": {"id": "XXBTZUSD", "send": "AddOrder", "ours": "cl_ord_id", "size": "volume", "tif": "timeinforce"},
    "binance": {"id": "BTCUSD", "send": "order", "ours": "newClientOrderId", "size": "quantity", "tif": "timeInForce"},
    "okx": {"id": "BTC-USD", "send": "trade/order", "ours": "clOrdId", "size": "sz", "tif": "ordType"},
}
SHAPES |= {"binanceus": SHAPES["binance"], "okxus": SHAPES["okx"], "myokx": SHAPES["okx"]}
ANSWERS = {
    "kraken": {"error": [], "result": {"descr": {"order": "buy 0.02 XBTUSD @ market"}, "txid": ["O1"]}},
    "binance": {
        "orderId": 1,
        "clientOrderId": OURS,
        "symbol": "BTCUSD",
        "status": "NEW",
        "side": "BUY",
        "type": "MARKET",
    },
    "okx": {"code": "0", "data": [{"ordId": "1", "clOrdId": OURS, "instId": "BTC-USD", "sCode": "0", "side": "buy"}]},
}


def family(venue: str) -> str:
    return next(f for f in ("kraken", "binance", "okx") if f in venue)


def broker(venue: str, answer: Any = None) -> tuple[CCXTBroker, list[tuple[str, str, dict[str, Any]]]]:
    """The adapter on ccxt's own class. ``answer(path, method, params)`` answers its requests; all are noted."""
    exchange, asked = getattr(ccxt, venue)({"apiKey": "k", "secret": "c2VjcmV0", "password": "p"}), []
    market = {
        "id": SHAPES[venue]["id"], "altname": "XBTUSD", "lowercaseId": "btcusd", "symbol": "BTC/USD", "base": "BTC",
        "quote": "USD", "baseId": "BTC", "quoteId": "USD", "type": "spot", "spot": True, "margin": False, "swap": False,
        "future": False, "option": False, "contract": False, "active": True, "info": {"ordType": "market,limit,ioc"},
        "precision": {"amount": 1e-8, "price": 0.1}, "limits": {"amount": {"min": 1e-4}, "cost": {"min": 0.5}},
    }  # fmt: skip
    if venue == "binance" or venue == "binanceus":
        market["info"] = {"orderTypes": ["LIMIT", "MARKET"], "quoteOrderQtyMarketAllowed": True}
    exchange.set_markets([market])
    exchange.options["marketsByAltname"] = exchange.marketsByAltname = {"XBTUSD": exchange.markets["BTC/USD"]}

    def request(path: str, api: Any = "public", method: str = "GET", params: Any = None, *_: Any, **__: Any) -> Any:
        asked.append((path, method, dict(params[0] if isinstance(params, list) else params or {})))
        return (answer or (lambda *a: ANSWERS[family(venue)]))(path, method, asked[-1][2])

    exchange.request, exchange.load_markets = request, lambda *a, **k: exchange.markets
    return CCXTBroker(venue, live=True, api_key="k", secret="s", exchange=exchange), asked


def order(kind: OrderType = OrderType.MARKET, tif: TimeInForce = TimeInForce.DAY) -> BrokerOrder:
    limit = Decimal(60_000) if kind is OrderType.LIMIT else None
    return BrokerOrder(OURS, "BTC", AssetClass.CRYPTO, Side.BUY, Decimal("0.02"), kind, limit, None, tif)


@pytest.mark.parametrize("venue", sorted(VENUES))
def test_a_market_order_carries_our_id_and_the_quantity_in_coins(venue: str) -> None:
    b, asked = broker(venue)
    sent = b.submit(order())
    shape = SHAPES[venue]
    [(path, method, body)] = asked
    assert (path.endswith(shape["send"]) or path == "trade/batch-orders") and method == "POST"
    assert body[shape["ours"]] == OURS and Decimal(str(body[shape["size"]])) == Decimal("0.02")
    assert "quoteOrderQty" not in body and body.get("tgtCcy", "base_ccy") == "base_ccy"  # never an amount of money
    assert sent.client_order_id == OURS and sent.broker_order_id


@pytest.mark.parametrize("venue", sorted(VENUES))
@pytest.mark.parametrize("tif", [TimeInForce.GTC, TimeInForce.IOC])
def test_the_time_in_force_reaches_the_exchange(venue: str, tif: TimeInForce) -> None:
    """R4r1-20: it was dropped, and an order for now or never rested for good."""
    b, asked = broker(venue)
    b.submit(order(OrderType.LIMIT, tif))
    said = asked[0][2].get(SHAPES[venue]["tif"])
    if family(venue) == "okx":  # there it is the kind of order
        assert said == ("ioc" if tif is TimeInForce.IOC else "limit")
    elif family(venue) == "kraken" and tif is TimeInForce.GTC:
        assert said in (None, "GTC")  # which is what no word means there
    else:
        assert said == tif.value.upper()


@pytest.mark.parametrize("venue", sorted(VENUES))
def test_a_lost_order_is_asked_for_by_our_id(venue: str) -> None:
    """With nothing but our id: the exchange itself has to look, since a page of orders may not reach back to it."""

    def nothing(path: str, method: str, params: Any) -> Any:
        if family(venue) == "kraken":
            return {"error": [], "result": {"open": {}, "closed": {}, "count": 0}}
        raise ccxt.OrderNotFound("it does not exist")

    b, asked = broker(venue, nothing)
    assert b.refresh(OrderRef(OURS, None, "BTC")) is None
    if VENUES[venue] == "lists":
        assert [(p, body["cl_ord_id"]) for p, _, body in asked] == [("OpenOrders", OURS), ("ClosedOrders", OURS)]
    else:
        [(path, method, body)] = asked
        name = {"binance": "origClientOrderId", "okx": "clOrdId"}[family(venue)]
        assert path in ("order", "trade/order") and method == "GET" and body[name] == OURS
        assert not body.get("orderId") and not body.get("ordId")


@pytest.mark.parametrize("venue", sorted(VENUES))
def test_a_silent_exchange_is_not_one_without_the_order(venue: str) -> None:
    def silent(*_: Any) -> Any:
        raise ccxt.RequestTimeout("no answer")

    b, _ = broker(venue, silent)
    with pytest.raises(ccxt.RequestTimeout):
        b.refresh(OrderRef(OURS, None, "BTC"))


@pytest.mark.parametrize(
    ("venue", "code", "body"),
    [("binance", 400, {"code": -2013, "msg": "Order does not exist."}), ("okx", 200, {"code": "51603", "data": []})],
)
def test_no_such_order_is_told_from_other_errors(venue: str, code: int, body: dict[str, Any]) -> None:
    import json

    exchange = getattr(ccxt, venue)()
    with pytest.raises(ccxt.OrderNotFound):
        exchange.handle_errors(code, "", "https://x/order", "GET", {}, json.dumps(body), body, {}, "")


def test_a_kraken_order_is_found_and_read_as_kraken_writes_it() -> None:
    closed = {
        "status": "closed", "cl_ord_id": OURS, "opentm": 1.0, "vol": "0.02", "vol_exec": "0.02", "cost": "1200",
        "fee": "1.9", "price": "60000.0", "oflags": "fciq",
        "descr": {"pair": "XBTUSD", "type": "buy", "ordertype": "market", "price": "0", "price2": "0", "order": ""},
    }  # fmt: skip
    pages = {"OpenOrders": {"open": {}}, "ClosedOrders": {"closed": {"O1": closed}, "count": 1}}
    b, _ = broker("kraken", lambda path, *_: {"error": [], "result": pages[path]})
    found = b.refresh(OrderRef(OURS, None, "BTC"))
    assert found is not None and (found.status, found.symbol) == (OrderStatus.FILLED, "BTC")
    assert (found.filled_quantity, found.avg_fill_price, found.fees_total) == (Decimal("0.02"), 60_000, Decimal("1.9"))
