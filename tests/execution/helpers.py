"""Builders for execution-plane tests: snapshots, intents, limits and a wired runtime in a temp directory."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from quantradar.core.config import RiskLimitsSettings, Settings
from quantradar.core.events import StrategyIntentEvent
from quantradar.core.types import AssetClass, ExecutionMode, OrderStatus, OrderType, Origin, Side
from quantradar.execution.brokers.base import Balance, BrokerUpdate, OrderRef
from quantradar.execution.risk import MarketSnapshot, PortfolioSnapshot, Position, Quote, RiskEngine, Working
from quantradar.execution.runtime import ExecutionRuntime, build_runtime
from quantradar.quant.audit.certify import Certified
from quantradar.quant.audit.trials import DEFAULT_FILE, params_hash

NOW = datetime(2026, 3, 2, 15, 0, tzinfo=UTC)  # a Monday, 10:00 in New York
D = Decimal
PARAMS: dict[str, object] = {"lookback": 20}  # what the test strategy trades with
PARAMS_HASH = params_hash(PARAMS)
EVERY_FILL = 10**9  # more than any test books

# limits that approve the orders a test does not mean to stop
PERMISSIVE = {
    "max_order_notional_pct": 10.0,
    "max_position_weight": 10.0,
    "max_gross_exposure": 100.0,
    "max_net_exposure": 100.0,
    "max_sector_weight": 10.0,
    "max_crypto_weight": 10.0,
    "max_open_positions": 1000,
    "daily_loss_limit_pct": 0.99,
    "rolling_drawdown_pct": 0.99,
    "strategy_orders_per_min": 10_000,
    "market_order_max_notional_pct": 10.0,
    "max_adv_participation": 1.0,
    "allow_shorting": True,
}


def limits(**kw: Any) -> RiskLimitsSettings:
    return RiskLimitsSettings(**kw)


def engine(**kw: Any) -> RiskEngine:
    confirm = kw.pop("confirm_required", False)
    return RiskEngine(limits(**kw), confirm_required=confirm)


def portfolio(
    equity: float = 100_000,
    positions: dict[str, tuple[float, float]] | None = None,
    *,
    sod: float | None = None,
    hwm: float | None = None,
    crypto: tuple[str, ...] = (),
    sectors: dict[str, str] | None = None,
    as_of: datetime = NOW,
    working: dict[str, Working] | None = None,
    fills: int = EVERY_FILL,
) -> PortfolioSnapshot:
    """``fills``: the last fill in it, all of them unless a test says otherwise."""
    pos = {
        s: Position(
            s, D(str(q)), D(str(p)), AssetClass.CRYPTO if s in crypto else AssetClass.EQUITY, (sectors or {}).get(s)
        )
        for s, (q, p) in (positions or {}).items()
    }
    eq = D(str(equity))
    start, high = D(str(sod if sod is not None else equity)), D(str(hwm if hwm is not None else equity))
    return PortfolioSnapshot(as_of, eq, eq, start, high, pos, fills, working or {})


def market(
    prices: dict[str, float] | None = None,
    *,
    age_s: float = 0.0,
    atr: float = 2.0,
    adv: float = 1_000_000.0,
    open_: bool = True,
    now: datetime = NOW,
    **kw: Any,
) -> MarketSnapshot:
    prices = prices or {"AAPL": 100.0}
    quotes = {s: Quote(last=D(str(p)), ts=now - timedelta(seconds=age_s)) for s, p in prices.items()}
    return MarketSnapshot(
        now,
        quotes=quotes,
        atr={s: atr for s in prices},
        adv={s: adv for s in prices},
        session_open={s: open_ for s in prices},
        **kw,
    )


def intent(
    symbol: str = "AAPL",
    side: Side = Side.BUY,
    quantity: float | None = 10,
    *,
    origin: Origin = Origin.STRATEGY,
    mode: ExecutionMode = ExecutionMode.SHADOW,
    order_type: OrderType = OrderType.MARKET,
    limit_price: float | None = None,
    asset_class: AssetClass = AssetClass.EQUITY,
    **kw: Any,
) -> StrategyIntentEvent:
    return StrategyIntentEvent(
        ts_event=NOW,
        source="test",
        strategy_id=kw.pop("strategy_id", "momentum"),
        strategy_version=kw.pop("strategy_version", "1+test"),
        strategy_params_hash=kw.pop("strategy_params_hash", PARAMS_HASH),
        origin=origin,
        mode=mode,
        symbol=symbol,
        asset_class=asset_class,
        side=side,
        quantity=None if quantity is None else D(str(quantity)),
        order_type=order_type,
        limit_price=None if limit_price is None else D(str(limit_price)),
        **kw,
    )


def settings(mode: ExecutionMode = ExecutionMode.SHADOW, data_dir: Path | None = None, **execution: Any) -> Settings:
    risk = execution.pop("risk", {})
    return Settings(
        data_dir=data_dir or Path("data"),
        execution={"mode": mode, "risk": risk, **execution},
    )


def runtime(
    tmp_path: Path, *, mode: ExecutionMode = ExecutionMode.SHADOW, risk: dict[str, Any] | None = None, **kw: Any
) -> ExecutionRuntime:
    execution = kw.pop("execution", {})
    s = settings(mode, tmp_path, risk=risk if risk is not None else dict(PERMISSIVE), **execution)
    return build_runtime(s, data_dir=tmp_path, **kw)


# ---------------------------------------------------------------------- fakes for paper and live routes
class FakeBroker:
    """A broker adapter that never leaves the process: it records what it is sent and reports what the test
    says, cumulatively like Alpaca and ccxt. ``submit_error``, ``cancel_error`` and ``ask_error`` make those calls
    fail; with ``lost_answer`` the order gets through before the submit fails. With ``fills_at_once``, market orders
    trade as they arrive, at 100, and the account holds the result."""

    def __init__(self, name: str = "alpaca", *, live: bool = False, fills_at_once: bool = False) -> None:
        self.name = self.venue = name
        self.live = live
        self.number = "PA-1"  # the account's
        self.fills_at_once = fills_at_once
        self.symbols: dict[str, str] = {}
        self.submitted: list[Any] = []
        self.cancelled: list[str] = []
        self.asked: list[Any] = []
        self.submit_error: Exception | None = None
        self.cancel_error: Exception | None = None
        self.ask_error: Exception | None = None
        self.lost_answer = False
        self.on_submit: Any = None  # called while an order is being sent
        self.after_cancel: OrderStatus = OrderStatus.CANCELED  # what a cancel is answered with
        self.state: dict[str, tuple[OrderStatus, Decimal, Decimal | None]] = {}  # cid -> (status, cum, avg)
        self.held: dict[str, Decimal] = {}  # what the account holds
        self.worth = Balance(Decimal(100_000), Decimal(100_000), Decimal(100_000))

    def account(self) -> str:
        return self.number

    def _update(self, cid: str, fees: Decimal | None = None) -> BrokerUpdate:
        status, cum, avg = self.state[cid]
        return BrokerUpdate(cid, "b-" + cid, status, cum, avg, fees_total=fees, symbol=self.symbols.get(cid, ""))

    def submit(self, order: Any) -> BrokerUpdate:
        self.submitted.append(order)
        self.symbols[order.client_order_id] = order.symbol
        if self.submit_error is None or self.lost_answer:
            self.state[order.client_order_id] = (OrderStatus.ACCEPTED, Decimal(0), None)
            if self.fills_at_once and order.order_type is OrderType.MARKET:
                self.state[order.client_order_id] = (OrderStatus.FILLED, order.quantity, Decimal(100))
                signed = order.quantity if order.side is Side.BUY else -order.quantity
                self.held[order.symbol] = self.held.get(order.symbol, Decimal(0)) + signed
        if self.on_submit is not None:
            self.on_submit()
        if self.submit_error is not None:
            raise self.submit_error
        return self._update(order.client_order_id)

    def report(self, cid: str, status: Any, cum: float, avg: float | None, fees: float | None = None) -> BrokerUpdate:
        self.state[cid] = (status, Decimal(str(cum)), None if avg is None else Decimal(str(avg)))
        return self._update(cid, None if fees is None else Decimal(str(fees)))

    def cancel(self, ref: OrderRef) -> BrokerUpdate | None:
        if self.cancel_error is not None:
            raise self.cancel_error
        self.cancelled.append(ref.client_order_id)
        if ref.client_order_id not in self.state:
            return None
        _status, cum, avg = self.state[ref.client_order_id]
        self.state[ref.client_order_id] = (self.after_cancel, cum, avg)
        return self._update(ref.client_order_id)

    def refresh(self, ref: OrderRef) -> BrokerUpdate | None:
        self.asked.append(ref)
        if self.ask_error is not None:
            raise self.ask_error
        return self._update(ref.client_order_id) if ref.client_order_id in self.state else None

    def open_orders(self) -> list[BrokerUpdate]:
        if self.ask_error is not None:
            raise self.ask_error
        live = (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.SUBMITTED)
        return [self._update(c) for c, (s, _, _) in self.state.items() if s in live]

    def positions(self) -> dict[str, Decimal]:
        if self.ask_error is not None:
            raise self.ask_error
        return {s: q for s, q in self.held.items() if q != 0}

    def balance(self) -> Balance:
        if self.ask_error is not None:
            raise self.ask_error
        return self.worth


def certified(data_dir: Path, **kw: Any) -> Certified:
    """A certification LIVE accepts for the default order; keywords change what it says."""
    says: dict[str, Any] = {
        "verdict": "PASS",
        "asset_class": "equity",
        "symbols": ("AAPL",),
        "dataset": "vendor:daily",
        "last_bar": NOW - timedelta(days=3),
        "trial_registry": str(data_dir.resolve() / DEFAULT_FILE),
        "created_at": NOW.isoformat(),
    }
    return Certified(**{**says, **kw})


class FakeCertifications:
    """``Certifications`` for the gate: one per (strategy id, version, parameters, asset class)."""

    def __init__(self, *made: Certified, strategy_id: str = "momentum", version: str = "1+test") -> None:
        self.made = {(strategy_id, version, PARAMS_HASH, c.asset_class): c for c in made}
        self.asked: list[tuple[str, str, str, str | None]] = []

    def by_hash(
        self, strategy_id: str, version: str, params_hash: str, *, asset_class: str | None = None
    ) -> Certified | None:
        self.asked.append((strategy_id, version, params_hash, asset_class))
        return self.made.get((strategy_id, version, params_hash, str(asset_class)))


LIVE_ENV = {
    "ALPACA_LIVE_API_KEY": "live-key-placeholder",
    "ALPACA_LIVE_SECRET_KEY": "live-secret-placeholder",
    "ALPACA_PAPER_API_KEY": "paper-key-placeholder",
    "ALPACA_PAPER_SECRET_KEY": "paper-secret-placeholder",
}


def live_settings(monkeypatch: Any, data_dir: Path, **execution: Any) -> Settings:
    """Settings in LIVE mode, built with the process opt-in present only while they are validated (the gate
    re-checks the opt-in on its own injected environment, which is what the tests vary)."""
    from quantradar.core.config import LIVE_OPT_IN_VAR

    monkeypatch.setenv(LIVE_OPT_IN_VAR, "true")
    try:
        risk = execution.pop("risk", dict(PERMISSIVE))
        return Settings(
            data_dir=data_dir,
            execution={"mode": ExecutionMode.LIVE, "risk": risk, "live_account_id": "ACC-1", **execution},
        )
    finally:
        monkeypatch.delenv(LIVE_OPT_IN_VAR)
