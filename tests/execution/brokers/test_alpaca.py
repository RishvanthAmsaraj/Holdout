"""P4-06: the Alpaca adapter, against a fake ``TradingClient`` (no network, no keys).

Paper by default: PAPER builds it with the paper credentials and ``paper=True``; the live endpoint is built only
after the gate allows LIVE, with the distinct live credentials. Reports are cumulative and booked once;
reconciliation compares orders and positions with the broker's.
"""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

pytest.importorskip("alpaca.trading.requests")

import alpaca.trading.client
from alpaca.common.exceptions import APIError
from alpaca.common.rest import RESTClient
from alpaca.trading.requests import (
    LimitOrderRequest,
    MarketOrderRequest,
    StopLimitOrderRequest,
    StopOrderRequest,
)

from quantradar.core.audit import AuditVault
from quantradar.core.clock import SimClock
from quantradar.core.config import LIVE_OPT_IN_VAR
from quantradar.core.types import AssetClass, ExecutionMode, OrderStatus, OrderType, Side, TimeInForce
from quantradar.execution.brokers.alpaca import TIMEOUT_S, AlpacaBroker, _with_timeout
from quantradar.execution.brokers.base import BrokerAdapter, BrokerOrder, BrokerRejected, NotConfigured, OrderRef
from quantradar.execution.killswitch import KillSwitch
from quantradar.execution.modes import ExecutionModeGate, LiveConfirmation
from quantradar.execution.oms import OMS
from quantradar.execution.store import ExecutionStore
from tests.execution.helpers import (
    LIVE_ENV,
    NOW,
    PARAMS,
    PERMISSIVE,
    FakeCertifications,
    certified,
    engine,
    intent,
    live_settings,
    market,
    portfolio,
    settings,
)

S = OrderStatus


@dataclass
class FakeOrder:
    id: str
    client_order_id: str
    status: str = "accepted"
    filled_qty: str | None = "0"
    filled_avg_price: str | None = None
    qty: str | None = "10"
    time_in_force: str = "day"


@dataclass
class FakePosition:
    symbol: str
    qty: str
    side: str = "long"


def api_error(status: int, message: str = "refused") -> APIError:
    """What alpaca-py raises for an HTTP error answer."""
    http = SimpleNamespace(response=SimpleNamespace(status_code=status), request=None)
    return APIError(json.dumps({"code": status * 100_000, "message": message}), http)


class FakeTradingClient:
    """The slice of ``alpaca.trading.client.TradingClient`` the adapter uses."""

    built: ClassVar[list[dict[str, Any]]] = []
    account: ClassVar[SimpleNamespace] = SimpleNamespace(id="7c1c-uuid", account_number="ACC-1")

    def __init__(self, api_key: str | None = None, secret_key: str | None = None, paper: bool = True, **_: Any):
        FakeTradingClient.built.append({"api_key": api_key, "secret_key": secret_key, "paper": paper})
        self.requests: list[Any] = []
        self.orders: dict[str, FakeOrder] = {}
        self.held: list[FakePosition] = []
        self.filters: list[Any] = []

    def submit_order(self, order_data: Any) -> FakeOrder:
        self.requests.append(order_data)
        o = FakeOrder(f"alp-{len(self.requests)}", order_data.client_order_id)
        self.orders[o.id] = o
        return o

    def get_account(self) -> SimpleNamespace:
        return self.account

    def get_order_by_id(self, order_id: str) -> FakeOrder:
        if order_id not in self.orders:
            raise api_error(404, "order not found")
        return self.orders[order_id]

    def get_order_by_client_id(self, client_id: str) -> FakeOrder:
        found = [o for o in self.orders.values() if o.client_order_id == client_id]
        if not found:
            raise api_error(404, "order not found")
        return found[0]

    def cancel_order_by_id(self, order_id: str) -> None:
        if self.get_order_by_id(order_id).status in ("filled", "canceled", "expired"):
            raise api_error(422, "order is not cancelable")
        self.orders[order_id].status = "canceled"

    def get_orders(self, filter: Any = None) -> list[FakeOrder]:
        self.filters.append(filter)
        return [o for o in self.orders.values() if o.status in ("new", "accepted", "partially_filled")]

    def get_all_positions(self) -> list[FakePosition]:
        return list(self.held)


@pytest.fixture(autouse=True)
def _fake_client(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeTradingClient.built = []
    monkeypatch.setattr(alpaca.trading.client, "TradingClient", FakeTradingClient)


def order(kind: OrderType = OrderType.MARKET, **kw: Any) -> BrokerOrder:
    return BrokerOrder("qr-1", "AAPL", AssetClass.EQUITY, Side.BUY, Decimal("2.5"), kind, tif=TimeInForce.GTC, **kw)


def test_without_credentials_nothing_is_built() -> None:
    with pytest.raises(NotConfigured, match="paper credentials"):
        AlpacaBroker(live=False, api_key=None, secret_key=None)
    with pytest.raises(NotConfigured, match="live credentials"):
        AlpacaBroker(live=True, api_key="k", secret_key="")
    assert FakeTradingClient.built == []


def test_it_speaks_the_broker_protocol() -> None:
    broker = AlpacaBroker(live=False, api_key="k", secret_key="s")
    assert isinstance(broker, BrokerAdapter) and FakeTradingClient.built == [
        {"api_key": "k", "secret_key": "s", "paper": True}
    ]


@pytest.mark.parametrize(
    ("kind", "extra", "request_type"),
    [
        (OrderType.MARKET, {}, MarketOrderRequest),
        (OrderType.LIMIT, {"limit_price": Decimal("101.5")}, LimitOrderRequest),
        (OrderType.STOP, {"stop_price": Decimal("99")}, StopOrderRequest),
        (OrderType.STOP_LIMIT, {"limit_price": Decimal("98"), "stop_price": Decimal("99")}, StopLimitOrderRequest),
    ],
)
def test_orders_are_translated_faithfully(kind: OrderType, extra: dict[str, Any], request_type: type) -> None:
    client = FakeTradingClient()
    update = AlpacaBroker(live=False, api_key=None, secret_key=None, client=client).submit(order(kind, **extra))
    [req] = client.requests
    assert isinstance(req, request_type)
    assert (req.symbol, req.qty, req.client_order_id) == ("AAPL", 2.5, "qr-1")
    assert str(getattr(req.side, "value", req.side)).lower() == "buy"
    assert str(getattr(req.time_in_force, "value", req.time_in_force)).lower() == "gtc"
    if "limit_price" in extra:
        assert req.limit_price == float(extra["limit_price"])
    assert update.status is S.ACCEPTED and update.broker_order_id == "alp-1" and update.fills == ()


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("new", S.ACCEPTED),
        ("pending_new", S.SUBMITTED),
        ("partially_filled", S.PARTIALLY_FILLED),
        ("filled", S.FILLED),
        ("done_for_day", S.EXPIRED),
        ("expired", S.EXPIRED),
        ("canceled", S.CANCELED),
        ("replaced", S.CANCELED),
        ("rejected", S.REJECTED),
        ("stopped", S.ACCEPTED),  # its trade is guaranteed and has not happened yet: it can still fill
        ("suspended", S.ACCEPTED),
        ("pending_cancel", S.ACCEPTED),
        ("something_new", S.ACCEPTED),
    ],
)
def test_statuses_map_and_quantities_stay_cumulative(status: str, expected: OrderStatus) -> None:
    update = AlpacaBroker._update(FakeOrder("alp-9", "qr-9", status, "3", "101.25"))
    assert update.status is expected and update.filled_quantity == Decimal(3)
    assert update.avg_fill_price == Decimal("101.25") and update.fees_total == Decimal(0) and update.fills == ()


@pytest.mark.parametrize(
    ("status", "filled", "tif", "expected"),
    [
        ("done_for_day", "3", "day", S.EXPIRED),
        ("done_for_day", "3", "gtc", S.ACCEPTED),  # it trades again tomorrow
        ("done_for_day", "10", "gtc", S.FILLED),
        ("calculated", "10", "day", S.FILLED),  # over for the day, its settlement being worked out
        ("calculated", "4", "day", S.EXPIRED),
    ],
)
def test_the_end_of_a_day_ends_only_what_is_over(status: str, filled: str, tif: str, expected: OrderStatus) -> None:
    order = FakeOrder("alp-9", "qr-9", status, filled, "101.25", qty="10", time_in_force=tif)
    assert AlpacaBroker._update(order).status is expected


@pytest.mark.parametrize(
    ("side", "asked", "sent"),
    [(Side.BUY, "101.2399", 101.23), (Side.SELL, "101.2301", 101.24), (Side.BUY, "0.45678", 0.4567)],
)
def test_prices_and_quantities_are_cut_to_what_alpaca_takes(side: Side, asked: str, sent: float) -> None:
    client = FakeTradingClient()
    broker = AlpacaBroker(live=False, api_key=None, secret_key=None, client=client)
    wanted = BrokerOrder(
        "qr-1", "AAPL", AssetClass.EQUITY, side, Decimal("1.12345678999"), OrderType.LIMIT, Decimal(asked)
    )
    broker.submit(wanted)
    [req] = client.requests
    assert req.limit_price == sent and req.qty == 1.123456789  # never more, nor nearer the market, than approved


def test_an_order_that_rounds_to_nothing_is_refused_before_it_is_sent() -> None:
    client = FakeTradingClient()
    broker = AlpacaBroker(live=False, api_key=None, secret_key=None, client=client)
    dust = BrokerOrder("qr-1", "AAPL", AssetClass.EQUITY, Side.BUY, Decimal("1e-12"), OrderType.MARKET)
    with pytest.raises(BrokerRejected, match="rounds to zero"):
        broker.submit(dust)
    assert client.requests == []


def test_a_refusal_is_told_from_an_unknown_outcome() -> None:
    client = FakeTradingClient()
    broker = AlpacaBroker(live=False, api_key=None, secret_key=None, client=client)

    def answer(exc: Exception) -> None:
        def fail(order_data: Any) -> Any:
            raise exc

        client.submit_order = fail  # type: ignore[method-assign]

    for status in (403, 422, 429):
        answer(api_error(status, "insufficient buying power"))
        with pytest.raises(BrokerRejected, match="insufficient buying power"):
            broker.submit(order())
    for exc in (api_error(500), api_error(504), api_error(408), TimeoutError("no answer"), ConnectionError("reset")):
        answer(exc)
        with pytest.raises(type(exc)):  # it may be there: the OMS asks
            broker.submit(order())


def test_only_a_404_means_there_is_no_such_order() -> None:
    client = FakeTradingClient()
    broker = AlpacaBroker(live=False, api_key=None, secret_key=None, client=client)
    ref = OrderRef("qr-1", None, "AAPL")
    assert broker.refresh(ref) is None and broker.cancel(ref) is None
    broker.submit(order())
    assert broker.refresh(ref) is not None and broker.refresh(OrderRef("qr-1", "alp-1", "AAPL")) is not None

    def down(*_: Any) -> Any:
        raise api_error(503, "maintenance")

    client.get_order_by_client_id = down  # type: ignore[method-assign]
    client.get_order_by_id = down  # type: ignore[method-assign]
    for asked in (ref, OrderRef("qr-1", "alp-1", "AAPL")):
        with pytest.raises(APIError):
            broker.refresh(asked)
        with pytest.raises(APIError):
            broker.cancel(asked)


def test_a_cancel_that_comes_too_late_reports_what_happened() -> None:
    client = FakeTradingClient()
    broker = AlpacaBroker(live=False, api_key=None, secret_key=None, client=client)
    broker.submit(order())
    client.orders["alp-1"].status, client.orders["alp-1"].filled_qty = "filled", "2.5"
    client.orders["alp-1"].filled_avg_price = "100"
    report = broker.cancel(OrderRef("qr-1", None, "AAPL"))  # Alpaca answers 422; our id is enough to ask
    assert report is not None and report.status is S.FILLED and report.filled_quantity == Decimal("2.5")


def test_every_request_has_a_timeout() -> None:
    seen: list[dict[str, Any]] = []
    session = SimpleNamespace(request=lambda method, url, **kw: seen.append(kw))
    client = _with_timeout(SimpleNamespace(_session=session))
    client._session.request("GET", "https://example.invalid", params={})
    assert seen == [{"timeout": TIMEOUT_S, "params": {}}]
    assert inspect.signature(RESTClient._one_request)  # where alpaca-py makes its requests, through that session
    assert "self._session.request(" in inspect.getsource(RESTClient._one_request)


def test_it_asks_for_every_open_order() -> None:
    client = FakeTradingClient()
    AlpacaBroker(live=False, api_key=None, secret_key=None, client=client).open_orders()
    assert client.filters[0].limit == 500  # Alpaca gives 50 unless asked for more


def test_live_credentials_must_open_the_account_that_was_confirmed() -> None:
    for known in ("ACC-1", "7c1c-uuid"):  # its number or its id
        assert AlpacaBroker(live=True, api_key="k", secret_key="s", account_id=known).live
    with pytest.raises(NotConfigured, match="another account"):
        AlpacaBroker(live=True, api_key="k", secret_key="s", account_id="ACC-2")
    assert AlpacaBroker(live=False, api_key="k", secret_key="s", account_id="ACC-2").live is False  # paper: any


# ---------------------------------------------------------------------- through the OMS and the gate
def _paper(tmp_path: Path, env: dict[str, str]) -> OMS:
    store = ExecutionStore(tmp_path / "execution.db")
    vault = AuditVault(tmp_path / "audit.db")
    s = settings(ExecutionMode.PAPER, tmp_path, risk=dict(PERMISSIVE))
    gate = ExecutionModeGate(s, KillSwitch(tmp_path, store, vault), env=env)
    return OMS(store, gate, audit=vault, env=env)


def _approved(mode: ExecutionMode) -> Any:
    d = engine(**PERMISSIVE).evaluate(intent(mode=mode), portfolio(), market(), mode, NOW)
    assert d.approved is not None
    return d.approved


def test_paper_mode_builds_the_paper_client_with_the_paper_keys(tmp_path: Path) -> None:
    oms = _paper(tmp_path, LIVE_ENV)
    event = oms.submit(_approved(ExecutionMode.PAPER))
    assert event.status is S.ACCEPTED and event.broker == "alpaca"
    assert FakeTradingClient.built == [
        {"api_key": "paper-key-placeholder", "secret_key": "paper-secret-placeholder", "paper": True}
    ]


def test_live_keys_alone_never_reach_an_endpoint_outside_live(tmp_path: Path) -> None:
    only_live = {k: v for k, v in LIVE_ENV.items() if "LIVE" in k}
    oms = _paper(tmp_path, only_live)
    event = oms.submit(_approved(ExecutionMode.PAPER))
    assert event.status is S.REJECTED and "paper credentials missing" in event.reason
    assert FakeTradingClient.built == []  # no client was built, paper or live


def test_the_live_endpoint_is_built_only_once_the_gate_allows_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = live_settings(monkeypatch, tmp_path)
    store = ExecutionStore(tmp_path / "execution.db")
    kill = KillSwitch(tmp_path, store)
    env = {**LIVE_ENV, LIVE_OPT_IN_VAR: "true"}
    certs = FakeCertifications(certified(tmp_path))
    strategy = SimpleNamespace(id="momentum", version="1+test", params=SimpleNamespace(model_dump=lambda mode: PARAMS))

    def oms_with(confirmation: LiveConfirmation | None) -> OMS:
        gate = ExecutionModeGate(s, kill, env=env, confirmation=confirmation, certifications=certs, clock=SimClock(NOW))
        assert gate.admit(strategy, AssetClass.EQUITY) == []
        return OMS(store, gate, env=env)

    refused = oms_with(None).submit(_approved(ExecutionMode.LIVE))
    assert refused.status is S.REJECTED and FakeTradingClient.built == []
    second = engine(**PERMISSIVE).evaluate(
        intent(mode=ExecutionMode.LIVE, quantity=11), portfolio(), market(), ExecutionMode.LIVE, NOW
    )
    assert second.approved is not None
    allowed = oms_with(LiveConfirmation("ops", "ACC-1", NOW)).submit(second.approved)
    assert allowed.status is S.ACCEPTED
    assert FakeTradingClient.built == [
        {"api_key": "live-key-placeholder", "secret_key": "live-secret-placeholder", "paper": False}
    ]


def test_cumulative_progress_and_reconciliation(tmp_path: Path) -> None:
    oms = _paper(tmp_path, LIVE_ENV)
    ours = _approved(ExecutionMode.PAPER)
    oms.submit(ours)
    adapter = oms._adapters["paper:alpaca"]
    client = adapter._client  # type: ignore[attr-defined]
    [placed] = client.orders.values()
    placed.status, placed.filled_qty, placed.filled_avg_price = "partially_filled", "4", "100"
    client.orders["alp-x"] = FakeOrder("alp-x", "qr-not-ours")
    client.held = [FakePosition("AAPL", "4"), FakePosition("TSLA", "3", "short")]
    [report] = oms.reconcile()
    assert report.updated == [ours.order_id] and report.unknown_to_us == ["qr-not-ours"]
    assert report.positions == {"AAPL": "4", "TSLA": "-3"}
    assert report.position_drift == {"TSLA": ["0", "-3"]}  # AAPL agrees with our fills
    placed.status, placed.filled_qty, placed.filled_avg_price = "filled", "10", "101.2"
    oms.reconcile()
    oms.reconcile()  # the same cumulative report again books nothing
    with oms.store.read() as conn:
        rows = conn.execute("SELECT quantity, price FROM fills ORDER BY rowid").fetchall()
    assert [(Decimal(r["quantity"]), Decimal(r["price"])) for r in rows] == [
        (Decimal(4), Decimal(100)),
        (Decimal(6), Decimal(102)),  # (10 x 101.2 - 4 x 100) / 6
    ]
    rec = oms.get(ours.order_id)
    assert rec is not None and rec.status is S.FILLED and rec.filled_quantity == 10


def test_cancel_goes_to_the_broker_and_waits_for_its_word(tmp_path: Path) -> None:
    oms = _paper(tmp_path, LIVE_ENV)
    ours = _approved(ExecutionMode.PAPER)
    oms.submit(ours)
    gone = oms.cancel(ours.order_id, "halt")
    assert gone is not None and gone.status is S.CANCELED
    client = oms._adapters["paper:alpaca"]._client  # type: ignore[attr-defined]
    assert next(iter(client.orders.values())).status == "canceled"


def test_live_refuses_to_trade_another_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(FakeTradingClient, "account", SimpleNamespace(id="other", account_number="ACC-9"))
    s = live_settings(monkeypatch, tmp_path)
    env = {**LIVE_ENV, LIVE_OPT_IN_VAR: "true"}
    store = ExecutionStore(tmp_path / "execution.db")
    confirmed = LiveConfirmation("ops", "ACC-1", NOW)
    certs = FakeCertifications(certified(tmp_path))
    switch = KillSwitch(tmp_path, store)
    gate = ExecutionModeGate(s, switch, certifications=certs, env=env, confirmation=confirmed, clock=SimClock(NOW))
    strategy = SimpleNamespace(id="momentum", version="1+test", params=SimpleNamespace(model_dump=lambda mode: PARAMS))
    assert gate.admit(strategy, AssetClass.EQUITY) == []
    event = OMS(store, gate, env=env).submit(_approved(ExecutionMode.LIVE))
    assert event.status is S.REJECTED and "another account" in event.reason
