"""Fills and exits inside one bar (R3r7-04), against every way the bar could have been traded.

A price moves one tick at a time from the open, up or down. Over every walk of ``STEPS`` steps, each as likely as the
others, whatever a strategy does earns nothing on average, because every order fills at its level. The engine sees only
the bar a walk leaves (open, high, low, close), and must not come out ahead of that, with any kind of order. It must
book the worst result that some walk leaving the same bar, however long, could have given."""

from __future__ import annotations

import itertools
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache
from typing import Any

import numpy as np
import pandas as pd
import pytest

from quantradar.quant.audit.certify import CertificationPolicy, certify
from quantradar.quant.audit.trials import TrialRegistry
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.backtest.engine import BacktestEngine
from quantradar.quant.runner import run_grid
from quantradar.quant.strategies.base import BarContext, BaseStrategy, StrategyIntent

STEPS, REACH, OPEN, TICK = 12, 6, 100.0, 1.0
Bar = tuple[int, int, int]  # high, low and close, in ticks from the open
Levels = tuple[int | None, int | None]  # stop-loss and take-profit, in ticks from the open


@dataclass(frozen=True)
class Case:
    """A position held into the bar (a weight, with its levels) and an order that rests during it."""

    name: str
    held: float = 0.0
    levels: Levels = (None, None)
    order: str = ""  # limit | stop | nothing
    at: int = 0
    to: float = 0.0  # the weight the order asks for
    new: Levels = (None, None)  # the levels it brings

    def mirrored(self) -> Case:
        def turn(levels: Levels) -> Levels:
            return tuple(None if x is None else -x for x in levels)  # type: ignore[return-value]

        return Case(
            f"{self.name}, short", -self.held, turn(self.levels), self.order, -self.at, -self.to, turn(self.new)
        )


LONG = [
    Case("bracket alone", 1.0, (-3, 3)),
    Case("profit taken by a limit order, under a stop-loss", 1.0, (-3, None), "limit", 3),
    Case("loss cut by a stop order, under a take-profit", 1.0, (None, 3), "stop", -3),
    Case("reduced by a limit order, in a bracket", 1.0, (-3, 4), "limit", 2, 0.5),
    Case("reduced by a stop order, in a bracket", 1.0, (-4, 3), "stop", -2, 0.5),
    Case("enlarged on a dip, with a target", 0.5, (None, 2), "limit", -2, 1.0),
    Case("enlarged on a dip, in a new bracket", 0.5, (-4, 3), "limit", -2, 1.0, (-4, 2)),
    Case("enlarged on the way up, in a bracket", 0.5, (-2, 4), "stop", 2, 1.0),
    Case("enlarged on the way up, in a new bracket", 0.5, (-3, 4), "stop", 2, 1.0, (-1, 4)),
    Case("turned by a limit order, new bracket", 1.0, (None, None), "limit", 2, -1.0, (4, 0)),
    Case("turned by a limit order, in an old and a new bracket", 1.0, (-3, None), "limit", 2, -1.0, (4, 1)),
    Case("turned by a stop order, new bracket", 1.0, (None, None), "stop", -2, -1.0, (0, -4)),
    Case("turned by a stop order, in an old and a new bracket", 1.0, (-5, 3), "stop", -2, -1.0, (0, -4)),
    Case("opened by a limit order, near target", 0.0, (None, None), "limit", -2, 1.0, (-4, -1)),
    Case("opened by a limit order, far target", 0.0, (None, None), "limit", -2, 1.0, (-4, 2)),
    Case("opened by a stop order, bracket", 0.0, (None, None), "stop", 2, 1.0, (0, 4)),
]
CASES = [c for case in LONG for c in (case, case.mirrored())]


@cache
def walks() -> dict[Bar, list[tuple[int, ...]]]:
    """Every walk of ``STEPS`` steps, by the bar it leaves: (high, low, close), in ticks from the open."""
    out: dict[Bar, list[tuple[int, ...]]] = defaultdict(list)
    for steps in itertools.product((1, -1), repeat=STEPS):
        walk = (0, *itertools.accumulate(steps))
        out[max(walk), min(walk), walk[-1]].append(walk)
    return dict(out)


@dataclass(frozen=True)
class State:
    """A case part-way through a walk: the weight held, its levels, whether the order still rests, and the P&L."""

    held: float
    levels: Levels
    waiting: bool
    pnl: float = 0.0

    def step(self, case: Case, before: int, now: int) -> State:
        """The price moves one tick. Every order and level acts at the first tick that reaches it."""
        pnl = self.pnl + self.held * (now - before)
        if self.held and now in self.levels:
            return State(0.0, (None, None), False, pnl)  # the bracket closed it, and cancels the order
        if not (self.waiting and now == case.at):
            return State(self.held, self.levels, self.waiting, pnl)
        levels = self.levels if case.new == (None, None) and self.held * case.to > 0 else case.new
        return State(case.to, levels, False, pnl)


def started(case: Case) -> State:
    return State(case.held, case.levels, bool(case.order))


def truth(case: Case, walk: Sequence[int]) -> float:
    """What the case earns on one walk, in ticks."""
    state = started(case)
    for before, now in itertools.pairwise(walk):
        state = state.step(case, before, now)
    return state.pnl


@cache
def possible(case: Case) -> dict[Bar, set[float]]:
    """For every bar within ``REACH`` ticks of the open, everything the case can have earned on it, by a walk of any
    length: all the states a walk can get into, tried one after another."""
    start = (0, 0, 0, started(case))
    seen, new = {start}, [start]
    while new:
        price, high, low, state = new.pop()
        for now in (price - 1, price + 1):
            nxt = (now, max(high, now), min(low, now), state.step(case, price, now))
            if abs(now) <= REACH and nxt not in seen:
                seen.add(nxt)
                new.append(nxt)
    out: dict[Bar, set[float]] = defaultdict(set)
    for price, high, low, state in seen:
        out[high, low, price].add(state.pnl)
    return dict(out)


class Script(BaseStrategy):
    """Three bars an episode: enter at the open of the first, let the order rest during the second (the bar on trial),
    and be flat from the third."""

    id = "script"

    def __init__(self, case: Case) -> None:
        super().__init__()
        self.case = case

    def on_bar(self, ctx: BarContext) -> list[StrategyIntent]:
        def price(ticks: int | None) -> float | None:
            return None if ticks is None else OPEN + ticks * TICK

        c, phase = self.case, ctx.t % 3
        if phase == 0 and c.held:
            return [StrategyIntent(ctx.symbol, c.held, stop_loss=price(c.levels[0]), take_profit=price(c.levels[1]))]
        if phase == 1 and c.order:
            at: Any = {f"{c.order}_price": price(c.at)}
            levels: Any = {"stop_loss": price(c.new[0]), "take_profit": price(c.new[1])} if c.to else {}
            return [StrategyIntent(ctx.symbol, c.to, order_type=c.order, **at, **levels)]
        return [StrategyIntent(ctx.symbol, 0.0)] if phase == 2 else []


@cache
def booked(case: Case) -> dict[Bar, float]:
    """What the engine books on every bar, in ticks."""
    every = sorted({*walks(), *possible(case)})
    rows = [(0, 0, 0)]  # the first decision
    for bar in every:
        rows += [(0, 0, 0), bar, (0, 0, 0)]
    index = pd.date_range("2020-01-01", periods=len(rows), freq="D", tz="UTC")
    frame = pd.DataFrame(
        [(OPEN, OPEN + h * TICK, OPEN + low * TICK, OPEN + c * TICK, 1e6) for h, low, c in rows],
        columns=["open", "high", "low", "close", "volume"],
        index=index,
    )
    result = BacktestEngine(CostModel.zero(), _record=False).run(Script(case), frame, mode="event")
    ticks = result.returns[2::3] * OPEN / TICK
    return dict(zip(every, ticks.tolist(), strict=True))


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_no_kind_of_order_beats_the_walks_behind_the_bars(case: Case) -> None:
    n = sum(len(some) for some in walks().values())
    assert n == 2**STEPS
    assert sum(truth(case, w) for some in walks().values() for w in some) == pytest.approx(0.0, abs=1e-6)  # a fair game
    average = sum(booked(case)[bar] * len(some) for bar, some in walks().items()) / n
    assert average <= 1e-9, f"{case.name}: {average:+.4f} ticks a bar out of nothing"


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_the_engine_books_the_worst_a_bar_allows(case: Case) -> None:
    """So what every walk behind a bar agrees on is booked as it happened, too. The one exception is a position that a
    stop order opened or turned: its stop-loss counts from the next bar, so it leaves later than it may have. (The test
    above says that this does not flatter it: where the bar proves the stop was hit, the close is beyond it.)"""
    opened_by_a_stop = case.order == "stop" and case.held * case.to <= 0
    for bar, results in possible(case).items():
        got = booked(case)[bar]
        assert got == pytest.approx(min(results), abs=1e-9) or opened_by_a_stop, (bar, got, results)


def test_a_position_opened_inside_the_bar_never_leaves_at_the_open() -> None:
    """The reviewer's bar: long, a resting sell at 101 turns it short with a target at 100.5. The short cannot have
    been closed at the open, 100: it did not exist yet."""
    frame = pd.DataFrame(
        {"open": 100.0, "high": [100.0, 100.0, 101.5], "low": [100.0, 100.0, 99.9], "close": [100.0, 100.0, 101.4],
         "volume": 1e6},
        index=pd.date_range("2020-01-01", periods=3, freq="D", tz="UTC"),
    )  # fmt: skip

    class Turn(BaseStrategy):
        id = "turn"

        def on_bar(self, ctx: BarContext) -> list[StrategyIntent]:
            if ctx.t == 0:
                return [StrategyIntent(ctx.symbol, 1.0)]
            short = StrategyIntent(ctx.symbol, -1.0, order_type="limit", limit_price=101.0, take_profit=100.5)
            return [short]

    fills = BacktestEngine(CostModel.zero(), _record=False).run(Turn(), frame, mode="event").fills
    assert [(f.reason, f.reference) for f in fills] == [("signal", 100.0), ("signal", 101.0), ("liquidation", 101.4)]


def test_a_breakout_is_not_stopped_in_the_bar_that_opens_it() -> None:
    """The one exception to the worst case: the bar traded at the stop, 99.5, perhaps only on its way to 101."""

    class Breakout(BaseStrategy):
        id = "breakout"

        def on_bar(self, ctx: BarContext) -> list[StrategyIntent]:
            order = StrategyIntent(ctx.symbol, 1.0, order_type="stop", stop_price=101.0, stop_loss=99.5)
            return [order] if ctx.t == 0 else []

    def run(low: float) -> list[tuple[int, str, float]]:
        frame = pd.DataFrame(
            {"open": [100.0, 100.0, 101.5], "high": [100.0, 102.0, 102.0], "low": [100.0, 99.0, low],
             "close": [100.0, 101.5, 101.0], "volume": 1e6},
            index=pd.date_range("2020-01-01", periods=3, freq="D", tz="UTC"),
        )  # fmt: skip
        fills = BacktestEngine(CostModel.zero(), _record=False).run(Breakout(), frame, mode="event").fills
        return [(f.t, f.reason, f.reference) for f in fills]

    assert run(100.5) == [(1, "signal", 101.0), (2, "liquidation", 101.0)]
    assert run(99.0) == [(1, "signal", 101.0), (2, "stop_loss", 99.5)]  # and from then on it counts


# ---------------------------------------------------------------------- the strategies that lived off it
class BandReversal(BaseStrategy):
    """Always in the market: a limit order fades every move of 1% from the last close, with a bracket."""

    id = "band_reversal"

    def on_bar(self, ctx: BarContext) -> list[StrategyIntent]:
        if ctx.t < 20:
            return []
        if ctx.target == 0.0:
            return [StrategyIntent(ctx.symbol, -1.0 if ctx.close > ctx.value("close", 1) else 1.0)]
        side = -1.0 if ctx.target > 0 else 1.0
        entry = ctx.close * (1.0 - side * 0.01)
        return [
            StrategyIntent(ctx.symbol, side, order_type="limit", limit_price=entry,
                           stop_loss=entry * (1.0 - side * 0.03), take_profit=entry * (1.0 + side * 0.01))
        ]  # fmt: skip


class ScaleIn(BaseStrategy):
    """Half a position with a target, the other half bid 0.8% lower."""

    id = "scale_in"

    def on_bar(self, ctx: BarContext) -> list[StrategyIntent]:
        target = ctx.close * 1.008
        if ctx.target == 0.0:
            return [StrategyIntent(ctx.symbol, 0.5, take_profit=target)]
        dip = ctx.close * 0.992
        return [StrategyIntent(ctx.symbol, 1.0, order_type="limit", limit_price=dip, take_profit=target)]


def one_path(n: int, seed: int, steps: int = 390) -> pd.DataFrame:
    """Daily bars cut from one driftless random walk, so their order inside the day is a real one."""
    rng = np.random.default_rng(seed)
    per = 0.01 / np.sqrt(steps)
    path = np.cumsum(rng.normal(-0.5 * per**2, per, size=(n, steps)).ravel()).reshape(n, steps)
    first = np.concatenate([[0.0], path[:-1, -1]])
    high, low = np.maximum(path.max(axis=1), first), np.minimum(path.min(axis=1), first)
    prices = {"open": first, "high": high, "low": low, "close": path[:, -1]}
    frame = pd.DataFrame({k: 100.0 * np.exp(v) for k, v in prices.items()} | {"volume": 2e6})
    frame.index = pd.bdate_range("2010-01-04", periods=n, tz="UTC")
    return frame


@pytest.mark.parametrize("cls", [BandReversal, ScaleIn])
def test_resting_orders_have_no_edge_on_a_random_walk(
    cls: type[BaseStrategy], tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both were certified PASS with a Sharpe ratio above 2 before R3r7-04."""
    import quantradar.quant.strategies as registry

    monkeypatch.setattr(registry, "strategy_classes", lambda: {cls.id: cls})
    quick = CertificationPolicy(lookahead_cuts=0)  # the audit has nothing to say here
    for seed in range(4):
        data = one_path(2520, seed)
        trials = TrialRegistry(tmp_path / f"{seed}.db")
        (run,) = run_grid(cls.id, [{}], data, registry=trials, mode="event")
        assert run.sharpe is not None and run.sharpe < 0.8, (cls.id, seed, run.sharpe)
        report = certify(cls.id, data, registry=trials, policy=quick)
        assert report.verdict == "FAIL", (cls.id, seed, report.reasons)
