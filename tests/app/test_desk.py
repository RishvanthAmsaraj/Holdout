"""What the dashboard's pages read besides the book: proposals and what became of them, prices, the watchlist, limits in
use, the audit record, and what was tried for a certification. All of it is read-only."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from quantradar.app import desk
from quantradar.app.api import create_app
from quantradar.core.clock import SimClock
from quantradar.core.storage.lake import LAKE_DIR, Lake
from quantradar.core.types import AssetClass, ExecutionMode, OrderStatus, OrderType, Origin, Side
from quantradar.data_hub.connectors.base import daily_bar_frame
from quantradar.data_hub.pit_store import PITStore
from quantradar.execution import closing
from quantradar.execution.killswitch import KillSwitchError, Place
from quantradar.execution.risk import Quote
from quantradar.execution.runtime import ExecutionRuntime
from quantradar.execution.snapshots import account_portfolio
from quantradar.execution.wire import Balance
from quantradar.quant.audit.certify import CertificationPolicy, CertificationStore, certify
from quantradar.quant.audit.trials import TrialRegistry
from quantradar.quant.runner import run_grid
from quantradar.radar.store import RadarStore
from tests.app.test_api import BASE, signal
from tests.execution import helpers as h

NOW = h.NOW


def bars(symbol: str, closes: list[float]) -> pd.DataFrame:
    ends = pd.Series(pd.date_range(end=NOW - timedelta(days=1), periods=len(closes), freq="D"))
    c = np.asarray(closes)
    return pd.DataFrame(
        {"symbol": symbol, "timeframe": "1d", "bar_start": ends - pd.Timedelta(hours=6), "bar_end": ends, "open": c,
         "high": c + 1, "low": c - 1, "close": c, "volume": 1e6, "knowledge_ts": ends, "source": "test"}
    )  # fmt: skip


@pytest.fixture
def world(tmp_path: Path) -> tuple[ExecutionRuntime, TestClient]:
    """An order that filled, one the risk engine refused, one waiting for a person, and one resting."""
    clock = SimClock(NOW)
    risk = {**h.PERMISSIVE, "symbol_denylist": ["BAD"]}
    rt = h.runtime(tmp_path, risk=risk, clock=clock)
    prices = h.market({"AAPL": 100.0, "BAD": 5.0, "MSFT": 50.0})
    for asked in (
        h.intent("AAPL", Side.BUY, 10, hypothesis='It says "decision":"REJECT" here.'),
        h.intent("BAD", Side.BUY, 1),
        h.intent("MSFT", Side.BUY, 2, origin=Origin.AGENT),
    ):
        rt.service.submit_intent(asked, h.portfolio(), prices, NOW)
    rt.oms.on_bar("AAPL", NOW + timedelta(minutes=1), 101.0, 102.0, 100.0, 0.01, 1e6)
    rt.service.submit_intent(h.intent("MSFT", Side.BUY, 3), h.portfolio(), prices, NOW)
    PITStore(Lake(tmp_path / LAKE_DIR)).ingest_bars(bars("AAPL", [100.0, 101.0, 104.0]), fetched_at=NOW)
    radar = RadarStore(tmp_path / "radar.db")
    radar.add_to_watchlist("NVDA", "equity", "operator")
    radar.insert_signal(signal(0))
    app = create_app(h.settings(ExecutionMode.SHADOW, tmp_path, risk=risk), data_dir=tmp_path, clock=clock)
    return rt, TestClient(app, base_url=BASE)


def test_every_proposal_is_listed_with_what_became_of_it(world: tuple[ExecutionRuntime, TestClient]) -> None:
    _, c = world
    page = c.get("/api/proposals").json()
    resting, waiting, refused, filled = page["proposals"]
    assert page["count"] == 4 and page["next"] is None
    assert (filled["symbol"], filled["decision"], filled["order"]["status"]) == ("AAPL", "APPROVE", "FILLED")
    assert filled["order"]["filled"] == 10 and filled["order"]["price"] == pytest.approx(101.0, rel=0.01)
    assert (refused["decision"], refused["failed"], refused["order"]) == ("REJECT", ["symbol_lists"], None)
    assert waiting["decision"] == "REQUIRE_CONFIRMATION" and waiting["approval"]["status"] == "pending"
    assert resting["order"]["status"] == "ACCEPTED" and resting["approval"] is None


def test_proposals_are_paged_and_filtered(world: tuple[ExecutionRuntime, TestClient]) -> None:
    _, c = world

    def symbols(**query: Any) -> list[str]:
        return [p["symbol"] for p in c.get("/api/proposals", params=query).json()["proposals"]]

    first = c.get("/api/proposals", params={"limit": 3}).json()
    assert len(first["proposals"]) == 3 and symbols(limit=3, before=first["next"]) == ["AAPL"]
    assert symbols(symbol="MSFT") == ["MSFT", "MSFT"] and symbols(symbol="NONE") == []
    assert symbols(decision="REJECT") == ["BAD"]  # a hypothesis that spells it out is no match
    assert symbols(decision="REQUIRE_CONFIRMATION", symbol="MSFT") == ["MSFT"]
    assert c.get("/api/proposals", params={"decision": "MAYBE"}).status_code == 422


def test_a_ticket_tells_the_whole_path(world: tuple[ExecutionRuntime, TestClient]) -> None:
    rt, c = world
    *_, refused, filled = c.get("/api/proposals").json()["proposals"]
    t = c.get(f"/api/proposals/{filled['seq']}").json()
    assert [s["status"] for s in t["steps"]] == ["NEW", "SUBMITTED", "ACCEPTED", "FILLED"]
    assert [f["quantity"] for f in t["fills"]] == [10] and t["mode"] == "SHADOW"
    size = next(r for r in t["rules"] if r["rule"] == "max_order_notional")
    assert (
        size["passed"]
        and size["value"] == pytest.approx(0.01)
        and size["limit"] == h.PERMISSIVE["max_order_notional_pct"]
    )
    assert rt.audit is not None
    [record] = [r for r in rt.audit.records("risk.evaluation") if r.seq == filled["seq"]]
    assert t["record"] == {"seq": record.seq, "hash": record.hash, "previous": record.prev_hash, "at": record.ts}
    t = c.get(f"/api/proposals/{refused['seq']}").json()
    assert t["steps"] == t["fills"] == [] and [r["rule"] for r in t["rules"] if not r["passed"]] == ["symbol_lists"]
    other = next(r.seq for r in rt.audit.records("order.transition"))
    assert c.get(f"/api/proposals/{other}").status_code == c.get("/api/proposals/999999").status_code == 404


def test_prices_come_from_the_lake_with_our_fills_on_them(world: tuple[ExecutionRuntime, TestClient]) -> None:
    _, c = world
    got = c.get("/api/market/chart", params={"symbol": "AAPL"}).json()
    assert [b["close"] for b in got["bars"]] == [100.0, 101.0, 104.0] and got["bars"][0]["high"] == 101.0
    assert [(f["side"], f["quantity"]) for f in got["fills"]] == [("buy", 10.0)]
    assert c.get("/api/market/chart", params={"symbol": "NONE"}).json()["bars"] == []


def test_what_is_held_keeps_its_last_price(tmp_path: Path) -> None:
    """R5g-03: weeks after the last quote it is still worth that, not what was paid for it."""
    clock = SimClock(NOW)
    rt = h.runtime(tmp_path, clock=clock)
    rt.service.submit_intent(h.intent("AAPL", Side.BUY, 10), h.portfolio(), h.market({"AAPL": 100.0}), NOW)
    rt.oms.on_bar("AAPL", NOW, 100.0, 100.0, 100.0, 0.0, 1e6)
    RadarStore(tmp_path / "radar.db").record_price("AAPL", NOW, 60.0, "t", asset_class="equity")
    PITStore(Lake(tmp_path / LAKE_DIR)).ingest_bars(bars("AAPL", [70.0, 75.0]), fetched_at=NOW)  # of the day before
    for days in (1, 30):
        app = create_app(h.settings(data_dir=tmp_path), data_dir=tmp_path, clock=SimClock(NOW + timedelta(days=days)))
        book = TestClient(app, base_url=BASE).get("/api/portfolio").json()
        [held] = book["positions"]
        assert (held["mark"], datetime.fromisoformat(held["mark_time"])) == (60.0, NOW), days
        assert book["equity"] == pytest.approx(99_600, abs=5)
        [seen] = TestClient(app, base_url=BASE).get("/api/market/symbols").json()["symbols"]
        assert (seen["last"], datetime.fromisoformat(seen["at"])) == (60.0, NOW), days


def test_one_symbols_bars_are_one_vendors(tmp_path: Path) -> None:
    """R3r8-03: where one vendor stopped, the other's prices went on, and the chart jumped."""
    store = PITStore(Lake(tmp_path / LAKE_DIR))
    for vendor, closes in (("yahoo", [100.0, 101.0, 102.0]), ("stooq", [25.0, 25.5])):
        days = pd.bdate_range(NOW.date() - timedelta(days=9), periods=len(closes))
        raw = pd.DataFrame({k: closes for k in ("Open", "High", "Low", "Close")} | {"Volume": 1.0}, days)
        store.ingest_bars(daily_bar_frame(raw, "AAPL", vendor, tz="America/New_York"), fetched_at=NOW)
    radar = RadarStore(tmp_path / "radar.db")

    def closes_of(source: str) -> list[float]:
        return [b["close"] for b in desk.Prices(tmp_path, radar, source).daily(["AAPL"], NOW, 60)["AAPL"]]

    assert closes_of("") == closes_of("yahoo") == closes_of("nobody") == [100.0, 101.0, 102.0]
    assert closes_of("stooq") == [25.0, 25.5]


def test_without_a_lake_the_radars_quotes_do(tmp_path: Path) -> None:
    radar = RadarStore(tmp_path / "radar.db")
    for hours, price in ((50, 10.0), (26, 11.0), (25, 12.0), (1, 13.0)):
        radar.record_price("AAPL", NOW - timedelta(hours=hours), price, "test")
    got = desk.Prices(tmp_path, radar).daily(["AAPL"], NOW, 30)["AAPL"]
    assert [b["close"] for b in got] == [10.0, 12.0, 13.0]  # the last quote of each day
    assert desk.Prices(tmp_path, radar).daily(["AAPL"], NOW - timedelta(hours=2), 30)["AAPL"][-1]["close"] == 12.0


def test_what_is_held_and_watched(world: tuple[ExecutionRuntime, TestClient]) -> None:
    _, c = world
    rows = {s["symbol"]: s for s in c.get("/api/market/symbols").json()["symbols"]}
    assert set(rows) == {"AAPL", "NVDA"}
    aapl = rows["AAPL"]
    assert (aapl["quantity"], aapl["last"], aapl["closes"]) == (10, 104.0, [100.0, 101.0, 104.0])
    assert aapl["change"] == pytest.approx(104 / 101 - 1) and aapl["view"]["direction"] == "long"
    assert rows["NVDA"]["last"] is None and rows["NVDA"]["change"] is None and rows["NVDA"]["view"] is None


def test_how_much_of_each_limit_is_in_use(world: tuple[ExecutionRuntime, TestClient]) -> None:
    _, c = world
    used = {u["rule"]: (u["value"], u["limit"]) for u in c.get("/api/risk/usage").json()["usage"]}
    assert used["max_position_weight"] == (pytest.approx(0.0104, rel=0.02), h.PERMISSIVE["max_position_weight"])
    assert used["max_open_positions"][0] == 2 and used["crypto_cap"][0] == 0  # with the order that rests
    assert used["max_gross_exposure"][0] == pytest.approx(0.0119, rel=0.02)
    limits = h.limits()
    held = {"AAPL": (100.0, 100.0), "TSLA": (-50.0, 100.0), "BTC": (20.0, 100.0)}
    book = h.portfolio(80_000, held, sod=100_000, hwm=160_000, crypto=("BTC",))
    values = {u["rule"]: u["value"] for u in desk.usage(book, limits)}
    assert values == {
        "max_position_weight": pytest.approx(10_000 / 80_000),
        "max_gross_exposure": pytest.approx(17_000 / 80_000),
        "max_net_exposure": pytest.approx(7_000 / 80_000),
        "crypto_cap": pytest.approx(2_000 / 80_000),
        "max_open_positions": 3,
        "daily_loss": pytest.approx(0.2),
        "drawdown_breaker": pytest.approx(0.5),
    }
    assert desk.usage(h.portfolio(0), limits) == []


def test_the_audit_record_can_be_read_and_checked(world: tuple[ExecutionRuntime, TestClient]) -> None:
    rt, c = world
    assert rt.audit is not None
    page = c.get("/api/audit", params={"limit": 2}).json()
    head, before = page["records"]
    assert head["previous"] == before["hash"] and (head["seq"], head["hash"]) == rt.audit.head()
    older = c.get("/api/audit", params={"limit": 200, "before": page["next"]}).json()
    assert [r["seq"] for r in older["records"]] == list(range(before["seq"] - 1, 0, -1)) and older["next"] is None
    assert c.get("/api/audit/verify").json() == {"ok": True, "records": head["seq"], "errors": []}
    lines = rt.audit.jsonl_path.read_text().splitlines()
    first = json.loads(lines[0])
    rt.audit.jsonl_path.write_text("\n".join([json.dumps({**first, "ts": "2020-01-01"}), *lines[1:]]) + "\n")
    assert c.get("/api/audit/verify").json()["ok"] is False


def test_one_idea_in_full(world: tuple[ExecutionRuntime, TestClient]) -> None:
    _, c = world
    [short] = c.get("/api/radar/signals").json()["signals"]
    whole = c.get(f"/api/radar/signals/{short['signal_id']}").json()
    assert whole["symbol"] == "AAPL" and "provenance" in whole and "attribution" in whole
    assert c.get("/api/radar/signals/nothing").status_code == 404


def test_every_variant_that_was_tried_is_shown(tmp_path: Path) -> None:
    from quantradar.data_hub.synthetic import gbm

    frame, grid = gbm(400, seed=3), [{"lookback": n} for n in (10, 20, 40)]
    registry = TrialRegistry(tmp_path / "research" / "trials.db")
    run_grid("momentum", grid, frame, registry=registry, dataset="test")
    run_grid("momentum", [{"lookback": 5}], gbm(400, seed=4), registry=registry, dataset="other bars")
    policy = CertificationPolicy(min_trades_warn=1)
    report = certify("momentum", frame, grid=grid, registry=registry, dataset="test", policy=policy)
    store = CertificationStore(tmp_path / "research" / "certifications.db")
    store.save(report)
    app = create_app(h.settings(ExecutionMode.SHADOW, tmp_path), data_dir=tmp_path, clock=SimClock(NOW))
    c = TestClient(app, base_url=BASE)
    [listed] = c.get("/api/certifications").json()["certifications"]
    got = c.get(f"/api/certifications/{listed['id']}/tried", params={"points": 50}).json()
    assert {t["params"]["lookback"] for t in got["tried"]} == {10, 20, 40}  # not the ones on other bars
    [chosen] = [t for t in got["tried"] if t["chosen"]]
    assert chosen["params"] == report.params and len(chosen["curve"]) == 50
    assert chosen["curve"][-1] == pytest.approx(report.metrics["total_return"], abs=1e-3)
    assert c.get("/api/certifications/99/tried").status_code == 404


def test_crypto_is_counted_as_crypto() -> None:
    book = h.portfolio(positions={"ETH": (10.0, 100.0)}, crypto=("ETH",))
    assert book.positions["ETH"].asset_class is AssetClass.CRYPTO
    assert {u["rule"]: u["value"] for u in desk.usage(book, h.limits())}["crypto_cap"] == pytest.approx(0.01)


# ---------------------------------------------------------------------- the figures are the engine's (R5-01, R5-02)
def paper_app(tmp_path: Path, fake: h.FakeBroker, mode: ExecutionMode = ExecutionMode.PAPER) -> tuple[Any, TestClient]:
    """A process that trades on a practice account, and the dashboard's, which has no keys."""
    clock = SimClock(NOW)
    rt = h.runtime(tmp_path, mode=mode, env=h.LIVE_ENV, clock=clock, adapters={"paper:alpaca": fake})
    app = create_app(h.settings(mode, tmp_path, risk=dict(h.PERMISSIVE)), data_dir=tmp_path, clock=clock)
    return rt, TestClient(app, base_url=BASE)


def test_on_a_real_account_the_figures_are_the_accounts(tmp_path: Path) -> None:
    fake = h.FakeBroker(fills_at_once=True)
    rt, c = paper_app(tmp_path, fake)
    nothing = c.get("/api/portfolio").json()
    assert nothing["account"] and nothing["equity"] is nothing["cash"] is nothing["seen_at"] is None
    assert c.get("/api/risk/usage").json()["usage"] is None and c.get("/api/portfolio/equity").json()["points"] == []
    fake.worth, fake.held = Balance(h.D(9_000), h.D(10_000), h.D(10_500)), {"MSFT": h.D(10)}
    prices = {"MSFT": Quote(h.D(100), NOW)}
    account_portfolio(rt.store, rt.oms.accounts(), rt.service.last_fill(), NOW, prices, mode=ExecutionMode.PAPER)
    rt.service.submit_intent(h.intent(mode=ExecutionMode.PAPER), h.portfolio(), h.market(), NOW)  # 10 AAPL at 100
    RadarStore(tmp_path / "radar.db").record_price("AAPL", NOW, 70.0, "test")
    book = c.get("/api/portfolio").json()
    assert (book["equity"], book["cash"], book["seen_at"]) == (9_700, 8_000, NOW.isoformat())
    assert book["total_pnl"] == -300 and {p["symbol"]: p["avg_cost"] for p in book["positions"]} == {
        "MSFT": None,  # the account had it before us
        "AAPL": 100,
    }
    page = c.get("/api/risk/usage").json()
    used = {u["rule"]: u["value"] for u in page["usage"]}
    assert page["seen_at"] == NOW.isoformat() and used["max_position_weight"] == pytest.approx(1_000 / 9_700)
    assert used["daily_loss"] == pytest.approx(1 - 9_700 / 10_500)
    assert {s["symbol"]: s["quantity"] for s in c.get("/api/market/symbols").json()["symbols"]} == {
        "AAPL": 10,
        "MSFT": 10,
    }
    assert c.get("/api/portfolio/equity").json() == {
        "start": 10_000, "points": [{"day": NOW.date().isoformat(), "equity": 10_000}],
    }  # fmt: skip


def test_a_loss_since_the_last_fill_shows_in_the_limits(
    world: tuple[ExecutionRuntime, TestClient], tmp_path: Path
) -> None:
    _, c = world
    RadarStore(tmp_path / "radar.db").record_price("AAPL", NOW, 41.0, "test")  # bought at 101
    used = {u["rule"]: u["value"] for u in c.get("/api/risk/usage").json()["usage"]}
    assert used["daily_loss"] == used["drawdown_breaker"] == pytest.approx(0.006, rel=0.05)
    assert c.get("/api/portfolio").json()["total_pnl"] == pytest.approx(-600, rel=0.05)


# ---------------------------------------------------------------------- days and prices (R5-03)
def test_a_bar_is_named_by_its_session_and_the_newest_price_shows(tmp_path: Path) -> None:
    """A vendor's daily bar ends at the exchange's midnight: the next day already, by its date in UTC."""
    noon = datetime(2026, 12, 24, 17, 30, tzinfo=UTC)  # Thursday, 12:30 in New York
    sessions = pd.DatetimeIndex(["2026-12-21", "2026-12-22", "2026-12-23"])
    raw = pd.DataFrame({k: [98.0, 99.0, 100.0] for k in ("Open", "High", "Low", "Close")} | {"Volume": 1}, sessions)
    store = PITStore(Lake(tmp_path / LAKE_DIR))
    store.ingest_bars(daily_bar_frame(raw, "AAPL", "test", tz="America/New_York"), fetched_at=noon)
    store.ingest_bars(daily_bar_frame(raw, "kraken:BTC/USD", "test", tz="UTC"), fetched_at=noon)
    radar = RadarStore(tmp_path / "radar.db")
    radar.add_to_watchlist("AAPL", "equity", "operator")
    radar.add_to_watchlist("BTC", "crypto", "operator")
    prices = desk.Prices(tmp_path, radar)
    for symbol in ("AAPL", "BTC"):  # in the lake a coin goes by its exchange and pair
        assert [b["day"] for b in prices.daily([symbol], noon, 30)[symbol]] == [
            "2026-12-21",
            "2026-12-22",
            "2026-12-23",
        ]
    [aapl, _] = desk.watching(radar, prices, {}, noon)
    assert (aapl["last"], aapl["change"]) == (100.0, pytest.approx(1 / 99))
    radar.record_price("AAPL", noon - timedelta(hours=22), 77.0, "test")  # yesterday's session: the bar has it
    assert desk.watching(radar, prices, {}, noon)[0]["last"] == 100.0
    radar.record_price("AAPL", noon - timedelta(seconds=20), 81.5, "test")
    [aapl, _] = desk.watching(radar, prices, {}, noon)
    assert (aapl["last"], aapl["at"]) == (81.5, (noon - timedelta(seconds=20)).isoformat())
    assert aapl["change"] == pytest.approx(81.5 / 100 - 1)


def test_a_fill_is_drawn_on_the_day_it_was_made(world: tuple[ExecutionRuntime, TestClient]) -> None:
    rt, c = world
    with rt.store.write() as conn:  # 20:00 in New York: the next day by UTC
        conn.execute("UPDATE fills SET ts = '2026-03-03T01:00:00+00:00'")
    [fill] = c.get("/api/market/chart", params={"symbol": "AAPL"}).json()["fills"]
    assert fill["day"] == "2026-03-02"


# ---------------------------------------------------------------------- live, and after a halt (R5-04, R5-05)
def test_what_is_known_of_live_trading_is_said_and_nothing_else(tmp_path: Path) -> None:
    rt, c = paper_app(tmp_path, h.FakeBroker(fills_at_once=True))
    r = c.get("/api/risk").json()
    assert "live_blockers" not in r and r["last_order"] is None and r["halt"] is None
    rt.service.submit_intent(h.intent(mode=ExecutionMode.PAPER), h.portfolio(), h.market(), NOW)
    last = c.get("/api/risk").json()["last_order"]
    assert (last["side"], last["symbol"], last["quantity"], last["status"]) == ("buy", "AAPL", 10, "FILLED")


def test_what_a_halt_left_is_shown_until_it_is_settled(tmp_path: Path) -> None:
    fake = h.FakeBroker()
    rt, c = paper_app(tmp_path, fake)
    out = rt.service.submit_intent(h.intent(mode=ExecutionMode.PAPER), h.portfolio(), h.market(), NOW)
    assert out.order is not None
    header = {"X-Holdout-Action": "engage-kill-switch"}
    refused = c.post("/api/kill-switch/engage", json={"reason": "stop it"}, headers=header)  # no keys here
    assert refused.status_code == 500 and "may still fill" in refused.json()["detail"]
    for _ in range(2):  # it does not go away by itself
        r = c.get("/api/risk").json()
        assert r["kill_switch"]["engaged"] and r["halt"]["cancelled"] == r["halt"]["settled"] == 0
        assert [line for line in r["halt"]["left"] if out.order.order_id in line and "may still fill" in line]
    fake.report(rt.oms.open_orders()[0].client_order_id, OrderStatus.CANCELED, 0, None)
    rt.oms.reconcile()
    halt = c.get("/api/risk").json()["halt"]
    assert halt["settled"] == 1 and ["cannot be asked" in line for line in halt["left"]] == [True]  # that is still so
    rt.kill_switch.clear("tester", "over", interactive=True)
    assert c.get("/api/risk").json()["halt"] is None


def flattening(tmp_path: Path, fake: h.FakeBroker) -> tuple[Any, TestClient]:
    _, c = paper_app(tmp_path, fake)
    halt = {"kill_switch_flatten": True}
    rt = h.runtime(
        tmp_path, mode=ExecutionMode.PAPER, env=h.LIVE_ENV, clock=SimClock(NOW), adapters={"paper:alpaca": fake},
        risk=dict(h.PERMISSIVE), execution=halt,
    )  # fmt: skip
    rt.service.submit_intent(h.intent(quantity=10, mode=ExecutionMode.PAPER), h.portfolio(), h.market(), NOW)
    return rt, c


def test_a_position_is_settled_when_the_account_no_longer_holds_it(tmp_path: Path) -> None:
    """R5r2-01: our close of 10 had filled and our book was empty, so the page said "all of it": the account held 15."""
    fake = h.FakeBroker(fills_at_once=True)
    rt, c = flattening(tmp_path, fake)
    fake.held["AAPL"] += 15  # bought by hand
    with pytest.raises(KillSwitchError):
        rt.service.engage("me", "stop")
    for _ in range(2):
        halt = c.get("/api/risk").json()["halt"]
        [line] = halt["left"]
        assert "AAPL: 15 still held" in line and (halt["settled"], halt["flattened"]) == (0, False)
        rt.oms.reconcile()  # it changes nothing about that
    fake.held["AAPL"] = h.D(0)  # sold by hand; whoever trades next asks the account, and says so
    account_portfolio(
        rt.store, rt.oms.accounts(), rt.service.last_fill(), NOW + timedelta(minutes=1), {}, mode=ExecutionMode.PAPER
    )
    halt = c.get("/api/risk").json()["halt"]
    assert halt["left"] == [] and halt["settled"] == 1


def test_a_second_halt_without_keys_forgets_nothing(tmp_path: Path) -> None:
    """The dashboard's button, pressed after a halt that could ask the account: it named the 15 shares no more."""
    fake = h.FakeBroker(fills_at_once=True)
    rt, c = flattening(tmp_path, fake)
    fake.held["AAPL"] += 15
    with pytest.raises(KillSwitchError):
        rt.service.engage("me", "stop")
    header = {"X-Holdout-Action": "engage-kill-switch"}
    c.post("/api/kill-switch/engage", json={"reason": "again"}, headers=header)
    left = c.get("/api/risk").json()["halt"]["left"]
    assert any("AAPL: 15 still held" in line for line in left), left
    assert len(left) == len(set(left))


def told(*halts: Place) -> list[dict[str, Any]]:
    """What several halts said of their places, given the oldest first."""
    noted = [{"ts_event": f"2026-12-0{k}T00:00:00+00:00", "places": [asdict(p)]} for k, p in enumerate(halts, 1)]
    return desk._places(noted[::-1])


def test_whoever_could_ask_the_broker_has_the_last_word() -> None:
    """Halts with keys and without, in any order: the page kept the first reason, or lost what somebody else has."""
    blind = Place("PAPER", "alpaca", left={"AAPL": "it cannot be asked", "XOM": "nor this"}, problems=["no keys"])
    asked = Place("PAPER", "alpaca", "alpaca", waiting={"AAPL": "its close waits"}, not_ours=["MSFT 7"], there={})
    for halts in ((blind, asked), (asked, blind), (blind, asked, blind)):
        [place] = told(*halts)
        assert place["why"] == {"AAPL": "its close waits", "XOM": "nor this"} and place["venue"] == "alpaca"
        assert place["not_ours"] == ["MSFT 7"] and place["there"] == {}
        assert place["problems"] == ([] if halts[-1] is asked else ["no keys"])
    down = Place("PAPER", "alpaca", "alpaca", may_fill={"client id a": "503", "ord-1": "503"})
    [place] = told(down, Place("PAPER", "alpaca", "alpaca", cancelled=["client id a"]))
    assert place["may_fill"] == {"ord-1": "503"}
    [place] = told(down, blind)  # nobody has asked the account since the first: a look at it after that counts
    assert place["at"].startswith("2026-12-01")


def test_a_store_that_can_be_read_again_is_no_problem_any_more() -> None:
    locked = Place("PAPER", "order store", problems=["it cannot be read"])
    assert told(locked, Place("PAPER", "alpaca", "alpaca"))[0]["broker"] == "alpaca"
    assert told(locked, locked)[0]["problems"] == ["it cannot be read"]


def test_two_exchanges_are_two_places() -> None:
    first = Place("PAPER", "ccxt", "binance", left={"BTC": "2 still held"}, there={"BTC": "2"})
    places = told(first, Place("PAPER", "ccxt", "okx", there={}))
    assert [(p["venue"], p["why"]) for p in places] == [("binance", {"BTC": "2 still held"}), ("okx", {})]


def test_an_order_that_fills_after_a_halt_is_told(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R5r2-01: it could not be cancelled, and once it was over it counted as settled, also when it had filled."""
    monkeypatch.setattr(closing, "FILL_WAIT_S", 0.0)
    fake = h.FakeBroker(fills_at_once=True)
    rt, c = flattening(tmp_path, fake)
    fake.fills_at_once = False
    resting = h.intent("MSFT", quantity=3, mode=ExecutionMode.PAPER)
    out = rt.service.submit_intent(resting, h.portfolio(), h.market({"MSFT": 100.0}), NOW)
    assert out.order is not None
    fake.cancel_error = TimeoutError("read timed out")
    with pytest.raises(KillSwitchError):
        rt.service.engage("me", "stop")
    left = c.get("/api/risk").json()["halt"]["left"]
    assert [("may still fill" in x, "AAPL: 10 still held" in x) for x in left] == [(True, False), (False, True)]
    for o in fake.submitted[1:]:  # the close trades, and so does the order that could not be cancelled
        fake.report(o.client_order_id, OrderStatus.FILLED, float(o.quantity), 100.0)
    fake.held = {"MSFT": h.D(3)}
    rt.oms.reconcile()
    halt = c.get("/api/risk").json()["halt"]
    assert halt["settled"] == 1 and len(halt["left"]) == 1
    assert f"order {out.order.order_id} filled after the halt: buy 3 MSFT" in halt["left"][0]


def test_not_every_position_was_closed_when_an_order_fills_later(tmp_path: Path) -> None:
    fake = h.FakeBroker(fills_at_once=True)
    rt, c = flattening(tmp_path, fake)
    limit = h.intent("MSFT", quantity=3, mode=ExecutionMode.PAPER, order_type=OrderType.LIMIT, limit_price=99)
    rt.service.submit_intent(limit, h.portfolio(), h.market({"MSFT": 100.0}), NOW)
    fake.cancel_error = TimeoutError("read timed out")
    with pytest.raises(KillSwitchError):
        rt.service.engage("me", "stop")
    assert c.get("/api/risk").json()["halt"]["flattened"]
    fake.report(fake.submitted[1].client_order_id, OrderStatus.FILLED, 3, 99.0)
    fake.held["MSFT"] = h.D(3)
    rt.oms.reconcile()
    halt = c.get("/api/risk").json()["halt"]
    assert not halt["flattened"] and "filled after the halt: buy 3 MSFT" in halt["left"][0]


def test_what_had_filled_before_a_halt_is_not_news(tmp_path: Path) -> None:
    fake = h.FakeBroker()
    rt, c = paper_app(tmp_path, fake)
    out = rt.service.submit_intent(h.intent(mode=ExecutionMode.PAPER), h.portfolio(), h.market(), NOW)
    assert out.order is not None
    rt.oms.apply(fake.report(fake.submitted[0].client_order_id, OrderStatus.PARTIALLY_FILLED, 4, 100.0))
    fake.cancel_error = TimeoutError("read timed out")
    with pytest.raises(KillSwitchError):
        rt.service.engage("me", "stop")
    fake.report(fake.submitted[0].client_order_id, OrderStatus.CANCELED, 4, 100.0)
    rt.oms.reconcile()
    halt = c.get("/api/risk").json()["halt"]
    assert halt["left"] == [] and halt["settled"] == 1


def test_an_account_that_was_not_asked_since_settles_nothing(tmp_path: Path) -> None:
    """Another terminal has the keys of one broker only: what is held at the other is not gone for that."""
    fake = h.FakeBroker(fills_at_once=True)
    rt, c = flattening(tmp_path, fake)
    fake.held["AAPL"] += 15
    with pytest.raises(KillSwitchError):
        rt.service.engage("me", "stop")
    fake.held["AAPL"] = h.D(0)
    accounts, later = rt.oms.accounts(), NOW + timedelta(minutes=1)
    for broker, left in (("ccxt", 1), ("alpaca", 0)):
        seen = {broker: accounts["alpaca"]}
        account_portfolio(rt.store, seen, rt.service.last_fill(), later, {}, mode=ExecutionMode.PAPER)
        assert len(c.get("/api/risk").json()["halt"]["left"]) == left


def test_a_coins_prices_are_in_dollars(tmp_path: Path) -> None:
    """R5r2-02: with BTC/EUR stored beside BTC/USD, the chart showed euros and the rail a rise of 18%."""
    days = pd.bdate_range(NOW.date() - timedelta(days=9), periods=3)
    store, radar = PITStore(Lake(tmp_path / LAKE_DIR)), RadarStore(tmp_path / "radar.db")

    def put(pair: str, close: float) -> None:
        raw = pd.DataFrame({k: close for k in ("Open", "High", "Low", "Close")} | {"Volume": 1.0}, days)
        store.ingest_bars(daily_bar_frame(raw, pair, "test", tz="UTC"), fetched_at=NOW)

    def shown(*coins: str) -> float | None:
        prices = desk.Prices(tmp_path, radar, coins=(coins[0], coins[1]))
        bars = prices.daily(["BTC"], NOW, 60).get("BTC")
        return bars[-1]["close"] if bars else None

    put("binance:BTC/EUR", 85.0)
    assert shown("kraken", "USD") is None  # no price is better than one in another currency
    put("okx:BTC/USDT", 99.0)
    assert shown("kraken", "USD") == 99.0
    put("kraken:BTC/USD", 100.0)
    put("binance:BTC/USD", 101.0)
    assert [shown("kraken", "USD"), shown("binance", "USD"), shown("okx", "USDT")] == [100.0, 101.0, 99.0]


# ---------------------------------------------------------------------- who said what
def test_who_approved_and_what_the_engine_made_of_it(tmp_path: Path) -> None:
    rt = h.runtime(tmp_path, risk=dict(h.PERMISSIVE), clock=SimClock(NOW), execution={"confirm_required": True})
    asked = [
        rt.service.submit_intent(h.intent(quantity=q), h.portfolio(), h.market(), NOW).approval_id for q in (1, 2, 3)
    ]
    assert rt.service.approve(str(asked[0]), "alice", h.portfolio(), h.market(), NOW).order is not None
    assert rt.service.approve(str(asked[1]), "alice", h.portfolio(), h.market(open_=False), NOW).order is None
    rt.service.reject(str(asked[2]), "alice", "no", NOW)
    c = TestClient(create_app(h.settings(data_dir=tmp_path), data_dir=tmp_path, clock=SimClock(NOW)), base_url=BASE)
    rows = c.get("/api/proposals").json()["proposals"]
    said = {(r["decision"], r["quantity"]): (r["approval"] or {}) for r in rows}
    assert said["REQUIRE_CONFIRMATION", 1]["status"] == said["APPROVE", 1]["status"] == "approved"
    assert said["APPROVE", 1]["operator"] == "alice"  # the sheet of the order names who let it go
    second, third = said["REQUIRE_CONFIRMATION", 2], said["REQUIRE_CONFIRMATION", 3]
    assert (second["status"], second["overruled"]) == ("rejected", True)
    assert (third["status"], third["overruled"]) == ("rejected", False)
    assert rt.audit is not None
    assert [r.type for r in rt.audit.records() if r.type.startswith("hitl.") and "request" not in r.type] == [
        "hitl.approve", "hitl.overruled", "hitl.reject",
    ]  # fmt: skip


def test_no_number_breaks_a_page(world: tuple[ExecutionRuntime, TestClient]) -> None:
    _, c = world
    for path in (
        "/api/proposals/9223372036854775807",
        "/api/proposals?before=99999999999999999999",
        "/api/audit?before=0",
    ):
        assert c.get(path).status_code == 422, path
    assert c.get(f"/api/proposals/{2**63 - 2}").status_code == 404
