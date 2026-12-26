"""The pre-trade rules (SPEC 4.4, "Default risk rules"). Each is a small pure function returning a
``RuleResult``; a hard rule that fails rejects the order, a soft one requires a human's confirmation.

Every rule reads only its arguments. Ratios are of equity at the snapshot; a position's notional uses its
mark, the traded symbol's the order's reference price. Exposure is what the book can still become: positions, plus
orders on their way (``snapshots.Working``), plus this order.

An order that only brings a position closer to flat, whatever the orders on their way do (``Sizing.reduces``), is a
way out, and no limit may close it: the exposure rules, the caps on one order, its share of the volume, the duplicate
and lockout rules, the drawdown breaker and the prices of everything else let it pass (R4r1-21, R4r2-09, R4r2-10). Past
flat it is an order like any other.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal

from quantradar.core.config import RiskLimitsSettings
from quantradar.core.events import RuleResult, StrategyIntentEvent
from quantradar.core.types import AssetClass, ExecutionMode, OrderType, Origin, Side
from quantradar.execution.risk.snapshots import (
    SLACK,
    MarketSnapshot,
    PortfolioSnapshot,
    RiskHistory,
    Working,
    session_day,
    who,
)
from quantradar.execution.symbols import canonical, known_as

QTY_STEP = Decimal("0.000001")  # sizing precision; brokers round further to their own lot sizes
SHOWN_TOLERANCE = Decimal("0.05")
DAY = timedelta(days=1)
MINUTE = timedelta(minutes=1)
CLOSED_MARK_AGE = timedelta(days=5)  # the last price of a share whose market is closed: a long weekend ago
ASKING = frozenset({"lockout", "rate_per_min", "rate_per_day", "duplicate"})  # how often one asks, not what for


def hard(
    rule: str, passed: bool, value: float | None = None, limit: float | None = None, message: str = ""
) -> RuleResult:
    return RuleResult(rule=rule, passed=passed, hard=True, value=value, limit=limit, message=message)


def soft(
    rule: str, passed: bool, value: float | None = None, limit: float | None = None, message: str = ""
) -> RuleResult:
    return RuleResult(rule=rule, passed=passed, hard=False, value=value, limit=limit, message=message)


# ---------------------------------------------------------------------- sizing
@dataclass(frozen=True)
class Sizing:
    side: Side
    quantity: Decimal  # the order, > 0
    price: Decimal  # reference: the limit or stop price, else the quote
    current: Decimal  # position before
    resulting: Decimal  # position after a full fill of this order alone
    low: Decimal  # the lowest and the highest position this order and those on their way can lead to
    high: Decimal

    @property
    def notional(self) -> Decimal:
        return self.quantity * self.price

    @property
    def worst(self) -> Decimal:
        """The larger of the two, long or short."""
        return self.high if abs(self.high) >= abs(self.low) else self.low

    @property
    def reduces(self) -> bool:
        """Only brings the position closer to flat, even if every order on its way fills (never flips or adds)."""
        if self.current > 0:
            return self.side is Side.SELL and self.low >= 0
        if self.current < 0:
            return self.side is Side.BUY and self.high <= 0
        return False


def size(intent: StrategyIntentEvent, portfolio: PortfolioSnapshot, market: MarketSnapshot) -> Sizing | str:
    """The order an intent asks for, or why it cannot be sized."""
    quote = market.quotes.get(intent.symbol)
    if intent.order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT) and intent.limit_price is not None:
        price = intent.limit_price
    elif intent.order_type is OrderType.STOP and intent.stop_price is not None:
        price = intent.stop_price
    elif quote is not None and quote.reference > 0:
        price = quote.reference
    else:
        return "no quote to price the order"
    current = portfolio.quantity(intent.symbol)
    if intent.quantity is not None:
        qty = intent.quantity  # as asked: brokers round to their own lot sizes (a replay matches the backtester)
        side = intent.side
    else:
        assert intent.target_weight is not None  # the event validates exactly one of the two
        if portfolio.equity <= 0:
            return "equity is not positive"
        w = portfolio.working.get(intent.symbol, Working())
        if w.unsure:  # what the position will be is not known, so neither is what is missing (R4r1-19)
            return "orders on their way for it may or may not fill: cancel them, or give a quantity"
        desired = (intent.target_weight * portfolio.equity / price).quantize(QTY_STEP, rounding=ROUND_DOWN)
        delta = desired - (current + w.sure_buys - w.sure_sells)  # orders on their way already do part of it
        side = Side.BUY if delta > 0 else Side.SELL
        qty = abs(delta)
        if qty == 0:
            return "the position is already at the target"
        if side is not intent.side:
            return f"the intent says {intent.side.value} but reaching its target weight needs a {side.value}"
    if qty <= 0:
        return "the order quantity rounds to zero"
    return _sized(
        side, qty, price, current, portfolio.reach(intent.symbol), market=intent.order_type is OrderType.MARKET
    )


def _sized(
    side: Side, qty: Decimal, price: Decimal, current: Decimal, reach: tuple[Decimal, Decimal], *, market: bool
) -> Sizing:
    low, high = reach
    if side is Side.BUY:
        return Sizing(side, qty, price, current, current + qty, low + qty if market else low, high + qty)
    return Sizing(side, qty, price, current, current - qty, low - qty, high - qty if market else high)


def intent_hash(intent: StrategyIntentEvent) -> str:
    """What makes two intents the same order (ids and timestamps aside)."""
    fields = {
        "strategy": intent.strategy_id,
        "origin": intent.origin.value,
        "symbol": intent.symbol,
        "side": intent.side.value,
        "quantity": str(intent.quantity),
        "target_weight": str(intent.target_weight),
        "type": intent.order_type.value,
        "limit": str(intent.limit_price),
        "stop": str(intent.stop_price),
    }
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()[:24]


# ---------------------------------------------------------------------- exposure after the order
def reachable(symbol: str, sizing: Sizing | None, portfolio: PortfolioSnapshot) -> dict[str, tuple[Decimal, Decimal]]:
    """Per symbol, the lowest and highest notional the book can still reach: positions, orders on their way and,
    for ``symbol``, this order (``sizing``; None: the book before it)."""
    out = {}
    for sym in {*portfolio.positions, *portfolio.working, symbol}:
        if sym == symbol and sizing is not None:
            low, high, price = sizing.low, sizing.high, sizing.price
        else:
            low, high = portfolio.reach(sym)
            held = portfolio.positions.get(sym)
            price = held.price if held is not None else portfolio.working.get(sym, Working()).price
        if low != 0 or high != 0:
            out[sym] = (low * price, high * price)
    return out


def _ratio(x: Decimal, equity: Decimal) -> float:
    return float(x / equity) if equity > 0 else float("inf")


def _gross(reach: tuple[Decimal, Decimal]) -> Decimal:
    return max(abs(reach[0]), abs(reach[1]))


def exposure(after: Mapping[str, tuple[Decimal, Decimal]], equity: Decimal) -> dict[str, float]:
    gross = sum((_gross(r) for r in after.values()), Decimal(0))
    low = sum((r[0] for r in after.values()), Decimal(0))
    high = sum((r[1] for r in after.values()), Decimal(0))
    return {"gross": _ratio(gross, equity), "net": _ratio(high if abs(high) >= abs(low) else low, equity)}


# ---------------------------------------------------------------------- the rules
def mode_match(intent: StrategyIntentEvent, mode: ExecutionMode) -> RuleResult:
    ok = intent.mode is mode
    return hard("mode", ok, message="" if ok else f"intent for {intent.mode.value} evaluated in {mode.value}")


def positive_equity(sizing: Sizing | None, portfolio: PortfolioSnapshot) -> RuleResult:
    ok = portfolio.equity > 0 or (sizing is not None and sizing.reduces)
    return hard("equity", ok, float(portfolio.equity), 0.0, "" if ok else "equity is not positive")


def fresh_portfolio(portfolio: PortfolioSnapshot) -> RuleResult:
    """A fill booked since the snapshot was taken is in neither its positions nor the orders on their way. The two are
    compared by which fills they hold: their times are not all from one clock (R4r1-16)."""
    ok = portfolio.fills >= portfolio.last_fill
    message = "" if ok else f"the portfolio (as of {portfolio.as_of.isoformat()}) lacks the fills booked since"
    return hard("fresh_portfolio", ok, portfolio.fills, portfolio.last_fill, message)


def nothing_on_its_way(intent: StrategyIntentEvent, portfolio: PortfolioSnapshot) -> RuleResult:
    """For an order that was worked out from what is held: another one in its symbol, whoever placed it since, would
    make it one too many (R4r3-02)."""
    working = portfolio.working.get(intent.symbol, Working())
    ok = not working.buys and not working.sells
    return hard("nothing_on_its_way", ok, message="" if ok else "another order in it was placed meanwhile")


def fresh_marks(
    sizing: Sizing | None,
    portfolio: PortfolioSnapshot,
    market: MarketSnapshot,
    now: datetime,
    limits: RiskLimitsSettings,
) -> RuleResult:
    """Equity, and with it every limit and both loss rules, is as good as the prices the positions are marked at
    (R4r1-26). A share keeps its last one while its market is closed. A way out is held to no share of equity."""
    old = {}
    for sym, held in portfolio.positions.items():
        if held.marked_at is None:  # marked by whoever took the snapshot, when they took it
            continue
        closed = held.asset_class is not AssetClass.CRYPTO and market.session_open.get(sym) is False
        age = now - held.marked_at
        if not -SLACK <= age <= (CLOSED_MARK_AGE if closed else timedelta(seconds=limits.mark_max_age_s)):
            old[sym] = age.total_seconds()
    if not old:
        return hard("fresh_marks", True)
    names = ", ".join(f"{sym} ({age:.0f} s)" for sym, age in sorted(old.items()))
    message = f"no fresh price for what is held: {names}; is it on the radar's watchlist?"
    leaving = sizing is not None and sizing.reduces
    return hard("fresh_marks", leaving, max(old.values()), limits.mark_max_age_s, message)


def symbol_name(intent: StrategyIntentEvent, quote: str) -> RuleResult:
    """A market has one name, or it would have a limit for each (R4r1-30). The service gives intents theirs."""
    try:
        name = canonical(intent.symbol, intent.asset_class, quote)
    except ValueError as exc:
        return hard("symbol", False, message=str(exc))
    ok = name == intent.symbol
    return hard("symbol", ok, message="" if ok else f"{intent.symbol} is called {name} here")


def symbol_lists(intent: StrategyIntentEvent, limits: RiskLimitsSettings, quote: str) -> RuleResult:
    def listed(names: list[str]) -> bool:
        return intent.symbol in {known_as(n, intent.asset_class, quote) for n in names}

    if listed(limits.symbol_denylist):
        return hard("symbol_lists", False, message=f"{intent.symbol} is on the deny list")
    if limits.symbol_allowlist is not None and not listed(limits.symbol_allowlist):
        return hard("symbol_lists", False, message=f"{intent.symbol} is not on the allow list")
    return hard("symbol_lists", True)


def shorting(sizing: Sizing, limits: RiskLimitsSettings) -> RuleResult:
    ok = sizing.low >= 0 or limits.allow_shorting or sizing.side is Side.BUY
    message = "" if ok else "the order, with those on their way, can leave a short position"
    return hard("shorting", ok, float(sizing.low), 0.0, message)


def session(intent: StrategyIntentEvent, market: MarketSnapshot) -> RuleResult:
    if intent.asset_class is AssetClass.CRYPTO:
        return hard("session", True)
    state = market.session_open.get(intent.symbol)
    msg = "" if state else ("the market is closed" if state is False else "the session state is unknown")
    return hard("session", bool(state), message=msg)


def order_notional(sizing: Sizing, portfolio: PortfolioSnapshot, limits: RiskLimitsSettings) -> RuleResult:
    v = _ratio(sizing.notional, portfolio.equity)
    ok = v <= limits.max_order_notional_pct or sizing.reduces
    return hard("max_order_notional", ok, v, limits.max_order_notional_pct)


def position_weight(sizing: Sizing, portfolio: PortfolioSnapshot, limits: RiskLimitsSettings) -> RuleResult:
    v = _ratio(abs(sizing.worst * sizing.price), portfolio.equity)
    ok = v <= limits.max_position_weight or sizing.reduces
    return hard("max_position_weight", ok, v, limits.max_position_weight)


def gross_net(
    sizing: Sizing, symbol: str, portfolio: PortfolioSnapshot, limits: RiskLimitsSettings
) -> list[RuleResult]:
    e = exposure(reachable(symbol, sizing, portfolio), portfolio.equity)
    return [
        hard(
            "max_gross_exposure",
            e["gross"] <= limits.max_gross_exposure or sizing.reduces,
            e["gross"],
            limits.max_gross_exposure,
        ),
        hard(
            "max_net_exposure",
            abs(e["net"]) <= limits.max_net_exposure or sizing.reduces,
            e["net"],
            limits.max_net_exposure,
        ),
    ]


def _sector_of(sym: str, portfolio: PortfolioSnapshot, sectors: Mapping[str, str]) -> str | None:
    held = portfolio.positions.get(sym)
    return sectors.get(sym) or (held.sector if held is not None else None)


def by_sector(
    after: Mapping[str, tuple[Decimal, Decimal]],
    portfolio: PortfolioSnapshot,
    market: MarketSnapshot,
    limits: RiskLimitsSettings,
) -> dict[str, float]:
    """``sector:<name>``: its share of equity, for every sector that is known."""
    out: dict[str, Decimal] = {}
    for sym, reach in after.items():
        if (sector := _sector_of(sym, portfolio, {**limits.sectors, **market.sectors})) is not None:
            out[f"sector:{sector}"] = out.get(f"sector:{sector}", Decimal(0)) + _gross(reach)
    return {name: _ratio(x, portfolio.equity) for name, x in out.items()}


def sector_and_crypto(
    intent: StrategyIntentEvent,
    sizing: Sizing,
    portfolio: PortfolioSnapshot,
    market: MarketSnapshot,
    limits: RiskLimitsSettings,
) -> list[RuleResult]:
    after = reachable(intent.symbol, sizing, portfolio)
    out = []
    sector = _sector_of(intent.symbol, portfolio, {**limits.sectors, **market.sectors})
    if sector is not None:
        v = by_sector(after, portfolio, market, limits).get(f"sector:{sector}", 0.0)
        out.append(
            hard("sector_cap", v <= limits.max_sector_weight or sizing.reduces, v, limits.max_sector_weight, sector)
        )
    coin = intent.symbol if intent.asset_class is AssetClass.CRYPTO else None
    crypto = [s for s in after if s == coin or _is_coin(s, portfolio)]
    if intent.asset_class is AssetClass.CRYPTO or crypto:
        v = _ratio(sum((_gross(after[s]) for s in crypto), Decimal(0)), portfolio.equity)
        out.append(hard("crypto_cap", v <= limits.max_crypto_weight or sizing.reduces, v, limits.max_crypto_weight))
    return out


def _is_coin(symbol: str, portfolio: PortfolioSnapshot) -> bool:
    known = portfolio.positions.get(symbol) or portfolio.working.get(symbol)
    return known is not None and known.asset_class is AssetClass.CRYPTO


def open_positions(sizing: Sizing, symbol: str, portfolio: PortfolioSnapshot, limits: RiskLimitsSettings) -> RuleResult:
    n = len(reachable(symbol, sizing, portfolio))
    return soft("max_open_positions", n <= limits.max_open_positions or sizing.reduces, n, limits.max_open_positions)


def _lost(since: Decimal, portfolio: PortfolioSnapshot) -> float:
    """What part of an earlier equity is gone (below zero: gained). Not known, so none, without every price."""
    return _ratio(since - portfolio.equity, since) if since > 0 and portfolio.priced else 0.0


def daily_loss(
    sizing: Sizing, portfolio: PortfolioSnapshot, history: RiskHistory, now: datetime, limits: RiskLimitsSettings
) -> RuleResult:
    loss = _lost(portfolio.start_of_day_equity, portfolio)
    tripped = loss >= limits.daily_loss_limit_pct or history.reduce_only_session == session_day(now)
    ok = not tripped or sizing.reduces
    msg = "" if ok else "the daily loss limit tripped: reduce-only for the rest of the session"
    return hard("daily_loss", ok, loss, limits.daily_loss_limit_pct, msg)


def drawdown(sizing: Sizing | None, portfolio: PortfolioSnapshot, limits: RiskLimitsSettings) -> RuleResult:
    """A way out neither trips it nor is stopped by it: after a halt was cleared, positions can be closed. A position
    without a price is no loss, and halts nothing: ``fresh_marks`` refuses the order."""
    dd = _lost(portfolio.high_water_mark, portfolio)
    ok = dd < limits.rolling_drawdown_pct or (sizing is not None and sizing.reduces)
    return hard(
        "drawdown_breaker",
        ok,
        dd,
        limits.rolling_drawdown_pct,
        "" if ok else "drawdown breaker: the kill switch engages",
    )


def rate_and_lockout(
    intent: StrategyIntentEvent,
    sizing: Sizing | None,
    history: RiskHistory,
    now: datetime,
    limits: RiskLimitsSettings,
) -> list[RuleResult]:
    whose = who(intent.origin, intent.strategy_id)
    until = history.locked_out(whose, now)
    ok = until is None or (sizing is not None and sizing.reduces)
    out = [hard("lockout", ok, message="" if ok or until is None else f"locked out until {until.isoformat()}")]
    per_min: Mapping[Origin, int] = {
        Origin.STRATEGY: limits.strategy_orders_per_min,
        Origin.AGENT: limits.agent_orders_per_min,
    }
    if intent.origin in per_min:
        n = len(history.since(now, MINUTE, whose)) + 1
        out.append(hard("rate_per_min", n <= per_min[intent.origin], n, per_min[intent.origin]))
    if intent.origin is Origin.AGENT:
        n = len(history.since(now, DAY, whose)) + 1
        out.append(hard("rate_per_day", n <= limits.agent_orders_per_day, n, limits.agent_orders_per_day))
    return out


def duplicate(
    intent: StrategyIntentEvent,
    sizing: Sizing | None,
    digest: str,
    history: RiskHistory,
    now: datetime,
    limits: RiskLimitsSettings,
    *,
    alone: bool = False,
) -> RuleResult:
    """``alone``: a step's order, worked out from what the account holds. One that closes and then opens the other side
    may ask for the same twice; whoever sends an order by hand twice would go short with the second."""
    window = timedelta(seconds=limits.duplicate_window_s)
    same = [a for a in history.since(now, window) if a.intent_hash == digest and a.intent_id != intent.intent_id]
    same = [a for a in same if not (alone and a.out)]
    ok = not same or (sizing is not None and sizing.reduces)  # closing in equal parts is not a mistake
    return hard("duplicate", ok, len(same), 0, "" if ok else "the same order was seen within the window")


def price_collar(
    intent: StrategyIntentEvent,
    sizing: Sizing,
    portfolio: PortfolioSnapshot,
    market: MarketSnapshot,
    now: datetime,
    limits: RiskLimitsSettings,
) -> list[RuleResult]:
    quote = market.quotes.get(intent.symbol)
    age = (now - quote.ts).total_seconds() if quote is not None else None
    fresh = age is not None and 0 <= age <= limits.quote_max_age_s
    out = [hard("fresh_quote", fresh, age, limits.quote_max_age_s, "" if fresh else "no quote fresher than the limit")]
    if not fresh or quote is None:
        return out
    ref = quote.reference
    if intent.order_type is OrderType.MARKET:
        v = _ratio(sizing.notional, portfolio.equity)
        out.append(
            hard(
                "market_order_notional",
                v <= limits.market_order_max_notional_pct or sizing.reduces,
                v,
                limits.market_order_max_notional_pct,
            )
        )
        return out
    band = max(
        Decimal(str(limits.collar_bps)) / Decimal(10_000) * ref,
        Decimal(str(limits.collar_atr_mult * market.atr.get(intent.symbol, 0.0))),
    )
    for name, price in (("limit", intent.limit_price), ("stop", intent.stop_price)):
        if price is not None:
            off = abs(price - ref)
            ok = off <= band or (name == "stop" and sizing.reduces)  # a protective stop belongs far from the market
            out.append(hard(f"price_collar_{name}", ok, float(off), float(band), f"{name} price vs reference {ref}"))
    return out


def participation(sizing: Sizing, symbol: str, market: MarketSnapshot, limits: RiskLimitsSettings) -> RuleResult:
    adv = market.adv.get(symbol)
    if not adv or adv <= 0:
        message = "average daily volume unknown"
        return soft("participation", sizing.reduces, None, limits.max_adv_participation, message)
    v = float(sizing.quantity) / adv
    ok = v <= limits.max_adv_participation or sizing.reduces
    return soft("participation", ok, v, limits.max_adv_participation)


def as_shown(sizing: Sizing, side: Side, quantity: Decimal, price: Decimal) -> RuleResult:
    """Is it still the order a human approved: the same side, no larger than they saw, and near the price they saw
    (5% aside for both)? No approval can satisfy this rule: whatever changed is shown again (R4r1-01)."""
    ok = (
        sizing.side is side
        and sizing.quantity <= quantity * (1 + SHOWN_TOLERANCE)
        and abs(sizing.price - price) <= price * SHOWN_TOLERANCE
    )
    now, shown = f"{sizing.side.value} {sizing.quantity} at {sizing.price}", f"{side.value} {quantity} at {price}"
    return soft("as_shown", ok, message="" if ok else f"the order is now {now}; the approval was for {shown}")


def in_use(
    portfolio: PortfolioSnapshot, market: MarketSnapshot, limits: RiskLimitsSettings
) -> dict[str, tuple[float, float]]:
    """How much of each standing limit the book takes, as the rules above work it out: with the orders on their way, and
    before any new one. Rule -> (value, limit)."""
    if portfolio.equity <= 0:
        return {}
    after = reachable("", None, portfolio)
    exposed = exposure(after, portfolio.equity)
    largest = max((_gross(r) for r in after.values()), default=Decimal(0))
    coins = sum((_gross(r) for s, r in after.items() if _is_coin(s, portfolio)), Decimal(0))
    out = {
        "max_position_weight": (_ratio(largest, portfolio.equity), limits.max_position_weight),
        "max_gross_exposure": (exposed["gross"], limits.max_gross_exposure),
        "max_net_exposure": (abs(exposed["net"]), limits.max_net_exposure),
        "crypto_cap": (_ratio(coins, portfolio.equity), limits.max_crypto_weight),
        "max_open_positions": (float(len(after)), float(limits.max_open_positions)),
        "daily_loss": (max(0.0, _lost(portfolio.start_of_day_equity, portfolio)), limits.daily_loss_limit_pct),
        "drawdown_breaker": (max(0.0, _lost(portfolio.high_water_mark, portfolio)), limits.rolling_drawdown_pct),
    }
    if sectors := by_sector(after, portfolio, market, limits):
        out["sector_cap"] = (max(sectors.values()), limits.max_sector_weight)
    return out


def agent_origin(intent: StrategyIntentEvent) -> RuleResult:
    ok = intent.origin is not Origin.AGENT
    return soft("agent_origin", ok, message="" if ok else "agent-originated intents always need a human")


def confirm_required(enabled: bool) -> RuleResult:
    return soft(
        "confirm_required", not enabled, message="confirm_required mode: every order needs a human" if enabled else ""
    )
