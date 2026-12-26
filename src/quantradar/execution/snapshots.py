"""Building fresh risk snapshots outside a replay (the CLI's approval path, status reports).

- ``book_portfolio``: positions and cash from the fills in the execution store (Decimal), marked at the
  given quotes (else the last fill price). Start-of-day equity and the high-water mark come from the same fills,
  each time marked at the last prices traded by then, so the daily-loss and drawdown rules hold here too. Moves
  between fills are not in them: a running process that marks its book at every bar knows more.
- ``account_portfolio``: what the accounts say they hold and are worth (PAPER and LIVE). Limits are of the money that
  is there, not of what our fills would have left of an assumed sum (R4r1-26). Its start of day and high-water mark
  are of the equity these same accounts had before (``remember_equity``); money paid in or out moves them like a gain
  or a loss.
- ``seen_portfolio``: those accounts as they were last asked, with the fills booked since, at the prices of now. It is
  what the dashboard shows, whose process has no keys (R5-01).
- ``own_book``: the book of the fills, each position at its own mark, whenever it is asked for: what the kill switch
  flattens where nobody gives it a better one.
- ``radar_market``: quotes from the radar's price observations, for the asset that is meant (a coin and a share can
  have one symbol), with their real timestamps, so a stale quote fails the risk engine's freshness check: an approval
  made while no feed is running is rejected rather than executed on old prices. With them, from the radar's own daily
  bars, the ATR and the returns that a worst-case estimate needs, and its reading of the regime.
- ``us_equity_session_open``: the regular NYSE/Nasdaq session (Monday to Friday, 09:30-16:00 New York).
  Exchange holidays are not known here; a broker refuses those orders anyway.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from quantradar.core.clock import US_EASTERN, Clock
from quantradar.core.types import AssetClass, ExecutionMode
from quantradar.execution.risk import MarketSnapshot, PortfolioSnapshot, Position, Quote
from quantradar.execution.store import ExecutionStore
from quantradar.execution.symbols import known_as
from quantradar.execution.wire import Balance

log = logging.getLogger(__name__)
ZERO = Decimal(0)
DUST = Decimal("1e-9")  # a position this small beside the largest one held in it is round-off: it is flat
LONG_AGO = datetime(1970, 1, 1, tzinfo=UTC)  # when a position was marked that nobody has a price for


def us_equity_session_open(now: datetime) -> bool:
    local = now.astimezone(US_EASTERN)
    return local.weekday() < 5 and time(9, 30) <= local.time() < time(16, 0)


# ---------------------------------------------------------------------- the book that the fills leave
def book_portfolio(
    store: ExecutionStore,
    initial_cash: Decimal,
    now: datetime,
    quotes: Mapping[str, Quote] | None = None,
    *,
    mode: ExecutionMode | None = None,
    quote: str = "USD",
) -> PortfolioSnapshot:
    """The book that the fills recorded in ``mode`` (None: in any) leave."""
    qty: dict[str, Decimal] = {}
    peak: dict[str, Decimal] = {}
    last: dict[str, tuple[Decimal, datetime]] = {}
    cash = initial_cash
    with store.read() as conn:
        rows = conn.execute(
            "SELECT f.rowid, f.symbol, f.side, f.quantity, f.price, f.fees, f.ts, o.asset_class FROM fills f "
            "JOIN orders o ON o.order_id = f.order_id WHERE ? IS NULL OR f.mode = ? ORDER BY f.ts, f.rowid",
            (mode, mode.value) if mode is not None else (None, None),
        ).fetchall()
    classes: dict[str, AssetClass] = {}
    start_of_day = high = initial_cash
    today = now.astimezone(UTC).date()  # the day the risk engine's reduce-only flag lasts
    for r in rows:
        asset_class = AssetClass(r["asset_class"])
        symbol = known_as(r["symbol"], asset_class, quote)
        q, p, fee = Decimal(r["quantity"]), Decimal(r["price"]), Decimal(r["fees"])
        signed = q if r["side"] == "buy" else -q
        now_held = qty.get(symbol, ZERO) + signed
        peak[symbol] = max(peak.get(symbol, Decimal(1)), abs(now_held), q)
        qty[symbol] = ZERO if abs(now_held) <= DUST * peak[symbol] else now_held
        cash -= signed * p + fee
        at = datetime.fromisoformat(r["ts"])
        last[symbol], classes[symbol] = (p, at), asset_class
        then = cash + sum((n * last[sym][0] for sym, n in qty.items()), ZERO)
        high = max(high, then)
        if at.astimezone(UTC).date() < today:
            start_of_day = then
    quotes = quotes or {}
    positions = {}
    for sym, q in qty.items():
        if q != 0:
            price, at = (quotes[sym].reference, quotes[sym].ts) if sym in quotes else last[sym]
            positions[sym] = Position(sym, q, price, classes[sym], marked_at=at)
    equity = cash + sum((p.notional for p in positions.values()), ZERO)
    booked = max((int(r["rowid"]) for r in rows), default=0)
    return PortfolioSnapshot(now, equity, cash, start_of_day, max(high, equity), positions, fills=booked)


def own_book(
    store: ExecutionStore, mode: ExecutionMode, clock: Clock, *, quote: str = "USD"
) -> Callable[[], tuple[PortfolioSnapshot, MarketSnapshot, datetime]]:
    """Positions to close, from the fills alone. Its cash and equity are not to be relied on: closing uses neither."""

    def latest() -> tuple[PortfolioSnapshot, MarketSnapshot, datetime]:
        now = clock.now()
        return book_portfolio(store, ZERO, now, mode=mode, quote=quote), MarketSnapshot(now), now

    return latest


# ---------------------------------------------------------------------- the accounts themselves
@dataclass(frozen=True)
class Account:
    """What one broker says our account there is worth and holds."""

    asset_class: AssetClass
    balance: Balance
    positions: Mapping[str, Decimal]
    name: str = ""  # which account it is: its venue, and its number there


def account_portfolio(
    store: ExecutionStore,
    accounts: Mapping[str, Account],
    fills: int,
    now: datetime,
    quotes: Mapping[str, Quote],
    *,
    mode: ExecutionMode,
) -> PortfolioSnapshot:
    """The accounts added up, and noted (``seen_portfolio``). ``fills``: the last fill booked before they were asked
    (``ExecutionService.last_fill``). A position nobody has a price for is marked at nothing, long ago: the risk
    engine opens nothing on such a book. Where the account does not say what it is worth, that is no loss either: the
    book is not ``priced``."""
    positions: dict[str, Position] = {}
    cash, worth, starts, priced = ZERO, {}, [], True
    for broker, account in accounts.items():
        value = account.balance.cash
        for sym, q in account.positions.items():
            price, at = (quotes[sym].reference, quotes[sym].ts) if sym in quotes else (ZERO, LONG_AGO)
            value += q * price
            positions[sym] = Position(sym, q, price, account.asset_class, marked_at=at)
        if account.balance.equity is not None:
            value = account.balance.equity
        elif any(sym not in quotes for sym in account.positions):
            priced = False
        cash += account.balance.cash
        worth[f"{mode.value} {account.name or broker}"] = value
        starts.append(account.balance.day_start)
    equity = sum(worth.values(), ZERO)
    with store.write() as conn:
        start, high = remember_equity(conn, now, worth) if priced else (equity, equity)
        if starts and all(s is not None for s in starts):
            start = sum((s for s in starts if s is not None), ZERO)
        book = PortfolioSnapshot(now, equity, cash, start, max(high, start, equity), positions, fills, priced=priced)
        _note(conn, mode, book, accounts)
    return book


def remember_equity(conn: sqlite3.Connection, now: datetime, worth: Mapping[str, Decimal]) -> tuple[Decimal, Decimal]:
    """Note what each account is worth now, and say what the day began with and the most they were ever worth together.

    Accounts are compared with themselves (R4r2-06): one whose keys are missing here is no loss, and a new one no gain.
    The day began with the last value each had before it, else its first in it. The most is that of the best day, each
    account at its highest of that day; on a day that it was not seen, at what it was last seen at, and before its first
    at its first (R4r3-03): an account that joins must not make the others forget what they have lost."""
    day, start = now.astimezone(UTC).date().isoformat(), ZERO
    seen: list[dict[str, tuple[Decimal, Decimal, Decimal]]] = []  # by account: day -> first, last, high
    for account, value in worth.items():
        rows = {
            r["day"]: (Decimal(r["first"]), Decimal(r["last"]), Decimal(r["high"]))
            for r in conn.execute("SELECT * FROM equity_days WHERE account = ? ORDER BY day", (account,))
        }
        if not rows:
            _tell_of_a_new_account(conn, account)
        first, _, high = rows.get(day, (value, value, value))
        before = max((d for d in rows if d < day), default=None)
        start += first if before is None else rows[before][1]
        rows[day] = (first, value, max(value, high))
        conn.execute(
            """INSERT INTO equity_days (account, day, first, last, high) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (account, day) DO UPDATE SET last = excluded.last, high = excluded.high""",
            (account, day, *(str(x) for x in rows[day])),
        )
        seen.append(rows)
    held = [rows[min(rows)][0] for rows in seen]
    most = ZERO
    for d in sorted({d for rows in seen for d in rows}):
        most = max(most, sum((rows[d][2] if d in rows else held[k] for k, rows in enumerate(seen)), ZERO))
        held = [rows[d][1] if d in rows else held[k] for k, rows in enumerate(seen)]
    return start, most


def _tell_of_a_new_account(conn: sqlite3.Connection, account: str) -> None:
    """An exchange account goes by its key. Under a new one its losses would be counted from today, unseen."""
    mode, venue, name = (*account.split(" ", 2), "", "")[:3]
    if not name.startswith("key "):
        return
    rows = conn.execute("SELECT account FROM equity_days GROUP BY account ORDER BY MAX(day) DESC").fetchall()
    others = [r["account"] for r in rows if r["account"].startswith(f"{mode} {venue} ")]
    if others:
        old = others[0].removeprefix(f"{mode} {venue} ")
        log.warning(
            "%s is seen for the first time: its losses are counted from now on. Before it there was %s. If it is the "
            "same account and only the key is new, set execution.ccxt_account to %r",
            account,
            others[0],
            old,
        )


def _note(conn: sqlite3.Connection, mode: ExecutionMode, book: PortfolioSnapshot, asked: Iterable[str]) -> None:
    """Keep the book as it was seen, the newest one per mode, and at which brokers."""
    said = {
        "asked": sorted(asked),
        "fills": book.fills,
        "equity": str(book.equity),
        "cash": str(book.cash),
        "start": str(book.start_of_day_equity),
        "high": str(book.high_water_mark),
        "priced": book.priced,
        "positions": {
            s: [str(p.quantity), str(p.price), p.asset_class.value, (p.marked_at or book.as_of).isoformat()]
            for s, p in book.positions.items()
        },
    }
    conn.execute(
        """INSERT INTO books_seen (mode, at, book) VALUES (?, ?, ?) ON CONFLICT (mode) DO UPDATE
           SET at = excluded.at, book = excluded.book""",
        (mode.value, book.as_of.isoformat(), json.dumps(said)),
    )


def seen_at(store: ExecutionStore, mode: ExecutionMode) -> set[str]:
    """The brokers whose accounts are in ``seen_portfolio``: one whose keys were missing is not."""
    with store.read() as conn:
        row = conn.execute("SELECT book FROM books_seen WHERE mode = ?", (mode.value,)).fetchone()
    return set() if row is None else set(json.loads(row["book"]).get("asked", ()))


def seen_portfolio(
    store: ExecutionStore, mode: ExecutionMode, now: datetime, quotes: Mapping[str, Quote], *, quote: str = "USD"
) -> PortfolioSnapshot | None:
    """The accounts of ``mode`` as they were last asked, whichever process did, moved on by the fills booked since and
    marked at ``quotes`` where those are newer. ``as_of`` is when they were asked. None: nobody has asked them yet."""
    with store.read() as conn:
        row = conn.execute("SELECT at, book FROM books_seen WHERE mode = ?", (mode.value,)).fetchone()
        if row is None:
            return None
        said, at = json.loads(row["book"]), datetime.fromisoformat(row["at"])
        since = conn.execute(
            "SELECT f.rowid, f.symbol, f.side, f.quantity, f.price, f.fees, f.ts, o.asset_class FROM fills f "
            "JOIN orders o ON o.order_id = f.order_id WHERE f.mode = ? AND f.rowid > ? ORDER BY f.rowid",
            (mode.value, said["fills"]),
        ).fetchall()
    cash, fills = Decimal(said["cash"]), int(said["fills"])
    held = {s: Decimal(p[0]) for s, p in said["positions"].items()}
    marks = {s: (Decimal(p[1]), datetime.fromisoformat(p[3])) for s, p in said["positions"].items()}
    classes = {s: AssetClass(p[2]) for s, p in said["positions"].items()}
    unpriced = {s for s, (_, when) in marks.items() if when == LONG_AGO}

    def worth() -> Decimal:
        return cash + sum((q * marks[s][0] for s, q in held.items() if s not in unpriced), ZERO)

    before = worth()
    for r in since:
        asset_class = AssetClass(r["asset_class"])
        symbol = known_as(r["symbol"], asset_class, quote)
        price, signed = Decimal(r["price"]), Decimal(r["quantity"]) * (1 if r["side"] == "buy" else -1)
        cash -= signed * price + Decimal(r["fees"])
        held[symbol], classes[symbol] = held.get(symbol, ZERO) + signed, asset_class
        marks.setdefault(symbol, (price, datetime.fromisoformat(r["ts"])))
        fills = int(r["rowid"])
    for s, (_, when) in list(marks.items()):
        if s in quotes and quotes[s].ts >= when:
            marks[s] = (quotes[s].reference, quotes[s].ts)
    equity = Decimal(said["equity"]) + worth() - before
    today = at.astimezone(UTC).date() == now.astimezone(UTC).date()
    start = Decimal(said["start"] if today else said["equity"])
    positions = {
        s: Position(s, q, marks[s][0], classes[s], marked_at=marks[s][1]) for s, q in sorted(held.items()) if q != 0
    }
    high = max(Decimal(said["high"]), equity)
    return PortfolioSnapshot(at, equity, cash, start, high, positions, fills, priced=bool(said["priced"]))


# ---------------------------------------------------------------------- the market as the radar saw it
def radar_market(
    radar_store: Any, symbols: Mapping[str, AssetClass], now: datetime, *, lookback: timedelta = timedelta(days=7)
) -> MarketSnapshot:
    """What the radar's store knows of ``symbols`` (each with what it is), at the times it was quoted."""
    from quantradar.radar.regime import market_regime

    quotes: dict[str, Quote] = {}
    radar: dict[str, tuple[dict[str, Any], ...]] = {}
    atr: dict[str, float] = {}
    returns: dict[str, tuple[float, ...]] = {}
    for sym, asset_class in symbols.items():
        series = radar_store.price_series(sym, now - lookback, now, asset_class=asset_class.value)
        if series:
            ts, price = series[-1]
            quotes[sym] = Quote(last=Decimal(repr(float(price))), ts=ts)
        move, days = _daily_moves(radar_store, sym, asset_class, now)
        if move is not None:
            atr[sym] = move
        returns[sym] = days
        latest = [s for s in radar_store.signals_for_symbol(sym, limit=6) if s.asset_class is asset_class]
        radar[sym] = tuple(
            {"direction": s.direction.value, "conviction": s.conviction, "as_of": s.as_of.isoformat()}
            for s in latest[:3]
        )
    regimes = {ac: market_regime(radar_store, ac.value, now).label for ac in set(symbols.values())}
    open_now = us_equity_session_open(now)
    return MarketSnapshot(
        now,
        quotes=quotes,
        atr=atr,
        daily_returns=returns,
        session_open={s: open_now for s, ac in symbols.items() if ac is not AssetClass.CRYPTO},
        regime={s: regimes[ac] for s, ac in symbols.items()},
        radar=radar,
    )


def _daily_moves(
    radar_store: Any, symbol: str, asset_class: AssetClass, now: datetime
) -> tuple[float | None, tuple[float, ...]]:
    """The 14-day ATR in price units (None before there are enough days) and the daily returns, over 100 days."""
    from quantradar.quant.features.indicators import atr
    from quantradar.radar.regime import daily_bars

    bars = daily_bars(radar_store, symbol, now, days=100, asset_class=asset_class.value)
    if len(bars) < 2:
        return None, ()
    moves = atr(bars["high"], bars["low"], bars["close"])
    last = float(moves.iloc[-1]) if len(bars) > 14 else math.nan
    changes = bars["close"].pct_change().dropna()
    return (last if math.isfinite(last) and last > 0 else None), tuple(float(x) for x in changes)
