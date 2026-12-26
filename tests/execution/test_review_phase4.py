"""Findings of the first cold review of Phase 4 that belong to no other file here (the others are named where they are
tested; the report is ``.agent/reviews/phase4-round1.md``)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

import quantradar.app.cli_exec as cli_exec
import quantradar.execution.oms as oms_module
from quantradar.app.cli import app
from quantradar.core.clock import SimClock
from quantradar.core.config import Settings
from quantradar.core.types import AssetClass, Decision, ExecutionMode, OrderStatus, OrderType, Origin, Side, TimeInForce
from quantradar.execution.brokers.base import BrokerUpdate
from quantradar.execution.killswitch import KillSwitchError
from quantradar.execution.records import compare
from quantradar.execution.risk import MarketSnapshot, Quote
from quantradar.execution.risk.engine import worst_case
from quantradar.execution.runtime import ExecutionRuntime
from quantradar.execution.snapshots import book_portfolio, radar_market
from quantradar.radar.store import BY_AGENT, RadarStore
from tests.execution.helpers import (
    LIVE_ENV,
    NOW,
    PERMISSIVE,
    D,
    FakeBroker,
    engine,
    intent,
    market,
    portfolio,
    runtime,
)

S = OrderStatus
PAPER = ExecutionMode.PAPER


def paper(root: Path, fake: FakeBroker, **kw: Any) -> ExecutionRuntime:
    kw.setdefault("clock", SimClock(NOW))
    return runtime(root, mode=PAPER, env=LIVE_ENV, adapters={"paper:alpaca": fake}, **kw)


def send(rt: ExecutionRuntime, **kw: Any) -> Any:
    now = rt.oms.clock.now()
    out = rt.service.submit_intent(intent(mode=PAPER, **kw), portfolio(as_of=now), market(now=now), now)
    assert out.order is not None, out.decision.failed
    return rt.oms.get(out.order.order_id)


def test_what_the_account_holds_that_was_never_ours_is_named(tmp_path: Path) -> None:
    """R4r1-14: "flattened", while the account still held 500 TSLA."""
    fake = FakeBroker(fills_at_once=True)
    rt = paper(tmp_path, fake)
    send(rt)
    fake.held["TSLA"] = D(500)
    with pytest.raises(KillSwitchError, match=r"TSLA is not closed \(500 of 500 still held, our book says 0\)") as told:
        rt.kill_switch.engage("cli", "stop", halter=rt.service, flatten=True)
    assert fake.positions() == {"TSLA": D(500)} and told.value.report is not None
    assert not told.value.report.flattened


def test_no_setting_lifts_a_condition_of_live() -> None:
    """R4r1-23: one did, with no operator, no reason and no record."""
    with pytest.raises(ValidationError, match="require_certification"):
        Settings(execution={"require_certification": False})


def test_an_approver_sees_everything_there_is_to_the_order(tmp_path: Path) -> None:
    """R4r1-25, R4r1-35: not the stop price, the time in force, the mode or where it goes; and a guess passed for an
    estimate."""
    rt = paper(tmp_path, FakeBroker())
    asked = intent(
        "BTC", Side.SELL, 2, mode=PAPER, origin=Origin.AGENT, asset_class=AssetClass.CRYPTO, order_type=OrderType.STOP,
        stop_price=D(95), tif=TimeInForce.GTC, hypothesis="It broke down.",
    )  # fmt: skip
    seen = MarketSnapshot(NOW, quotes={"BTC": Quote(last=D(100), ts=NOW)}, adv={"BTC": 1e9})
    out = rt.service.submit_intent(asked, portfolio(positions={"BTC": (2.0, 100.0)}, crypto=("BTC",)), seen, NOW)
    waiting = rt.approvals.get(str(out.approval_id))
    assert waiting is not None
    shown, order = waiting.summary(), waiting.summary()["order"]
    expected = {
        "symbol": "BTC", "side": "sell", "quantity": "2", "order_type": "stop", "stop_price": "95", "limit_price": None,
        "time_in_force": "gtc", "asset_class": "crypto", "mode": "PAPER", "origin": "agent",
        "hypothesis": "It broke down.",
    }  # fmt: skip
    assert {k: order[k] for k in expected} == expected and order["venue"]
    assert shown["worst_case_basis"].startswith("a guess: a move of 10%")


def test_what_a_worst_case_rests_on_is_said() -> None:
    d = engine(**PERMISSIVE).evaluate(intent(quantity=10), portfolio(), market(), ExecutionMode.SHADOW, NOW)
    known = replace(market(), daily_returns={"AAPL": (-0.3, -0.2, *[0.001] * 198)})
    assert worst_case(d.sizing, "AAPL", market())[1] == "3 x ATR"
    assert worst_case(d.sizing, "AAPL", known) == (pytest.approx(200.0), "the worst day in 100 of the last 200")
    assert worst_case(d.sizing, "AAPL", MarketSnapshot(NOW))[1].startswith("a guess")
    assert worst_case(None, "AAPL", market()) == (0.0, "the order has no size")


def test_nothing_is_approved_on_a_book_that_is_known_to_be_wrong(
    _execution_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4r1-26: the reconcile before it had just reported the difference."""
    fake, cli = FakeBroker(), CliRunner()
    rt = runtime(_execution_data_dir, mode=PAPER, env=LIVE_ENV, adapters={"paper:alpaca": fake})
    now = rt.approvals.clock.now()
    out = rt.service.submit_intent(
        intent(mode=PAPER, origin=Origin.AGENT, quantity=1), portfolio(as_of=now), market(now=now), now
    )
    waiting = str(out.approval_id)
    monkeypatch.setenv("QR_EXECUTION__MODE", "PAPER")
    monkeypatch.setattr(oms_module.OMS, "_build", lambda self, route, broker: fake)
    monkeypatch.setattr(cli_exec, "_typed_code", lambda what: True)
    fake.held = {"TSLA": D(500)}
    approve = ["approvals", "approve", waiting, "--operator", "alice"]
    told = cli.invoke(app, approve)
    assert told.exit_code == 2 and "no credentials for alpaca" in told.output  # not judged on an empty account
    for name in ("ALPACA_PAPER_API_KEY", "ALPACA_PAPER_SECRET_KEY"):
        monkeypatch.setenv(name, LIVE_ENV[name])
    told = cli.invoke(app, approve)
    assert told.exit_code == 2 and "TSLA: our fills leave 0, the account holds 500" in told.output
    fake.ask_error = ConnectionError("down")
    assert "a broker does not answer" in cli.invoke(app, approve).output
    still = rt.approvals.get(waiting)
    assert still is not None and still.status == "pending"  # nothing was decided
    fake.ask_error = None
    taken = cli.invoke(app, [*approve, "--accept-drift", "tsla"])
    assert taken.exit_code == 0, taken.output  # by name, on the account's word


def test_what_is_booked_and_its_record_are_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R4r1-27: a fill whose record failed at that moment was never recorded, and ``audit verify`` found nothing."""
    fake = FakeBroker()
    rt = paper(tmp_path, fake)
    rec, heard = send(rt), []
    assert rt.audit is not None
    rt.oms.on_fill(lambda *fill: heard.append(fill))
    report = fake.report(rec.client_order_id, S.FILLED, 10, 100.0)
    with monkeypatch.context() as m:
        m.setattr(rt.records, "add", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("disk full")))
        with pytest.raises(sqlite3.OperationalError):
            rt.oms.apply(report)
    assert rt.oms.book.holdings(PAPER) == {} and heard == []  # neither happened
    with monkeypatch.context() as m:
        m.setattr(rt.audit, "extend", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
        rt.oms.apply(report)
        assert len(heard) == 1 and any("wait in execution.db" in x for x in compare(rt.store, rt.audit))
    rt.records.flush()
    assert compare(rt.store, rt.audit) == [] and len(rt.audit.records("order.fill")) == 1


def test_the_store_and_the_vault_are_compared(tmp_path: Path) -> None:
    fake = FakeBroker(fills_at_once=True)
    rt = paper(tmp_path, fake)
    rec = send(rt)
    assert rt.audit is not None and compare(rt.store, rt.audit) == []
    with rt.store.write() as conn:
        conn.execute("DELETE FROM fills")
    assert any("are about nothing execution.db holds" in x for x in compare(rt.store, rt.audit))
    with rt.store.write() as conn:
        conn.execute(
            "INSERT INTO order_transitions (order_id, from_status, to_status, reason, ts) VALUES (?, 'FILLED', "
            "'CANCELED', 'by hand', ?)",
            (rec.order_id, NOW.isoformat()),
        )
    assert any("have no record in the vault" in x for x in compare(rt.store, rt.audit))


def test_nothing_is_cleared_that_cannot_be_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R4r1-31: it cleared all the same, while the command said that it had failed."""
    rt = runtime(tmp_path)
    rt.kill_switch.engage("cli", "stop")
    assert rt.audit is not None
    with monkeypatch.context() as m:
        m.setattr(rt.audit, "extend", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(KillSwitchError, match="it is not cleared, since that cannot be recorded"):
            rt.kill_switch.clear("ops", "over", interactive=True)
    assert rt.kill_switch.engaged()
    rt.kill_switch.clear("ops", "over", interactive=True)
    told = [json.loads(r.payload)["reason"] for r in rt.audit.records("killswitch.clear")]
    assert not rt.kill_switch.engaged() and told == ["over"]


def test_an_order_approved_under_other_limits_is_not_sent(tmp_path: Path) -> None:
    """R4r1-38: any ``RiskEngine`` could mint one, with limits of its own."""
    rt = runtime(tmp_path, risk={})  # the limits as shipped
    lax = engine(**PERMISSIVE).evaluate(intent(quantity=1000), portfolio(), market(), ExecutionMode.SHADOW, NOW)
    assert lax.approved is not None
    event = rt.oms.submit(lax.approved)
    assert event.status is S.REJECTED and "under other" in event.reason and rt.oms.open_orders() == []


def test_an_agents_word_on_what_a_symbol_is_does_not_count(tmp_path: Path) -> None:
    """R4r1-24: it chose the rules (market hours, crypto cap) that its own proposal was checked by."""
    radar = RadarStore(tmp_path / "radar.db")
    radar.add_to_watchlist("AAPL", "crypto", BY_AGENT)
    assert radar.operators_class("AAPL") is None
    radar.add_to_watchlist("MSFT", "equity", "operator")
    assert radar.operators_class("MSFT") == "equity"
    saturday = NOW + timedelta(days=5)
    radar.record_price("AAPL", saturday, 100.0, "coins", asset_class="crypto")  # another thing of the same name
    seen = radar_market(radar, {"AAPL": AssetClass.EQUITY}, saturday)
    assert seen.quotes == {} and seen.session_open["AAPL"] is False


def test_round_off_is_not_a_position(tmp_path: Path) -> None:
    fake = FakeBroker()
    rt = paper(tmp_path, fake)
    for side, q in ((Side.BUY, "0.3"), (Side.SELL, "0.1"), (Side.SELL, "0.1999999999999999")):
        rec = send(rt, side=side, quantity=Decimal(q))
        rt.oms.apply(BrokerUpdate(rec.client_order_id, "b", S.FILLED, Decimal(q), D(100)))
    assert book_portfolio(rt.store, D(1000), NOW, mode=PAPER).positions == {}


def test_a_decision_is_the_configured_engines_alone(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    out = rt.service.submit_intent(intent(), portfolio(), market(), NOW)
    assert out.decision.decision is Decision.APPROVE and out.decision.approved is not None
    assert out.decision.approved.limits == rt.engine.limits_hash != engine().limits_hash
