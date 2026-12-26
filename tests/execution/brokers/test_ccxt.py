"""P4-07: the ccxt adapter, against a fake exchange (no network, no keys). ``test_ccxt_venues`` checks the requests that
the real exchange classes make.

PAPER switches the exchange to its sandbox and refuses an exchange without one; LIVE is never built without the gate.
Quantities and prices follow the market's own precision, never past what was approved, and its minimum amount and
cost.
"""

from __future__ import annotations

import math
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from quantradar.core.audit import AuditVault
from quantradar.core.types import AssetClass, ExecutionMode, OrderStatus, OrderType, Side, TimeInForce
from quantradar.execution.brokers.base import BrokerAdapter, BrokerOrder, BrokerRejected, NotConfigured, OrderRef
from quantradar.execution.brokers.ccxt import CCXTBroker
from quantradar.execution.killswitch import KillSwitch
from quantradar.execution.modes import ExecutionModeGate
from quantradar.execution.oms import OMS
from quantradar.execution.risk import client_order_id
from quantradar.execution.store import ExecutionStore
from tests.execution.helpers import NOW, PERMISSIVE, engine, intent, market, portfolio, settings

S = OrderStatus


class FakeExchange:
    """The slice of a ccxt exchange the adapter uses. BTC/USD: amount step 0.0001 (min 0.001), price step 0.1,
    minimum cost 10."""

    def __init__(self, *, sandbox: bool = True) -> None:
        self.has_sandbox = sandbox
        self.sandbox: bool | None = None
        self.precisionMode = 4  # ccxt's TICK_SIZE
        spot = {"spot": True, "contract": False, "precision": {"amount": 0.0001, "price": 0.1}}
        self.markets: dict[str, dict[str, Any]] = {
            "BTC/USD": {**spot, "limits": {"amount": {"min": 0.001}, "cost": {"min": 10.0}}},
            "ETH/USD": {**spot, "spot": False, "contract": True, "contractSize": 10},
        }
        self.created: list[tuple[Any, ...]] = []
        self.orders: dict[str, dict[str, Any]] = {}
        self.loaded = False
        self.asked: list[tuple[str, str | None]] = []

    def set_sandbox_mode(self, on: bool) -> None:
        if not self.has_sandbox:
            raise RuntimeError("NotSupported: this exchange has no sandbox")
        self.sandbox = on

    def load_markets(self) -> dict[str, Any]:
        self.loaded = True
        return self.markets

    def market(self, symbol: str) -> dict[str, Any]:
        return self.markets[symbol]

    def amount_to_precision(self, symbol: str, amount: float) -> str:
        return f"{math.floor(amount * 10_000) / 10_000:.4f}"  # ccxt's TRUNCATE

    def price_to_precision(self, symbol: str, price: float) -> str:
        return f"{round(price, 1):.1f}"

    def create_order(self, symbol: str, kind: str, side: str, amount: float, price: float | None, params: dict) -> dict:  # type: ignore[type-arg]
        self.created.append((symbol, kind, side, amount, price, dict(params)))
        o = {
            "id": f"x-{len(self.created)}",
            "status": "open",
            "filled": 0.0,
            "average": None,
            "fee": None,
            "clientOrderId": params.get("clientOrderId"),
        }
        self.orders[o["id"]] = o
        return dict(o)

    def fetch_order(self, order_id: str, symbol: str | None = None) -> dict[str, Any]:
        self.asked.append((order_id, symbol))
        return dict(self.orders[order_id])

    def cancel_order(self, order_id: str, symbol: str | None = None) -> None:
        self.asked.append((order_id, symbol))
        self.orders[order_id]["status"] = "canceled"

    def _listed(self, params: dict[str, Any] | None, *, open_: bool) -> list[dict[str, Any]]:
        wanted = (params or {}).get("clientOrderId")
        found = [o for o in self.orders.values() if (o["status"] == "open") is open_]
        return [dict(o) for o in found if wanted in (None, o["clientOrderId"])]

    def fetch_open_orders(self, symbol: Any = None, since: Any = None, limit: Any = None, params: Any = None) -> Any:
        return self._listed(params, open_=True)

    def fetch_closed_orders(self, symbol: Any = None, since: Any = None, limit: Any = None, params: Any = None) -> Any:
        return self._listed(params, open_=False)

    def fetch_balance(self) -> dict[str, Any]:
        return {"total": {"USD": 1000.0, "BTC": 0.25, "ETH": 0.0}}


def broker(ex: FakeExchange | None = None, *, live: bool = False) -> tuple[CCXTBroker, FakeExchange]:
    ex = ex or FakeExchange()
    return CCXTBroker("kraken", live=live, api_key=None, secret=None, exchange=ex), ex


def btc(
    qty: str,
    kind: OrderType = OrderType.MARKET,
    limit: str | None = None,
    side: Side = Side.BUY,
    tif: TimeInForce = TimeInForce.GTC,
    price: str | None = None,
) -> BrokerOrder:
    at, near = (None if x is None else Decimal(x) for x in (limit, price))
    return BrokerOrder("qr-1", "BTC", AssetClass.CRYPTO, side, Decimal(qty), kind, at, None, tif, near)


def update(o: dict[str, Any], client_order_id: str = "c") -> Any:
    return broker()[0]._update(o, client_order_id)


def test_paper_is_the_sandbox_and_an_exchange_without_one_is_refused() -> None:
    b, ex = broker()
    assert isinstance(b, BrokerAdapter) and ex.sandbox is True and ex.loaded and b.live is False
    with pytest.raises(NotConfigured, match="no sandbox"):
        broker(FakeExchange(sandbox=False))
    _, live_ex = broker(FakeExchange(sandbox=False), live=True)
    assert live_ex.sandbox is None  # live never touches the sandbox switch


def test_without_credentials_no_exchange_is_built() -> None:
    with pytest.raises(NotConfigured, match="sandbox credentials"):
        CCXTBroker("kraken", live=False, api_key=None, secret=None)
    with pytest.raises(NotConfigured, match="live credentials"):
        CCXTBroker("kraken", live=True, api_key="k", secret=None)


def test_only_exchanges_that_can_be_asked_for_our_orders_are_traded() -> None:
    """R4r1-07: elsewhere an order whose answer was lost was taken for one that never arrived, while it traded."""
    with pytest.raises(NotConfigured, match="could not be asked for by our id"):
        CCXTBroker("bybit", live=False, api_key="k", secret="s", exchange=FakeExchange())


def test_amounts_are_truncated_to_the_markets_precision() -> None:
    b, ex = broker()
    sent = b.submit(btc("0.123456789", tif=TimeInForce.DAY))
    [(symbol, kind, side, amount, price, params)] = ex.created
    assert (symbol, kind, side, price) == ("BTC/USD", "market", "buy", None)
    assert amount == 0.1234 and params == {"clientOrderId": "qr-1"}  # never more than approved
    assert sent.status is S.ACCEPTED and sent.broker_order_id == "x-1"


@pytest.mark.parametrize(
    ("order", "reason"),
    [
        (btc("0.00099"), "rounds to 0.0009, below the minimum 0.001"),
        (btc("0.00001"), "rounds to 0.0000"),
        (btc("0.001", OrderType.LIMIT, "5000"), "below the minimum cost 10"),
        (btc("0.001", price="5000"), "below the minimum cost 10"),  # a market order, by what it was checked at
        (BrokerOrder("qr-1", "DOGE", AssetClass.CRYPTO, Side.BUY, Decimal(1), OrderType.MARKET), "is not listed"),
        (BrokerOrder("qr-1", "ETH", AssetClass.CRYPTO, Side.BUY, Decimal(1), OrderType.MARKET), "not a spot market"),
        (btc("1", OrderType.STOP), "orders are not routed to ccxt"),
        (btc("0.01", OrderType.LIMIT, "60000", tif=TimeInForce.DAY), "no order lasts for the day"),
    ],
)
def test_orders_the_market_cannot_take_are_rejected_before_they_are_sent(order: BrokerOrder, reason: str) -> None:
    """R4r1-32: dust was reported as sent and lost, and rested for good. R4r1-37: one contract is not one coin."""
    b, ex = broker()
    with pytest.raises(BrokerRejected, match=reason):
        b.submit(order)
    assert ex.created == []


@pytest.mark.parametrize(
    ("side", "limit", "sent"),
    [
        (Side.BUY, "60123.46", 60123.4),  # the nearest, 60123.5, is more than was approved
        (Side.SELL, "60123.44", 60123.5),
        (Side.BUY, "60123.44", 60123.4),
        (Side.SELL, "60123.46", 60123.5),
        (Side.BUY, "60123.5", 60123.5),
    ],
)
def test_a_limit_price_is_never_worse_than_the_one_approved(side: Side, limit: str, sent: float) -> None:
    b, ex = broker()
    b.submit(btc("0.01", OrderType.LIMIT, limit, side))
    assert ex.created[0][4] == sent and ex.created[0][5]["timeInForce"] == "GTC"


@pytest.mark.parametrize(
    ("mode", "precision", "limit", "sent"), [(2, 1, "60123.46", 60123.4), (3, 6, "60123.46", 60123.4)]
)
def test_it_knows_every_way_a_market_states_its_grid(mode: int, precision: int, limit: str, sent: float) -> None:
    b, ex = broker()
    ex.precisionMode, ex.markets["BTC/USD"]["precision"]["price"] = mode, precision  # decimals; significant digits
    b.submit(btc("0.01", OrderType.LIMIT, limit))
    assert ex.created[0][4] == sent


def test_cumulative_reports_map_to_statuses() -> None:
    part = update({"id": "x", "status": "open", "filled": 0.004, "average": 60_000, "fee": {"cost": 1.5}}, "qr-1")
    assert part.status is S.PARTIALLY_FILLED and part.filled_quantity == Decimal("0.004")
    assert part.avg_fill_price == Decimal(60_000) and part.fees_total == Decimal("1.5") and part.fills == ()
    assert update({"id": "x", "status": "closed", "filled": 1}).status is S.FILLED
    assert update({"id": "x", "status": "canceled"}).status is S.CANCELED
    assert update({"id": "x", "status": "canceled"}).filled_quantity is None  # unsaid, which is not nothing


def test_the_average_can_come_from_what_was_paid() -> None:
    paid = update({"id": "x", "status": "closed", "filled": 0.5, "average": None, "cost": 30_000})
    assert paid.avg_fill_price == Decimal(60_000)
    unknown = update({"id": "x", "status": "closed", "filled": 0.5})
    assert unknown.avg_fill_price is None and unknown.fees_total is None  # the OMS waits for the price


@pytest.mark.parametrize(
    ("side", "fee", "taken", "fees"),
    [
        ("buy", {"cost": 0.002, "currency": "BTC"}, "0.002", "0"),  # out of the coin bought
        ("buy", {"cost": 90.0, "currency": "USD"}, "0", "90"),
        ("sell", {"cost": 90.0, "currency": "USD"}, "0", "90"),
        ("sell", {"cost": 0.002, "currency": "BTC"}, "0", "120"),  # worth that much at the fill's price
        ("buy", {"cost": 0.1, "currency": "BNB"}, "0", None),  # what it is worth, this order cannot say
        ("buy", None, "0", None),
    ],
)
def test_a_fee_is_reported_as_it_was_taken(side: str, fee: dict[str, Any] | None, taken: str, fees: str | None) -> None:
    o = {"id": "x", "symbol": "BTC/USD", "side": side, "status": "closed", "filled": 1.0, "average": 60_000, "fee": fee}
    one = update(o)
    assert (one.filled_quantity, one.fees_in_kind) == (1, Decimal(taken))
    assert one.fees_total == (None if fees is None else Decimal(fees))
    two = update({**o, "fee": None, "fees": [fee, fee] if fee else []})
    assert two.fees_in_kind == 2 * Decimal(taken) and two.fees_total == (None if fees is None else 2 * Decimal(fees))


def test_a_refusal_is_told_from_an_unknown_outcome() -> None:
    errors = pytest.importorskip("ccxt")
    b, ex = broker()

    def answer(exc: Exception) -> None:
        def fail(*_: Any) -> Any:
            raise exc

        ex.create_order = fail  # type: ignore[method-assign]

    for name in ("InsufficientFunds", "InvalidOrder", "AuthenticationError", "NotSupported"):
        answer(getattr(errors, name)("no"))
        with pytest.raises(BrokerRejected, match=name):
            b.submit(btc("0.01"))
    unknown = ("RequestTimeout", "NetworkError", "ExchangeNotAvailable", "OnMaintenance", "BadResponse")
    for exc in (*(getattr(errors, n)("?") for n in unknown), ConnectionError("reset")):
        answer(exc)
        with pytest.raises(type(exc)):  # it may be there: the OMS asks
            b.submit(btc("0.01"))


def test_an_order_is_found_by_our_id_or_by_the_exchanges() -> None:
    errors = pytest.importorskip("ccxt")
    b, ex = broker()
    ours = OrderRef("qr-1", None, "BTC")
    assert b.refresh(ours) is None and b.cancel(ours) is None  # neither open nor closed: the exchange has none
    b.submit(btc("0.01"))
    found = b.refresh(ours)
    assert found is not None and (found.broker_order_id, found.status) == ("x-1", S.ACCEPTED)
    ex.orders["x-1"].update(status="closed", filled=0.01, average=60_000)
    closed = b.refresh(ours)
    assert closed is not None and closed.status is S.FILLED
    assert b.refresh(OrderRef("qr-1", "x-1", "BTC")) == closed and ex.asked[-1] == ("x-1", "BTC/USD")

    def no_such(*_: Any) -> Any:
        raise errors.OrderNotFound("unknown order")

    ex.fetch_order = no_such  # type: ignore[method-assign]
    assert b.refresh(OrderRef("qr-1", "x-9", "BTC")) is None

    def down(*_: Any) -> Any:
        raise errors.RequestTimeout("no answer")

    ex.fetch_order = ex.fetch_open_orders = down  # type: ignore[method-assign]
    for ref in (ours, OrderRef("qr-1", "x-1", "BTC")):
        with pytest.raises(errors.RequestTimeout):  # not an answer, so not "there is none"
            b.refresh(ref)


def test_a_cancel_that_comes_too_late_reports_what_happened() -> None:
    errors = pytest.importorskip("ccxt")
    b, ex = broker()
    b.submit(btc("0.01"))
    ex.orders["x-1"].update(status="closed", filled=0.01, average=60_000)

    def over(*_: Any) -> Any:
        raise errors.OrderNotFound("already closed")

    ex.cancel_order = over  # type: ignore[method-assign]
    report = b.cancel(OrderRef("qr-1", "x-1", "BTC"))
    assert report is not None and report.status is S.FILLED and report.filled_quantity == Decimal("0.01")


def test_our_order_ids_have_a_form_every_venue_takes() -> None:
    one, two = client_order_id("01J9ZZZ"), client_order_id("01J9ZZY")
    assert one != two and one == client_order_id("01J9ZZZ")
    assert uuid.UUID(one).hex == one and uuid.UUID(one).version == 4  # Kraken: a UUID, or at most 18 characters
    assert len(one) == 32 and one.isalnum()  # OKX: at most 32 letters and digits


def test_asking_for_every_open_order_at_once_is_allowed() -> None:
    ex = FakeExchange()
    ex.options = {"warnOnFetchOpenOrdersWithoutSymbol": True}  # type: ignore[attr-defined]
    broker(ex)
    assert ex.options == {"warnOnFetchOpenOrdersWithoutSymbol": False}  # type: ignore[attr-defined]


def test_an_answer_about_another_order_is_not_ours() -> None:
    b, ex = broker()
    b.submit(btc("0.01"))
    ex.orders["x-1"]["clientOrderId"] = "somebody-elses"
    with pytest.raises(RuntimeError, match="answered with another order"):
        b.refresh(OrderRef("qr-1", "x-1", "BTC"))


def test_the_account_is_its_spot_holdings_and_its_cash() -> None:
    b, _ = broker()
    assert b.positions() == {"BTC": Decimal("0.25")}
    worth = b.balance()
    assert worth.cash == 1000 and worth.equity is None  # what the coins are worth is for whoever has their prices
    with_key = CCXTBroker("kraken", live=False, api_key="k1", secret="s", exchange=FakeExchange())
    other = CCXTBroker("kraken", live=False, api_key="k2", secret="s", exchange=FakeExchange())
    assert with_key.account() != other.account() and "k1" not in with_key.account()


# ---------------------------------------------------------------------- through the gate
def test_live_crypto_is_refused_without_the_gate(tmp_path: Path) -> None:
    store = ExecutionStore(tmp_path / "execution.db")
    vault = AuditVault(tmp_path / "audit.db")
    only_live = {"CCXT_LIVE_API_KEY": "k", "CCXT_LIVE_SECRET": "s"}
    s = settings(ExecutionMode.PAPER, tmp_path, risk=dict(PERMISSIVE))
    gate = ExecutionModeGate(s, KillSwitch(tmp_path, store, vault), env=only_live)
    oms = OMS(store, gate, audit=vault, env=only_live)
    d = engine(**PERMISSIVE).evaluate(
        intent("BTC", quantity=0.01, asset_class=AssetClass.CRYPTO, mode=ExecutionMode.PAPER),
        portfolio(),
        market({"BTC": 60_000.0}),
        ExecutionMode.PAPER,
        NOW,
    )
    assert d.approved is not None
    event = oms.submit(d.approved)
    assert event.status is S.REJECTED and "paper credentials missing: CCXT_SANDBOX_API_KEY" in event.reason
    assert oms._adapters == {}  # no exchange object was ever built
