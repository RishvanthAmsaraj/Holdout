"""The episodic trade journal (SPEC 4.3 ``app``; P5-04): one entry per round trip, from the moment a position
opens to the moment it is flat again, linking its outcome to what was known when it was taken.

Each ``Episode`` records the strategy and its hypothesis, the regime at entry and at exit, the radar context at
entry (the latest signals on the symbol known by then: id, direction, conviction, ``as_of``), and why it was
closed. ``Journal.similar`` answers "what happened the last times the market and the radar looked like this?":
past episodes ranked by how closely their regime and radar state match, with their outcomes.

Episodes are built from the execution store's orders and fills (``episodes_from_fills``) with three lookups the
caller supplies: the hypothesis behind an order, the regime at a time, and the radar signals known at a time.
Nothing here can place an order: the journal only reads what the order path already recorded.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from quantradar.core.storage.sqlite import Migration, migrate, session

NAMESPACE = "journal"
MIGRATIONS = [
    Migration(
        1,
        "episodic trade journal",
        """
CREATE TABLE episodes (
    episode_id TEXT PRIMARY KEY,
    strategy_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('long', 'short')),
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    quantity REAL NOT NULL,
    entry_price REAL NOT NULL,
    exit_price REAL,
    fees REAL NOT NULL,
    pnl REAL,
    return_pct REAL,
    regime_entry TEXT,
    regime_exit TEXT,
    radar_direction TEXT,
    radar_conviction REAL,
    radar_json TEXT NOT NULL,
    hypothesis TEXT NOT NULL,
    exit_reason TEXT,
    order_ids TEXT NOT NULL
);
CREATE INDEX episodes_regime ON episodes(regime_entry, radar_direction);
CREATE INDEX episodes_symbol ON episodes(symbol, opened_at);
""",
    )
]


@dataclass(frozen=True)
class RadarContext:
    """A radar signal that was known when the episode began."""

    signal_id: str
    direction: str  # LONG | SHORT | NEUTRAL
    conviction: float
    as_of: str  # ISO time: what the signal's inputs were as of


@dataclass(frozen=True)
class Episode:
    episode_id: str
    strategy_id: str
    symbol: str
    side: str  # long | short
    opened_at: datetime
    closed_at: datetime | None  # None while the position is open
    quantity: float  # the largest absolute position held during the episode
    entry_price: float  # quantity-weighted price of the fills that built the position
    exit_price: float | None  # quantity-weighted price of the fills that reduced it
    fees: float
    pnl: float | None  # realised, net of fees; None while open
    return_pct: float | None  # pnl over the capital the entry fills committed
    regime_entry: str | None
    regime_exit: str | None
    radar: tuple[RadarContext, ...] = ()
    hypothesis: str = ""
    exit_reason: str | None = None
    order_ids: tuple[str, ...] = field(default=())

    @property
    def radar_direction(self) -> str | None:
        """The direction of the most recent radar signal known at entry."""
        return self.radar[0].direction if self.radar else None

    @property
    def radar_conviction(self) -> float | None:
        return self.radar[0].conviction if self.radar else None

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["opened_at"] = self.opened_at.isoformat()
        out["closed_at"] = self.closed_at.isoformat() if self.closed_at else None
        out["radar"] = [asdict(r) for r in self.radar]
        out["order_ids"] = list(self.order_ids)
        out["radar_direction"] = self.radar_direction
        out["radar_conviction"] = self.radar_conviction
        return out


@dataclass(frozen=True)
class Similar:
    episode: Episode
    score: float  # 0..1: how closely its regime and radar state match the query


@dataclass(frozen=True)
class SimilarReport:
    matches: list[Similar]
    n: int
    win_rate: float | None
    mean_return_pct: float | None


def _dt(x: str | None) -> datetime | None:
    return None if x is None else datetime.fromisoformat(x)


class Journal:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        migrate(self.path, MIGRATIONS, namespace=NAMESPACE)

    def record(self, episode: Episode) -> None:
        """Insert or update an episode (an open one is updated when it closes)."""
        with session(self.path) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO episodes (episode_id, strategy_id, symbol, side, opened_at, closed_at,
                   quantity, entry_price, exit_price, fees, pnl, return_pct, regime_entry, regime_exit,
                   radar_direction, radar_conviction, radar_json, hypothesis, exit_reason, order_ids)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    episode.episode_id,
                    episode.strategy_id,
                    episode.symbol,
                    episode.side,
                    episode.opened_at.isoformat(),
                    episode.closed_at.isoformat() if episode.closed_at else None,
                    episode.quantity,
                    episode.entry_price,
                    episode.exit_price,
                    episode.fees,
                    episode.pnl,
                    episode.return_pct,
                    episode.regime_entry,
                    episode.regime_exit,
                    episode.radar_direction,
                    episode.radar_conviction,
                    json.dumps([asdict(r) for r in episode.radar]),
                    episode.hypothesis,
                    episode.exit_reason,
                    json.dumps(list(episode.order_ids)),
                ),
            )

    def record_all(self, episodes: Iterable[Episode]) -> int:
        n = 0
        for e in episodes:
            self.record(e)
            n += 1
        return n

    @staticmethod
    def _from_row(row: Any) -> Episode:
        return Episode(
            episode_id=row["episode_id"],
            strategy_id=row["strategy_id"],
            symbol=row["symbol"],
            side=row["side"],
            opened_at=datetime.fromisoformat(row["opened_at"]),
            closed_at=_dt(row["closed_at"]),
            quantity=row["quantity"],
            entry_price=row["entry_price"],
            exit_price=row["exit_price"],
            fees=row["fees"],
            pnl=row["pnl"],
            return_pct=row["return_pct"],
            regime_entry=row["regime_entry"],
            regime_exit=row["regime_exit"],
            radar=tuple(RadarContext(**r) for r in json.loads(row["radar_json"])),
            hypothesis=row["hypothesis"],
            exit_reason=row["exit_reason"],
            order_ids=tuple(json.loads(row["order_ids"])),
        )

    def get(self, episode_id: str) -> Episode | None:
        with session(self.path) as conn:
            row = conn.execute("SELECT * FROM episodes WHERE episode_id = ?", (episode_id,)).fetchone()
        return self._from_row(row) if row else None

    def episodes(
        self, *, symbol: str | None = None, strategy_id: str | None = None, closed: bool | None = None, limit: int = 100
    ) -> list[Episode]:
        """Newest first."""
        sym = symbol.upper() if symbol else None
        done = None if closed is None else int(closed)
        with session(self.path) as conn:
            rows = conn.execute(
                """SELECT * FROM episodes
                   WHERE (? IS NULL OR symbol = ?) AND (? IS NULL OR strategy_id = ?)
                     AND (? IS NULL OR (closed_at IS NOT NULL) = ?)
                   ORDER BY opened_at DESC, episode_id LIMIT ?""",
                (sym, sym, strategy_id, strategy_id, done, done, max(1, min(limit, 1000))),
            ).fetchall()
        return [self._from_row(r) for r in rows]

    def similar(
        self,
        *,
        regime: str | None,
        radar_direction: str | None,
        radar_conviction: float | None = None,
        symbol: str | None = None,
        strategy_id: str | None = None,
        limit: int = 10,
    ) -> SimilarReport:
        """Closed episodes ranked by how closely their entry matched this state: the regime (half the score:
        the same label, or a quarter for the same trend or the same volatility), the radar's direction at entry
        (a third) and its conviction (the rest, by closeness). Their outcomes are summarised."""
        candidates = self.episodes(symbol=symbol, strategy_id=strategy_id, closed=True, limit=1000)
        scored = sorted(
            (Similar(e, _similarity(e, regime, radar_direction, radar_conviction)) for e in candidates),
            key=lambda s: (-s.score, -s.episode.opened_at.timestamp()),
        )
        top = [s for s in scored if s.score > 0][: max(1, min(limit, 100))]
        rets = [s.episode.return_pct for s in top if s.episode.return_pct is not None]
        return SimilarReport(
            top,
            len(top),
            sum(r > 0 for r in rets) / len(rets) if rets else None,
            sum(rets) / len(rets) if rets else None,
        )


def _similarity(e: Episode, regime: str | None, direction: str | None, conviction: float | None) -> float:
    score = 0.0
    if regime and e.regime_entry:
        if e.regime_entry == regime:
            score += 0.5
        elif set(e.regime_entry.split()) & set(regime.split()):
            score += 0.25
    if direction and e.radar_direction and e.radar_direction.upper() == direction.upper():
        score += 1 / 3
        if conviction is not None and e.radar_conviction is not None:
            score += (1 / 6) * max(0.0, 1.0 - abs(e.radar_conviction - conviction))
    return round(score, 6)


# ---------------------------------------------------------------------- building episodes from the order path
@dataclass(frozen=True)
class FillRow:
    """A fill joined with its order: what ``execution.db`` records."""

    order_id: str
    intent_id: str
    strategy_id: str
    symbol: str
    side: str  # buy | sell
    quantity: float
    price: float
    fees: float
    ts: datetime
    purpose: str = "trade"  # "flatten" for a kill-switch close


def fills_from_store(store: Any) -> list[FillRow]:
    """Every fill in an ``ExecutionStore``, oldest first, with its order's strategy and intent."""
    with store.read() as conn:
        rows = conn.execute(
            """SELECT f.order_id, o.intent_id, o.strategy_id, f.symbol, f.side, f.quantity, f.price, f.fees, f.ts,
                      (SELECT t.reason FROM order_transitions t WHERE t.order_id = o.order_id AND t.from_status IS NULL
                       LIMIT 1) AS purpose
               FROM fills f JOIN orders o ON o.order_id = f.order_id ORDER BY f.ts, f.rowid"""
        ).fetchall()
    return [
        FillRow(
            r["order_id"],
            r["intent_id"],
            r["strategy_id"],
            r["symbol"],
            r["side"],
            float(r["quantity"]),
            float(r["price"]),
            float(r["fees"]),
            datetime.fromisoformat(r["ts"]),
            r["purpose"] or "trade",
        )
        for r in rows
    ]


Hypotheses = Callable[[str], str]  # intent id -> the hypothesis the intent carried
RegimeAt = Callable[[str, datetime], str | None]  # (symbol, time) -> regime label known then
RadarAt = Callable[[str, datetime], Sequence[RadarContext]]  # (symbol, time) -> signals known then, newest first


def episodes_from_fills(
    fills: Sequence[FillRow],
    *,
    hypotheses: Hypotheses | None = None,
    regime_at: RegimeAt | None = None,
    radar_at: RadarAt | None = None,
) -> list[Episode]:
    """Split each (strategy, symbol)'s fills into round trips: an episode opens when the position leaves zero
    and closes when it returns to zero; a fill that flips the position closes one episode and opens the next
    with the remainder. The last episode of a symbol may still be open."""
    out: list[Episode] = []
    books: dict[tuple[str, str], _Open] = {}
    for f in sorted(fills, key=lambda x: (x.ts, x.order_id)):
        signed = f.quantity if f.side == "buy" else -f.quantity
        if f.purpose == "flatten":  # the kill switch closes the symbol for every strategy holding it
            rest = _close_by_flatten(f, signed, books, out, regime_at, hypotheses)
            if abs(rest) <= 1e-12 * max(1.0, abs(signed)):
                continue
            f = replace(f, quantity=abs(rest), fees=f.fees * abs(rest) / abs(signed))  # nothing took it: its own
            signed = rest
        key = (f.strategy_id, f.symbol)
        book = books.get(key)
        if book is None:
            books[key] = _Open.start(f, signed, hypotheses, regime_at, radar_at)
            continue
        closing = math.copysign(min(abs(signed), abs(book.position)), signed) if signed * book.position < 0 else 0.0
        if closing:
            share = abs(closing) / abs(signed)
            book.reduce(f, abs(closing), f.fees * share)
            if abs(book.position) <= 1e-12 * max(1.0, book.peak):
                out.append(book.close(f, regime_at, hypotheses))
                del books[key]
                rest = signed - closing
                if abs(rest) > 1e-12 * max(1.0, abs(signed)):
                    books[key] = _Open.start(f, rest, hypotheses, regime_at, radar_at, fees=f.fees * (1 - share))
            continue
        book.add(f, signed)
    out += [b.snapshot() for b in books.values()]
    return out


def _close_by_flatten(
    f: FillRow,
    signed: float,
    books: dict[tuple[str, str], _Open],
    out: list[Episode],
    regime_at: RegimeAt | None,
    hypotheses: Hypotheses | None,
) -> float:
    """Book a kill-switch close (its order is the kill switch's, not a strategy's) against the episodes open on
    its symbol that it reduces, oldest first; return what none of them took."""
    remaining = signed
    for key in [k for k in books if k[1] == f.symbol]:
        book = books[key]
        if remaining == 0 or book.position * remaining >= 0:
            continue
        qty = min(abs(remaining), abs(book.position))
        book.reduce(f, qty, f.fees * qty / abs(signed))
        remaining += qty if remaining < 0 else -qty
        if abs(book.position) <= 1e-12 * max(1.0, book.peak):
            out.append(book.close(f, regime_at, hypotheses))
            del books[key]
    return remaining


@dataclass
class _Open:
    strategy_id: str
    symbol: str
    side: str
    opened_at: datetime
    position: float
    peak: float
    entry_cost: float  # sum of quantity x price of the entry fills
    entry_qty: float
    exit_value: float = 0.0
    exit_qty: float = 0.0
    fees: float = 0.0
    regime_entry: str | None = None
    radar: tuple[RadarContext, ...] = ()
    hypothesis: str = ""
    order_ids: list[str] = field(default_factory=list)

    @classmethod
    def start(
        cls,
        f: FillRow,
        signed: float,
        hypotheses: Hypotheses | None,
        regime_at: RegimeAt | None,
        radar_at: RadarAt | None,
        *,
        fees: float | None = None,
    ) -> _Open:
        return cls(
            strategy_id=f.strategy_id,
            symbol=f.symbol,
            side="long" if signed > 0 else "short",
            opened_at=f.ts,
            position=signed,
            peak=abs(signed),
            entry_cost=abs(signed) * f.price,
            entry_qty=abs(signed),
            fees=f.fees if fees is None else fees,
            regime_entry=regime_at(f.symbol, f.ts) if regime_at else None,
            radar=tuple(radar_at(f.symbol, f.ts)) if radar_at else (),
            hypothesis=(hypotheses(f.intent_id) if hypotheses else "") or "",
            order_ids=[f.order_id],
        )

    def add(self, f: FillRow, signed: float) -> None:
        self.position += signed
        self.peak = max(self.peak, abs(self.position))
        self.entry_cost += abs(signed) * f.price
        self.entry_qty += abs(signed)
        self.fees += f.fees
        if f.order_id not in self.order_ids:
            self.order_ids.append(f.order_id)

    def reduce(self, f: FillRow, qty: float, fees: float) -> None:
        self.position += qty if self.position < 0 else -qty
        self.exit_value += qty * f.price
        self.exit_qty += qty
        self.fees += fees
        if f.order_id not in self.order_ids:
            self.order_ids.append(f.order_id)

    def _id(self) -> str:
        return (
            "ep-"
            + hashlib.sha256(f"{self.strategy_id}|{self.symbol}|{self.opened_at.isoformat()}".encode()).hexdigest()[:20]
        )

    def snapshot(self) -> Episode:
        entry = self.entry_cost / self.entry_qty
        return Episode(
            self._id(), self.strategy_id, self.symbol, self.side, self.opened_at, None, self.peak, entry,
            self.exit_value / self.exit_qty if self.exit_qty else None, self.fees, None, None, self.regime_entry,
            None, self.radar, self.hypothesis, None, tuple(self.order_ids),
        )  # fmt: skip

    def close(self, f: FillRow, regime_at: RegimeAt | None, hypotheses: Hypotheses | None) -> Episode:
        entry = self.entry_cost / self.entry_qty
        exit_ = self.exit_value / self.exit_qty
        sign = 1.0 if self.side == "long" else -1.0
        pnl = sign * (exit_ - entry) * self.exit_qty - self.fees
        closing_reason = (hypotheses(f.intent_id) if hypotheses else "") or "strategy exit"
        reason = "kill switch flatten" if f.purpose == "flatten" else closing_reason
        return Episode(
            self._id(), self.strategy_id, self.symbol, self.side, self.opened_at, f.ts, self.peak, entry, exit_,
            self.fees, pnl, pnl / (entry * self.exit_qty) if entry > 0 else None, self.regime_entry,
            regime_at(f.symbol, f.ts) if regime_at else None, self.radar, self.hypothesis, reason,
            tuple(self.order_ids),
        )  # fmt: skip
