"""Replaying bars through the order path (BACKTEST and SHADOW), with the backtester's timing and books.

``ReplayRunner.run(strategy, data)`` feeds historical (or recorded) bars one at a time through the whole
execution plane: strategy -> ``StrategyIntentEvent`` -> risk engine -> gate -> OMS -> simulated paper
broker. It keeps the backtester's conventions exactly:

- a decision at bar t's close is an order for the difference between the target and the position, filled
  by the simulated broker at bar t+1 (same reference prices, same ``CostModel``, same volatility and volume
  inputs through ``impact_inputs``);
- cash, positions and short-borrow/funding carry are booked in floats with the backtester's operations in
  the backtester's order (``Ledger``), so equity, and therefore every later order size, is identical.

So with limits that approve every order, a replay produces the same fills as ``BacktestEngine`` on the same
data (the SHADOW parity test). With real limits it shows what the risk engine would have done. Protective
stop-loss and take-profit levels are not replayed (``StrategyIntentEvent`` carries no levels yet), and
nothing is liquidated at the end.

A replay books an account from its first bar on, so it needs an execution store of its own: on one that already
holds orders (another replay's, or a running process's) it would mix two books, and is refused. So is one whose orders
would go to a broker: these bars are old.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd

from quantradar.core.events import FillEvent, StrategyIntentEvent
from quantradar.core.types import AssetClass, Decision, OrderStatus, OrderType, Origin, Side
from quantradar.execution.orders import OrderRecord
from quantradar.execution.risk import MarketSnapshot, PortfolioSnapshot, Position, Quote
from quantradar.execution.service import ExecutionService
from quantradar.execution.symbols import known_as
from quantradar.quant.audit.trials import params_hash
from quantradar.quant.backtest.align import untraded
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.backtest.engine import BacktestConfig, as_universe, impact_inputs
from quantradar.quant.strategies.base import (
    BarContext,
    Strategy,
    StrategyIntent,
    frame_columns,
    own_copy,
    params_of,
)


def _d(x: float) -> Decimal:
    return Decimal(repr(float(x)))


class Ledger:
    """Cash and positions booked exactly as ``BacktestEngine`` books them."""

    def __init__(self, cash: float) -> None:
        self.cash = cash
        self.qty: dict[str, float] = {}

    def _book(self, symbol: str, leg: float, price: float, commission: float) -> None:
        self.cash += -leg * price - commission
        before = self.qty.get(symbol, 0.0)
        after = before + leg
        if abs(after) <= 1e-12 * max(1.0, abs(before)):
            after = 0.0
        self.qty[symbol] = after

    def fill(self, symbol: str, delta: float, price: float, commission: float) -> None:
        old = self.qty.get(symbol, 0.0)
        if old != 0.0 and (old > 0) != (old + delta > 0) and old + delta != 0.0:  # a flip: close, then open
            first = commission * abs(old) / abs(delta)
            self._book(symbol, -old, price, first)
            self._book(symbol, delta + old, price, commission - first)
        else:
            self._book(symbol, delta, price, commission)


@dataclass
class ReplayResult:
    index: pd.DatetimeIndex
    symbols: list[str]
    equity: np.ndarray
    fills: list[FillEvent] = field(default_factory=list)
    decisions: dict[str, int] = field(default_factory=dict)  # APPROVE / REQUIRE_CONFIRMATION / REJECT counts
    failed_rules: dict[str, int] = field(default_factory=dict)  # how often each rule failed
    approvals: list[str] = field(default_factory=list)


class ReplayRunner:
    def __init__(
        self,
        service: ExecutionService,
        *,
        config: BacktestConfig | None = None,
        costs: CostModel | None = None,
        asset_class: AssetClass = AssetClass.EQUITY,
        sectors: Mapping[str, str] | None = None,
    ) -> None:
        self.service = service
        self.oms = service.oms
        self.config = config or BacktestConfig()
        self.costs = costs if costs is not None else self.oms.costs
        self.asset_class = asset_class
        self.sectors = dict(sectors or {})

    def run(
        self,
        strategy: Strategy,
        data: pd.DataFrame | Mapping[str, pd.DataFrame],
        *,
        allocation: Mapping[str, float] | None = None,
    ) -> ReplayResult:
        if self.oms.gate.route != "simulated":
            raise ValueError(f"a replay sends orders on old bars: not in {self.service.mode.value}")
        frames = as_universe(data)
        symbols = list(frames)
        if odd := [s for s in symbols if known_as(s, self.asset_class, self.service.engine.quote) != s]:
            called = [known_as(s, self.asset_class, self.service.engine.quote) for s in odd]
            raise ValueError(f"orders for {odd} are booked as {called}: name the frames so")
        index = pd.DatetimeIndex(next(iter(frames.values())).index)
        utc = index.tz_localize("UTC") if index.tz is None else index.tz_convert("UTC")
        T, K, cfg, cm = len(index), len(symbols), self.config, self.costs
        alloc = [float((allocation or {}).get(s, 1.0 / K)) for s in symbols]
        cols = [frame_columns(f) for f in frames.values()]
        feats = [strategy.prepare(own_copy(f)) for f in frames.values()]
        o = [c["open"].tolist() for c in cols]
        h = [c["high"].tolist() for c in cols]
        lo = [c["low"].tolist() for c in cols]
        cl = [c["close"].tolist() for c in cols]
        idle = [untraded(c).tolist() for c in cols]  # an order waits there, as in the backtester
        sigma, adv = [], []
        for c in cols:
            s_k, a_k = impact_inputs(c["close"], c["volume"], cm.impact_window)
            sigma.append(s_k)
            adv.append(a_k)
        days = ((index - index[0]) / pd.Timedelta(days=1)).to_numpy(dtype=float).tolist()

        with self.service.store.read() as conn:
            if conn.execute("SELECT 1 FROM orders LIMIT 1").fetchone():
                raise ValueError(f"{self.service.store.path} already holds orders: replay into a new data directory")
        ledger = Ledger(cfg.initial_cash)
        result = ReplayResult(index, symbols, np.zeros(T))
        target = [0.0] * K
        pending: dict[int, tuple[str, float]] = {}  # symbol -> (order id, target to revert to if it expires)
        weights = [0.0] * K
        hwm = sod_equity = cfg.initial_cash
        day = utc[0].date()

        def booked(fill: FillEvent, rec: OrderRecord) -> None:
            delta = float(fill.quantity) if fill.side is Side.BUY else -float(fill.quantity)
            ledger.fill(fill.symbol, delta, float(fill.price), float(fill.fees))
            result.fills.append(fill)

        stop_listening = self.oms.on_fill(booked)
        try:
            for t in range(T):
                now = utc[t].to_pydatetime()
                if t > 0:  # (1) carry since the previous bar
                    dt = days[t] - days[t - 1]
                    for k, sym in enumerate(symbols):
                        q = ledger.qty.get(sym, 0.0)
                        if q != 0.0:
                            borrow, funding = cm.carry(q, cl[k][t - 1], dt)
                            if borrow or funding:
                                ledger.cash -= borrow + funding
                for k, sym in enumerate(symbols):  # (3) orders decided at the previous close
                    if idle[k][t]:
                        continue
                    s, a = (sigma[k][t - 1], adv[k][t - 1]) if t >= 1 else (float("nan"), float("nan"))
                    self.oms.on_bar(sym, now, o[k][t], h[k][t], lo[k][t], s, a)
                    if k in pending:
                        order_id, revert = pending.pop(k)
                        rec = self.oms.get(order_id)
                        if rec is not None and rec.status in (OrderStatus.EXPIRED, OrderStatus.CANCELED):
                            target[k] = revert
                # (5) mark to market
                marks = [ledger.qty.get(sym, 0.0) * cl[k][t] for k, sym in enumerate(symbols)]
                equity = ledger.cash + sum(marks)
                result.equity[t] = equity
                weights = [marks[k] / equity / alloc[k] if equity > 0 and alloc[k] else 0.0 for k in range(K)]
                if utc[t].date() != day:
                    day, sod_equity = utc[t].date(), result.equity[t - 1] if t else equity
                hwm = max(hwm, equity)
                if t == T - 1:
                    break
                # (6) decisions for the next bar: the last intent per symbol wins, as in the backtester
                chosen: dict[int, StrategyIntent] = {}
                for k, sym in enumerate(symbols):
                    ctx = BarContext(sym, t, index[t], cols[k], feats[k], position=weights[k], target=target[k])
                    for intent in strategy.on_bar(ctx):
                        if intent.symbol not in symbols:
                            raise ValueError(f"intent for {intent.symbol!r}, which is not in the universe")
                        chosen[symbols.index(intent.symbol)] = intent
                standing = [pending[k][1] if k in pending else target[k] for k in range(K)]
                wanted: list[tuple[bool, int, StrategyIntent, float]] = []
                for k, intent in sorted(chosen.items()):
                    if k in pending:  # one that still waits for a bar to trade in: this decision takes its place
                        self.oms.cancel(pending.pop(k)[0], "decided anew before it could trade")
                    cap = cfg.max_gross * alloc[k]
                    w = max(-cap, min(cap, intent.target_weight * alloc[k]))
                    if not cfg.allow_short and w < 0:
                        w = 0.0
                    desired = w * equity / cl[k][t] if equity > 0 else 0.0
                    held = ledger.qty.get(symbols[k], 0.0)
                    target[k] = intent.target_weight
                    if desired - held != 0.0:
                        wanted.append((abs(desired) > abs(held), k, intent, desired - held))
                wanted.sort(key=lambda x: x[:2])  # what frees room for the rest goes first
                booked_to = self.service.last_fill()
                for _, k, intent, delta in wanted:
                    event = self._intent(strategy, intent, symbols[k], delta, now)
                    portfolio, market = self._snapshots(ledger, symbols, cl, adv, t, now, equity, sod_equity, hwm)
                    portfolio = replace(portfolio, fills=booked_to)
                    outcome = self.service.submit_intent(event, portfolio, market, now)
                    key = outcome.decision.decision.value
                    result.decisions[key] = result.decisions.get(key, 0) + 1
                    for r in outcome.decision.failed:
                        result.failed_rules[r.rule] = result.failed_rules.get(r.rule, 0) + 1
                    if outcome.approval_id:
                        result.approvals.append(outcome.approval_id)
                    if outcome.decision.decision is Decision.APPROVE and outcome.order is not None:
                        if outcome.order.status in (OrderStatus.ACCEPTED, OrderStatus.SUBMITTED):
                            pending[k] = (outcome.order.order_id, standing[k])
                        elif outcome.order.status is OrderStatus.REJECTED:
                            target[k] = standing[k]
                    else:
                        target[k] = standing[k]  # nothing was ordered: the target stays what it was
        finally:
            stop_listening()
        return result

    def _intent(
        self, strategy: Strategy, intent: StrategyIntent, symbol: str, delta: float, now: datetime
    ) -> StrategyIntentEvent:
        return StrategyIntentEvent(
            ts_event=now,
            source=f"strategy:{strategy.id}",
            strategy_id=strategy.id,
            strategy_version=strategy.version,
            strategy_params_hash=params_hash(params_of(strategy)),
            origin=Origin.STRATEGY,
            mode=self.service.mode,
            symbol=symbol,
            asset_class=self.asset_class,
            side=Side.BUY if delta > 0 else Side.SELL,
            quantity=_d(abs(delta)),
            order_type=OrderType(intent.order_type),
            limit_price=None if intent.limit_price is None else _d(intent.limit_price),
            stop_price=None if intent.stop_price is None else _d(intent.stop_price),
            hypothesis=intent.hypothesis or f"{strategy.id} targets {intent.target_weight:+.2f}",
            attribution={k: float(v) for k, v in intent.attribution.items()},
        )

    def _snapshots(
        self,
        ledger: Ledger,
        symbols: list[str],
        cl: list[list[float]],
        adv: list[list[float]],
        t: int,
        now: datetime,
        equity: float,
        sod_equity: float,
        hwm: float,
    ) -> tuple[PortfolioSnapshot, MarketSnapshot]:
        positions: dict[str, Any] = {}
        quotes: dict[str, Quote] = {}
        for k, sym in enumerate(symbols):
            q = ledger.qty.get(sym, 0.0)
            if q != 0.0:
                positions[sym] = Position(sym, _d(q), _d(cl[k][t]), self.asset_class, self.sectors.get(sym))
            quotes[sym] = Quote(last=_d(cl[k][t]), ts=now)
        portfolio = PortfolioSnapshot(
            as_of=now,
            equity=_d(equity),
            cash=_d(ledger.cash),
            start_of_day_equity=_d(sod_equity),
            high_water_mark=_d(hwm),
            positions=positions,
        )
        market = MarketSnapshot(
            as_of=now,
            quotes=quotes,
            adv={sym: adv[k][t] for k, sym in enumerate(symbols)},
            session_open={sym: True for sym in symbols},
            sectors=self.sectors,
        )
        return portfolio, market
