"""Immutable inputs to the risk engine: what the book holds, what the market shows, and what the engine has
already seen. All plain data, so an evaluation is a pure function of its arguments.

Money is ``Decimal`` (prices, quantities, cash); ratios, volatilities and volumes are floats.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from quantradar.core.types import AssetClass, Origin, Side

SLACK = timedelta(minutes=5)  # processes read their clocks a moment apart: an entry just ahead of ``now`` counts


def _frozen(mapping: Mapping[Any, Any] | None) -> Mapping[Any, Any]:
    return MappingProxyType(dict(mapping or {}))


def within(now: datetime, at: datetime, window: timedelta) -> bool:
    """Is ``at`` in the ``window`` before ``now``? (Not when it lies well ahead: a replay of older bars on the same
    store does not see the future it left there.)"""
    return -SLACK <= now - at < window


def session_day(now: datetime) -> date:
    """The day that day-long limits run on: UTC's, whatever zone ``now`` is given in."""
    return now.astimezone(UTC).date()


@dataclass(frozen=True)
class Position:
    symbol: str
    quantity: Decimal  # signed: negative is short
    price: Decimal  # mark
    asset_class: AssetClass = AssetClass.EQUITY
    sector: str | None = None
    marked_at: datetime | None = None  # when ``price`` was quoted (None: at the snapshot's time)

    @property
    def notional(self) -> Decimal:
        return self.quantity * self.price


@dataclass(frozen=True)
class Working:
    """Orders for one symbol that are on their way: approved or sent, and not filled yet (remaining quantities).

    Limits hold for the position these can still lead to, not for the one held now: otherwise orders sent one
    after the other each pass a limit that they break together. A market order that the broker has will fill, so it
    counts for what it adds and for what it takes away (``sure_...``). A limit or stop order may never fill, and a
    market order that nobody has confirmed may never have arrived (R4r1-06): each counts only for what it can add,
    on either side."""

    asset_class: AssetClass = AssetClass.EQUITY
    price: Decimal = Decimal(0)  # the last order's reference price, to value a symbol that is not held yet
    buys: Decimal = Decimal(0)
    sells: Decimal = Decimal(0)
    sure_buys: Decimal = Decimal(0)  # the part of ``buys`` that will fill
    sure_sells: Decimal = Decimal(0)

    def plus(self, side: Side, quantity: Decimal, *, sure: bool, price: Decimal) -> Working:
        name = "buys" if side is Side.BUY else "sells"
        out = replace(self, price=price, **{name: getattr(self, name) + quantity})
        if sure:
            out = replace(out, **{f"sure_{name}": getattr(out, f"sure_{name}") + quantity})
        return out

    @property
    def unsure(self) -> bool:
        """Does any of them perhaps never fill?"""
        return self.buys != self.sure_buys or self.sells != self.sure_sells


@dataclass(frozen=True)
class PortfolioSnapshot:
    as_of: datetime
    equity: Decimal
    cash: Decimal
    start_of_day_equity: Decimal
    high_water_mark: Decimal
    positions: Mapping[str, Position] = field(default_factory=dict)
    fills: int = 0  # the last fill in ``positions``: its row in the order store (``OrderBook.last_fill``)
    # the service fills these two in from the order store, whatever the caller gave
    working: Mapping[str, Working] = field(default_factory=dict)
    last_fill: int = 0  # the last one booked: a fill after ``fills`` is in neither ``positions`` nor ``working``
    priced: bool = True  # False: ``equity`` lacks a position that nobody has a price for, so no loss is judged by it

    def __post_init__(self) -> None:
        object.__setattr__(self, "positions", _frozen(self.positions))
        object.__setattr__(self, "working", _frozen(self.working))

    def quantity(self, symbol: str) -> Decimal:
        p = self.positions.get(symbol)
        return p.quantity if p is not None else Decimal(0)

    def reach(self, symbol: str) -> tuple[Decimal, Decimal]:
        """The lowest and the highest position the working orders can still lead to."""
        held, w = self.quantity(symbol), self.working.get(symbol, Working())
        return held - w.sells + w.sure_buys, held + w.buys - w.sure_sells


@dataclass(frozen=True)
class Quote:
    last: Decimal
    ts: datetime
    bid: Decimal | None = None
    ask: Decimal | None = None

    @property
    def reference(self) -> Decimal:
        """Mid when both sides are known, else the last trade."""
        if self.bid is not None and self.ask is not None and self.bid > 0 and self.ask >= self.bid:
            return (self.bid + self.ask) / 2
        return self.last


@dataclass(frozen=True)
class MarketSnapshot:
    """Quotes plus the context rules and approval bundles need. ``session_open`` lists equity symbols whose
    market is open now (crypto trades around the clock); ``radar`` holds plain summaries of the latest radar
    signals per symbol, prepared by the caller (the risk engine never reads the radar itself)."""

    as_of: datetime
    quotes: Mapping[str, Quote] = field(default_factory=dict)
    atr: Mapping[str, float] = field(default_factory=dict)  # in price units
    adv: Mapping[str, float] = field(default_factory=dict)  # 20-day average daily volume, in units
    daily_returns: Mapping[str, tuple[float, ...]] = field(default_factory=dict)  # for the 1-day VaR
    session_open: Mapping[str, bool] = field(default_factory=dict)
    sectors: Mapping[str, str] = field(default_factory=dict)
    regime: Mapping[str, str] = field(default_factory=dict)
    radar: Mapping[str, tuple[Mapping[str, Any], ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("quotes", "atr", "adv", "daily_returns", "session_open", "sectors", "regime", "radar"):
            object.__setattr__(self, name, _frozen(getattr(self, name)))


@dataclass(frozen=True)
class Attempt:
    at: datetime
    origin: Origin
    intent_id: str
    intent_hash: str
    who: str = ""  # whose orders it counts with (``who``)
    out: bool = False  # it only made a position smaller


@dataclass(frozen=True)
class RiskHistory:
    """What earlier evaluations leave behind for later ones (rate limits, lockouts, duplicates, the session's
    reduce-only flag). Immutable: ``RiskEngine.evaluate`` returns the next history. Rejects and lockouts are kept for
    each strategy by itself (``who``), and for all agents together: one could call itself another."""

    attempts: tuple[Attempt, ...] = ()
    consecutive_rejects: Mapping[str, int] = field(default_factory=dict)
    lockout_until: Mapping[str, datetime] = field(default_factory=dict)
    reduce_only_session: date | None = None  # the daily loss limit tripped in this session

    def __post_init__(self) -> None:
        object.__setattr__(self, "consecutive_rejects", _frozen(self.consecutive_rejects))
        object.__setattr__(self, "lockout_until", _frozen(self.lockout_until))

    def since(self, now: datetime, window: timedelta, whose: str | None = None) -> list[Attempt]:
        return [a for a in self.attempts if within(now, a.at, window) and (whose is None or a.who == whose)]

    def locked_out(self, who: str, now: datetime) -> datetime | None:
        """Until when ``who`` is locked out, if it is."""
        until = self.lockout_until.get(who)
        return until if until is not None and now < until else None

    def pruned(self, now: datetime, keep: timedelta) -> RiskHistory:
        return replace(self, attempts=tuple(a for a in self.attempts if now - a.at < keep))


def who(origin: Origin, strategy_id: str) -> str:
    """Whose rejects count together."""
    return f"strategy:{strategy_id}" if origin is Origin.STRATEGY else origin.value
