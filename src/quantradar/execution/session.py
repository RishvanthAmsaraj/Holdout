"""One step of a strategy on an account (PAPER and LIVE): what it wants to hold after the newest closed bar, what the
account holds, and orders for the difference.

``model`` runs the strategy over its whole history with the backtester and takes the portfolio it ends with, so a step
depends on the bars and on nothing remembered: one that was missed, or a restart, changes nothing. An order that the
strategy placed on the last bar keeps its kind and its limit; anything else that differs by more than ``BAND`` is
brought into line at the market. A protective exit is followed at the next step, not inside the day. Every order goes
the way of all orders: risk engine, gate, broker.

- **The ways out come first, and alone** (R4r2-01). A position that changes sides is closed by an order of its own, with
  the other ways out; the other side is opened with the entries, once that has traded. A short that the limits forbid
  is not wanted at all.
- **No more is sold than is held** (R4r2-02): a close is for exactly the position, every other size is rounded down.
- **Every symbol is judged by its own last bar** (R4r2-03), before the calendars are aligned: ``late``. A day on which
  one of them traded was a session for all (R4r3-04).
- **One step at a time** (R4r2-04): ``one_at_a_time`` makes the next one wait, so it sees what this one ordered. Others
  do not wait for it (an operator's ``trade flatten``, an approval, a halt): what is on its way is looked at again
  before every order, and the risk engine refuses one beside another in its symbol (R4r3-02).
- An order never asks for more than one order may (``risk.max_order_notional_pct`` and its like): the rest follows at
  the next step.
"""

from __future__ import annotations

import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

import numpy as np
import pandas as pd

from quantradar.core.clock import bar_day, market_day
from quantradar.core.config import RiskLimitsSettings
from quantradar.core.events import OrderEvent, RadarSignalEvent, StrategyIntentEvent
from quantradar.core.storage.locks import file_lock
from quantradar.core.types import AssetClass, ExecutionMode, OrderStatus, OrderType, Origin, Side
from quantradar.execution.closing import Snapshots
from quantradar.execution.desk import why as because
from quantradar.execution.orders import UNKNOWN
from quantradar.execution.risk import MarketSnapshot, PortfolioSnapshot
from quantradar.execution.service import ExecutionService, Outcome
from quantradar.execution.symbols import known_as
from quantradar.execution.wire import TOO_SMALL
from quantradar.quant.audit.trials import params_hash
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.backtest.engine import BacktestConfig, BacktestEngine
from quantradar.quant.strategies.base import Strategy, StrategyIntent, params_of

BAND = 0.1  # a position within this share of what it should be is left alone
COIN_BAR_AGE = timedelta(hours=26)  # a coin trades every day: its newest bar ended last midnight, and vendors are slow
MISSING_SESSIONS = 1  # weekdays that may lie between a share's newest bar and today: a holiday
UNDER = Decimal("0.99")  # of the largest order allowed: the price moves while an order is on its way
LOT = {AssetClass.EQUITY: Decimal("0.0001"), AssetClass.CRYPTO: Decimal("0.00000001")}
STEP_WAIT_S = 120.0
TRADE_WAIT_S = 5.0  # an open market trades a way out within this; a closed one does not
ZERO = Decimal(0)


def late(newest: datetime, asset_class: AssetClass, now: datetime) -> bool:
    """Is a symbol's newest daily bar too old to decide on? The calendar of holidays is not known here."""
    if asset_class is AssetClass.CRYPTO:
        return now - newest > COIN_BAR_AGE
    day, today, missing = bar_day(newest) + timedelta(days=1), market_day(now), 0
    while day < today:
        missing += day.weekday() < 5
        day += timedelta(days=1)
    return missing > MISSING_SESSIONS


class StepRunning(RuntimeError):
    """Another step held this data directory for too long."""


@contextmanager
def one_at_a_time(data_dir: Path | str, mode: ExecutionMode) -> Iterator[None]:
    """Hold this around everything a step reads and orders. ``StepRunning`` when another one takes too long."""
    lock = file_lock(Path(data_dir) / f"step-{mode.value.lower()}.lock", wait_s=STEP_WAIT_S)
    try:
        lock.__enter__()
    except TimeoutError as exc:
        raise StepRunning("another step is still running on this data directory") from exc
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


@dataclass(frozen=True)
class Wanted:
    """What the strategy wants to hold of one symbol, as a share of equity, and the order it placed for it on the last
    bar, if it placed one."""

    weight: float
    order: StrategyIntent | None = None


def model(
    strategy: Strategy,
    frames: Mapping[str, pd.DataFrame],
    allocation: Mapping[str, float],
    *,
    costs: CostModel | None = None,
    radar: tuple[RadarSignalEvent, ...] = (),
) -> dict[str, Wanted]:
    """The portfolio the strategy ends its history with. The orders of the last bar would trade at the next one, so
    each frame gets one more bar at its last close, and nothing is decided on that one. It is no trial: nobody sees how
    it did, so nothing is chosen by it, and a step a day would be a dataset a day to the certification."""
    later = {}
    for symbol, frame in frames.items():
        step = frame.index[-1] - frame.index[-2]
        last = frame.iloc[[-1]].copy()
        last.index = pd.DatetimeIndex([frame.index[-1] + step], name=frame.index.name)
        last[["open", "high", "low"]] = float(last["close"].iloc[0])
        later[symbol] = pd.concat([frame, last])
        later[symbol].attrs = dict(frame.attrs)
    engine = BacktestEngine(costs, BacktestConfig(liquidate_at_end=False), _record=False)
    result = engine.run(strategy, later, allocation=dict(allocation), mode="event", radar=radar)
    decided = len(result.index) - 2
    placed = {i.symbol: i for t, i in result.intents if t == decided}
    held = dict(zip(result.symbols, result.weights[-1], strict=True))
    out = {}
    for symbol in frames:
        order = placed.get(symbol)
        rests = order is not None and OrderType(order.order_type) is not OrderType.MARKET
        weight = order.target_weight * allocation[symbol] if order is not None and rests else float(held[symbol])
        out[symbol] = Wanted(weight, order)
    return out


@dataclass(frozen=True)
class Move:
    """What a step did about one symbol: the order it proposed and what became of it, or why it proposed none."""

    symbol: str
    wants: float | None  # share of equity, as far as the limits allow it; None: not known
    holds: float | None  # None: the account is worth nothing
    outcome: Outcome | None = None
    why: str = ""
    stuck: bool = False  # nothing was proposed, and nothing will be before somebody does something
    day: date | None = None  # the day whose bar it was decided on

    @property
    def failed(self) -> bool:
        """Was something wanted that did not happen? An order that waits for a person is no order yet, one that was
        cancelled or expired at once is none any more, and one whose outcome nobody knows may not be there; one that
        its broker has, and says is pending, is (R4r4-01). What is too small to be traded is left as it is."""
        if self.outcome is None:
            return self.stuck
        order = self.outcome.order
        if order is None:
            return True
        if order.status in (OrderStatus.REJECTED, OrderStatus.CANCELED, OrderStatus.EXPIRED):
            return TOO_SMALL not in order.reason
        return order.status is OrderStatus.SUBMITTED and order.reason.startswith(UNKNOWN)


@dataclass(frozen=True)
class _Desk:
    """What every order of a step is worked out with."""

    service: ExecutionService
    strategy: Strategy
    frames: Mapping[str, pd.DataFrame]
    look: Snapshots
    asset_class: AssetClass
    busy: Mapping[str, str]

    def name(self, symbol: str) -> str:
        return known_as(symbol, self.asset_class, self.service.engine.quote)

    def waits(self, symbol: str) -> str:
        """Why nothing is ordered in ``symbol`` at the moment, if so."""
        for o in self.service.oms.open_orders():
            if o.mode is self.service.mode and self.name(o.symbol) == symbol:
                return f"order {o.order_id} is still open"
        return self.busy.get(symbol, "")

    def has_traded(self, order: OrderEvent) -> bool:
        """Has a way out traded? A market order is given a moment; its fill is booked with the answer."""
        until, pause = time.monotonic() + (TRADE_WAIT_S if order.order_type is OrderType.MARKET else 0.0), 0.1
        while True:
            with suppress(Exception):  # a broker that cannot be asked now: the next step will know
                rec = self.service.oms.ask(order.order_id)
                if rec is not None and rec.status is OrderStatus.FILLED:
                    return True
            if time.monotonic() + pause > until:
                return False
            time.sleep(pause)
            pause *= 2


def step(
    service: ExecutionService,
    strategy: Strategy,
    frames: Mapping[str, pd.DataFrame],
    allocation: Mapping[str, float],
    look: Snapshots,
    *,
    newest: Mapping[str, datetime],
    asset_class: AssetClass,
    costs: CostModel | None = None,
    radar: tuple[RadarSignalEvent, ...] = (),
    busy: Mapping[str, str] | None = None,
) -> list[Move]:
    """Propose the orders that bring the account to where the strategy wants it, the ways out first. ``look`` gives the
    book, the market and the time, and is asked again before every order: an order that has traded meanwhile is in it.
    ``newest``: when each symbol's own last bar ended. A symbol with an order still open is left alone, and so is one
    named in ``busy`` (and why). ``ValueError`` for a symbol by another name than its market's: the account would seem
    to hold nothing of it."""
    desk = _Desk(service, strategy, frames, look, asset_class, busy or {})
    if other := [f"{s} is called {desk.name(s)} here" for s in frames if desk.name(s) != s]:
        raise ValueError(f"{', '.join(other)}: name it so, and fetch its prices under that name")
    portfolio, market, now = look()
    days = {s: bar_day(newest[s]) for s in frames}
    last = max(days.values())
    old = {s for s in frames if late(newest[s], asset_class, now) or days[s] < last}
    moves = [
        Move(s, None, _share(portfolio, s, market, frames), why=_too_old(days[s], last), stuck=True)
        for s in sorted(old)
    ]
    fresh = {s: f for s, f in frames.items() if s not in old}
    wants = model(strategy, fresh, allocation, costs=costs, radar=radar) if fresh else {}
    shorts = service.engine.limits.allow_shorting and asset_class is not AssetClass.CRYPTO  # coins trade spot
    aims = {s: w.weight if shorts else max(w.weight, 0.0) for s, w in wants.items()}

    def bring(symbol: str, after: OrderEvent | None = None) -> Move:
        try:
            return _bring(desk, symbol, wants[symbol], aims[symbol], after=after)
        except Exception as exc:  # what was ordered before it is told all the same, and the others are tried
            return Move(symbol, aims[symbol], None, why=because(exc), stuck=True)

    out, turning = [], {}
    for symbol in sorted(wants):  # the ways out
        held, price = portfolio.quantity(symbol), _price(symbol, market, frames)
        target = _target(aims[symbol], portfolio.equity, price, held)
        if held * target < 0 or abs(target) < abs(held):
            moves.append(bring(symbol))
            out.append(symbol)
            order = moves[-1].outcome.order if moves[-1].outcome is not None else None
            if held * target < 0 and order is not None and order.status is not OrderStatus.REJECTED:
                turning[symbol] = order
    for symbol in sorted((set(wants) - set(out)) | set(turning)):  # what opens or adds
        moves.append(bring(symbol, turning.get(symbol)))
    return [replace(m, day=days[m.symbol]) for m in moves]


def _too_old(day: date, newest: date) -> str:
    others = f", and others have one from {newest}" if day < newest else ""
    return f"its newest bar is from {day}{others}: fetch prices first"


def _bring(desk: _Desk, symbol: str, want: Wanted, aim: float, *, after: OrderEvent | None = None) -> Move:
    """One order toward ``aim``, worked out from what is held now. A position that changes sides takes two: this one
    closes it, and the other side is opened ``after`` that has traded."""
    traded = after is None or desk.has_traded(after)
    portfolio, market, now = desk.look()
    market = replace(market, adv={**_volumes(desk.frames), **market.adv})
    price, held = _price(symbol, market, desk.frames), portfolio.quantity(symbol)
    share = _share(portfolio, symbol, market, desk.frames)
    if not traded or (after is not None and held != 0):
        why = "the other side is opened at the next step: the way out has not traded yet"
        return Move(symbol, aim, share, why=why)
    if waits := desk.waits(symbol):
        return Move(symbol, aim, share, why=waits)
    target = _target(aim, portfolio.equity, price, held)
    told = "" if aim == want.weight else "it wants to be short, which is not possible here"
    if abs(target - held) <= Decimal(repr(BAND)) * max(abs(target), abs(held)):
        return Move(symbol, aim, share, why=told or "it holds what it should")
    if held * target < 0 or target == 0:
        side, quantity, note = (Side.SELL if held > 0 else Side.BUY), abs(held), told
    else:
        side, quantity, note = (Side.BUY if target > held else Side.SELL), abs(target - held), ""
        if abs(target) > abs(held):
            kind = OrderType(want.order.order_type) if want.order is not None else OrderType.MARKET
            most = _most(desk.service.engine.limits, kind) * portfolio.equity / price
            if quantity > most:
                quantity, note = most, "as much as one order may ask for: the rest follows at the next step"
        quantity = quantity.quantize(LOT[desk.asset_class], rounding=ROUND_DOWN) or quantity
    intent = _intent(desk.service, desk.strategy, symbol, want, side, quantity, desk.asset_class, now)
    return Move(symbol, aim, share, desk.service.submit_intent(intent, portfolio, market, now, alone=True), note)


def _target(weight: float, equity: Decimal, price: Decimal, held: Decimal) -> Decimal:
    """How much of it to hold. With an account that is worth nothing only the way out is known."""
    if weight == 0:
        return ZERO
    if equity > 0:
        return Decimal(repr(weight)) * equity / price
    return held if held * Decimal(repr(weight)) > 0 else ZERO


def _most(limits: RiskLimitsSettings, kind: OrderType) -> Decimal:
    """The largest order that opens or adds, as a share of equity."""
    allowed = [limits.max_order_notional_pct]
    if kind is OrderType.MARKET:
        allowed.append(limits.market_order_max_notional_pct)
    return UNDER * Decimal(repr(min(allowed)))


def _share(
    portfolio: PortfolioSnapshot, symbol: str, market: MarketSnapshot, frames: Mapping[str, pd.DataFrame]
) -> float | None:
    if portfolio.equity <= 0:
        return None
    return float(portfolio.quantity(symbol) * _price(symbol, market, frames) / portfolio.equity)


def _price(symbol: str, market: MarketSnapshot, frames: Mapping[str, pd.DataFrame]) -> Decimal:
    quote = market.quotes.get(symbol)
    return quote.reference if quote is not None else Decimal(repr(float(frames[symbol]["close"].iloc[-1])))


def _volumes(frames: Mapping[str, pd.DataFrame]) -> dict[str, float]:
    """The average volume of a day, over the last 20."""
    volumes = {s: f["volume"].tail(20).mean() for s, f in frames.items()}
    return {s: float(v) for s, v in volumes.items() if np.isfinite(v)}


def _intent(
    service: ExecutionService,
    strategy: Strategy,
    symbol: str,
    want: Wanted,
    side: Side,
    quantity: Decimal,
    asset_class: AssetClass,
    now: datetime,
) -> StrategyIntentEvent:
    placed = want.order
    kind = OrderType(placed.order_type) if placed is not None else OrderType.MARKET

    def price(x: float | None) -> Decimal | None:
        return None if x is None else Decimal(repr(float(x)))

    return StrategyIntentEvent(
        ts_event=now,
        source=f"strategy:{strategy.id}",
        strategy_id=strategy.id,
        strategy_version=strategy.version,
        strategy_params_hash=params_hash(params_of(strategy)),
        origin=Origin.STRATEGY,
        mode=service.mode,
        symbol=symbol,
        asset_class=asset_class,
        side=side,
        quantity=quantity,
        order_type=kind,
        limit_price=price(placed.limit_price) if placed is not None else None,
        stop_price=price(placed.stop_price) if placed is not None else None,
        hypothesis=(placed.hypothesis if placed is not None else "")
        or f"{strategy.id} wants {want.weight:+.2%} of equity in {symbol}",
        attribution={k: float(v) for k, v in placed.attribution.items()} if placed is not None else {},
    )
