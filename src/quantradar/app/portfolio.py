"""The book as the dashboard and the API show it: positions, cash and P&L from the fills the OMS recorded, and in PAPER
and LIVE what the account itself holds and is worth (``account_view``): the fills know nothing of what it began with.

Average-cost accounting in ``Decimal``: a fill that adds to a position moves its average cost; one that reduces it
realises the difference; one that flips it closes the old position and opens the new one at the fill price.
Positions are marked at the latest recorded quote (``marks``), else at the last fill price. Read-only: nothing
here can place an order.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from quantradar.core.types import ExecutionMode
from quantradar.execution.risk import PortfolioSnapshot, Position
from quantradar.execution.snapshots import DUST

ZERO = Decimal(0)


@dataclass(frozen=True)
class PositionView:
    symbol: str
    quantity: Decimal  # signed: negative is short
    avg_cost: Decimal
    mark: Decimal
    mark_time: datetime | None  # when the mark was quoted (None: the last fill price)
    market_value: Decimal
    unrealized_pnl: Decimal


@dataclass(frozen=True)
class PortfolioView:
    as_of: datetime
    initial_cash: Decimal
    cash: Decimal
    realized_pnl: Decimal  # gross of fees
    fees: Decimal
    equity: Decimal
    fills: int
    positions: list[PositionView] = field(default_factory=list)

    @property
    def total_pnl(self) -> Decimal:
        return self.equity - self.initial_cash

    def as_dict(self) -> dict[str, Any]:
        def num(x: Decimal) -> float:
            return float(x)

        return {
            "as_of": self.as_of.isoformat(),
            "initial_cash": num(self.initial_cash),
            "cash": num(self.cash),
            "realized_pnl": num(self.realized_pnl),
            "fees": num(self.fees),
            "equity": num(self.equity),
            "total_pnl": num(self.total_pnl),
            "fills": self.fills,
            "positions": [
                {
                    "symbol": p.symbol,
                    "quantity": num(p.quantity),
                    "avg_cost": num(p.avg_cost),
                    "mark": num(p.mark),
                    "mark_time": p.mark_time.isoformat() if p.mark_time else None,
                    "market_value": num(p.market_value),
                    "unrealized_pnl": num(p.unrealized_pnl),
                }
                for p in self.positions
            ],
        }


@dataclass
class _Book:
    qty: Decimal = ZERO
    avg: Decimal = ZERO
    realized: Decimal = ZERO
    last_price: Decimal = ZERO
    peak: Decimal = ZERO

    def fill(self, signed: Decimal, price: Decimal) -> None:
        self._fill(signed, price)
        self.peak = max(self.peak, abs(self.qty), abs(signed))
        if self.qty != 0 and abs(self.qty) <= DUST * max(Decimal(1), self.peak):  # round-off left by a close
            self.qty, self.avg = ZERO, ZERO

    def _fill(self, signed: Decimal, price: Decimal) -> None:
        self.last_price = price
        if self.qty == 0 or (self.qty > 0) == (signed > 0):  # opening or adding
            total = self.qty + signed
            self.avg = (self.avg * abs(self.qty) + price * abs(signed)) / abs(total)
            self.qty = total
            return
        closing = min(abs(signed), abs(self.qty))
        direction = Decimal(1) if self.qty > 0 else Decimal(-1)
        self.realized += (price - self.avg) * closing * direction
        rest = abs(signed) - closing
        self.qty += signed
        if self.qty == 0:
            self.avg = ZERO
        elif rest > 0:  # flipped: the remainder opens at this price
            self.avg = price


def _fills(store: Any, mode: ExecutionMode | None) -> list[Any]:
    """The fills recorded in ``mode`` (None: in any), oldest first. One data directory can hold a simulated book and
    a paper one, and the two must never be added up."""
    with store.read() as conn:
        rows: list[Any] = conn.execute(
            """SELECT symbol, side, quantity, price, fees, ts FROM fills WHERE ? IS NULL OR mode = ?
               ORDER BY ts, rowid""",
            (mode.value, mode.value) if mode else (None, None),
        ).fetchall()
    return rows


def portfolio_view(
    store: Any,
    initial_cash: Decimal,
    now: datetime,
    marks: Mapping[str, tuple[Decimal, datetime]] | None = None,
    *,
    mode: ExecutionMode | None = None,
) -> PortfolioView:
    """The book from the fills in ``store`` (an ``ExecutionStore``) made in ``mode``, marked at ``marks`` where
    given."""
    books: dict[str, _Book] = {}
    cash, fees, n = initial_cash, ZERO, 0
    for r in _fills(store, mode):
        qty, price, fee = Decimal(r["quantity"]), Decimal(r["price"]), Decimal(r["fees"])
        signed = qty if r["side"] == "buy" else -qty
        books.setdefault(r["symbol"], _Book()).fill(signed, price)
        cash -= signed * price + fee
        fees += fee
        n += 1
    positions = []
    for sym, b in sorted(books.items()):
        if b.qty == 0:
            continue
        mark, mark_time = (marks or {}).get(sym, (b.last_price, None))
        positions.append(PositionView(sym, b.qty, b.avg, mark, mark_time, b.qty * mark, (mark - b.avg) * b.qty))
    equity = cash + sum((p.market_value for p in positions), ZERO)
    realized = sum((b.realized for b in books.values()), ZERO)
    return PortfolioView(now, initial_cash, cash, realized, fees, equity, n, positions)


def account_view(book: PortfolioSnapshot | None, ours: Mapping[str, Any]) -> dict[str, Any]:
    """``ours`` (``PortfolioView.as_dict``) with the account's own figures (None: nobody has asked it yet). A position
    has the average cost and the P&L of our fills only where those explain all of it."""
    out = {**ours, "initial_cash": None, "equity": None, "cash": None, "seen_at": None, "positions": []}
    if book is None:
        return out
    known = {p["symbol"]: p for p in ours["positions"]}

    def held(p: Position) -> dict[str, Any]:
        mine, quantity = known.get(p.symbol), float(p.quantity)
        explained = mine is not None and abs(mine["quantity"] - quantity) <= 1e-9 * max(1.0, abs(quantity))
        cost = mine["avg_cost"] if mine is not None and explained else None
        return {
            "symbol": p.symbol,
            "quantity": quantity,
            "avg_cost": cost,
            "mark": float(p.price),
            "mark_time": None if p.marked_at is None else p.marked_at.isoformat(),
            "market_value": float(p.notional),
            "unrealized_pnl": None if cost is None else (float(p.price) - cost) * quantity,
        }

    figures = {"equity": float(book.equity), "cash": float(book.cash), "seen_at": book.as_of.isoformat()}
    return {**out, **figures, "positions": [held(p) for p in book.positions.values()]}


def account_curve(store: Any, mode: ExecutionMode) -> list[tuple[date, Decimal]]:
    """What the accounts of ``mode`` were worth together at the end of each day (UTC) on which one was asked; one that
    was not asked on a day counts with its last value."""
    with store.read() as conn:
        rows = conn.execute(
            "SELECT account, day, last FROM equity_days WHERE account LIKE ? ORDER BY day", (f"{mode.value} %",)
        ).fetchall()
    worth: dict[str, Decimal] = {}
    days: dict[date, Decimal] = {}
    for r in rows:
        worth[r["account"]] = Decimal(r["last"])
        days[date.fromisoformat(r["day"])] = sum(worth.values(), ZERO)
    return list(days.items())


def equity_curve(store: Any, initial_cash: Decimal, *, mode: ExecutionMode | None = None) -> list[tuple[date, Decimal]]:
    """Equity at the end of each day (UTC) with a fill in ``mode``, every position at the last price it traded at by
    then. Moves between fills are not in it."""
    cash = initial_cash
    qty: dict[str, Decimal] = {}
    last: dict[str, Decimal] = {}
    days: dict[date, Decimal] = {}
    for r in _fills(store, mode):
        signed = Decimal(r["quantity"]) * (1 if r["side"] == "buy" else -1)
        price = last[r["symbol"]] = Decimal(r["price"])
        qty[r["symbol"]] = qty.get(r["symbol"], ZERO) + signed
        cash -= signed * price + Decimal(r["fees"])
        day = datetime.fromisoformat(r["ts"]).astimezone(UTC).date()
        days[day] = cash + sum((q * last[s] for s, q in qty.items()), ZERO)
    return list(days.items())
