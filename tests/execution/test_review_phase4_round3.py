"""Phase 4 review, round 3 (``.agent/reviews/phase4-round3.md``): what others do at the same time, what an account was
worth before another joined it, and a day that is missing."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from quantradar.core.types import AssetClass, ExecutionMode, OrderStatus, Origin, Side
from quantradar.execution import session
from quantradar.execution.killswitch import KillSwitchError
from quantradar.execution.risk import Working
from quantradar.execution.runtime import ExecutionRuntime
from quantradar.execution.session import StepRunning, one_at_a_time
from quantradar.execution.snapshots import remember_equity
from quantradar.execution.store import ExecutionStore
from quantradar.execution.wire import TOO_SMALL, BrokerRejected
from tests.execution.helpers import LIVE_ENV, NOW, PERMISSIVE, D, FakeBroker, engine, intent, market, portfolio, runtime
from tests.execution.test_session import account, go, order, place

PAPER, DAY = ExecutionMode.PAPER, timedelta(days=1)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session, "TRADE_WAIT_S", 0.0)


# ---------------------------------------------------------------------- closed once, whoever closes (R4r3-01)
class Interrupted(FakeBroker):
    """Something else happens right after the account was asked what it holds."""

    then: Callable[[], Any] | None = None

    def positions(self) -> dict[str, Decimal]:
        held, act, self.then = super().positions(), self.then, None
        if act is not None:
            act()
        return held


def flattens(tmp_path: Path, fake: FakeBroker, **risk: Any) -> ExecutionRuntime:
    limits, halt = {**PERMISSIVE, **risk}, {"kill_switch_flatten": True}
    return runtime(tmp_path, mode=PAPER, env=LIVE_ENV, adapters={"paper:alpaca": fake}, risk=limits, execution=halt)


def halts(rt: ExecutionRuntime) -> None:
    with suppress(KillSwitchError):  # not everything is done: that is said, and not what is asked here
        rt.service.engage("tester", "stop")


@pytest.mark.parametrize("first", ["halt", "flatten"])
@pytest.mark.parametrize("second", ["halt", "flatten"])
def test_two_closes_at_once_close_once(tmp_path: Path, first: str, second: str) -> None:
    """B has asked the account; before it decides, A's close of the same position trades and is booked."""
    fake = Interrupted(fills_at_once=True)
    a, b = flattens(tmp_path, fake), flattens(tmp_path, fake, allow_shorting=False)
    b.service.submit_intent(intent(quantity=10, mode=PAPER), portfolio(), market(), NOW)

    def close(rt: ExecutionRuntime, how: str) -> None:
        halts(rt) if how == "halt" else rt.service.close_positions("done", by="operator")

    fake.then = lambda: close(a, first)
    close(b, second)
    assert [o.quantity for o in fake.submitted if o.side is Side.SELL] == [10] and fake.positions() == {}


def test_halts_that_overlap_close_every_position_once(tmp_path: Path) -> None:
    class Slow(FakeBroker):
        def positions(self) -> dict[str, Decimal]:
            time.sleep(0.004)
            return super().positions()

        def submit(self, order: Any) -> Any:
            time.sleep(0.004)
            return super().submit(order)

    for k in range(4):
        fake, symbols = Slow(fills_at_once=True), ("AAPL", "MSFT", "TSLA", "XOM")
        rts = [flattens(tmp_path / str(k), fake) for _ in range(3)]
        prices = market(dict.fromkeys(symbols, 100.0))
        for s in symbols:
            rts[0].service.submit_intent(intent(s, quantity=10, mode=PAPER), portfolio(), prices, NOW)
        threads = [threading.Thread(target=halts, args=(rt,)) for rt in rts]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert fake.positions() == {} and len(fake.submitted) == 8


# ---------------------------------------------------------------------- a step beside others (R4r3-02)
def meanwhile(monkeypatch: pytest.MonkeyPatch, rt: ExecutionRuntime, act: Callable[[], Any]) -> None:
    """``act`` happens when the step has worked out its first order, and before that is stored."""
    real, once = rt.service.submit_intent, [act]

    def late(*args: Any, **kw: Any) -> Any:
        if once:
            once.pop()()
        return real(*args, **kw)

    monkeypatch.setattr(rt.service, "submit_intent", late)


def test_a_steps_order_is_refused_beside_one_that_came_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeBroker(fills_at_once=True)
    rt, look = account(tmp_path, fake)
    go(rt, look, 1.0, "AAPL", "MSFT")
    fake.fills_at_once = False
    meanwhile(monkeypatch, rt, lambda: rt.service.close_positions("an operator", only={"AAPL"}))
    aapl, msft = go(rt, look, 0.0, "AAPL", "MSFT")
    assert aapl.failed and aapl.outcome is not None and aapl.outcome.order is None
    assert [r.message for r in aapl.outcome.decision.failed] == ["another order in it was placed meanwhile"]
    assert order(msft)[0] is Side.SELL and sorted(o.symbol for o in fake.submitted[2:]) == ["AAPL", "MSFT"]
    again = go(rt, look, 0.0, "AAPL", "MSFT")  # when it is there already, nothing is proposed
    assert ["is still open" in m.why for m in again] == [True, True] and not any(m.failed for m in again)


def test_a_steps_order_is_refused_after_a_fill_that_came_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeBroker(fills_at_once=True)
    rt, look = account(tmp_path, fake)
    go(rt, look, 1.0)
    meanwhile(monkeypatch, rt, lambda: rt.service.close_positions("an operator"))
    [aapl] = go(rt, look, 0.0)
    assert aapl.outcome is not None and "fresh_portfolio" in {r.rule for r in aapl.outcome.decision.failed}
    assert fake.positions() == {} and len(fake.submitted) == 2


def test_an_agents_order_approved_during_a_step_is_not_doubled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeBroker()
    rt, look = account(tmp_path, fake)
    asked = intent("AAPL", quantity=15, origin=Origin.AGENT, strategy_id="agent", mode=PAPER)
    waits = str(rt.service.submit_intent(asked, portfolio(), market(), NOW).approval_id)
    meanwhile(monkeypatch, rt, lambda: rt.service.approve(waits, "me", portfolio(), market(), NOW))
    [move] = go(rt, look, 1.0)
    assert move.failed and [o.quantity for o in fake.submitted] == [15]


def test_only_an_order_that_asks_for_it_has_to_be_alone() -> None:
    waiting = Working(AssetClass.EQUITY, D(100), sells=D(2), sure_sells=D(2))
    book = replace(portfolio(positions={"AAPL": (10, 100.0)}), working={"AAPL": waiting})
    sale = intent(side=Side.SELL, quantity=1, mode=PAPER)
    for alone in (False, True):
        said = engine().evaluate(sale, book, market(), PAPER, NOW, alone=alone)
        assert ("nothing_on_its_way" in {r.rule for r in said.failed}) is alone


def test_the_way_out_of_a_turn_is_given_a_moment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A broker says "accepted", and trades a moment later: the other side can still be opened in the same step."""
    monkeypatch.setattr(session, "TRADE_WAIT_S", 2.0)

    class Later(FakeBroker):
        asks = 0

        def refresh(self, ref: Any) -> Any:
            self.asks += 1
            if self.asks == 2:
                self.state[ref.client_order_id] = (OrderStatus.FILLED, self.submitted[-1].quantity, D(100))
                self.held["AAPL"] = D(0)
            return super().refresh(ref)

    fake = Later(fills_at_once=True)
    rt, look = account(tmp_path, fake)
    go(rt, look, 1.0)
    fake.fills_at_once = False
    out, into = go(rt, look, -1.0)
    assert order(out)[2] is OrderStatus.ACCEPTED and order(into)[0] is Side.SELL and fake.asks == 2


def test_a_turn_in_equal_parts_is_no_order_sent_twice(tmp_path: Path) -> None:
    """Out of 100 shares and into a short of 100: the second was refused as a copy of the first for a minute."""
    [short] = go(*account(tmp_path / "flat", FakeBroker(fills_at_once=True)), -1.0)
    rt, look = account(tmp_path, FakeBroker(fills_at_once=True), duplicate_window_s=60)
    place(rt, "AAPL", order(short)[1])
    out, into = go(rt, look, -1.0)
    assert order(out) == order(into) == order(short)
    [again] = go(rt, look, -1.0)
    assert again.why == "it holds what it should"


def test_the_same_order_by_hand_is_still_a_copy() -> None:
    """Sent twice by mistake, a sale would close the position and then go short. A step's second one is refused as well
    when the account has not shown its first yet."""
    e, flat = engine(duplicate_window_s=60, allow_shorting=True), portfolio()

    def refused(book: Any, history: Any, alone: bool) -> tuple[bool, Any]:
        said = e.evaluate(intent(side=Side.SELL, quantity=10), book, market(), PAPER, NOW, history, alone=alone)
        return "duplicate" in {r.rule for r in said.failed}, said.history

    _, closed = refused(portfolio(positions={"AAPL": (10, 100)}), None, True)
    assert refused(flat, closed, False)[0]
    copy, opened = refused(flat, closed, True)
    assert not copy and refused(flat, opened, True)[0]


def test_every_way_out_comes_before_any_way_in(tmp_path: Path) -> None:
    """A turn whose new side is larger came after the entries, and a limit on orders could stop its way out."""
    fake = FakeBroker(fills_at_once=True)
    rt, look = account(tmp_path, fake)
    short = intent("MSFT", side=Side.SELL, quantity=5, mode=PAPER)
    rt.service.submit_intent(short, portfolio(), market({"MSFT": 100.0}), NOW)
    moves = go(rt, look, 1.0, "AAPL", "MSFT")
    assert [(m.symbol, order(m)[0]) for m in moves] == [("MSFT", Side.BUY), ("AAPL", Side.BUY), ("MSFT", Side.BUY)]
    assert order(moves[0])[1] == 5 and moves[1].day == moves[2].day


# ---------------------------------------------------------------------- what an account was worth (R4r3-03)
def worth_over(tmp_path: Path, days: list[dict[str, float]]) -> list[tuple[float, float]]:
    store, out = ExecutionStore(tmp_path / "execution.db"), []
    for k, worth in enumerate(days):
        with store.write() as conn:
            start, high = remember_equity(conn, NOW + k * DAY, {a: D(str(v)) for a, v in worth.items()})
        out.append((float(start), float(high)))
    return out


def test_an_account_that_joins_does_not_hide_what_another_has_lost(tmp_path: Path) -> None:
    falling = [100_000.0 - 1_000 * k for k in range(18)]
    days = [{"PAPER alpaca 1": v} | ({"PAPER kraken 1": 50_000.0} if k >= 9 else {}) for k, v in enumerate(falling)]
    seen = worth_over(tmp_path, days)
    assert seen[8] == (93_000, 100_000) and seen[9] == (
        142_000,
        150_000,
    )  # the coins were always there, as far as known
    assert seen[-1] == (134_000, 150_000) and 1 - (falling[-1] + 50_000) / seen[-1][1] > 0.1


def test_an_account_that_is_not_asked_one_day_keeps_its_value(tmp_path: Path) -> None:
    both, one = {"PAPER a 1": 100.0, "PAPER b 1": 50.0}, {"PAPER a 1": 120.0}
    seen = worth_over(tmp_path, [both, one, {"PAPER a 1": 90.0, "PAPER b 1": 40.0}])
    assert seen == [(150, 150), (100, 120), (170, 170)]  # the best day: 120, and the 50 last seen of the other


def test_a_replaced_key_is_noticed(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    from quantradar.execution.brokers.ccxt import CCXTBroker

    class Exchange:
        def set_sandbox_mode(self, on: bool) -> None: ...

        def load_markets(self) -> None: ...

    def named(key: str, account: str = "") -> str:
        broker = CCXTBroker("kraken", live=False, api_key=key, secret="s", exchange=Exchange(), account=account)
        return f"PAPER kraken {broker.account()}"

    old, new = named("one"), named("two")
    with caplog.at_level(logging.WARNING):
        worth_over(tmp_path, [{old: 100.0}, {old: 80.0}])
        assert not caplog.records
        store = ExecutionStore(tmp_path / "execution.db")
        with store.write() as conn:
            remember_equity(conn, NOW + 2 * DAY, {new: D(80)})
    [told] = caplog.records
    name = old.removeprefix("PAPER kraken ")
    assert "execution.ccxt_account" in told.getMessage() and repr(name) in told.getMessage()
    assert named("two", name) == old  # with it, the account goes on


# ---------------------------------------------------------------------- a day that is missing (R4r3-04)
def test_a_day_that_one_symbol_has_was_a_session_for_all(tmp_path: Path) -> None:
    """One download failed: MSFT was traded on the day before yesterday, and nothing said so."""
    fake = FakeBroker(fills_at_once=True)
    rt, look = account(tmp_path, fake)
    msft, aapl = go(rt, look, 1.0, "AAPL", "MSFT", ended={"MSFT": NOW - DAY - timedelta(hours=2)})
    assert msft.failed and "from 2026-03-01, and others have one from 2026-03-02" in msft.why
    assert order(aapl)[2] is OrderStatus.FILLED and str(aapl.day) == "2026-03-02" and str(msft.day) == "2026-03-01"
    [alone] = go(rt, look, 1.0, "MSFT", ended={"MSFT": NOW - DAY - timedelta(hours=2)})  # it may have been a holiday
    assert alone.outcome is not None and str(alone.day) == "2026-03-01"


# ---------------------------------------------------------------------- minors
def test_what_is_too_small_to_sell_is_left(tmp_path: Path) -> None:
    fake = FakeBroker(fills_at_once=True)
    rt, look = account(tmp_path, fake)
    place(rt, "BTC", D("0.0000004"))
    fake.submit_error = BrokerRejected(f"{TOO_SMALL}: 4E-7 rounds to 0, below the minimum 0.0001")
    [left] = go(rt, look, 0.0, "BTC", kind=AssetClass.CRYPTO)
    assert order(left)[2] is OrderStatus.REJECTED and not left.failed
    fake.submit_error = BrokerRejected("insufficient funds")
    [refused] = go(rt, look, 0.0, "BTC", kind=AssetClass.CRYPTO)
    assert refused.failed


def test_a_symbol_by_another_name_is_refused(tmp_path: Path) -> None:
    """The account holds AAPL, and a step on ``aapl`` saw nothing to sell."""
    rt, look = account(tmp_path, FakeBroker(fills_at_once=True))
    with pytest.raises(ValueError, match="aapl is called AAPL here"):
        go(rt, look, 0.0, "aapl")
    with pytest.raises(ValueError, match="BTC/USD is called BTC here"):
        go(rt, look, 0.0, "BTC/USD", kind=AssetClass.CRYPTO)


def test_what_nobody_confirmed_is_not_done(tmp_path: Path) -> None:
    fake = FakeBroker()
    rt, look = account(tmp_path, fake, max_open_positions=0)
    [waits] = go(rt, look, 1.0)
    assert waits.outcome is not None and waits.outcome.approval_id and waits.failed
    lost = FakeBroker()
    lost.submit_error, lost.ask_error = TimeoutError("read timed out"), TimeoutError("read timed out")
    rt, look = account(tmp_path / "lost", lost)
    [unknown] = go(rt, look, 1.0)
    assert order(unknown)[2] is OrderStatus.SUBMITTED and unknown.failed


def test_an_order_that_its_broker_calls_pending_is_ordered(tmp_path: Path) -> None:
    """R4r4-01: Alpaca first answers ``pending_new``. The step said "not done", and a person would order it again."""

    class Pending(FakeBroker):
        def submit(self, order: Any) -> Any:
            super().submit(order)
            return self.report(order.client_order_id, OrderStatus.SUBMITTED, 0, None)

    fake = Pending()
    rt, look = account(tmp_path, fake)
    [move] = go(rt, look, 1.0)
    assert order(move)[2] is OrderStatus.SUBMITTED and not move.failed
    fake.report(fake.submitted[0].client_order_id, OrderStatus.FILLED, float(fake.submitted[0].quantity), 100.0)
    rt.oms.reconcile()
    assert rt.oms.open_orders() == []


@pytest.mark.parametrize("over", [OrderStatus.CANCELED, OrderStatus.EXPIRED])
def test_an_order_that_is_over_at_once_is_not_ordered(tmp_path: Path, over: OrderStatus) -> None:
    class Over(FakeBroker):
        def submit(self, order: Any) -> Any:
            super().submit(order)
            return self.report(order.client_order_id, over, 0, None)

    [move] = go(*account(tmp_path, Over()), 1.0)
    assert order(move)[2] is over and move.failed


@pytest.mark.parametrize("fails", ["AAPL", "MSFT"])
def test_an_error_in_one_symbol_is_told_and_stops_no_other(tmp_path: Path, fails: str) -> None:
    rt, look = account(tmp_path, FakeBroker(fills_at_once=True))
    looks = iter(["the first", "AAPL", "MSFT"])

    def unreachable() -> Any:
        if next(looks) == fails:
            raise TimeoutError("read timed out")
        return look()

    moves = {m.symbol: m for m in go(rt, unreachable, 1.0, "AAPL", "MSFT")}
    lost = moves.pop(fails)
    assert lost.failed and lost.why == "TimeoutError: read timed out"
    assert [order(m)[2] for m in moves.values()] == [OrderStatus.FILLED]


def test_a_brokers_timeout_is_not_another_step(tmp_path: Path) -> None:
    with pytest.raises(TimeoutError, match="the broker"), one_at_a_time(tmp_path, PAPER):
        raise TimeoutError("the broker did not answer")
    assert not issubclass(StepRunning, TimeoutError)
