"""Halting when things fail (SPEC 4.4, layer 4; VR-3). Engaging the kill switch tries every step, whatever happened to
the one before it, at every broker at once and within a deadline, and says what failed; a flag that cannot be read
halts; an order that is being sent, or whose cancel is not confirmed, is never mistaken for a cancelled one; and a
flatten closes what is held, no more, and says what is left."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

import quantradar.execution.halting as halting
import quantradar.execution.killswitch as killswitch
import quantradar.execution.oms as oms_module
from quantradar.app.api import create_app
from quantradar.app.cli import app
from quantradar.core.clock import SimClock
from quantradar.core.config import LIVE_OPT_IN_VAR
from quantradar.core.types import AssetClass, ExecutionMode, OrderStatus, OrderType, Origin, Side
from quantradar.execution.killswitch import SENTINEL_NAME, KillSwitchError
from quantradar.execution.modes import LiveConfirmation
from quantradar.execution.runtime import ExecutionRuntime, build_runtime
from quantradar.execution.store import ExecutionStore
from quantradar.quant.strategies.momentum import Momentum
from tests.execution.helpers import (
    LIVE_ENV,
    NOW,
    PERMISSIVE,
    D,
    FakeBroker,
    intent,
    live_settings,
    market,
    portfolio,
    runtime,
    settings,
)

S = OrderStatus
PAPER = ExecutionMode.PAPER
BOTH = {**LIVE_ENV, "CCXT_SANDBOX_API_KEY": "k", "CCXT_SANDBOX_SECRET": "s"}  # keys for stocks and for coins


def paper(tmp_path: Path, broker: FakeBroker | None = None, **kw: Any) -> tuple[ExecutionRuntime, FakeBroker, SimClock]:
    clock, fake = SimClock(NOW), broker or FakeBroker()
    kw.setdefault("adapters", {"paper:alpaca": fake})
    kw.setdefault("env", LIVE_ENV)
    return runtime(tmp_path, mode=PAPER, clock=clock, **kw), fake, clock


def place(rt: ExecutionRuntime, symbol: str = "AAPL", quantity: float = 10, side: Side = Side.BUY, **kw: Any) -> str:
    prices = dict.fromkeys(("AAPL", "MSFT", "TSLA", "BTC"), 100.0)
    now = rt.oms.clock.now() if rt.service.mode is not ExecutionMode.SHADOW else NOW
    out = rt.service.submit_intent(
        intent(symbol, side, quantity, mode=rt.service.mode, **kw), portfolio(as_of=now), market(prices, now=now), now
    )
    assert out.order is not None, out.decision.failed
    return out.order.order_id


def status(rt: ExecutionRuntime, order_id: str) -> OrderStatus:
    rec = rt.oms.get(order_id)
    assert rec is not None
    return rec.status


def hold(rt: ExecutionRuntime, fake: FakeBroker, **positions: float) -> None:
    """Trade at the broker until our book and the account hold ``positions``."""
    was, fake.fills_at_once = fake.fills_at_once, True
    for symbol, quantity in positions.items():
        kw = {"asset_class": AssetClass.CRYPTO} if symbol == "BTC" else {}
        place(rt, symbol, abs(quantity), Side.BUY if quantity > 0 else Side.SELL, **kw)
    fake.fills_at_once = was


def raises(exc: Exception) -> Callable[..., Any]:
    def fail(*_: Any, **__: Any) -> Any:
        raise exc

    return fail


def closes(rt: ExecutionRuntime) -> list[tuple[str, Side, Decimal]]:
    """The closing orders made, in order."""
    with rt.store.read() as conn:
        ids = conn.execute("SELECT order_id FROM orders WHERE purpose = 'flatten' ORDER BY rowid").fetchall()
    found = [rt.oms.get(r["order_id"]) for r in ids]
    return [(o.symbol, o.side, o.quantity) for o in found if o is not None]


def recorded(rt: ExecutionRuntime, kind: str) -> list[dict[str, Any]]:
    assert rt.audit is not None
    return [json.loads(r.payload) for r in rt.audit.records(kind)]


# ---------------------------------------------------------------------- no step is skipped
@pytest.mark.parametrize("failing", ["halt file", "halt row", "cancel", "record"])
def test_a_step_that_fails_stops_none_of_the_others(
    failing: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, fake, _ = paper(tmp_path)
    hold(rt, fake, MSFT=5)
    resting = place(rt)
    fake.fills_at_once = True
    with monkeypatch.context() as m:
        if failing == "halt file":
            m.setattr(killswitch, "write_halt_file", raises(OSError("disk full")))
        elif failing == "halt row":
            m.setattr(rt.kill_switch, "_write_row", raises(sqlite3.OperationalError("database is locked")))
        elif failing == "cancel":
            m.setattr(rt.service, "stop", raises(RuntimeError("no broker")))
        else:
            m.setattr(rt.kill_switch, "_keep", raises(OSError("disk full")))
        with pytest.raises(
            KillSwitchError, match=f"the kill switch is engaged, but not everything is done: .*{failing}"
        ) as told:
            rt.kill_switch.engage("cli", "stop", halter=rt.service, flatten=True)
    assert rt.kill_switch.engaged() and told.value.report is not None
    assert (tmp_path / SENTINEL_NAME).exists() is (failing != "halt file")
    assert status(rt, resting) is (S.ACCEPTED if failing == "cancel" else S.CANCELED)
    assert closes(rt) == ([] if failing == "cancel" else [("MSFT", Side.SELL, D(5))])
    assert told.value.report.flattened is (failing != "cancel")
    assert len(recorded(rt, "killswitch.engage")) == (0 if failing == "record" else 1)


def test_not_being_engaged_at_all_is_said_plainly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = runtime(tmp_path)
    monkeypatch.setattr(killswitch, "write_halt_file", raises(OSError("disk full")))
    monkeypatch.setattr(rt.kill_switch, "_write_row", raises(sqlite3.OperationalError("disk full")))
    with pytest.raises(KillSwitchError, match="NOT ENGAGED"):
        rt.kill_switch.engage("cli", "stop")


@pytest.mark.parametrize("broken", ["file", "row"])
def test_a_flag_that_cannot_be_read_halts(broken: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = runtime(tmp_path)
    assert not rt.kill_switch.engaged()
    if broken == "file":
        (tmp_path / "not-a-directory").touch()  # asking for a file below it fails, and not with "no such file"
        rt.kill_switch.sentinel = tmp_path / "not-a-directory" / SENTINEL_NAME
    else:
        monkeypatch.setattr(rt.kill_switch, "_last", raises(sqlite3.DatabaseError("malformed")))
        assert "cannot be read: malformed" in str(rt.kill_switch.state().reason)
    assert rt.kill_switch.engaged() and rt.kill_switch.state().engaged
    out = rt.service.submit_intent(intent(), portfolio(), market(), NOW)
    assert out.order is not None and out.order.status is S.REJECTED and "kill switch" in out.order.reason


# ---------------------------------------------------------------------- cancelling
def test_one_order_that_cannot_be_cancelled_stops_none_of_the_others(tmp_path: Path) -> None:
    rt, fake, _ = paper(tmp_path)
    ids = [place(rt, s) for s in ("AAPL", "MSFT", "TSLA")]
    stuck = rt.oms.get(ids[0])
    assert stuck is not None and rt.audit is not None
    cancel = fake.cancel

    def first_fails(ref: Any) -> Any:
        if ref.client_order_id == stuck.client_order_id:
            raise ConnectionError("reset")
        return cancel(ref)

    fake.cancel = first_fails  # type: ignore[method-assign]
    with pytest.raises(KillSwitchError, match=f"order {ids[0]} may still fill"):
        rt.kill_switch.engage("cli", "stop", halter=rt.service)
    assert [status(rt, i) for i in ids] == [S.ACCEPTED, S.CANCELED, S.CANCELED]
    [event] = rt.audit.records("killswitch.engage")
    assert sorted(json.loads(event.payload)["cancelled_order_ids"]) == sorted(ids[1:])


def test_a_broken_file_of_verdicts_stops_no_cancel(tmp_path: Path) -> None:
    """What was certified matters to a live order and to nothing else, so nothing else opens that file."""
    verdicts = tmp_path / "research" / "certifications.db"
    verdicts.parent.mkdir()
    verdicts.write_bytes(b"not a database at all, " * 50)
    rt, fake, _ = paper(tmp_path)
    place(rt)
    assert rt.service.engage("tester", "test").failed == [] and len(fake.cancelled) == 1
    with pytest.raises(sqlite3.DatabaseError):  # a live admission asks for it, and is not given without it
        rt.gate.admissions.admit(Momentum(), AssetClass.EQUITY)


def test_a_vault_that_cannot_be_written_stops_no_cancel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R4r1-11: the records wait in the order store, beside what they record, and reach the vault later, once."""
    rt, fake, _ = paper(tmp_path)
    ids = [place(rt, s) for s in ("AAPL", "MSFT", "TSLA")]
    assert rt.audit is not None
    with monkeypatch.context() as m:
        m.setattr(rt.audit, "extend", raises(OSError("disk full")))
        report = rt.kill_switch.engage("cli", "stop", halter=rt.service)
        assert report.records_waiting == rt.records.waiting() == 4  # three cancels and the halt
    assert [status(rt, i) for i in ids] == [S.CANCELED] * 3 and len(fake.cancelled) == 3
    assert recorded(rt, "killswitch.engage") == []
    rt.records.flush()
    assert rt.records.waiting() == 0
    [halt], moves = recorded(rt, "killswitch.engage"), recorded(rt, "order.transition")
    assert halt["reason"] == "stop" and [m["order_id"] for m in moves if m["to"] == "CANCELED"] == ids


def test_a_locked_vault_costs_a_halt_one_short_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R4r2-07: each answer that was booked waited five seconds for it, and the positions were never closed."""
    rt, fake, _ = paper(tmp_path)
    hold(rt, fake, MSFT=5)
    for n in range(5):
        place(rt, quantity=10 + n)
    fake.fills_at_once = True
    waits: list[float] = []

    def locked(batch: Any, *, wait_s: float, **kw: Any) -> Any:
        waits.append(wait_s)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(rt.audit, "extend", locked)
    report = rt.service.engage("tester", "test")  # without flattening first: the cancels alone
    assert len(fake.cancelled) == 5 and report.records_waiting > 0
    assert rt.kill_switch.engage("cli", "stop", halter=rt.service, flatten=True).flattened
    assert waits and len(waits) == 2 and max(waits) <= killswitch.VAULT_WAIT_S  # once per halt, when all was done


def test_a_store_that_is_locked_holds_up_no_cancel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R4r1-12: every step waited for the lock in turn, for minutes, before the first broker heard of the halt."""
    monkeypatch.setattr(killswitch, "STORE_WAIT_S", 0.05)
    monkeypatch.setattr(halting, "STORE_WAIT_S", 0.05)
    rt, fake, _ = paper(tmp_path)
    ids = [place(rt, s) for s in ("AAPL", "MSFT")]
    writer = sqlite3.connect(tmp_path / "execution.db", isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(KillSwitchError, match="the kill switch is engaged") as told:
            rt.kill_switch.engage("cli", "stop", halter=rt.service)
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    assert len(fake.cancelled) == 2 and "which is not booked" in str(told.value)
    assert told.value.report is not None and sorted(told.value.report.cancelled_order_ids) == sorted(ids)
    rt.oms.reconcile()
    assert [status(rt, i) for i in ids] == [S.CANCELED] * 2


def test_a_broker_that_hangs_holds_up_no_other(tmp_path: Path) -> None:
    """R4r1-12: all brokers at once, under one deadline."""
    stocks, coins, over = FakeBroker(), FakeBroker("ccxt"), threading.Event()
    rt, _, _ = paper(tmp_path, env=BOTH, adapters={"paper:alpaca": stocks, "paper:ccxt": coins})
    hold(rt, stocks, MSFT=5)
    stuck, gone = place(rt, "AAPL"), place(rt, "BTC", 1, asset_class=AssetClass.CRYPTO)
    cancel = stocks.cancel
    stocks.cancel = lambda ref: (over.wait(20), cancel(ref))[1]  # type: ignore[assignment,method-assign,func-returns-value]
    began = time.monotonic()
    try:
        with pytest.raises(KillSwitchError, match="PAPER alpaca: it did not answer within") as told:
            rt.kill_switch.engage("cli", "stop", halter=rt.service, flatten=True)
        assert time.monotonic() - began < 5
        assert "MSFT is not closed (5 held, its broker has not answered)" in str(told.value)
        assert f"order {stuck} may still fill (its broker has not answered)" in str(told.value)
        assert status(rt, gone) is S.CANCELED and told.value.report is not None
        assert told.value.report.cancelled_order_ids == [gone]
    finally:
        over.set()


def test_nothing_is_ordered_that_cannot_be_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, fake, _ = paper(tmp_path)
    assert rt.audit is not None
    monkeypatch.setattr(rt.audit, "extend", raises(OSError("disk full")))
    rec = rt.oms.get(place(rt))
    assert rec is not None and rec.status is S.REJECTED and "disk full" in rec.reason
    assert fake.submitted == []


def test_a_cancel_whose_report_cannot_be_booked_stops_none_of_the_others(tmp_path: Path) -> None:
    rt, fake, _ = paper(tmp_path)
    ids = [place(rt, s) for s in ("AAPL", "MSFT", "TSLA")]
    first = rt.oms.get(ids[0])
    assert first is not None
    fake.report(first.client_order_id, S.PARTIALLY_FILLED, 4, 100.0)  # the cancel's report brings news of a fill
    rt.oms.on_fill(raises(ValueError("a listener's bug")))
    event = rt.kill_switch.engage("cli", "stop", halter=rt.service)
    assert sorted(event.cancelled_order_ids) == sorted(ids) and len(fake.cancelled) == 3


def test_a_broker_that_confirms_later_is_waited_for(tmp_path: Path) -> None:
    fake = FakeBroker()
    fake.after_cancel = S.ACCEPTED  # "pending cancel"
    rt, _, _ = paper(tmp_path, fake)
    first = place(rt)
    asked = fake.refresh

    def then_gone(ref: Any) -> Any:
        if len(fake.asked) == 2:
            fake.report(ref.client_order_id, S.CANCELED, 0, None)
        return asked(ref)

    fake.refresh = then_gone  # type: ignore[method-assign]
    event = rt.kill_switch.engage("cli", "stop", halter=rt.service)
    assert event.cancelled_order_ids == [first] and len(fake.asked) == 3
    fake.refresh = asked  # type: ignore[method-assign]
    rt.kill_switch.clear("ops", "again", interactive=True)
    never = place(rt, quantity=11)
    with pytest.raises(KillSwitchError, match=f"{never} may still fill"):  # it is not told it was cancelled
        rt.kill_switch.engage("cli", "stop", halter=rt.service)
    assert status(rt, never) is S.ACCEPTED


def test_an_order_on_its_way_is_cancelled_once_it_arrives(tmp_path: Path) -> None:
    fake = FakeBroker()
    fake.submit_error = TimeoutError("no answer")
    rt, _, _ = paper(tmp_path, fake)
    rec = rt.oms.get(place(rt))
    assert rec is not None and rec.status is S.SUBMITTED
    cancel, tries = fake.cancel, []

    def arrives_meanwhile(ref: Any) -> Any:
        tries.append(ref)
        if len(tries) == 2:
            fake.report(rec.client_order_id, S.ACCEPTED, 0, None)
        return cancel(ref)

    fake.cancel = arrives_meanwhile  # type: ignore[method-assign]
    event = rt.kill_switch.engage("cli", "stop", halter=rt.service)
    assert event.cancelled_order_ids == [rec.order_id] and len(tries) == 2


def test_an_order_being_sent_while_the_switch_engages_is_cancelled(tmp_path: Path) -> None:
    rt, fake, _ = paper(tmp_path)
    elsewhere, _, _ = paper(tmp_path, fake)

    def halt_meanwhile() -> None:
        fake.on_submit = None
        elsewhere.kill_switch.engage("cli", "stop")  # another process: it sees no order at the broker yet

    fake.on_submit = halt_meanwhile
    assert status(rt, place(rt)) is S.CANCELED and len(fake.submitted) == len(fake.cancelled) == 1


def test_a_listener_that_fails_does_not_hide_the_halt(tmp_path: Path) -> None:
    fake = FakeBroker()
    rt, _, _ = paper(tmp_path, fake)
    submit = fake.submit

    def fills_a_part(sent: Any) -> Any:
        submit(sent)
        rt.kill_switch.engage("cli", "stop")
        return fake.report(sent.client_order_id, S.PARTIALLY_FILLED, 4, 100.0)

    fake.submit = fills_a_part  # type: ignore[method-assign]
    rt.oms.on_fill(raises(ValueError("a listener's bug")))
    with pytest.raises(ValueError, match="a listener's bug"):
        place(rt)
    assert len(fake.cancelled) == 1 and rt.oms.open_orders() == []


def test_an_order_cancelled_before_it_is_sent_is_not_sent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, fake, _ = paper(tmp_path)
    adapter = rt.oms._adapter

    def halt_first(*a: Any) -> Any:
        monkeypatch.setattr(rt.oms, "_adapter", adapter)
        rt.kill_switch.engage("cli", "stop", halter=rt.service)
        return adapter(*a)

    monkeypatch.setattr(rt.oms, "_adapter", halt_first)
    assert status(rt, place(rt)) is S.CANCELED and fake.submitted == []


# ---------------------------------------------------------------------- what is open there beside what we know of
def test_orders_that_only_the_broker_still_has_are_cancelled_too(tmp_path: Path) -> None:
    """R4r1-09: one the store has closed, and one it never heard of. Those of others are left alone, and named."""
    rt, fake, _ = paper(tmp_path)
    closed = rt.oms.get(place(rt))
    assert closed is not None
    rt.oms.book.close(closed, S.CANCELED, "on hearsay")
    fake.report(stranger := uuid.uuid4().hex, S.ACCEPTED, 0, None)  # ids of our form
    fake.report("placed-by-hand", S.ACCEPTED, 0, None)
    with pytest.raises(
        KillSwitchError, match="open there and not ours, so not cancelled: order b-placed-by-hand"
    ) as told:
        rt.kill_switch.engage("cli", "stop", halter=rt.service)
    assert {k: v[0] for k, v in fake.state.items()} == {
        closed.client_order_id: S.CANCELED,
        stranger: S.CANCELED,
        "placed-by-hand": S.ACCEPTED,
    }
    assert told.value.report is not None and len(told.value.report.cancelled_order_ids) == 2


def test_without_the_store_the_brokers_are_still_asked(tmp_path: Path) -> None:
    """R4r1-10: a halt opened the store and the vault first, and stopped there when they could not be."""
    rt, fake, _ = paper(tmp_path)
    place(rt)
    s, broken = settings(PAPER, tmp_path), b"not a database, whatever its name says" * 100

    def engage(store: Path | None) -> Any:
        if store is None:
            raise sqlite3.DatabaseError("file is not a database")
        opened = build_runtime(
            s, data_dir=tmp_path, store=ExecutionStore(store), audit=store.with_name("audit.db"), env=LIVE_ENV,
            adapters={"paper:alpaca": fake},
        )  # fmt: skip
        return opened.kill_switch.engage("cli", "stop", halter=opened.service)

    (tmp_path / "execution.db").write_bytes(broken)
    with pytest.raises(KillSwitchError, match="only orders with ids like ours") as told:
        halting.halt(tmp_path, "cli", "stop", engage)
    assert (tmp_path / SENTINEL_NAME).exists() and len(fake.cancelled) == 1
    assert told.value.report is not None and len(told.value.report.cancelled_order_ids) == 1
    assert (tmp_path / "execution.db").read_bytes() == broken  # it is left for whoever repairs it


def test_a_halt_on_the_wrong_directory_says_so(tmp_path: Path) -> None:
    rt = runtime(tmp_path / "other")
    with pytest.raises(KillSwitchError, match=r"nothing traded there: is it the data directory of your"):
        halting.halt(tmp_path / "empty", "cli", "stop", lambda store: rt.kill_switch.engage("cli", "stop"))


# ---------------------------------------------------------------------- flattening
def test_it_flattens_the_recorded_book_when_nobody_gives_it_one(tmp_path: Path) -> None:
    rt, fake, _ = paper(tmp_path)
    hold(rt, fake, AAPL=10, MSFT=-5)
    fake.fills_at_once = True
    report = rt.kill_switch.engage("cli", "stop", halter=rt.service, flatten=True)
    assert report.flattened and closes(rt) == [("AAPL", Side.SELL, D(10)), ("MSFT", Side.BUY, D(5))]
    assert fake.positions() == {} == rt.oms.book.holdings(PAPER)


@pytest.mark.parametrize(
    ("ours", "theirs", "closed", "said"),
    [
        (10, 7, D(7), "0 of 0 still held, our book says 3"),  # three were sold elsewhere
        (10, 25, D(10), "15 of 15 still held, our book says 0"),  # the rest is not ours to sell, and is named
        (-5, -3, D(3), "0 of 0 still held, our book says -2"),
    ],
)
def test_a_flatten_closes_no_more_than_the_account_holds(
    ours: float, theirs: float, closed: Decimal, said: str, tmp_path: Path
) -> None:
    rt, fake, _ = paper(tmp_path)
    hold(rt, fake, AAPL=ours)
    fake.held, fake.fills_at_once = {"AAPL": D(theirs)}, True
    with pytest.raises(KillSwitchError, match=rf"AAPL is not closed \({said}") as told:
        rt.kill_switch.engage("cli", "stop", halter=rt.service, flatten=True)
    assert closes(rt) == [("AAPL", Side.SELL if ours > 0 else Side.BUY, closed)]
    assert told.value.report is not None and not told.value.report.flattened


@pytest.mark.parametrize(("ours", "theirs"), [(10, 0), (10, -4), (-5, 2)])
def test_an_account_that_disagrees_about_the_side_is_not_traded_but_told(
    ours: float, theirs: float, tmp_path: Path
) -> None:
    rt, fake, _ = paper(tmp_path)
    hold(rt, fake, AAPL=ours)
    fake.held = {"AAPL": D(theirs)}
    with pytest.raises(KillSwitchError, match=rf"AAPL is not closed .*the account holds {theirs}, our book {ours}\)"):
        rt.kill_switch.engage("cli", "stop", halter=rt.service, flatten=True)
    assert closes(rt) == []


def test_an_account_that_cannot_be_asked_is_flattened_by_the_book_and_that_is_said(tmp_path: Path) -> None:
    rt, fake, _ = paper(tmp_path)
    hold(rt, fake, AAPL=10)
    fake.positions, fake.fills_at_once = raises(ConnectionError("down")), True  # type: ignore[method-assign]
    with pytest.raises(KillSwitchError, match=r"cannot be asked what it holds .*closed by our book alone"):
        rt.kill_switch.engage("cli", "stop", halter=rt.service, flatten=True)
    assert closes(rt) == [("AAPL", Side.SELL, D(10))]


@pytest.mark.parametrize("arrived", [True, False])
def test_a_close_that_nobody_confirmed_is_not_a_close(arrived: bool, tmp_path: Path) -> None:
    """R4r1-03: its answer was lost, and the position was reported as closed. Halting again settles it first, and sends
    another only if the first never got there."""
    rt, fake, clock = paper(tmp_path)
    hold(rt, fake, AAPL=10)
    fake.submit_error, fake.lost_answer, fake.ask_error = TimeoutError("no answer"), arrived, None
    refresh = fake.refresh
    fake.refresh = raises(ConnectionError("down"))  # type: ignore[method-assign]
    with pytest.raises(KillSwitchError, match=r"AAPL is not closed .*outcome unknown: TimeoutError") as told:
        rt.kill_switch.engage("cli", "stop", halter=rt.service, flatten=True)
    assert told.value.report is not None and not told.value.report.flattened
    fake.refresh, fake.submit_error, fake.fills_at_once = refresh, None, True  # type: ignore[method-assign]
    clock.advance(timedelta(hours=1))
    if arrived:  # it is still on its way out there
        [cid] = [k for k, v in fake.state.items() if v[0] is S.ACCEPTED]
        fake.report(cid, S.FILLED, 10, 100.0)
        fake.held = {}
    assert rt.kill_switch.engage("cli", "stop", halter=rt.service, flatten=True).flattened is not arrived
    assert closes(rt) == [("AAPL", Side.SELL, D(10))] * (1 if arrived else 2)
    assert rt.oms.book.holdings(PAPER) == {} == fake.positions()


def test_what_a_stuck_sale_still_sells_is_not_sold_again(tmp_path: Path) -> None:
    rt, fake, _ = paper(tmp_path)
    hold(rt, fake, AAPL=10)
    stuck = place(rt, "AAPL", 4, Side.SELL, order_type=OrderType.LIMIT, limit_price=101.0)
    fake.cancel_error = ConnectionError("reset")
    with pytest.raises(KillSwitchError, match=stuck) as told:
        rt.kill_switch.engage("cli", "stop", halter=rt.service, flatten=True)
    assert closes(rt) == [("AAPL", Side.SELL, D(6))]
    assert "4 of 10 still held" in str(told.value)  # and what waits in it is not called closed


def test_two_halts_at_the_same_moment_send_one_close(tmp_path: Path) -> None:
    """The drawdown breaker of one process and an operator's halt, or two breakers: selling twice opens a short."""
    fake = FakeBroker()
    rts = [paper(tmp_path, fake)[0] for _ in range(5)]
    hold(rts[0], fake, AAPL=10, MSFT=-5)
    barrier = threading.Barrier(len(rts))

    def halt(rt: ExecutionRuntime) -> None:
        barrier.wait()
        with contextlib.suppress(KillSwitchError):  # the closes have not traded, and it says so
            rt.kill_switch.engage("breaker", "stop", halter=rt.service, flatten=True)

    threads = [threading.Thread(target=halt, args=(rt,)) for rt in rts]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(closes(rts[0])) == [("AAPL", Side.SELL, D(10)), ("MSFT", Side.BUY, D(5))]


def test_a_position_is_held_until_its_close_has_traded(tmp_path: Path) -> None:
    """R4r2-08: with the market closed, the broker takes the close and keeps it for the next session."""
    rt, fake, _ = paper(tmp_path)
    hold(rt, fake, AAPL=10)
    for _ in range(2):  # halting again leaves the close alone
        with pytest.raises(KillSwitchError, match=r"AAPL is still held \(its close ord-\w+ has not traded") as told:
            rt.kill_switch.engage("cli", "stop", halter=rt.service, flatten=True)
        assert told.value.report is not None and not told.value.report.flattened
        assert told.value.report.cancelled_order_ids == [] and fake.cancelled == []
        assert closes(rt) == [("AAPL", Side.SELL, D(10))]
    kept, _ = rt.kill_switch.reports()  # for whoever looks later (R5-05)
    assert "AAPL" in kept["places"][0]["waiting"] and "AAPL is still held" in kept["failed"][0]
    [cid] = [o.client_order_id for o in rt.oms.open_orders()]
    fake.report(cid, S.FILLED, 10, 100.0)
    fake.held = {}
    assert not rt.kill_switch.engage("cli", "stop", halter=rt.service, flatten=True).failed
    rt.kill_switch.clear("tester", "over", interactive=True)
    assert rt.kill_switch.reports() == []


def test_a_close_that_could_not_be_stored_is_sent_when_halting_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, fake, _ = paper(tmp_path)
    hold(rt, fake, AAPL=10)
    with monkeypatch.context() as m:
        m.setattr(rt.oms.book, "insert", raises(sqlite3.OperationalError("database is locked")))
        with pytest.raises(KillSwitchError, match=r"AAPL is not closed .*locked"):
            rt.kill_switch.engage("cli", "stop", halter=rt.service, flatten=True)
    assert closes(rt) == []
    fake.fills_at_once = True
    assert rt.kill_switch.engage("cli", "stop", halter=rt.service, flatten=True).flattened
    assert closes(rt) == [("AAPL", Side.SELL, D(10))]


def test_in_live_only_the_confirmed_process_can_flatten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Halting works from anywhere. A close is an order for real money, so it needs every LIVE condition."""
    s = live_settings(monkeypatch, tmp_path)
    fake, held = FakeBroker(live=True), portfolio(positions={"AAPL": (10.0, 100.0)})
    fake.held = {"AAPL": D(10)}
    rt = build_runtime(
        s,
        data_dir=tmp_path,
        env={**LIVE_ENV, LIVE_OPT_IN_VAR: "true"},
        clock=SimClock(NOW),
        adapters={"live:alpaca": fake},
        snapshots=lambda: (held, market(), NOW),
    )
    with pytest.raises(KillSwitchError, match=r"AAPL is not closed .*no live confirmation"):
        rt.kill_switch.engage("cli", "stop", halter=rt.service, flatten=True)
    assert rt.kill_switch.engaged() and fake.submitted == []


def test_a_position_that_cannot_be_closed_stops_none_of_the_others(tmp_path: Path) -> None:
    stocks, coins = FakeBroker(), FakeBroker("ccxt")
    rt, _, _ = paper(tmp_path, env=BOTH, adapters={"paper:alpaca": stocks, "paper:ccxt": coins})
    hold(rt, stocks, AAPL=10, MSFT=5)
    hold(rt, coins, BTC=1)
    stocks.fills_at_once = True
    without, _, _ = paper(tmp_path, stocks)  # a terminal that has no keys for the exchange
    with pytest.raises(KillSwitchError, match=r"PAPER ccxt: it cannot be asked: .*credentials are missing") as told:
        without.kill_switch.engage("cli", "stop", halter=without.service, flatten=True)
    assert closes(rt) == [("AAPL", Side.SELL, D(10)), ("MSFT", Side.SELL, D(5))] and stocks.positions() == {}
    assert told.value.report is not None and not told.value.report.flattened
    assert "BTC is not closed (1 held, its broker cannot be asked)" in str(told.value)


def test_a_book_in_another_mode_is_named_and_not_touched(tmp_path: Path) -> None:
    """R4r1-02: a halt from a terminal in SHADOW called itself complete while the paper account held everything."""
    rt, fake, _ = paper(tmp_path)
    hold(rt, fake, AAPL=10)
    resting, shadow = place(rt, "MSFT"), runtime(tmp_path, env=LIVE_ENV, adapters={"paper:alpaca": fake})
    fake.fills_at_once = True
    with pytest.raises(
        KillSwitchError, match=r"this terminal is in SHADOW: halt again with execution\.mode PAPER"
    ) as told:
        shadow.kill_switch.engage("cli", "stop", halter=shadow.service, flatten=True)
    assert status(rt, resting) is S.CANCELED and closes(rt) == [] and fake.positions() == {"AAPL": D(10)}
    assert told.value.report is not None and not told.value.report.flattened


def test_a_close_is_not_refused_for_being_late(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """In LIVE an order goes out within 30 s of its approval; the closes of a flatten may take longer than that."""
    s = live_settings(monkeypatch, tmp_path)
    clock, fake = SimClock(NOW), FakeBroker(live=True)
    held = portfolio(positions={"AAPL": (10.0, 100.0), "MSFT": (5.0, 100.0)})
    rt = build_runtime(
        s,
        data_dir=tmp_path,
        env={**LIVE_ENV, LIVE_OPT_IN_VAR: "true"},
        clock=clock,
        confirmation=LiveConfirmation("ops", "ACC-1", NOW),
        adapters={"live:alpaca": fake},
        snapshots=lambda: (held, market(), NOW),
    )
    fake.held, fake.fills_at_once = {"AAPL": D(10), "MSFT": D(5)}, True
    fake.on_submit = lambda: clock.advance(timedelta(seconds=40))  # a broker that takes its time
    with contextlib.suppress(KillSwitchError):  # the snapshots here never change, so the book seems to hold them still
        rt.kill_switch.engage("cli", "stop", halter=rt.service, flatten=True)
    assert closes(rt) == [("AAPL", Side.SELL, D(10)), ("MSFT", Side.SELL, D(5))] and fake.positions() == {}
    late = rt.service.submit_intent(intent(mode=ExecutionMode.LIVE), portfolio(), market(), NOW)
    assert late.order is not None and "evaluate it again" in late.order.reason


# ---------------------------------------------------------------------- how it is told
def test_the_cli_exits_1_when_an_order_may_still_fill(
    _execution_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeBroker()
    rt, _, _ = paper(_execution_data_dir, fake)
    left = place(rt)
    fake.cancel_error = ConnectionError("reset")
    monkeypatch.setenv("QR_EXECUTION__MODE", "PAPER")
    monkeypatch.setattr(oms_module.OMS, "_build", lambda self, route, broker: fake)
    out = CliRunner().invoke(app, ["kill-switch", "engage", "--reason", "stop"])
    assert out.exit_code == 1 and left in out.output and "the kill switch is engaged" in out.output
    assert rt.kill_switch.engaged()


def test_the_cli_halts_even_when_the_store_cannot_be_opened(_execution_data_dir: Path) -> None:
    (_execution_data_dir / "execution.db").write_bytes(b"not a database, whatever its name says" * 100)
    out = CliRunner().invoke(app, ["kill-switch", "engage", "--reason", "stop"])
    assert out.exit_code == 1 and "the rest did not open: DatabaseError" in out.output
    assert (_execution_data_dir / SENTINEL_NAME).read_text().endswith("cli: stop\n")


def test_the_api_says_what_failed(tmp_path: Path) -> None:
    fake = FakeBroker()
    api = create_app(settings(PAPER, tmp_path), data_dir=tmp_path)
    rt = api.state.ctx.runtime
    rt.oms._adapters["paper:alpaca"], rt.gate._env, rt.oms.clock = fake, LIVE_ENV, SimClock(NOW)
    left = place(rt, quantity=1, origin=Origin.HUMAN)
    fake.cancel_error = ConnectionError("reset")
    headers = {"X-Holdout-Action": "engage-kill-switch"}
    with TestClient(api, base_url="http://127.0.0.1:8000") as client:
        r = client.post("/api/kill-switch/engage", json={"reason": "stop now"}, headers=headers)
    assert r.status_code == 500 and left in r.json()["detail"] and rt.kill_switch.engaged()


def test_the_operator_commands_show_cancel_and_reconcile(
    _execution_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, cli = FakeBroker(), CliRunner()
    rt, _, _ = paper(_execution_data_dir, fake)
    first, second, third = place(rt), place(rt, "MSFT"), place(rt, "TSLA")
    monkeypatch.setenv("QR_EXECUTION__MODE", "PAPER")
    monkeypatch.setattr(oms_module.OMS, "_build", lambda self, route, broker: fake)
    listed = json.loads(cli.invoke(app, ["trade", "orders"]).output)
    assert [(o["order_id"], o["status"]) for o in listed] == [(i, "ACCEPTED") for i in (first, second, third)]
    gone = cli.invoke(app, ["trade", "cancel", first])
    assert gone.exit_code == 0 and json.loads(gone.output)["status"] == "CANCELED"
    fake.cancel_error = ConnectionError("reset")
    assert cli.invoke(app, ["trade", "cancel", second]).exit_code == 1  # it may still fill
    assert cli.invoke(app, ["trade", "cancel", "ord-none"]).exit_code == 2
    rec = rt.oms.get(second)
    assert rec is not None
    fake.report(rec.client_order_id, S.FILLED, 10, 100.0)
    told = cli.invoke(app, ["trade", "reconcile"])
    assert told.exit_code == 0 and json.loads(told.output)[0]["updated"] == [second]
    assert status(rt, third) is S.ACCEPTED
    fake.ask_error = ConnectionError("down")
    assert cli.invoke(app, ["trade", "reconcile"]).exit_code == 1 and status(rt, third) is S.ACCEPTED


def test_permissive_limits_are_what_these_tests_run_with() -> None:
    assert PERMISSIVE["max_gross_exposure"] == 100.0  # so that nothing here is refused by a limit
