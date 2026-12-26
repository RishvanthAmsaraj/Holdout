"""The order path under pressure (SPEC 4.4; VR-3): an order exists, and counts toward every limit, from its approval; a
lost answer is not a refusal, and makes no room either; fills are booked as they happened; an approval covers what was
shown and no more; and the order store, not a process, decides what rests at the simulated broker."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from quantradar.core.clock import SimClock
from quantradar.core.types import AssetClass, Decision, ExecutionMode, OrderStatus, OrderType, Origin, Side, TimeInForce
from quantradar.execution.brokers.base import BrokerRejected, BrokerUpdate
from quantradar.execution.hitl import ApprovalError
from quantradar.execution.oms import ARRIVES_WITHIN, OMS
from quantradar.execution.risk import Working
from quantradar.execution.runner import ReplayRunner
from quantradar.execution.runtime import ExecutionRuntime
from quantradar.execution.service import Outcome
from quantradar.execution.snapshots import book_portfolio
from quantradar.quant.strategies.base import BarContext, Strategy, StrategyIntent
from tests.execution.helpers import (
    EVERY_FILL,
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
SYMBOLS = [f"S{k}" for k in range(10)]
PRICES = dict.fromkeys(["AAPL", "MSFT", "TSLA", "BTC", "ETH", *SYMBOLS], 100.0)
MARKET = market(PRICES)


def send(rt: ExecutionRuntime, symbol: str, side: Side, quantity: float, **kw: Any) -> Outcome:
    held, now, fills = kw.pop("held", None), kw.pop("now", NOW), kw.pop("fills", EVERY_FILL)
    book = portfolio(positions=held, as_of=now, crypto=("BTC", "ETH"), fills=fills)
    return rt.service.submit_intent(intent(symbol, side, quantity, **kw), book, market(PRICES, now=now), now)


def failed(out: Outcome) -> set[str]:
    return {r.rule for r in out.decision.failed}


def paper(tmp_path: Path, broker: FakeBroker | None = None, **kw: Any) -> tuple[ExecutionRuntime, FakeBroker, SimClock]:
    clock, fake = kw.pop("clock", None) or SimClock(NOW), broker or FakeBroker()
    kw.setdefault("adapters", {"paper:alpaca": fake})
    return runtime(tmp_path, mode=ExecutionMode.PAPER, env=LIVE_ENV, clock=clock, **kw), fake, clock


def place(rt: ExecutionRuntime, quantity: float = 10, **kw: Any) -> str:
    out = send(rt, kw.pop("symbol", "AAPL"), kw.pop("side", Side.BUY), quantity, mode=ExecutionMode.PAPER, **kw)
    assert out.order is not None, failed(out)
    return out.order.order_id


def order(rt: ExecutionRuntime, order_id: str) -> Any:
    rec = rt.oms.get(order_id)
    assert rec is not None
    return rec


def cancelled(rt: ExecutionRuntime, order_id: str) -> bool:
    rec = rt.oms.cancel(order_id, "stop")
    return rec is not None and rec.status is S.CANCELED


def booked(rt: ExecutionRuntime) -> list[tuple[str, str, Decimal, Decimal]]:
    with rt.store.read() as conn:
        rows = conn.execute("SELECT symbol, side, quantity, price FROM fills ORDER BY rowid").fetchall()
    return [(r["symbol"], r["side"], Decimal(r["quantity"]), Decimal(r["price"])) for r in rows]


# ---------------------------------------------------------------------- limits hold for what the book can become
def test_orders_sent_one_after_the_other_share_the_gross_limit(tmp_path: Path) -> None:
    rt = runtime(tmp_path, risk={**PERMISSIVE, "max_gross_exposure": 1.0})
    sent = [send(rt, s, Side.BUY, 195) for s in SYMBOLS]  # 19.5% of equity each, and the book shows none of them yet
    assert [o.decision.decision is Decision.APPROVE for o in sent] == [True] * 5 + [False] * 5
    assert all("max_gross_exposure" in failed(o) for o in sent[5:])


@pytest.mark.parametrize(
    ("limit", "first", "second", "rule"),
    [
        ({"max_position_weight": 0.2}, ("AAPL", Side.BUY, 150), ("AAPL", Side.BUY, 60), "max_position_weight"),
        ({"max_net_exposure": 0.2}, ("AAPL", Side.SELL, 150), ("MSFT", Side.SELL, 60), "max_net_exposure"),
        (
            {"max_sector_weight": 0.2, "sectors": {"AAPL": "tech", "MSFT": "tech"}},
            ("AAPL", Side.BUY, 150),
            ("MSFT", Side.BUY, 60),
            "sector_cap",
        ),
        ({"max_open_positions": 1}, ("AAPL", Side.BUY, 1), ("MSFT", Side.BUY, 1), "max_open_positions"),
    ],
)
def test_every_limit_counts_the_order_before_it(
    limit: dict[str, Any], first: Any, second: Any, rule: str, tmp_path: Path
) -> None:
    rt = runtime(tmp_path, risk={**PERMISSIVE, **limit})
    assert failed(send(rt, *first)) == set()
    assert failed(send(rt, *second)) == {rule}
    alone = runtime(tmp_path / "alone", risk={**PERMISSIVE, **limit})
    assert failed(send(alone, *second)) == set()


def test_the_crypto_cap_counts_coins_on_their_way(tmp_path: Path) -> None:
    rt = runtime(tmp_path, risk={**PERMISSIVE, "max_crypto_weight": 0.2})
    assert failed(send(rt, "BTC", Side.BUY, 150, asset_class=AssetClass.CRYPTO)) == set()
    assert failed(send(rt, "ETH", Side.BUY, 60, asset_class=AssetClass.CRYPTO)) == {"crypto_cap"}


def test_a_position_cannot_be_sold_twice(tmp_path: Path) -> None:
    rt = runtime(tmp_path, risk={**PERMISSIVE, "allow_shorting": False})
    held = {"AAPL": (100.0, 100.0)}
    assert failed(send(rt, "AAPL", Side.SELL, 100, held=held)) == set()
    assert failed(send(rt, "AAPL", Side.SELL, 50, held=held)) == {"shorting"}


def test_a_rotation_fits_when_the_sale_is_certain(tmp_path: Path) -> None:
    held, full = {"AAPL": (1000.0, 100.0)}, {**PERMISSIVE, "max_gross_exposure": 1.0}
    rt = runtime(tmp_path / "market", risk=full)
    assert failed(send(rt, "AAPL", Side.SELL, 1000, held=held)) == set()
    assert failed(send(rt, "MSFT", Side.BUY, 1000, held=held)) == set()  # a market sale makes room at once
    rt = runtime(tmp_path / "limit", risk=full)
    resting = {"order_type": OrderType.LIMIT, "limit_price": 100.5}
    assert failed(send(rt, "AAPL", Side.SELL, 1000, held=held, **resting)) == set()
    assert failed(send(rt, "MSFT", Side.BUY, 1000, held=held)) == {"max_gross_exposure"}  # it may never trade


def test_a_target_weight_counts_what_is_on_its_way(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    ten = {"quantity": None, "target_weight": D("0.10")}
    first = rt.service.submit_intent(intent(**ten), portfolio(), MARKET, NOW)
    assert first.order is not None and first.order.quantity == 100
    again = rt.service.submit_intent(intent(**ten, strategy_id="other"), portfolio(), MARKET, NOW)
    assert again.order is None and "already at the target" in str([r.message for r in again.decision.failed])
    more = rt.service.submit_intent(intent(quantity=None, target_weight=D("0.15")), portfolio(), MARKET, NOW)
    assert more.order is not None and more.order.quantity == 50


def test_only_the_unfilled_part_is_on_its_way(tmp_path: Path) -> None:
    rt, fake, clock = paper(tmp_path, risk={**PERMISSIVE, "max_position_weight": 0.2})
    first = place(rt, 150)
    rt.oms.apply(fake.report(order(rt, first).client_order_id, S.PARTIALLY_FILLED, 100, 100.0))
    held, later = {"AAPL": (100.0, 100.0)}, clock.advance(timedelta(minutes=1))
    assert failed(send(rt, "AAPL", Side.BUY, 60, held=held, now=later, mode=ExecutionMode.PAPER)) == {
        "max_position_weight"
    }
    assert failed(send(rt, "AAPL", Side.BUY, 50, held=held, now=later, mode=ExecutionMode.PAPER)) == set()


def test_an_order_counts_from_its_approval_whoever_was_to_send_it(tmp_path: Path) -> None:
    """R4r1-05: it is stored in the transaction that approves it. There is no moment, and no time limit, in which
    another process does not see it; one that was never sent is closed, and then it no longer counts."""
    limits = {**PERMISSIVE, "max_gross_exposure": 1.0}
    clock = SimClock(NOW)
    here, there = (runtime(tmp_path, risk=limits, clock=clock) for _ in range(2))
    here.oms.submit = lambda approved: None  # type: ignore[assignment,method-assign,return-value]  # it dies here
    assert send(here, "AAPL", Side.BUY, 900).decision.decision is Decision.APPROVE
    [stored] = there.oms.open_orders()
    assert (stored.status, stored.symbol, stored.quantity) == (S.NEW, "AAPL", 900)
    much_later = clock.advance(timedelta(hours=3))
    assert failed(send(there, "MSFT", Side.BUY, 200, now=much_later)) == {"max_gross_exposure"}
    there.oms.reconcile()
    assert order(there, stored.order_id).reason == "it was never sent"
    assert failed(send(there, "MSFT", Side.BUY, 201, now=much_later)) == set()


def test_an_approval_that_cannot_be_stored_approves_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = runtime(tmp_path)
    monkeypatch.setattr(rt.oms.book, "insert", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("disk full")))
    with pytest.raises(sqlite3.OperationalError, match="disk full"):
        send(rt, "AAPL", Side.BUY, 10)
    assert rt.service.history().attempts == () and rt.records.waiting() == 0  # nor is it recorded, or counted


def test_processes_that_race_cannot_break_a_limit_together(tmp_path: Path) -> None:
    limits = {**PERMISSIVE, "max_gross_exposure": 1.0}
    runtimes = [runtime(tmp_path, risk=limits) for _ in SYMBOLS]
    barrier, outcomes = threading.Barrier(len(SYMBOLS)), []

    def go(rt: ExecutionRuntime, symbol: str) -> None:
        barrier.wait()
        outcomes.append(send(rt, symbol, Side.BUY, 195))

    threads = [threading.Thread(target=go, args=pair) for pair in zip(runtimes, SYMBOLS, strict=True)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(o.decision.decision.value for o in outcomes) == ["APPROVE"] * 5 + ["REJECT"] * 5


def test_a_book_that_lacks_a_fill_is_refused(tmp_path: Path) -> None:
    """R4r1-16: by which fills it holds. A simulated fill carries its bar's time, and a booking the time at which it
    began: neither says whether a snapshot has it."""
    rt = runtime(tmp_path)
    send(rt, "AAPL", Side.BUY, 10)
    before = rt.service.last_fill()
    rt.oms.on_bar("AAPL", NOW - timedelta(days=1), 100.0, 101.0, 99.0, 0.01, 1e6)  # an old bar
    assert before == 0 and rt.service.last_fill() == 1
    later = NOW + timedelta(days=1)  # when the snapshot says it was taken does not matter
    assert failed(send(rt, "MSFT", Side.BUY, 10, now=later, fills=before)) == {"fresh_portfolio"}
    assert failed(send(rt, "MSFT", Side.BUY, 11, now=later, fills=rt.service.last_fill())) == set()
    book = book_portfolio(rt.store, D(100_000), later, mode=ExecutionMode.SHADOW)
    assert book.fills == 1 and book.positions["AAPL"].quantity == 10
    assert book_portfolio(rt.store, D(100_000), later, mode=ExecutionMode.PAPER).fills == 0


def test_reach_is_what_the_orders_can_lead_to() -> None:
    w = Working().plus(Side.BUY, D(30), sure=False, price=D(100)).plus(Side.SELL, D(20), sure=True, price=D(100))
    book = portfolio(positions={"AAPL": (50.0, 100.0)}, working={"AAPL": w})
    assert book.reach("AAPL") == (30, 60)  # the sale the broker has happens, the purchase may
    assert book.reach("MSFT") == (0, 0)


@pytest.mark.parametrize("quiet", [True, False])
def test_an_order_nobody_can_confirm_makes_no_room(quiet: bool, tmp_path: Path) -> None:
    """R4r1-06: a market sale whose answer was lost may not have happened, nor may the purchase before a sale."""
    fake = FakeBroker()
    fake.submit_error = TimeoutError("no answer")
    if quiet:
        fake.ask_error = ConnectionError("down")
    risk = {**PERMISSIVE, "max_gross_exposure": 1.0, "allow_shorting": False}
    rt, _, _ = paper(tmp_path, fake, risk=risk)
    kw: dict[str, Any] = {"mode": ExecutionMode.PAPER}
    held = {"AAPL": (1000.0, 100.0)}
    assert failed(send(rt, "AAPL", Side.SELL, 1000, held=held, **kw)) == set()
    assert failed(send(rt, "MSFT", Side.BUY, 1000, held=held, **kw)) == {"max_gross_exposure"}
    fake.submit_error = fake.ask_error = None
    sure, _, _ = paper(tmp_path / "sure", FakeBroker(), risk=risk)
    assert failed(send(sure, "AAPL", Side.SELL, 1000, held=held, **kw)) == set()  # this one the broker has
    assert failed(send(sure, "MSFT", Side.BUY, 1000, held=held, **kw)) == set()
    lost, _, _ = paper(tmp_path / "lost", fake, risk=risk)
    fake.submit_error = TimeoutError("no answer")
    assert failed(send(lost, "TSLA", Side.BUY, 1, **kw)) == set()
    assert "shorting" in failed(send(lost, "TSLA", Side.SELL, 1, **kw))  # it may have nothing to sell


def test_a_target_weight_is_not_sized_beside_orders_that_may_not_fill(tmp_path: Path) -> None:
    """R4r1-19: with a protective stop resting, 'to 4%' bought the position a second time."""
    rt = runtime(tmp_path)
    held = {"AAPL": (30.0, 100.0)}
    stop = {"order_type": OrderType.STOP, "stop_price": D(80), "tif": TimeInForce.GTC}
    assert failed(send(rt, "AAPL", Side.SELL, 30, held=held, **stop)) == set()
    for side, weight in ((Side.BUY, "0.04"), (Side.SELL, "0")):
        out = rt.service.submit_intent(
            intent("AAPL", side, None, target_weight=D(weight)), portfolio(positions=held), MARKET, NOW
        )
        assert failed(out) == {"sizing"} and "may or may not fill" in out.decision.failed[0].message


# ---------------------------------------------------------------------- a way out is always open (R4r1-21)
def test_no_limit_on_orders_keeps_a_position_from_being_closed(tmp_path: Path) -> None:
    shipped = {"max_adv_participation": 1.0}  # the limits as shipped; the volume is not what this is about
    rt = runtime(tmp_path, risk=shipped)
    held = {"AAPL": (200.0, 100.0)}  # 20% of equity: four times what one order may be, ten times a market order
    for k in range(4):  # in equal parts, one right after the other
        out = send(rt, "AAPL", Side.SELL, 50, held=held)
        assert failed(out) == set() and out.order is not None, k
    assert {"max_order_notional", "shorting"} <= failed(send(rt, "AAPL", Side.SELL, 51, held=held))  # past flat
    rt = runtime(tmp_path / "again", risk=shipped)
    for _ in range(3):
        assert "max_order_notional" in failed(send(rt, "MSFT", Side.BUY, 60))
    assert "lockout" in failed(send(rt, "MSFT", Side.BUY, 1))  # the strategy may open nothing for a while
    assert failed(send(rt, "AAPL", Side.SELL, 200, held=held)) == set()  # and may still get out


def test_after_a_drawdown_positions_can_be_closed_and_not_opened(tmp_path: Path) -> None:
    rt = runtime(tmp_path, risk={**PERMISSIVE, "rolling_drawdown_pct": 0.10})
    down = {"hwm": 120_000, "positions": {"AAPL": (100.0, 100.0)}}
    out = rt.service.submit_intent(intent(side=Side.SELL, quantity=100), portfolio(100_000, **down), MARKET, NOW)
    assert out.order is not None and out.order.status is S.ACCEPTED and not rt.kill_switch.engaged()
    out = rt.service.submit_intent(intent("MSFT", quantity=1), portfolio(100_000, **down), MARKET, NOW)
    assert failed(out) == {"drawdown_breaker"} and rt.kill_switch.engaged()


def test_when_the_daily_loss_trips_resting_entries_go_and_exits_stay(tmp_path: Path) -> None:
    """R4r1-36: reduce-only for the rest of the session, also for what was sent before."""
    rt, _, _ = paper(tmp_path, risk={**PERMISSIVE, "daily_loss_limit_pct": 0.02})
    held: dict[str, Any] = {"AAPL": (10.0, 100.0), "TSLA": (-10.0, 100.0)}
    kw: dict[str, Any] = {
        "held": held,
        "mode": ExecutionMode.PAPER,
        "order_type": OrderType.LIMIT,
        "limit_price": 100.2,
    }
    entries = [
        send(rt, "AAPL", Side.BUY, 5, **kw),
        send(rt, "MSFT", Side.BUY, 5, **kw),
        send(rt, "TSLA", Side.SELL, 5, **kw),
    ]
    exits = [send(rt, "AAPL", Side.SELL, 10, **kw), send(rt, "TSLA", Side.BUY, 10, **kw)]
    lost = portfolio(97_000, held, sod=100_000)
    out = rt.service.submit_intent(intent("MSFT", quantity=1, mode=ExecutionMode.PAPER), lost, MARKET, NOW)
    assert failed(out) == {"daily_loss"}
    assert [order(rt, o.order.order_id).status for o in entries if o.order] == [S.CANCELED] * 3
    assert [order(rt, o.order.order_id).status for o in exits if o.order] == [S.ACCEPTED] * 2


def test_a_lockout_ends_for_one_that_keeps_asking(tmp_path: Path) -> None:
    """R4r1-22: being refused for the lockout, or for asking too often, is no new reject."""
    clock = SimClock(NOW)
    rt = runtime(tmp_path, risk={**PERMISSIVE, "symbol_denylist": ["BAD"]}, clock=clock)
    prices = market({**PRICES, "BAD": 100.0})
    for _ in range(3):
        rt.service.submit_intent(intent("BAD"), portfolio(), prices, NOW)
    assert failed(send(rt, "AAPL", Side.BUY, 1, strategy_id="other")) == set()  # it is not another one's lockout
    waited = 0
    while failed(send(rt, "AAPL", Side.BUY, 1, now=clock.now())) == {"lockout"}:
        clock.advance(timedelta(minutes=1))
        waited += 1
        assert waited < 60
    assert waited == 15


def test_one_market_has_one_name(tmp_path: Path) -> None:
    """R4r1-30: under two names it had two limits, and stood on no list."""
    rt = runtime(tmp_path, risk={**PERMISSIVE, "max_position_weight": 0.2, "symbol_denylist": ["ETH/USD", "brk-b"]})
    coin: dict[str, Any] = {"asset_class": AssetClass.CRYPTO}
    assert failed(send(rt, "BTC", Side.BUY, 180, **coin)) == set()
    for alias in ("BTC/USD", "btc", "XBT"):
        assert "max_position_weight" in failed(send(rt, alias, Side.BUY, 180, strategy_id=alias, **coin)), alias
    coin["strategy_id"] = "another"  # the first is locked out by now
    assert failed(send(rt, "eth", Side.BUY, 1, **coin)) == {"symbol_lists"}
    assert "symbol_lists" in failed(send(rt, "BRK.B", Side.BUY, 1, strategy_id="third"))
    out = send(rt, "BTC/USDT", Side.BUY, 1, **coin)
    assert "symbol" in failed(out) and "only pairs against USD" in str([r.message for r in out.decision.failed])
    assert failed(send(rt, "MSFT", Side.BUY, 10, strategy_id="fourth")) == set()
    assert failed(send(rt, "msft", Side.BUY, Decimal("10.0"), strategy_id="fourth")) == {"duplicate"}  # type: ignore[arg-type]
    assert [o.symbol for o in rt.oms.open_orders()] == ["BTC", "MSFT"]


def test_a_stop_that_protects_a_position_may_be_far_from_the_market() -> None:
    e = engine(**PERMISSIVE)
    stop = {"order_type": OrderType.STOP, "stop_price": D(80)}
    held = portfolio(positions={"AAPL": (10.0, 100.0)})
    protective = e.evaluate(intent(side=Side.SELL, **stop), held, market(atr=0.1), ExecutionMode.SHADOW, NOW)
    assert protective.decision is Decision.APPROVE
    opening = e.evaluate(intent(side=Side.SELL, **stop), portfolio(), market(atr=0.1), ExecutionMode.SHADOW, NOW)
    assert "price_collar_stop" in {r.rule for r in opening.failed}


# ---------------------------------------------------------------------- an approval covers what was shown
def asked(rt: ExecutionRuntime, now: Any = NOW, **kw: Any) -> str:
    kw = {"quantity": 10, **kw}
    out = rt.service.submit_intent(intent(origin=Origin.AGENT, **kw), portfolio(), market(now=now), now)
    assert out.approval_id is not None, failed(out)
    return out.approval_id


def test_an_operator_is_not_held_by_the_agents_limits(tmp_path: Path) -> None:
    """How often an agent may ask is decided when it asks: its later requests cannot block one already on the desk."""
    rt = runtime(tmp_path)
    first = asked(rt)
    for k in range(9):  # the same order again, then others, until it is refused for asking
        rt.service.submit_intent(intent(origin=Origin.AGENT, quantity=10 + k), portfolio(), market(), NOW)
    history = rt.service.history()
    assert len(history.since(NOW, timedelta(minutes=1), Origin.AGENT.value)) == 10
    out = rt.service.approve(first, "alice", portfolio(), market(), NOW)
    assert out.order is not None and out.order.status is S.ACCEPTED, failed(out)
    after = rt.service.history()
    assert after.attempts == history.attempts and after.lockout_until == history.lockout_until  # nor does it count


def test_a_refused_approval_is_not_the_agents_reject(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    ids = [asked(rt, quantity=q) for q in (10, 11, 12)]
    for i in ids:
        out = rt.service.approve(i, "alice", portfolio(), market(age_s=600), NOW)
        assert out.decision.decision is Decision.REJECT and failed(out) >= {"fresh_quote"}
    history = rt.service.history()
    assert history.lockout_until == {} and history.consecutive_rejects[Origin.AGENT] == 0


@pytest.mark.parametrize(
    ("price", "adv", "changed"),
    [
        (100.0, 1e6, None),
        (103.0, 1e6, None),  # near enough
        (106.0, 1e6, "as_shown"),
        (94.0, 1e6, "as_shown"),
        (100.0, 5.0, "participation"),  # a soft rule that was not shown
    ],
)
def test_what_changed_since_it_was_shown_is_asked_again(
    price: float, adv: float, changed: str | None, tmp_path: Path
) -> None:
    rt = runtime(tmp_path)
    first = asked(rt)
    out = rt.service.approve(first, "alice", portfolio(), market({"AAPL": price}, adv=adv), NOW)
    done = rt.approvals.get(first)
    assert done is not None
    if changed is None:
        assert out.order is not None and out.approval_id is None and done.status == "approved"
        return
    assert out.order is None and out.approval_id not in (None, first) and rt.oms.open_orders() == []
    assert done.status == "rejected" and "changed since it was shown" in str(done.reason) and changed in failed(out)
    again = rt.service.approve(str(out.approval_id), "alice", portfolio(), market({"AAPL": price}, adv=adv), NOW)
    assert again.order is not None and again.order.status is S.ACCEPTED  # shown as it is now, and approved


@pytest.mark.parametrize("showings", [1, 2, 3])
def test_however_often_it_was_shown_an_approval_covers_that_order(showings: int, tmp_path: Path) -> None:
    """R4r1-01: once an order had been shown again, "it is not what was shown" was among the rules accepted, and the
    next approval covered any size at any price."""
    rt = runtime(tmp_path)
    waiting = asked(rt, quantity=None, target_weight=D("0.10"))
    equity = 100_000.0
    for _ in range(showings):
        equity *= 2
        out = rt.service.approve(waiting, "alice", portfolio(equity), market(), NOW)
        assert out.order is None and "as_shown" in failed(out), equity
        waiting = str(out.approval_id)
    out = rt.service.approve(waiting, "alice", portfolio(equity), market({"AAPL": 106.0}), NOW)
    assert out.order is None and "as_shown" in failed(out)  # nor at another price
    out = rt.service.approve(str(out.approval_id), "alice", portfolio(equity), market({"AAPL": 106.0}), NOW)
    assert out.order is not None and out.order.status is S.ACCEPTED


@pytest.mark.parametrize(
    ("shown", "now", "again"),
    [
        (100.0, 100.0, False),  # 10 shares, a tenth of the day's volume, both times
        (100.0, 97.0, False),  # near enough
        (100.0, 10.0, True),  # the whole day's volume by now
        (None, 100.0, True),  # not known then, and a tenth of it now
        (None, None, False),
    ],
)
def test_a_rule_is_accepted_as_far_as_it_was_broken(
    shown: float | None, now: float | None, again: bool, tmp_path: Path
) -> None:
    rt = runtime(tmp_path, risk={**PERMISSIVE, "max_adv_participation": 0.01})

    def seen(adv: float | None) -> Any:
        return market(adv=float("nan") if adv is None else adv) if adv else replace(market(), adv={})

    out = rt.service.submit_intent(intent(origin=Origin.AGENT), portfolio(), seen(shown), NOW)
    assert failed(out) == {"agent_origin", "participation"}
    done = rt.service.approve(str(out.approval_id), "alice", portfolio(), seen(now), NOW)
    assert (done.order is None) is again


def test_an_approval_and_its_order_are_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R4r1-34: a process that died in between left an approval that was approved, and no order."""
    rt = runtime(tmp_path)
    first = asked(rt)
    with monkeypatch.context() as m:
        m.setattr(rt.oms.book, "insert", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("disk full")))
        with pytest.raises(sqlite3.OperationalError):
            rt.service.approve(first, "alice", portfolio(), market(), NOW)
    still = rt.approvals.get(first)
    assert still is not None and still.status == "pending"
    monkeypatch.setattr(rt.oms, "submit", lambda approved: None)  # it dies before it sends the order
    rt.service.approve(first, "alice", portfolio(), market(), NOW)
    done, [stored] = rt.approvals.get(first), rt.oms.open_orders()
    assert done is not None and (done.status, done.order_id) == ("approved", stored.order_id)


def test_an_approval_that_cannot_be_ordered_from_here_still_waits(tmp_path: Path) -> None:
    """R4r1-29: it was used up, and the order refused."""
    rt = runtime(tmp_path, mode=ExecutionMode.PAPER, env={}, clock=SimClock(NOW))
    first = asked(rt, mode=ExecutionMode.PAPER)
    with pytest.raises(ApprovalError, match="still waits: paper credentials missing"):
        rt.service.approve(first, "alice", portfolio(), market(), NOW)
    able, _, _ = paper(tmp_path)
    able.kill_switch._write_row(1, "ops", "a halt", NOW.isoformat())
    with pytest.raises(ApprovalError, match="while the kill switch is engaged, and still waits"):
        able.service.approve(first, "alice", portfolio(), market(), NOW)
    able.kill_switch._write_row(0, "ops", "over", NOW.isoformat())
    out = able.service.approve(first, "alice", portfolio(), market(), NOW)
    assert out.order is not None and out.order.status is S.ACCEPTED


def test_a_target_weight_that_grew_is_asked_again(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    ask = {"quantity": None, "target_weight": D("0.10")}
    first = asked(rt, **ask)
    out = rt.service.approve(first, "alice", portfolio(200_000), market(), NOW)  # twice the shares by now
    assert out.order is None and "as_shown" in failed(out) and out.approval_id is not None
    first = asked(rt, **ask, strategy_id="other")
    out = rt.service.approve(first, "alice", portfolio(50_000), market(), NOW)  # half: within what was approved
    assert out.order is not None and out.order.quantity == 50


def test_an_approval_expires_whatever_zone_it_is_asked_in(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    first = asked(rt)
    ahead = (NOW + timedelta(minutes=6)).astimezone(ZoneInfo("America/New_York"))  # "10:06" sorts before "15:05"
    with pytest.raises(ApprovalError, match="is expired"):
        rt.service.approve(first, "alice", portfolio(as_of=ahead), market(now=ahead), ahead)


def test_the_breaker_trips_on_an_approval_too(tmp_path: Path) -> None:
    rt = runtime(tmp_path, risk={**PERMISSIVE, "rolling_drawdown_pct": 0.10})
    first = asked(rt)
    out = rt.service.approve(first, "alice", portfolio(100_000, hwm=120_000), market(), NOW)
    assert out.order is None and rt.kill_switch.engaged()
    assert rt.kill_switch.state().actor == "drawdown_breaker"


# ---------------------------------------------------------------------- a failed call is not a refusal
def test_an_order_whose_answer_was_lost_is_found_again(tmp_path: Path) -> None:
    fake = FakeBroker()
    fake.submit_error, fake.lost_answer = TimeoutError("no answer"), True
    rt, _, _ = paper(tmp_path, fake)
    rec = order(rt, place(rt))
    assert rec.status is S.ACCEPTED and rec.broker_order_id == "b-" + rec.client_order_id
    assert rt.audit is not None and len(rt.audit.records("order.sent_despite_error")) == 1


@pytest.mark.parametrize("asking", [None, ConnectionError("down")])
def test_an_order_nobody_can_place_stays_open_and_counts(asking: Exception | None, tmp_path: Path) -> None:
    fake = FakeBroker()
    fake.submit_error, fake.ask_error = TimeoutError("no answer"), asking
    rt, _, clock = paper(tmp_path, fake, risk={**PERMISSIVE, "max_position_weight": 0.2})
    first = place(rt, 150)
    rec = order(rt, first)
    assert rec.status is S.SUBMITTED and rec.reason == "outcome unknown: TimeoutError: no answer"
    assert (rec.venue, rec.account, rec.sent_at) == ("alpaca", "PA-1", NOW.isoformat())
    assert failed(send(rt, "AAPL", Side.BUY, 60, mode=ExecutionMode.PAPER)) == {"max_position_weight"}
    fake.ask_error = None
    rt.oms.reconcile()  # it may still arrive
    assert order(rt, first).status is S.SUBMITTED
    clock.advance(ARRIVES_WITHIN)
    [report] = rt.oms.reconcile()
    assert report.updated == [first] and order(rt, first).status is S.REJECTED
    assert order(rt, first).reason == "it never reached the broker"


def test_an_order_that_arrives_late_is_picked_up(tmp_path: Path) -> None:
    fake = FakeBroker()
    fake.submit_error = TimeoutError("no answer")
    rt, _, clock = paper(tmp_path, fake)
    rec = order(rt, place(rt))
    fake.report(rec.client_order_id, S.FILLED, 10, 101.0)
    clock.advance(timedelta(minutes=10))
    rt.oms.reconcile()
    now = order(rt, rec.order_id)
    assert now.status is S.FILLED and booked(rt) == [("AAPL", "buy", D(10), D(101))]
    assert now.reason == ""  # its outcome is known


def test_only_the_brokers_refusal_rejects(tmp_path: Path) -> None:
    fake = FakeBroker()
    fake.submit_error = BrokerRejected("insufficient buying power")
    rt, _, _ = paper(tmp_path, fake)
    rec = order(rt, place(rt))
    assert rec.status is S.REJECTED and "insufficient buying power" in rec.reason
    fake.submit_error, fake.lost_answer = BrokerRejected("client order id must be unique"), True
    twice = order(rt, place(rt, 11))  # a retry inside the client library, refused because the first try got through
    assert twice.status is S.ACCEPTED


def test_an_order_without_a_broker_is_rejected_before_anything_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, _, _ = paper(tmp_path, adapters={})
    monkeypatch.setattr(OMS, "_build", lambda *a: (_ for _ in ()).throw(ConnectionError("markets not loaded")))
    rec = order(rt, place(rt))
    assert rec.status is S.REJECTED and rec.reason == "no broker: ConnectionError: markets not loaded"


def test_what_another_account_does_not_know_settles_nothing(tmp_path: Path) -> None:
    """R4r1-13, R4r1-07: with other keys, or another exchange, the wrong place is asked."""
    fake = FakeBroker()
    fake.submit_error = TimeoutError("no answer")
    rt, _, clock = paper(tmp_path, fake)
    rec = order(rt, place(rt))
    clock.advance(timedelta(hours=1))
    other = FakeBroker()
    other.number = "PA-2"
    elsewhere = runtime(tmp_path, mode=ExecutionMode.PAPER, env=LIVE_ENV, clock=clock, adapters={"paper:alpaca": other})
    [report] = elsewhere.oms.reconcile()
    assert report.unreachable == [rec.order_id] and order(rt, rec.order_id).status is S.SUBMITTED
    assert elsewhere.oms.cancel(rec.order_id, "stop") == rec
    other.number, other.venue = "PA-1", "elsewhere"
    [report] = elsewhere.oms.reconcile()
    assert report.unreachable == [rec.order_id] and other.asked == [other.asked[0]] * len(other.asked)
    other.state[rec.client_order_id] = (S.FILLED, D(10), D(1))  # another venue may use the same numbers
    [report] = elsewhere.oms.reconcile()
    assert booked(rt) == [] and order(rt, rec.order_id).status is S.SUBMITTED
    [report] = rt.oms.reconcile()  # the account it was sent to
    assert order(rt, rec.order_id).reason == "it never reached the broker"


# ---------------------------------------------------------------------- the last look (R4r1-04, R4r1-05)
def test_an_order_leaves_only_if_nothing_changed_while_it_waited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between its approval and the call that sends it an order may wait for anything: a slow login, a locked database,
    a machine that slept. What happened meanwhile is looked at after all of it."""
    rt, fake, clock = paper(tmp_path)
    adapter = rt.oms._adapter

    def slow_login(then: Any) -> Any:
        def build(*a: Any) -> Any:
            monkeypatch.setattr(rt.oms, "_adapter", adapter)
            then()
            return adapter(*a)

        return build

    monkeypatch.setattr(rt.oms, "_adapter", slow_login(lambda: rt.kill_switch.engage("cli", "stop")))
    rec = order(rt, place(rt))
    assert rec.status is S.REJECTED and rec.reason == "the kill switch engaged before it was sent"
    rt.kill_switch.clear("ops", "over", interactive=True)

    def settled_elsewhere() -> None:
        clock.advance(ARRIVES_WITHIN)
        paper(tmp_path, clock=clock)[0].oms.reconcile()

    monkeypatch.setattr(rt.oms, "_adapter", slow_login(settled_elsewhere))
    rec = order(rt, place(rt, 11))
    assert rec.reason == "it was never sent" and fake.submitted == []


def test_an_order_given_up_while_it_was_on_the_wire_is_open_again(tmp_path: Path) -> None:
    """R4r1-15: a slow send ended live at the broker and closed in the store."""
    fake = FakeBroker()
    rt, _, clock = paper(tmp_path, fake)

    def another_process_gives_it_up() -> None:
        clock.advance(ARRIVES_WITHIN)
        seen, fake.state = fake.state, {}  # it has not arrived
        paper(tmp_path, fake, clock=clock)[0].oms.reconcile()
        fake.state = seen

    fake.on_submit = another_process_gives_it_up
    for first_answer in (S.SUBMITTED, S.ACCEPTED):  # Alpaca's first word is often "pending"
        submit = FakeBroker.submit

        def answer(sent: Any, status: OrderStatus = first_answer, submit: Any = submit) -> Any:
            submit(fake, sent)
            return fake.report(sent.client_order_id, status, 0, None)

        fake.submit = answer  # type: ignore[method-assign]
        rec = order(rt, place(rt, 10 if first_answer is S.SUBMITTED else 11))
        assert rec.status is first_answer and rec.broker_order_id is not None
    assert [r.status for r in rt.oms.open_orders()] == [S.SUBMITTED, S.ACCEPTED]


# ---------------------------------------------------------------------- fills are facts
def test_a_fill_that_beat_the_cancel_is_booked(tmp_path: Path) -> None:
    rt, fake, _ = paper(tmp_path)
    rec = order(rt, place(rt))
    assert cancelled(rt, rec.order_id)
    rt.oms.apply(fake.report(rec.client_order_id, S.FILLED, 10, 101.0))
    assert order(rt, rec.order_id).status is S.FILLED and booked(rt) == [("AAPL", "buy", D(10), D(101))]
    assert rt.audit is not None and len(rt.audit.records("order.corrected")) == 1


def test_an_order_is_not_filled_before_its_price_is_known(tmp_path: Path) -> None:
    rt, fake, _ = paper(tmp_path)
    rec = order(rt, place(rt))
    for unknown in (None, 0):  # some brokers say 0
        assert rt.oms.apply(fake.report(rec.client_order_id, S.FILLED, 10, unknown)) == []
        assert order(rt, rec.order_id).status is S.ACCEPTED and booked(rt) == []
    fake.report(rec.client_order_id, S.FILLED, 10, 101.0)
    rt.oms.reconcile()  # still open here, so it is asked about again
    assert order(rt, rec.order_id).status is S.FILLED and booked(rt) == [("AAPL", "buy", D(10), D(101))]


def test_an_order_is_not_over_before_its_quantity_is_known(tmp_path: Path) -> None:
    """R4r1-18: it was closed for ever with nothing booked. The numbers of a closed order may come later."""
    rt, fake, _ = paper(tmp_path)
    for k, (status, quantity) in enumerate(((S.FILLED, 0), (S.FILLED, None), (S.CANCELED, None))):
        rec = order(rt, place(rt, 10 + k))
        unsaid = BrokerUpdate(rec.client_order_id, "b", status, None if quantity is None else D(quantity), D(101))
        assert rt.oms.apply(unsaid) == [] and order(rt, rec.order_id).status is S.ACCEPTED, (status, quantity)
        fake.report(rec.client_order_id, status, 4, 101.0)
        rt.oms.reconcile()
        assert order(rt, rec.order_id).status is status and booked(rt)[-1] == ("AAPL", "buy", D(4), D(101))
    plain = order(rt, place(rt, 20))
    rt.oms.apply(BrokerUpdate(plain.client_order_id, "b", S.CANCELED))  # it says: nothing
    assert order(rt, plain.order_id).status is S.CANCELED


def test_a_report_that_comes_late_changes_nothing(tmp_path: Path) -> None:
    """R4r1-17: two processes ask about one order, and the older answer is booked last. Its average priced the next
    fill."""
    rt, fake, _ = paper(tmp_path)
    rec = order(rt, place(rt, 300))
    cid = rec.client_order_id
    old, new = fake.report(cid, S.PARTIALLY_FILLED, 100, 100.0), fake.report(cid, S.PARTIALLY_FILLED, 200, 105.0)
    rt.oms.apply(new)
    assert rt.oms.apply(old) == [] and order(rt, rec.order_id).avg_fill_price == 105
    assert rt.oms.apply(BrokerUpdate(cid, "b", S.CANCELED, D(100), D(100))) == []
    assert order(rt, rec.order_id).status is S.PARTIALLY_FILLED  # nor is it over because an older report said so
    rt.oms.apply(fake.report(cid, S.FILLED, 300, 110.0))
    assert sum(q * p for *_, q, p in booked(rt)) == 300 * 110
    assert rt.audit is not None and len(rt.audit.records("order.contradicted")) == 2


def test_more_than_was_asked_for_is_booked_and_said(tmp_path: Path) -> None:
    rt, fake, _ = paper(tmp_path)
    rec = order(rt, place(rt))
    rt.oms.apply(fake.report(rec.client_order_id, S.FILLED, 25, 100.0))
    assert booked(rt) == [("AAPL", "buy", D(25), D(100))] and rt.audit is not None
    [said] = rt.audit.records("order.overfilled")
    assert (json.loads(said.payload)["asked"], json.loads(said.payload)["filled"]) == ("10", "25")


def test_a_fee_that_comes_after_the_fill_is_booked(tmp_path: Path) -> None:
    """R4r1-33: in money on the last fill; taken out of what was bought, as a sale of that much for the fee."""
    rt, fake, _ = paper(tmp_path)
    cid = order(rt, place(rt)).client_order_id
    rt.oms.apply(fake.report(cid, S.PARTIALLY_FILLED, 4, 100.0, fees=1.0))
    rt.oms.apply(fake.report(cid, S.FILLED, 10, 100.0))  # which says nothing of the fees
    rt.oms.apply(fake.report(cid, S.FILLED, 10, 100.0, fees=2.5))
    rt.oms.apply(fake.report(cid, S.FILLED, 10, 100.0, fees=2.5))
    book = book_portfolio(rt.store, D(100_000), NOW)
    assert book.cash == D(100_000) - 1000 - D("2.5") and book.positions["AAPL"].quantity == 10
    for k, late in enumerate((False, True)):  # with the fill, or after it
        rt, fake, _ = paper(tmp_path / str(k))
        cid = order(rt, place(rt)).client_order_id
        filled = BrokerUpdate(cid, "b", S.FILLED, D(10), D(100))
        if late:
            rt.oms.apply(filled)
        events = rt.oms.apply(replace(filled, fees_in_kind=D("0.02")))
        assert [(e.side, e.quantity, e.fees) for e in events][-1] == (Side.SELL, D("0.02"), 2)
        assert rt.oms.apply(replace(filled, fees_in_kind=D("0.02"))) == []
        book = book_portfolio(rt.store, D(100_000), NOW)
        assert book.positions["AAPL"].quantity == D("9.98") and book.cash == D(99_000)
        assert rt.oms.book.holdings(ExecutionMode.PAPER, "alpaca") == {"AAPL": D("9.98")}


def test_rounded_averages_never_make_a_price_below_zero(tmp_path: Path) -> None:
    rt, fake, _ = paper(tmp_path)
    rec = order(rt, place(rt, 1000.01))
    cid = rec.client_order_id
    rt.oms.apply(fake.report(cid, S.PARTIALLY_FILLED, 1000, 10.01))
    rt.oms.apply(fake.report(cid, S.FILLED, 1000.01, 10.00))  # both averages rounded: -99.9 for the last 0.01
    assert [p for *_, p in booked(rt)] == [D("10.01"), D("10.00")]


def test_a_partly_filled_order_that_is_cancelled_keeps_its_fill(tmp_path: Path) -> None:
    rt, fake, _ = paper(tmp_path)
    rec = order(rt, place(rt))
    fake.report(rec.client_order_id, S.PARTIALLY_FILLED, 4, 100.0)  # nobody has told us yet
    assert cancelled(rt, rec.order_id)
    final = order(rt, rec.order_id)
    assert final.status is S.CANCELED and final.filled_quantity == 4 and booked(rt) == [("AAPL", "buy", D(4), D(100))]


# ---------------------------------------------------------------------- reconciling
def test_reconciling_works_after_a_restart(tmp_path: Path) -> None:
    rt, fake, _ = paper(tmp_path)
    rec = order(rt, place(rt))
    fake.report(rec.client_order_id, S.FILLED, 10, 101.0)
    restarted, _, _ = paper(tmp_path, adapters={})
    built: list[tuple[str, str]] = []

    def build(route: str, broker: str) -> FakeBroker:
        built.append((route, broker))
        return fake

    restarted.oms._build = build  # type: ignore[assignment,method-assign]
    [report] = restarted.oms.reconcile()
    assert built == [("paper", "alpaca")] and report.updated == [rec.order_id] and not report.error
    assert booked(restarted) == [("AAPL", "buy", D(10), D(101))]


def test_an_order_that_was_never_sent_is_closed(tmp_path: Path) -> None:
    rt, _, clock = paper(tmp_path)
    simulated = runtime(tmp_path / "simulated", clock=clock)
    for dying, mode in ((rt, ExecutionMode.PAPER), (simulated, ExecutionMode.SHADOW)):
        with pytest.MonkeyPatch.context() as m:
            m.setattr(dying.oms, "submit", lambda approved: None)  # the process dies before sending it
            send(dying, "AAPL", Side.BUY, 10, mode=mode)
    [first], [second] = rt.oms.open_orders(), simulated.oms.open_orders()
    for reconciled in (rt, simulated):
        reconciled.oms.reconcile()
    assert order(rt, first.order_id).status is order(simulated, second.order_id).status is S.NEW
    clock.advance(ARRIVES_WITHIN)
    for reconciled, left in ((rt, first), (simulated, second)):
        reconciled.oms.reconcile()
        closed = order(reconciled, left.order_id)
        assert closed.status is S.REJECTED and closed.reason == "it was never sent"


def test_an_order_the_broker_had_and_lost_is_reported_not_guessed_at(tmp_path: Path) -> None:
    """R4r1-13: told as cancelled it could have been, and it counted no more, while it rested at another account."""
    rt, fake, clock = paper(tmp_path)
    rec = order(rt, place(rt))
    clock.advance(timedelta(hours=1))
    kept, fake.state = fake.state, {}  # a paper account that was reset, or the wrong keys
    [report] = rt.oms.reconcile()
    assert report.missing_at_broker == [rec.order_id]
    assert rt.oms.cancel(rec.order_id, "stop") == rec and rec.status is S.ACCEPTED  # it is still open
    with pytest.raises(ValueError, match="needs an operator and a reason"):
        rt.oms.write_off(rec.order_id, "", "the account was reset")
    fake.state = kept
    with pytest.raises(ValueError, match="its broker has it: cancel it"):
        rt.oms.write_off(rec.order_id, "alice", "the account was reset")
    fake.state, fake.ask_error = {}, ConnectionError("down")
    with pytest.raises(ValueError, match="its broker cannot be asked"):
        rt.oms.write_off(rec.order_id, "alice", "the account was reset")
    fake.ask_error = None
    gone = rt.oms.write_off(rec.order_id, "alice", "the account was reset")
    assert gone.status is S.CANCELED and gone.reason == "written off by alice: the account was reset"
    with pytest.raises(ValueError, match="no open order"):
        rt.oms.write_off(rec.order_id, "alice", "again")
    fake.state = kept
    rt.oms.reconcile()
    assert order(rt, rec.order_id).status is S.ACCEPTED  # the broker's word is better


def test_a_broker_is_asked_also_when_no_order_is_open(tmp_path: Path) -> None:
    """R4r1-08: an order the store had closed arrived after all, and nothing ever looked."""
    fake = FakeBroker()
    fake.submit_error = TimeoutError("no answer")
    rt, _, clock = paper(tmp_path, fake)
    rec = order(rt, place(rt))
    clock.advance(ARRIVES_WITHIN)
    rt.oms.reconcile()
    assert rt.oms.open_orders() == []
    fake.report(rec.client_order_id, S.ACCEPTED, 0, None)
    fake.held = {"TSLA": D(500)}
    restarted, _, _ = paper(tmp_path, fake, clock=clock, adapters={})
    restarted.oms._build = lambda route, broker: fake  # type: ignore[assignment,method-assign]
    [report] = restarted.oms.reconcile()
    assert report.updated == [rec.order_id] and report.position_drift == {"TSLA": ["0", "500"]}
    assert order(rt, rec.order_id).status is S.ACCEPTED
    no_orders = runtime(tmp_path / "new", mode=ExecutionMode.PAPER, env=LIVE_ENV, adapters={"paper:alpaca": fake})
    [report] = no_orders.oms.reconcile()  # it has credentials: that is enough
    assert report.unknown_to_us == [rec.client_order_id]


def test_what_a_reconcile_finds_alive_during_a_halt_is_cancelled(tmp_path: Path) -> None:
    fake = FakeBroker()
    fake.submit_error = TimeoutError("no answer")
    rt, _, clock = paper(tmp_path, fake)
    rec = order(rt, place(rt))
    clock.advance(ARRIVES_WITHIN)
    rt.kill_switch.engage("cli", "stop", halter=rt.service)
    assert order(rt, rec.order_id).status is S.REJECTED
    fake.report(rec.client_order_id, S.ACCEPTED, 0, None)
    rt.oms.reconcile()
    assert order(rt, rec.order_id).status is S.CANCELED and fake.state[rec.client_order_id][0] is S.CANCELED


def test_one_orders_report_does_not_stop_the_others(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, fake, _ = paper(tmp_path)
    first, second = place(rt), place(rt, symbol="MSFT")
    for i in (first, second):
        fake.report(order(rt, i).client_order_id, S.FILLED, 10, 100.0)
    apply = rt.oms.book.apply
    bad = order(rt, first).client_order_id
    monkeypatch.setattr(
        rt.oms.book, "apply", lambda u: apply(u) if u.client_order_id != bad else (_ for _ in ()).throw(ValueError("!"))
    )
    [report] = rt.oms.reconcile()
    assert report.unreachable == [first] and report.updated == [second] and not report.error


def test_an_order_closed_since_the_list_was_made_is_not_reopened(tmp_path: Path) -> None:
    rt, fake, _ = paper(tmp_path)
    rec = order(rt, place(rt))
    listed = fake.open_orders

    def and_then_a_halt() -> list[BrokerUpdate]:
        out = listed()
        fake.open_orders = listed  # type: ignore[method-assign]
        rt.kill_switch.engage("cli", "stop", halter=rt.service)
        return out

    fake.open_orders = and_then_a_halt  # type: ignore[method-assign]
    [report] = rt.oms.reconcile()
    assert order(rt, rec.order_id).status is S.CANCELED and rec.order_id not in report.updated


def test_an_order_we_closed_that_is_open_after_all_is_reopened(tmp_path: Path) -> None:
    rt, _, _ = paper(tmp_path)
    rec = order(rt, place(rt))
    rt.oms.book.close(rec, S.CANCELED, "on hearsay")
    [report] = rt.oms.reconcile()
    assert report.updated == [rec.order_id] and order(rt, rec.order_id).status is S.ACCEPTED


def test_a_broker_that_does_not_answer_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, fake, _ = paper(tmp_path)
    first = place(rt)
    fake.ask_error = ConnectionError("down")
    [report] = rt.oms.reconcile()
    assert report.error == "ConnectionError: down" and order(rt, first).status is S.ACCEPTED
    monkeypatch.setattr(OMS, "_build", lambda *a: (_ for _ in ()).throw(ConnectionError("no route")))
    restarted, _, _ = paper(tmp_path, adapters={})
    [report] = restarted.oms.reconcile()
    assert (report.broker, report.error) == ("alpaca", "ConnectionError: no route")


def test_reconciling_compares_positions(tmp_path: Path) -> None:
    rt, fake, _ = paper(tmp_path)
    rec = order(rt, place(rt))
    fake.report(rec.client_order_id, S.FILLED, 10, 101.0)
    fake.held = {"AAPL": D(7), "TSLA": D(3)}  # three were sold elsewhere, and TSLA was never ours
    [report] = rt.oms.reconcile()
    assert report.position_drift == {"AAPL": ["10", "7"], "TSLA": ["0", "3"]}
    fake.held = {"AAPL": D(10)}
    [report] = rt.oms.reconcile()
    assert report.position_drift == {} and report.positions == {"AAPL": "10"}


# ---------------------------------------------------------------------- the store decides what rests in simulation
def bar(rt: ExecutionRuntime, symbol: str = "AAPL", day: int = 1) -> int:
    return len(rt.oms.on_bar(symbol, NOW + timedelta(days=day), 100.0, 101.0, 99.0, 0.01, 1e6))


def test_an_order_cancelled_by_another_process_never_fills(tmp_path: Path) -> None:
    here, there = runtime(tmp_path), runtime(tmp_path)
    out = send(here, "AAPL", Side.BUY, 10)
    there.kill_switch.engage("cli", "stop", halter=there.service)
    assert out.order is not None and order(here, out.order.order_id).status is S.CANCELED
    assert bar(here) == 0 and booked(here) == []


def test_an_order_sent_by_another_process_fills_here_once(tmp_path: Path) -> None:
    here, there = runtime(tmp_path), runtime(tmp_path)
    send(here, "AAPL", Side.BUY, 10)
    assert bar(there) == 1 and bar(here, day=2) == 0  # one bar, one fill, whoever saw it first
    assert len(booked(here)) == 1


def test_two_processes_that_see_the_same_bar_book_one_fill(tmp_path: Path) -> None:
    runtimes = [runtime(tmp_path) for _ in range(6)]
    send(runtimes[0], "AAPL", Side.BUY, 10)
    barrier, made = threading.Barrier(len(runtimes)), []

    def go(rt: ExecutionRuntime) -> None:
        barrier.wait()
        made.append(bar(rt))

    threads = [threading.Thread(target=go, args=(rt,)) for rt in runtimes]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(made) == 1 and len(booked(runtimes[0])) == 1


def test_a_simulated_report_cannot_reopen_what_the_store_closed(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    out = send(rt, "AAPL", Side.BUY, 10)
    assert out.order is not None
    rt.oms.cancel(out.order.order_id, "stop")
    late = BrokerUpdate(out.order.client_order_id, "sim-x", S.FILLED, D(10), D(100))
    assert rt.oms.apply(late) == [] and order(rt, out.order.order_id).status is S.CANCELED and booked(rt) == []


def test_a_simulated_order_survives_the_process_that_sent_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R4r1-34: one whose process died before it heard "accepted" neither filled nor expired, and counted for good."""
    rt = runtime(tmp_path)
    with monkeypatch.context() as m:
        m.setattr(rt.oms, "_send", lambda *a: None)
        send(rt, "AAPL", Side.BUY, 10)
    [left] = rt.oms.open_orders()
    assert left.status is S.SUBMITTED and bar(runtime(tmp_path)) == 1 and rt.oms.open_orders() == []


def test_bars_do_nothing_outside_the_simulation(tmp_path: Path) -> None:
    rt, _, _ = paper(tmp_path)
    place(rt)
    assert rt.oms.on_bar("AAPL", NOW, 100.0, 101.0, 99.0, 0.01, 1e6) == [] and "simulated" not in rt.oms._adapters


def test_a_gtc_order_rests_across_processes_until_it_trades(tmp_path: Path) -> None:
    resting = {"order_type": OrderType.LIMIT, "limit_price": 99.5, "tif": TimeInForce.GTC}
    send(runtime(tmp_path), "AAPL", Side.BUY, 10, **resting)
    assert runtime(tmp_path).oms.on_bar("AAPL", NOW + timedelta(days=1), 100.0, 101.0, 99.8, 0.01, 1e6) == []
    [fill] = runtime(tmp_path).oms.on_bar("AAPL", NOW + timedelta(days=2), 100.0, 101.0, 99.0, 0.01, 1e6)
    assert fill.quantity == 10


# ---------------------------------------------------------------------- the book that fills leave
def test_the_book_knows_where_the_day_began_and_its_highest_point(tmp_path: Path) -> None:
    rt = runtime(tmp_path)

    def trade(side: Side, quantity: float, day: int, price: float) -> None:
        now = NOW + timedelta(days=day)
        held = {p.symbol: (float(p.quantity), 100.0) for p in book_portfolio(rt.store, D(0), now).positions.values()}
        assert failed(send(rt, "AAPL", side, quantity, held=held, now=now)) == set()
        rt.oms.on_bar("AAPL", now + timedelta(hours=1), price, price, price, float("nan"), float("nan"))

    trade(Side.BUY, 100, 0, 100.0)
    trade(Side.SELL, 50, 1, 120.0)  # up 1,000 on what was sold and 1,000 on the rest
    trade(Side.SELL, 25, 2, 90.0)
    book = book_portfolio(rt.store, D(100_000), NOW + timedelta(days=2, hours=2))
    assert book.positions["AAPL"].quantity == 25
    assert abs(book.start_of_day_equity - 102_000) < 60 and abs(book.high_water_mark - 102_000) < 60
    assert abs(book.equity - 100_500) < 60  # 1,000 realised, then 25 at -10 and 25 marked there
    assert book_portfolio(rt.store, D(100_000), NOW, mode=ExecutionMode.PAPER).positions == {}


# ---------------------------------------------------------------------- replays
class Rotates(Strategy):
    """All in the first symbol, then all in the second, in the order that asks for the purchase first."""

    id = "rotates_test"
    version = "1"

    def prepare(self, frame: Any) -> dict[str, Any]:
        return {}

    def on_bar(self, ctx: BarContext) -> list[StrategyIntent]:
        first = "BBB" if ctx.t < 5 else "AAA"
        return [StrategyIntent(ctx.symbol, 1.0 if ctx.symbol == first else 0.0)] if ctx.t in (1, 5) else []


def _pair() -> dict[str, Any]:
    from quantradar.data_hub.synthetic import gbm

    return {s: gbm(12, seed=k, sigma=1e-6) for k, s in enumerate(("AAA", "BBB"))}


def test_a_replay_sells_before_it_buys(tmp_path: Path) -> None:
    from quantradar.quant.backtest.costs import CostModel

    free = CostModel(half_spread_bps=0, slippage_bps=0, commission_bps=0, impact_coef=0, research_override=True)
    rt = runtime(tmp_path, risk={**PERMISSIVE, "max_gross_exposure": 1.001}, costs=free)
    out = ReplayRunner(rt.service).run(Rotates(), _pair(), allocation={"AAA": 1.0, "BBB": 1.0})
    assert out.decisions == {"APPROVE": 3} and [(f.symbol, f.side) for f in out.fills] == [
        ("BBB", Side.BUY),
        ("AAA", Side.BUY),
        ("BBB", Side.SELL),
    ]


def test_a_replay_needs_a_store_of_its_own(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    ReplayRunner(rt.service).run(Rotates(), _pair())
    assert rt.oms._listeners == []  # a finished replay hears nothing more
    with pytest.raises(ValueError, match="already holds orders"):
        ReplayRunner(rt.service).run(Rotates(), _pair())


def test_a_replay_sends_nothing_to_a_broker(tmp_path: Path) -> None:
    """R4r1-34: old bars, and orders at a paper account."""
    rt, fake, _ = paper(tmp_path)
    with pytest.raises(ValueError, match="not in PAPER"):
        ReplayRunner(rt.service).run(Rotates(), _pair())
    with pytest.raises(ValueError, match=r"\['BRK-B'\] are booked as \['BRK.B'\]"):
        ReplayRunner(runtime(tmp_path / "s").service).run(Rotates(), {"BRK-B": _pair()["AAA"]})
    assert fake.submitted == []


def test_a_replay_that_fails_stops_listening(tmp_path: Path) -> None:
    class Fails(Rotates):
        id = "fails_test"

        def on_bar(self, ctx: BarContext) -> list[StrategyIntent]:
            raise RuntimeError("boom")

    rt = runtime(tmp_path)
    with pytest.raises(RuntimeError, match="boom"):
        ReplayRunner(rt.service).run(Fails(), _pair())
    assert rt.oms._listeners == []
