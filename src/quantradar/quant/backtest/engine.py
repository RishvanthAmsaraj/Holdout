"""Multi-asset backtest engine (P3-04). Event-driven, with a fast path for vectorised targets.

Timing (no look-ahead by construction):
- A decision is taken at bar t's close from data up to t (``BarContext``). It becomes an order for bar t+1:
  market orders fill at t+1's open; limit and stop orders rest during bar t+1 only (gap rules in
  ``fills``). Order size is ``target weight * equity at t's close / close at t``. A bar on which nothing of the
  symbol traded (``align.untraded``) fills nothing: orders and protective levels wait for the next one that did,
  unless the strategy decides again meanwhile.
- Order of operations within bar t: (1) borrow/funding for the time since the last bar; (2) protective
  exits gapped through at the open; (3) the orders decided at t-1; (4) protective exits inside the bar's
  range; (5) mark to market at the close; (6) the next decisions. The last bar liquidates at its close
  (configurable), with costs.
- Impact uses volatility and volume measured up to the decision bar, never the fill bar.
- A protective exit flattens the position and sets the engine's target for that symbol to 0; the strategy
  sees ``ctx.target == 0`` and decides whether to re-enter. Levels belong to one position: a fill that
  flattens or flips it drops them, and levels already through at the entry price exit at once.
- Radar signals (``radar=``) reach the strategy's ``on_radar`` at the first bar whose time is at or after
  their ``known_at``, before that bar's decisions; the vectorised path gives them to ``with_radar`` instead.

Accounting: every fill and carry charge is a cash flow booked both to cash and to the open trade of that
symbol (a flip closes one trade and opens another, splitting the commission by quantity). After every run
the engine checks that the sum of trade P&L plus open marks equals the change in equity, and that the cash
flows equal the change in cash (audit QP1); a mismatch raises ``AccountingError``.
"""

from __future__ import annotations

import contextlib
import hashlib
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import numpy as np
import pandas as pd

from quantradar.core.events import RadarSignalEvent
from quantradar.quant.backtest.align import untraded
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.backtest.fills import (
    Levels,
    entry_reference,
    exit_after,
    exit_before,
    gap_exit,
    intrabar_exit,
)
from quantradar.quant.backtest.metrics import periods_per_year, summarize
from quantradar.quant.strategies.base import (
    BarContext,
    BaseStrategy,
    RadarHistory,
    Strategy,
    StrategyIntent,
    VectorizedStrategy,
    frame_columns,
    known_at,
    own_copy,
    radar_due,
    reads_radar,
)

ACCOUNTING_TOL = 1e-6  # currency units per 1.0 of the initial cash, or of the largest equity if that is more


class AccountingError(RuntimeError):
    """Trade P&L, cash and equity disagree: a bug, never a rounding tolerance to widen."""


@dataclass(frozen=True)
class BacktestConfig:
    initial_cash: float = 100_000.0
    liquidate_at_end: bool = True
    allow_short: bool = True
    max_gross: float = 1.0  # a symbol's |weight| never exceeds max_gross * its allocation
    calendar: Literal["XNYS", "24/7"] | None = None  # None: inferred from the timestamps
    regime_labels: bool = False  # compute regime labels for BarContext (event path)

    def __post_init__(self) -> None:
        if not (self.initial_cash > 0 and math.isfinite(self.initial_cash)):
            raise ValueError("initial_cash must be positive")
        if not self.max_gross > 0:
            raise ValueError("max_gross must be positive")


@dataclass(frozen=True, slots=True)
class Fill:
    t: int
    ts: pd.Timestamp
    symbol: str
    qty: float  # signed: + bought, - sold
    price: float  # paid, after spread, slippage and impact
    reference: float  # the bar price the rule used (open, level or close)
    commission: float
    spread_cost: float
    impact_cost: float
    reason: str  # signal | stop_loss | take_profit | liquidation
    target: float = 0.0  # the weight a signal asked for; 0 for an exit


@dataclass(slots=True)
class Trade:
    symbol: str
    side: int
    entry_t: int
    entry_ts: pd.Timestamp
    exit_t: int | None = None
    exit_ts: pd.Timestamp | None = None
    max_qty: float = 0.0
    pnl: float = 0.0  # every cash flow of the trade, costs included
    commission: float = 0.0
    carry: float = 0.0
    fills: int = 0

    @property
    def bars_held(self) -> int | None:
        return None if self.exit_t is None else self.exit_t - self.entry_t


@dataclass(frozen=True, slots=True)
class Decision:
    k: int
    target: float  # the strategy's raw weight (before allocation)
    order_type: str = "market"
    limit: float | None = None
    stop: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None


@dataclass
class BacktestResult:
    index: pd.DatetimeIndex
    symbols: list[str]
    equity: np.ndarray
    cash: np.ndarray
    weights: np.ndarray  # (T, K) at each close
    positions: np.ndarray  # (T, K) quantities at each close
    trades: list[Trade]
    fills: list[Fill]
    costs: dict[str, float]
    periods_per_year: float
    initial_cash: float
    cost_model: CostModel
    intents: list[tuple[int, StrategyIntent]] = field(default_factory=list)

    @property
    def returns(self) -> np.ndarray:
        prev = np.concatenate([[self.initial_cash], self.equity[:-1]])
        with np.errstate(divide="ignore", invalid="ignore"):
            return np.where(prev > 0, self.equity / prev - 1.0, 0.0)

    @property
    def outcome(self) -> str:
        """What the strategy did on these bars: when it traded, which way, at which of the bar's prices, for which
        target and why. Runs that agree on it are one trial, whatever they were charged and whatever their code
        looked like (R3r7-06)."""
        h = hashlib.sha256()
        for f in self.fills:  # six digits: another order of the same sums may round differently
            target = f.target + 0.0  # minus zero is zero: one path may well write it the other way (R3r8-06)
            h.update(f"{f.t}|{f.symbol}|{f.qty > 0}|{f.reference:.6g}|{target:.6g}|{f.reason}\n".encode())
        return h.hexdigest()[:24]

    def returns_series(self) -> pd.Series:
        return pd.Series(self.returns, index=self.index, name="returns")

    def equity_series(self) -> pd.Series:
        return pd.Series(self.equity, index=self.index, name="equity")

    def metrics(self, rf_annual: float = 0.0) -> dict[str, Any]:
        return summarize(
            np.concatenate([[self.initial_cash], self.equity]),
            self.returns,
            self.weights,
            self.index,
            [t.pnl for t in self.trades if t.exit_t is not None],
            self.periods_per_year,
            costs_total=sum(self.costs.values()),
            rf_annual=rf_annual,
        )


def impact_inputs(close: np.ndarray, volume: np.ndarray, window: int) -> tuple[list[float], list[float]]:
    """Per bar, the volatility (std of log returns) and average volume over the trailing ``window``, known at
    that bar's close. A fill at bar t uses bar t-1's values. Shared with the simulated paper broker, so a
    replay through SHADOW mode prices impact exactly as the backtest did."""
    logret = pd.Series(np.log(np.asarray(close, dtype=float))).diff()
    sigma = logret.rolling(window, min_periods=2).std(ddof=1).tolist()
    adv = pd.Series(np.asarray(volume, dtype=float)).rolling(window, min_periods=1).mean().tolist()
    return sigma, adv


def as_universe(data: pd.DataFrame | Mapping[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    """Validate bar frames: one shared, sorted, unique DatetimeIndex; finite positive OHLC with the open and
    close inside [low, high]; volume >= 0; no bar repeated to fill a gap (``quant.backtest.align`` fills them).

    Returns shallow copies labelled with ``attrs["symbol"]``; the caller's frames are never modified."""
    given = {str(data.attrs.get("symbol") or "ASSET"): data} if isinstance(data, pd.DataFrame) else dict(data)
    if not given:
        raise ValueError("no data")
    frames: dict[str, pd.DataFrame] = {}
    for sym, f in given.items():
        g = f.copy(deep=False)
        g.attrs = {**f.attrs, "symbol": str(sym)}
        frames[str(sym)] = g
    index: pd.DatetimeIndex | None = None
    for sym, f in frames.items():
        idx = pd.DatetimeIndex(f.index)
        if not idx.is_monotonic_increasing or not idx.is_unique:
            raise ValueError(f"{sym}: the index must be sorted and unique")
        if index is None:
            index = idx
        elif not idx.equals(index):
            raise ValueError(f"{sym}: every symbol must share the same bar index: align the frames first ({ALIGN})")
        cols = frame_columns(f)
        for c in ("open", "high", "low", "close"):
            arr = cols[c]
            if not (np.isfinite(arr).all() and (arr > 0).all()):
                raise ValueError(f"{sym}: {c} must be finite and positive on every bar")
        if not (np.isfinite(cols["volume"]).all() and (cols["volume"] >= 0).all()):
            raise ValueError(f"{sym}: volume must be finite and non-negative")
        lo, hi = cols["low"], cols["high"]
        for c in ("open", "close"):  # a fill at a price the bar did not trade is a data error (review N3)
            if ((cols[c] < lo) | (cols[c] > hi)).any():
                raise ValueError(f"{sym}: {c} must lie inside [low, high] on every bar")
        repeated = repeated_bars(cols)
        if repeated.size:
            raise ValueError(
                f"{sym}: the bar at {idx[repeated[0]]} repeats the one before it ({repeated.size} such bar(s); a "
                "forward fill?), so an order decided at the first would fill at the open of the second, a price from "
                f"before the decision. A missing bar is flat at the last close, with no volume ({ALIGN})"
            )
    return frames


ALIGN = "quantradar.quant.backtest.align.align"


def repeated_bars(cols: Mapping[str, np.ndarray]) -> np.ndarray:
    """Where a bar is the one before it again (R3r7-12): the same four prices, with a close that is not the open, and
    the same volume or none."""
    same = np.ones(len(cols["close"]), dtype=bool)
    same[:1] = False
    for c in ("open", "high", "low", "close"):
        same[1:] &= cols[c][1:] == cols[c][:-1]
    volume = cols["volume"]
    same[1:] &= (volume[1:] == volume[:-1]) | (volume[1:] == 0)
    return np.flatnonzero(same & (cols["open"] != cols["close"]))


class BacktestEngine:
    """Runs strategies over bars. Every ``run`` is recorded as a trial of the strategy's family (source ``engine``)
    in ``registry`` (default: the data directory's ``TrialRegistry``), registered or not: a search made through the
    engine in a notebook is counted where it happens, so a certification of its winner is deflated by every set tried
    (R3r3-01, R3r7-08); a composite's run is recorded for each member configuration too (R3r5-01). There is no public
    way to switch that off (R3r4-02): ``_record=False`` is private to callers that record the run themselves (the
    runner's workers, whose parent records each task), and to a trading step, which shows nobody how its run did.
    ``run_targets`` backtests raw weights, which no strategy id stands behind: it is recorded as raw research on the
    bars (``RAW_FAMILY``, source ``raw``), which no trial count can attribute, so certifying anything on those bars
    warns ``unattributed_research`` (R3r5-06)."""

    def __init__(
        self,
        costs: CostModel | None = None,
        config: BacktestConfig | None = None,
        *,
        registry: Any | None = None,
        _record: bool = True,
    ) -> None:
        self.costs = costs if costs is not None else CostModel()
        self.config = config if config is not None else BacktestConfig()
        self._record_runs = _record
        self.registry = registry

    # ------------------------------------------------------------------ public entry points
    def run(
        self,
        strategy: Strategy,
        data: pd.DataFrame | Mapping[str, pd.DataFrame],
        *,
        allocation: Mapping[str, float] | None = None,
        mode: Literal["auto", "event", "vectorized"] = "auto",
        radar: Sequence[RadarSignalEvent] = (),
    ) -> BacktestResult:
        frames = as_universe(data)
        radar_needs_history = bool(radar) and reads_radar(strategy)
        vector_ok = isinstance(strategy, VectorizedStrategy) and (
            not radar_needs_history or isinstance(strategy, RadarHistory)
        )
        if mode == "vectorized" or (mode == "auto" and vector_ok):
            if not isinstance(strategy, VectorizedStrategy):
                raise TypeError(f"{type(strategy).__name__} has no vectorised path")
            vectorised: Any = strategy
            if radar_needs_history:
                if not isinstance(strategy, RadarHistory):
                    raise TypeError(f"{type(strategy).__name__} reads radar but cannot take a radar history")
                vectorised = strategy.with_radar(radar)
            targets = np.column_stack(
                [np.asarray(vectorised.target_positions(own_copy(f)), dtype=float) for f in frames.values()]
            )
            result = self._run_targets(targets, frames, allocation)
        else:
            result = self._run_event(strategy, frames, allocation, radar)
        if self._record_runs:
            self._save_trial(strategy, data, allocation, radar, result)
        return result

    def _save_trial(
        self,
        strategy: Strategy,
        data: pd.DataFrame | Mapping[str, pd.DataFrame],
        allocation: Mapping[str, float] | None,
        radar: Sequence[RadarSignalEvent],
        result: BacktestResult,
    ) -> None:
        """Record this run as a trial of the strategy's family, whether or not its id is registered yet: a class
        tried in a notebook becomes a plugin afterwards, with this search behind it (R3r7-08). One that has no id or
        no parameters to file it under is recorded as raw research."""
        from quantradar.quant.audit.trials import (
            TrialRegistry,
            canonical_params,
            course,
            data_fingerprint,
            member_rows,
            terms_hash,
        )
        from quantradar.quant.strategies.base import params_of

        family, members = str(getattr(strategy, "id", "") or ""), []
        if family == BaseStrategy.id:  # the class never named itself
            family = ""
        try:
            params = params_of(strategy)
            members = member_rows(strategy)
        except (AttributeError, TypeError, ValueError):
            family = ""
        if not family:
            self._save_raw({"strategy": type(strategy).__qualname__, "outcome": result.outcome}, data, result)
            return
        with contextlib.suppress(ValueError, KeyError, AttributeError, TypeError):  # not registered: as they are
            params = canonical_params(family, params)
        reg = self.registry if self.registry is not None else TrialRegistry.default()
        first = next(iter(as_universe(data).values()))
        reg.record(
            family,
            params,
            dataset=str(first.attrs.get("dataset", "")),
            n_bars=len(first),
            sharpe=result.metrics().get("sharpe"),
            data_hash=data_fingerprint(data, list(radar)),
            source="engine",
            bars_hash=data_fingerprint(data),
            members=members,
            version=str(getattr(strategy, "version", "")),
            outcome=result.outcome,
            terms=terms_hash(self.costs, self.config, allocation),
            returns=result.returns,
            course=course(data, radar),
        )

    def run_targets(
        self,
        targets: np.ndarray,
        data: pd.DataFrame | Mapping[str, pd.DataFrame],
        *,
        allocation: Mapping[str, float] | None = None,
    ) -> BacktestResult:
        """Backtest raw target weights decided at each bar's close (shape (T,) or (T, K)). No strategy id stands
        behind raw weights, so this is no strategy's trial: it is recorded as raw research on the bars
        (``RAW_FAMILY``, source ``raw``), and a certification on those bars warns that research it cannot
        attribute was done there (R3r5-06)."""
        result = self._run_targets(targets, data, allocation)
        if self._record_runs:
            weights = np.ascontiguousarray(np.asarray(targets, dtype=float))
            digest = hashlib.sha256(weights.tobytes()).hexdigest()[:24]
            self._save_raw({"targets": digest, "shape": list(weights.shape)}, data, result)
        return result

    def _save_raw(
        self, what: dict[str, Any], data: pd.DataFrame | Mapping[str, pd.DataFrame], result: BacktestResult
    ) -> None:
        from quantradar.quant.audit.trials import RAW_FAMILY, TrialRegistry, bars_extent, data_fingerprint

        reg = self.registry if self.registry is not None else TrialRegistry.default()
        frames = as_universe(data)
        first = next(iter(frames.values()))
        bars = data_fingerprint(data)
        reg.record(
            RAW_FAMILY,
            {**what, "bars": bars_extent(frames)},  # where: matched by overlap, not by frame (R3r6-04)
            dataset=str(first.attrs.get("dataset", "")),
            n_bars=len(first),
            sharpe=result.metrics().get("sharpe"),
            data_hash=bars,
            source="raw",
            bars_hash=bars,
        )

    def _run_targets(
        self,
        targets: np.ndarray,
        data: pd.DataFrame | Mapping[str, pd.DataFrame],
        allocation: Mapping[str, float] | None,
    ) -> BacktestResult:
        frames = as_universe(data)
        tgt = np.asarray(targets, dtype=float).reshape(len(next(iter(frames.values()))), -1)
        if tgt.shape[1] != len(frames):
            raise ValueError("targets need one column per symbol")
        if not np.isfinite(tgt).all():
            raise ValueError("targets must be finite")
        rows = tgt.tolist()
        K = len(frames)

        def decide(t: int, _equity: float, current: list[float]) -> list[Decision]:
            row = rows[t]
            return [Decision(k, row[k]) for k in range(K) if row[k] != current[k]]

        return self._simulate(frames, allocation, decide)

    # ------------------------------------------------------------------ event path
    def _run_event(
        self,
        strategy: Strategy,
        frames: dict[str, pd.DataFrame],
        allocation: Mapping[str, float] | None,
        radar: Sequence[RadarSignalEvent],
    ) -> BacktestResult:
        symbols = list(frames)
        index = pd.DatetimeIndex(next(iter(frames.values())).index)
        cols = [frame_columns(f) for f in frames.values()]
        feats = [strategy.prepare(own_copy(f)) for f in frames.values()]
        regimes: list[list[str | None]] | None = None
        if self.config.regime_labels:
            from quantradar.quant.regime import labels

            regimes = [labels(f) for f in frames.values()]
        pending_radar = sorted((s for s in radar if s.symbol in symbols), key=known_at)
        due = radar_due(pending_radar, index).tolist()
        radar_ptr = 0
        on_radar = getattr(strategy, "on_radar", None)
        intents: list[tuple[int, StrategyIntent]] = []
        pos_ref: dict[str, Any] = {}

        def decide(t: int, equity: float, current: list[float]) -> list[Decision]:
            nonlocal radar_ptr
            weights = pos_ref.get("weights")

            def ctx_for(k: int) -> BarContext:
                return BarContext(
                    symbols[k],
                    t,
                    index[t],
                    cols[k],
                    feats[k],
                    position=float(weights[k]) if weights is not None else 0.0,
                    target=current[k],
                    regime=regimes[k][t] if regimes else None,
                )

            made: list[StrategyIntent] = []
            while radar_ptr < len(pending_radar) and due[radar_ptr] <= t:
                sig = pending_radar[radar_ptr]
                radar_ptr += 1
                if on_radar is not None:
                    made.extend(on_radar(sig, ctx_for(symbols.index(sig.symbol))))
            for k in range(len(symbols)):
                made.extend(strategy.on_bar(ctx_for(k)))
            out: list[Decision] = []
            for intent in made:
                if intent.symbol not in symbols:
                    raise ValueError(f"intent for {intent.symbol!r}, which is not in the universe")
                intents.append((t, intent))
                out.append(
                    Decision(
                        symbols.index(intent.symbol),
                        intent.target_weight,
                        intent.order_type,
                        intent.limit_price,
                        intent.stop_price,
                        intent.stop_loss,
                        intent.take_profit,
                    )
                )
            return out

        result = self._simulate(frames, allocation, decide, pos_ref=pos_ref)
        result.intents = intents
        return result

    # ------------------------------------------------------------------ the simulation loop
    def _simulate(
        self,
        frames: dict[str, pd.DataFrame],
        allocation: Mapping[str, float] | None,
        decide: Callable[[int, float, list[float]], list[Decision]],
        *,
        pos_ref: dict[str, Any] | None = None,
    ) -> BacktestResult:
        cfg, cm = self.config, self.costs
        symbols = list(frames)
        K = len(symbols)
        index = pd.DatetimeIndex(next(iter(frames.values())).index)
        T = len(index)
        if T == 0:
            raise ValueError("no bars")
        alloc = [float((allocation or {}).get(s, 1.0 / K if allocation is None else 0.0)) for s in symbols]
        cols = [frame_columns(f) for f in frames.values()]
        o = [c["open"].tolist() for c in cols]
        h = [c["high"].tolist() for c in cols]
        lo = [c["low"].tolist() for c in cols]
        cl = [c["close"].tolist() for c in cols]
        idle = [untraded(c).tolist() for c in cols]  # nothing traded: an order waits (R3r8-02)
        sigma, adv = [], []
        for c in cols:  # known at each bar's close; a fill at t uses t-1's values
            s_k, a_k = impact_inputs(c["close"], c["volume"], cm.impact_window)
            sigma.append(s_k)
            adv.append(a_k)
        days = ((index - index[0]) / pd.Timedelta(days=1)).to_numpy(dtype=float).tolist()  # any unit, any date

        cash = cfg.initial_cash
        qty = [0.0] * K
        target = [0.0] * K
        pending: list[tuple[Decision, float, float] | None] = [None] * K  # (decision, desired qty, previous target)
        protect: list[Levels | None] = [None] * K
        open_trade: list[Trade | None] = [None] * K
        trades: list[Trade] = []
        fills: list[Fill] = []
        tot = {"commission": 0.0, "spread": 0.0, "impact": 0.0, "borrow": 0.0, "funding": 0.0}
        flows = 0.0
        equity_arr, cash_arr = np.empty(T), np.empty(T)
        weights, positions = np.zeros((T, K)), np.zeros((T, K))

        def book(k: int, t: int, leg: float, price: float, commission: float) -> None:
            nonlocal cash, flows
            cf = -leg * price - commission
            cash += cf
            flows += cf
            tr = open_trade[k]
            if tr is None:
                tr = Trade(symbols[k], 1 if leg > 0 else -1, t, index[t])
                open_trade[k] = tr
            tr.pnl += cf
            tr.commission += commission
            tr.fills += 1
            after = qty[k] + leg
            if abs(after) <= 1e-12 * max(1.0, abs(qty[k])):
                after = 0.0
            qty[k] = after
            tr.max_qty = max(tr.max_qty, abs(after))
            if after == 0.0:
                tr.exit_t, tr.exit_ts = t, index[t]
                trades.append(tr)
                open_trade[k] = None

        def execute(k: int, t: int, delta: float, ref: float, reason: str, asked: float = 0.0) -> None:
            if delta == 0.0:
                return
            side = 1 if delta > 0 else -1
            s, a = (sigma[k][t - 1], adv[k][t - 1]) if t >= 1 else (math.nan, math.nan)
            price, spread_cost, impact_cost = cm.fill_price(side, ref, abs(delta), s, a)
            commission = cm.commission(abs(delta), abs(delta) * price)
            tot["commission"] += commission
            tot["spread"] += spread_cost
            tot["impact"] += impact_cost
            old = qty[k]
            if old != 0.0 and (old > 0) != (old + delta > 0) and old + delta != 0.0:  # a flip: close, then open
                first = commission * abs(old) / abs(delta)
                book(k, t, -old, price, first)
                book(k, t, delta + old, price, commission - first)
            else:
                book(k, t, delta, price, commission)
            fills.append(
                Fill(t, index[t], symbols[k], delta, price, ref, commission, spread_cost, impact_cost, reason, asked)
            )

        for t in range(T):
            # (1) carry since the previous bar
            if t > 0:
                dt = days[t] - days[t - 1]
                for k in range(K):
                    q = qty[k]
                    if q != 0.0:
                        borrow, funding = cm.carry(q, cl[k][t - 1], dt)
                        if borrow or funding:
                            cash -= borrow + funding
                            flows -= borrow + funding
                            tot["borrow"] += borrow
                            tot["funding"] += funding
                            tr = open_trade[k]
                            if tr is not None:
                                tr.pnl -= borrow + funding
                                tr.carry += borrow + funding
            # (2) protective exits gapped through at the open
            for k in range(K):
                p = protect[k]
                if p is not None and qty[k] != 0.0 and not idle[k][t]:
                    hit = gap_exit(qty[k], o[k][t], p[0], p[1])
                    if hit is not None:
                        execute(k, t, -qty[k], hit[0], hit[1])
                        protect[k], pending[k], target[k] = None, None, 0.0
            # (3) orders decided at the previous close
            whole_bar = [True] * K  # the position had all of the bar after it: its levels are checked in (4)
            for k in range(K):
                spec = pending[k]
                if spec is None or idle[k][t]:
                    continue
                pending[k] = None
                d, desired, prev_target = spec
                delta = desired - qty[k]
                if delta == 0.0:
                    continue
                ref = entry_reference(d.order_type, 1 if delta > 0 else -1, o[k][t], h[k][t], lo[k][t], d.limit, d.stop)
                if ref is None:  # a limit or stop that did not trade: it expires, the target reverts
                    target[k] = prev_target
                    continue
                before, inside, held = qty[k], ref != o[k][t], protect[k] or (None, None)
                if inside and before != 0.0:
                    adds = (delta > 0) == (before > 0)
                    hit = exit_before(before, adds, ref, o[k][t], h[k][t], lo[k][t], *held)
                    if hit is not None:  # the bracket closed the position first, which cancels the order
                        execute(k, t, -before, hit[0], hit[1])
                        protect[k], target[k] = None, 0.0
                        continue
                execute(k, t, delta, ref, "signal", d.target)
                after = qty[k]
                opened = before == 0.0 or (before > 0) != (after > 0)
                if after == 0.0 or opened:
                    protect[k] = None  # flat or flipped: the old position's levels go with it
                if after != 0.0 and (d.stop_loss is not None or d.take_profit is not None):
                    protect[k] = (d.stop_loss, d.take_profit)
                    through = gap_exit(after, ref, d.stop_loss, d.take_profit)  # already through at the fill
                    if through is not None:
                        execute(k, t, -after, ref, through[1])
                        protect[k], target[k] = None, 0.0
                levels = protect[k]
                if inside:  # part of the bar came before the fill
                    whole_bar[k] = False
                    if qty[k] != 0.0 and levels is not None:
                        kept = None if opened else held
                        hit = exit_after(qty[k], kept, ref, o[k][t], h[k][t], lo[k][t], cl[k][t], *levels)
                        if hit is not None:
                            execute(k, t, -qty[k], hit[0], hit[1])
                            protect[k], target[k] = None, 0.0
            # (4) protective exits inside the bar's range
            for k in range(K):
                p = protect[k]
                if p is not None and qty[k] != 0.0 and whole_bar[k] and not idle[k][t]:
                    hit = intrabar_exit(qty[k], o[k][t], h[k][t], lo[k][t], p[0], p[1])
                    if hit is not None:
                        execute(k, t, -qty[k], hit[0], hit[1])
                        protect[k], target[k] = None, 0.0
            # last bar: liquidate at the close
            if t == T - 1 and cfg.liquidate_at_end:
                for k in range(K):
                    if qty[k] != 0.0:
                        execute(k, t, -qty[k], cl[k][t], "liquidation")
                        protect[k] = None
            # (5) mark to market
            marks = [qty[k] * cl[k][t] for k in range(K)]
            equity = cash + sum(marks)
            equity_arr[t], cash_arr[t] = equity, cash
            for k in range(K):
                positions[t, k] = qty[k]
                weights[t, k] = marks[k] / equity if equity > 0 else 0.0
            if pos_ref is not None:
                pos_ref["weights"] = [weights[t, k] / alloc[k] if alloc[k] else 0.0 for k in range(K)]
            # (6) decisions for the next bar
            if t == T - 1:
                break
            # what an order that does not fill reverts to, however many intents came: not to one that still waits
            standing = [target[k] if (waits := pending[k]) is None else waits[2] for k in range(K)]
            for d in decide(t, equity, list(target)):
                k = d.k
                cap = cfg.max_gross * alloc[k]
                w = max(-cap, min(cap, d.target * alloc[k]))
                if not cfg.allow_short and w < 0:
                    w = 0.0
                desired = w * equity / cl[k][t] if equity > 0 else 0.0
                pending[k] = (d, desired, standing[k])
                target[k] = d.target

        last, largest = [c[-1] for c in cl], float(np.abs(equity_arr).max())
        self._check_accounting(cash, equity_arr[-1], flows, trades, open_trade, qty, last, largest)
        ppy = periods_per_year(index, cfg.calendar)
        return BacktestResult(
            index, symbols, equity_arr, cash_arr, weights, positions, trades, fills, tot, ppy, cfg.initial_cash, cm
        )

    def _check_accounting(
        self,
        cash: float,
        equity: float,
        flows: float,
        trades: list[Trade],
        open_trade: list[Trade | None],
        qty: list[float],
        last_close: list[float],
        largest: float = 0.0,
    ) -> None:
        tol = ACCOUNTING_TOL * max(1.0, self.config.initial_cash, largest)
        trade_flows = math.fsum([t.pnl for t in trades] + [t.pnl for t in open_trade if t is not None])
        marks = math.fsum(q * c for q, c in zip(qty, last_close, strict=True))
        d_cash, d_equity = cash - self.config.initial_cash, equity - self.config.initial_cash
        if abs(trade_flows - d_cash) > tol or abs(flows - d_cash) > tol:
            raise AccountingError(f"trade cash flows {trade_flows:.6f} != change in cash {d_cash:.6f}")
        if abs(trade_flows + marks - d_equity) > tol:
            raise AccountingError(f"trade P&L plus marks {trade_flows + marks:.6f} != change in equity {d_equity:.6f}")
