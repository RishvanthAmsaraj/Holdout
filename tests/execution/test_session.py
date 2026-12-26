"""One step of a strategy on an account: it ends where the backtester would, whatever was missed before, and every order
goes through the risk engine."""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd
import pytest

from quantradar.core.clock import SimClock
from quantradar.core.types import AssetClass, ExecutionMode, OrderStatus, Side
from quantradar.data_hub.synthetic import gbm
from quantradar.execution import session
from quantradar.execution.runtime import ExecutionRuntime
from quantradar.execution.session import Move, StepRunning, late, model, one_at_a_time, step
from quantradar.execution.snapshots import book_portfolio
from quantradar.quant.backtest.engine import BacktestConfig, BacktestEngine
from quantradar.quant.strategies import build_strategy
from quantradar.quant.strategies.base import BarContext, StrategyIntent
from tests.execution.helpers import LIVE_ENV, NOW, PERMISSIVE, D, FakeBroker, intent, market, portfolio, runtime

PAPER = ExecutionMode.PAPER


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session, "TRADE_WAIT_S", 0.0)


def frame(n: int = 200, seed: int = 0, symbol: str = "AAPL") -> pd.DataFrame:
    """Daily bars, the last of which closed two hours before ``NOW``."""
    f = gbm(n, seed=seed)
    f.index = pd.date_range(end=NOW - timedelta(hours=2), periods=n, freq="D")
    f.attrs = {"symbol": symbol}
    return f


@pytest.mark.parametrize("seed", range(6))
def test_the_model_portfolio_is_what_the_backtester_holds_at_the_next_bar(seed: int) -> None:
    """Wherever the history is cut off, a step wants what the backtest of the whole history holds right after."""
    whole, alloc = {"AAPL": frame(260, seed)}, {"AAPL": 0.5}
    strategy = build_strategy("momentum", lookback=20)
    config = BacktestConfig(liquidate_at_end=False)
    result = BacktestEngine(None, config).run(strategy, whole, allocation=alloc, mode="event")
    for cut in (120, 171, 222, 259):
        want = model(strategy, {"AAPL": whole["AAPL"].iloc[:cut]}, alloc)["AAPL"].weight
        there = result.weights[cut, 0]  # the first close after the cut: the same sign, and near in size
        assert np.sign(want) == np.sign(there) and want == pytest.approx(there, abs=0.08)


def test_a_step_is_no_trial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """It would be one on a frame that ends tomorrow: another dataset every day, and no certificate made again."""
    monkeypatch.setenv("QR_DATA_DIR", str(tmp_path / "data"))
    rt, look = account(tmp_path, FakeBroker(fills_at_once=True))
    go(rt, look, 1.0)
    model(build_strategy("momentum"), {"AAPL": frame()}, {"AAPL": 0.1})
    assert not (tmp_path / "data").exists()


class Rests:
    """Asks for a limit order on every bar."""

    id, version, params, warmup = "rests", "1", None, 1

    def prepare(self, f: pd.DataFrame) -> dict[str, np.ndarray]:
        return {}

    def on_bar(self, ctx: BarContext) -> list[StrategyIntent]:
        return [StrategyIntent(ctx.symbol, 1.0, order_type="limit", limit_price=ctx.value("close") * 0.9)]


def test_an_order_placed_on_the_last_bar_keeps_its_kind_and_its_limit() -> None:
    f = frame(50)
    want = model(Rests(), {"AAPL": f}, {"AAPL": 0.1})["AAPL"]  # type: ignore[arg-type]
    assert want.weight == pytest.approx(0.1) and want.order is not None
    assert want.order.limit_price == pytest.approx(f["close"].iloc[-1] * 0.9)


class Holds:
    """Wants ``weight`` of its share, from the first bar on."""

    id, version, params, warmup = "holds", "1", None, 1

    def __init__(self, weight: float) -> None:
        self.weight = weight

    def prepare(self, f: pd.DataFrame) -> dict[str, np.ndarray]:
        return {}

    def on_bar(self, ctx: BarContext) -> list[StrategyIntent]:
        return [] if ctx.target == self.weight else [StrategyIntent(ctx.symbol, self.weight)]


def account(tmp_path: Path, fake: FakeBroker, **risk: Any) -> tuple[ExecutionRuntime, Any]:
    clock = SimClock(NOW)
    limits = {**PERMISSIVE, "allow_shorting": True, **risk}
    fakes = {"paper:alpaca": fake, "paper:ccxt": fake}
    env = {**LIVE_ENV, "CCXT_SANDBOX_API_KEY": "placeholder", "CCXT_SANDBOX_SECRET": "placeholder"}
    rt = runtime(tmp_path, mode=PAPER, env=env, clock=clock, risk=limits, adapters=fakes)

    def look() -> Any:
        now = clock.now()
        prices = market({"AAPL": 100.0, "MSFT": 100.0, "BTC": 100.0}, now=now)
        return book_portfolio(rt.store, Decimal(100_000), now, prices.quotes, mode=PAPER), prices, now

    return rt, look


def go(
    rt: ExecutionRuntime,
    look: Any,
    weight: float,
    *symbols: str,
    kind: AssetClass = AssetClass.EQUITY,
    ended: dict[str, datetime] | None = None,
    busy: dict[str, str] | None = None,
) -> list[Move]:
    """A step of ``Holds(weight)``, with a tenth of equity for each symbol. ``ended``: when a symbol's own bars did."""
    frames = {s: frame(60, k, s) for k, s in enumerate(symbols or ("AAPL",))}
    for f in frames.values():
        f *= 100.0 / f["close"].iloc[-1]  # the bars end at the quote
        f["volume"] = 1e6
    newest = {s: f.index[-1].to_pydatetime() for s, f in frames.items()} | (ended or {})
    share, strategy = dict.fromkeys(frames, 0.1), cast(Any, Holds(weight))
    cast(SimClock, rt.oms.clock).advance(timedelta(minutes=10))  # the same order again at once would be a mistake
    return step(rt.service, strategy, frames, share, look, newest=newest, asset_class=kind, busy=busy)


def order(m: Move) -> tuple[Side, Decimal, OrderStatus]:
    assert m.outcome is not None and m.outcome.order is not None, m
    o = m.outcome.order
    return o.side, o.quantity, o.status


def test_a_step_trades_the_difference_and_a_second_one_nothing(tmp_path: Path) -> None:
    fake = FakeBroker(fills_at_once=True)
    rt, look = account(tmp_path, fake)
    first = go(rt, look, 1.0, "AAPL", "MSFT")
    assert [order(m)[2] for m in first] == [OrderStatus.FILLED] * 2 and not any(m.failed for m in first)
    held = {s: float(q) for s, q in fake.positions().items()}  # with 100,000 at 100 a share
    assert held == {m.symbol: pytest.approx((m.wants or 0) * 1000, rel=0.01) for m in first}
    again = go(rt, look, 1.0, "AAPL", "MSFT")
    assert [m.why for m in again] == ["it holds what it should"] * 2 and len(fake.submitted) == 2


def test_an_order_still_open_is_not_sent_twice(tmp_path: Path) -> None:
    rt, look = account(tmp_path, FakeBroker())
    [first] = go(rt, look, 1.0)
    assert first.outcome is not None and first.outcome.order is not None and order(first)[2] is OrderStatus.ACCEPTED
    [again] = go(rt, look, 1.0)
    assert again.why == f"order {first.outcome.order.order_id} is still open" and not again.failed
    [other] = go(rt, look, 1.0, "MSFT", busy={"MSFT": "somebody else's order"})
    assert other.outcome is None and other.why == "somebody else's order"


# ---------------------------------------------------------------------- the way out (R4r2-01, R4r2-02)
def test_a_turn_is_a_way_out_and_then_a_way_in(tmp_path: Path) -> None:
    fake = FakeBroker(fills_at_once=True)
    rt, look = account(tmp_path, fake, market_order_max_notional_pct=0.12)  # less than both parts together
    go(rt, look, 1.0)
    held = fake.positions()["AAPL"]
    out, into = go(rt, look, -1.0)
    assert order(out) == (Side.SELL, held, OrderStatus.FILLED) and order(into)[0] is Side.SELL
    assert float(fake.positions()["AAPL"]) == pytest.approx((into.wants or 0) * 1000, rel=0.02)
    back, _ = go(rt, look, 1.0)
    assert order(back)[0] is Side.BUY and float(fake.positions()["AAPL"]) > 0


def test_the_other_side_waits_until_the_way_out_has_traded(tmp_path: Path) -> None:
    fake = FakeBroker(fills_at_once=True)
    rt, look = account(tmp_path, fake)
    go(rt, look, 1.0)
    held, fake.fills_at_once = fake.positions()["AAPL"], False
    out, then = go(rt, look, -1.0)
    assert order(out) == (Side.SELL, held, OrderStatus.ACCEPTED)
    assert then.outcome is None and "has not traded yet" in then.why and not then.failed


@pytest.mark.parametrize("kind", [AssetClass.EQUITY, AssetClass.CRYPTO])
def test_a_short_that_is_not_possible_is_not_wanted(kind: AssetClass, tmp_path: Path) -> None:
    """As shipped, no short is allowed; and coins trade spot, whatever the limits say. The way out is still taken."""
    fake, symbol = FakeBroker(fills_at_once=True), "AAPL" if kind is AssetClass.EQUITY else "BTC"
    rt, look = account(tmp_path, fake, allow_shorting=kind is AssetClass.CRYPTO)
    go(rt, look, 1.0, symbol, kind=kind)
    held = fake.positions()[symbol]
    [out] = go(rt, look, -1.0, symbol, kind=kind)
    assert order(out) == (Side.SELL, held, OrderStatus.FILLED) and fake.positions() == {} and not out.failed
    [flat] = go(rt, look, -1.0, symbol, kind=kind)
    assert flat.outcome is None and flat.wants == 0 and "not possible" in flat.why and not flat.failed


@pytest.mark.parametrize("held", ["0.0195804", "7.123456789", "12"])
def test_a_close_is_for_exactly_what_is_held(held: str, tmp_path: Path) -> None:
    """A fee taken out of the coin leaves an odd amount: rounded up, its sale would be a short, and refused."""
    fake = FakeBroker(fills_at_once=True)
    rt, look = account(tmp_path, fake, allow_shorting=False)
    place(rt, "BTC", D(held))
    [out] = go(rt, look, 0.0, "BTC", kind=AssetClass.CRYPTO)
    assert order(out) == (Side.SELL, D(held), OrderStatus.FILLED) and fake.positions() == {}


def place(rt: ExecutionRuntime, symbol: str, quantity: Decimal) -> None:
    """Hold it, by an order of ours that has filled."""
    kind = AssetClass.CRYPTO if symbol == "BTC" else AssetClass.EQUITY
    bought = intent(symbol, quantity=None, target_weight=D("0.1"), mode=PAPER, asset_class=kind)
    bought = bought.model_copy(update={"quantity": quantity, "target_weight": None})
    out = rt.service.submit_intent(bought, portfolio(), market({symbol: 100.0}), NOW)
    assert out.order is not None and out.order.status is OrderStatus.FILLED


def test_every_other_size_is_rounded_down(tmp_path: Path) -> None:
    fake = FakeBroker(fills_at_once=True)
    rt, look = account(tmp_path, fake)
    place(rt, "AAPL", D("200.00009"))
    [less] = go(rt, look, 1.0)  # to 100 shares
    side, quantity, _ = order(less)
    assert side is Side.SELL and quantity == quantity.quantize(D("0.0001")) and fake.positions()["AAPL"] >= 99
    assert quantity <= D("200.00009") - D(repr(less.wants)) * 1000


def test_an_account_that_is_worth_nothing_can_still_leave(tmp_path: Path) -> None:
    fake = FakeBroker(fills_at_once=True)
    rt, look = account(tmp_path, fake)
    place(rt, "AAPL", D(100))

    def ruined() -> Any:
        book, prices, now = look()
        return replace(book, equity=D(-50)), prices, now

    [stays] = go(rt, ruined, 1.0)
    assert stays.outcome is None and stays.holds is None
    [out] = go(rt, ruined, 0.0)
    assert order(out) == (Side.SELL, D(100), OrderStatus.FILLED) and fake.positions() == {}


def test_one_order_asks_for_no_more_than_one_may(tmp_path: Path) -> None:
    """The rest follows step by step, so a weight at or above the cap for market orders still gets there."""
    fake = FakeBroker(fills_at_once=True)
    rt, look = account(tmp_path, fake, market_order_max_notional_pct=0.04)
    sizes = []
    for _ in range(4):
        [m] = go(rt, look, 1.0)
        sizes.append(float(order(m)[1]) if m.outcome is not None else m.why)
        assert not m.failed
    assert sizes[:2] == [pytest.approx(39.6, abs=0.5)] * 2 and sizes[3] == "it holds what it should"
    assert float(fake.positions()["AAPL"]) == pytest.approx((m.wants or 0) * 1000, rel=0.02)


def test_a_step_is_bound_by_every_limit(tmp_path: Path) -> None:
    fake = FakeBroker(fills_at_once=True)
    rt, look = account(tmp_path, fake, max_position_weight=0.05)
    [move] = go(rt, look, 1.0)
    assert move.outcome is not None and move.failed
    assert {r.rule for r in move.outcome.decision.failed} == {"max_position_weight"}
    assert fake.submitted == [] and move.outcome.order is None


# ---------------------------------------------------------------------- old bars (R4r2-03)
def test_a_symbol_whose_prices_stopped_is_not_traded_beside_a_fresh_one(tmp_path: Path) -> None:
    fake = FakeBroker(fills_at_once=True)
    rt, look = account(tmp_path, fake)
    old, fresh = go(rt, look, 1.0, "AAPL", "MSFT", ended={"MSFT": NOW - timedelta(days=9)})
    assert old.symbol == "MSFT" and old.failed and "from 2026-02-21, and others have one from 2026-03-02" in old.why
    assert fresh.symbol == "AAPL" and order(fresh)[2] is OrderStatus.FILLED and set(fake.positions()) == {"AAPL"}
    [alone] = go(rt, look, 1.0, "MSFT", ended={"MSFT": NOW - timedelta(days=9)})
    assert alone.failed and alone.wants is None


@pytest.mark.parametrize(
    ("kind", "newest", "now", "is_late"),
    [
        # a share's bar ends at midnight in New York, 05:00 UTC in winter
        ("equity", "2026-12-24T05:00", "2026-12-24T15:00", False),  # Wednesday's, on Thursday
        ("equity", "2026-12-25T05:00", "2026-12-28T15:00", False),  # Thursday's, on the Monday after Christmas
        ("equity", "2026-12-19T05:00", "2026-12-21T15:00", False),  # Friday's, on Monday
        ("equity", "2026-12-23T05:00", "2026-12-24T15:00", False),  # Tuesday's, on Thursday: it may have been a holiday
        ("equity", "2026-12-22T05:00", "2026-12-24T15:00", True),  # Monday's, on Thursday
        ("equity", "2026-12-17T05:00", "2026-12-21T15:00", True),  # Wednesday's, on Monday
        ("crypto", "2026-12-24T00:00", "2026-12-24T23:59", False),
        ("crypto", "2026-12-23T00:00", "2026-12-24T01:30", False),  # the vendor is not done with yesterday
        ("crypto", "2026-12-23T00:00", "2026-12-24T03:00", True),
        ("crypto", "2026-12-20T00:00", "2026-12-24T15:00", True),
    ],
)
def test_how_old_the_newest_bar_may_be(kind: str, newest: str, now: str, is_late: bool) -> None:
    ended, at = (datetime.fromisoformat(x).replace(tzinfo=UTC) for x in (newest, now))
    assert late(ended, AssetClass(kind), at) is is_late


# ---------------------------------------------------------------------- one at a time (R4r2-04)
def test_a_step_waits_for_the_one_before_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session, "STEP_WAIT_S", 0.1)
    order_of, inside = [], threading.Event()

    def first() -> None:
        with one_at_a_time(tmp_path, PAPER):
            inside.set()
            time.sleep(0.4)
            order_of.append("first")

    thread = threading.Thread(target=first)
    thread.start()
    inside.wait()
    with pytest.raises(StepRunning), one_at_a_time(tmp_path, PAPER):
        order_of.append("both at once")
    with one_at_a_time(tmp_path, ExecutionMode.LIVE):  # another account is no concern of it
        order_of.append("live")
    monkeypatch.setattr(session, "STEP_WAIT_S", 5.0)
    with one_at_a_time(tmp_path, PAPER):
        order_of.append("second")
    thread.join()
    assert order_of == ["live", "first", "second"]
