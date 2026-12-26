"""What the dashboard shows besides the book: every proposal and what became of it, one order's whole path, prices with
our fills on them, the symbols being watched, and how much of each limit the book uses now.

Everything here reads: the order store, the audit vault, the radar's store and the price lake. Nothing can place,
approve or change an order.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

from quantradar.core.audit import AuditRecord, AuditVault
from quantradar.core.clock import bar_day, market_day
from quantradar.core.config import DOLLARS, RiskLimitsSettings
from quantradar.core.storage.lake import LAKE_DIR, Lake
from quantradar.core.types import AssetClass, ExecutionMode
from quantradar.data_hub.pit_store import BARS, PITStore
from quantradar.data_hub.provider import Adjustment, Timeframe
from quantradar.execution.hitl import APPROVED_BUT
from quantradar.execution.killswitch import Place
from quantradar.execution.orders import OPEN
from quantradar.execution.risk import MarketSnapshot, PortfolioSnapshot
from quantradar.execution.risk.rules import in_use
from quantradar.execution.runtime import ExecutionRuntime
from quantradar.execution.snapshots import seen_at, seen_portfolio
from quantradar.execution.symbols import known_as, plain
from quantradar.radar.store import RadarStore

EVALUATION = "risk.evaluation"
WEEK = timedelta(days=7)


# ---------------------------------------------------------------------- proposals and their paths
def _number(value: Any) -> float | None:
    return None if value is None else float(value)


def _evaluation(record: AuditRecord) -> dict[str, Any]:
    """One risk evaluation in short: who proposed what, and what the risk engine said."""
    body = json.loads(record.payload)
    intent, decision = body["intent"], body["decision"]
    return {
        "seq": record.seq,
        "at": decision.get("ts_event") or record.ts,
        "symbol": intent["symbol"],
        "side": intent["side"],
        "quantity": _number(intent.get("quantity")),
        "target_weight": _number(intent.get("target_weight")),
        "order_type": intent.get("order_type"),
        "strategy": intent.get("strategy_id"),
        "origin": intent.get("origin"),
        "decision": decision["decision"],
        "failed": [r["rule"] for r in decision["rule_results"] if not r["passed"]],
        "order_id": decision.get("approved_order_id"),
        "decision_id": decision.get("event_id"),
    }


def _orders(store: Any, ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    with store.read() as conn:
        rows = conn.execute(
            "SELECT order_id, status, quantity, filled_quantity, avg_fill_price FROM orders "  # noqa: S608
            f"WHERE order_id IN ({marks})",
            list(ids),
        ).fetchall()
    return {
        r["order_id"]: {
            "status": r["status"],
            "quantity": _number(r["quantity"]),
            "filled": _number(r["filled_quantity"]),
            "price": _number(r["avg_fill_price"]),
        }
        for r in rows
    }


def _approvals(store: Any, rows: Sequence[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """What a person said, by the proposal it is about: the one that waited for them, and the one that became an order
    when they approved it. ``overruled``: they approved, and the risk engine did not let it go."""
    asked = {f"ap-{str(r['decision_id']).removeprefix('rd-')}": r["seq"] for r in rows if r["decision_id"]}
    became = {r["order_id"]: r["seq"] for r in rows if r["order_id"]}
    out = {}
    with store.read() as conn:
        for column, wanted in (("approval_id", asked), ("order_id", became)):
            marks = ",".join("?" * len(wanted))
            for r in conn.execute(
                "SELECT approval_id, order_id, status, expires_at, decided_at, operator, reason FROM approvals "  # noqa: S608
                f"WHERE {column} IN ({marks})",
                list(wanted),
            ):
                out[wanted[r[column]]] = {
                    **{k: r[k] for k in ("approval_id", "status", "expires_at", "decided_at", "operator")},
                    "overruled": r["status"] == "rejected" and str(r["reason"]).startswith(APPROVED_BUT),
                }
    return out


def proposals(
    store: Any,
    vault: AuditVault,
    *,
    limit: int = 50,
    before: int | None = None,
    symbol: str | None = None,
    decision: str | None = None,
    mode: str | None = None,
) -> dict[str, Any]:
    """The newest proposals made in ``mode`` (None: in any), newest first, each with the order and the approval it led
    to. ``next`` pages back."""
    asked = (("mode", mode), ("symbol", symbol), ("decision", decision))
    wanted = [f"{json.dumps(k)}:{json.dumps(v)}" for k, v in asked if v]
    records = vault.latest(EVALUATION, limit=limit, before=before, containing=wanted)
    rows = [_evaluation(r) for r in records]
    orders, answers = _orders(store, [r["order_id"] for r in rows if r["order_id"]]), _approvals(store, rows)
    for r in rows:
        r["order"], r["approval"] = orders.get(r["order_id"] or ""), answers.get(r["seq"])
        r.pop("decision_id")
    return {"count": len(rows), "proposals": rows, "next": records[-1].seq if len(records) == limit else None}


def ticket(store: Any, vault: AuditVault, seq: int) -> dict[str, Any] | None:
    """One proposal from first to last: the intent, every rule with its value and its limit, each step of the order
    and its fills. None if record ``seq`` is not a risk evaluation."""
    found = vault.latest(limit=1, before=seq + 1)
    if not found or found[0].seq != seq or found[0].type != EVALUATION:
        return None
    [record], body = found, json.loads(found[0].payload)
    short, intent, decision = _evaluation(record), body["intent"], body["decision"]
    order_id = short["order_id"]
    steps: list[dict[str, Any]] = []
    fills: list[dict[str, Any]] = []
    if order_id:
        with store.read() as conn:
            for r in conn.execute(
                "SELECT to_status, reason, ts FROM order_transitions WHERE order_id = ? ORDER BY id", (order_id,)
            ):
                steps.append({"status": r["to_status"], "reason": r["reason"], "at": r["ts"]})
            for r in conn.execute(
                "SELECT quantity, price, fees, ts FROM fills WHERE order_id = ? ORDER BY rowid", (order_id,)
            ):
                fills.append({k: _number(r[k]) for k in ("quantity", "price", "fees")} | {"at": r["ts"]})
    answers = _approvals(store, [short])
    short.pop("decision_id")
    return {
        **short,
        "limit_price": _number(intent.get("limit_price")),
        "stop_price": _number(intent.get("stop_price")),
        "tif": intent.get("tif"),
        "mode": intent.get("mode"),
        "strategy_version": intent.get("strategy_version"),
        "hypothesis": intent.get("hypothesis") or "",
        "rules": decision["rule_results"],
        "confirmed": body.get("confirmed"),
        "approval": answers.get(record.seq),
        "order": _orders(store, [order_id]).get(order_id) if order_id else None,
        "steps": steps,
        "fills": fills,
        "record": {"seq": record.seq, "hash": record.hash, "previous": record.prev_hash, "at": record.ts},
    }


# ---------------------------------------------------------------------- prices
class Prices:
    """Daily bars from the data directory's lake; where it has none, the radar's quotes by day. A symbol's bars are all
    one vendor's: ``source``'s where it sent any, else those that go on the longest (R3r8-03). A coin's are of the
    market ``coins`` names (exchange, quote), else of another one against a dollar, never of one against another
    currency: its prices would be shown as dollars (R5r2-02). Prices from before a split are in the shares of now, so a
    split is no crash (R5f-02); ``adjustment`` asks for something else."""

    def __init__(
        self, data_dir: Path, radar: RadarStore, source: str = "", coins: tuple[str, str] = ("kraken", "USD")
    ) -> None:
        self.radar = radar
        self.root = Path(data_dir) / LAKE_DIR
        self.source, self.coins = source, coins

    def _stored(self, store: PITStore, symbols: Sequence[str]) -> dict[str, str]:
        """What the lake calls those of ``symbols`` it has, and what they are here: a coin goes by an exchange and a
        pair there (``kraken:BTC/USD``)."""
        names, (exchange, quote) = set(store.lake.values(BARS)), self.coins
        coins: dict[str, list[tuple[bool, bool, str]]] = {}
        for name in names:
            venue, _, pair = name.partition(":")
            coin, _, against = pair.partition("/")
            if against in DOLLARS:
                coins.setdefault(coin, []).append((against != quote, venue != exchange, name))
        return {(s if s in names else min(coins[s])[2]): s for s in symbols if s in names or s in coins}

    def names(self) -> dict[str, str]:
        """Every symbol with stored daily bars, and what it is: "crypto" for what goes by an exchange and a dollar."""
        if not self.root.is_dir():
            return {}
        out = {}
        for name in PITStore(Lake(self.root)).lake.values(BARS):
            coin, _, against = name.partition(":")[2].partition("/")
            if ":" not in name:
                out[name] = AssetClass.EQUITY.value
            elif against in DOLLARS:
                out.setdefault(coin, AssetClass.CRYPTO.value)
        return out

    def _bars(
        self, store: PITStore, names: Sequence[str], since: datetime, now: datetime, adjustment: Adjustment
    ) -> dict[str, pd.DataFrame]:
        def read(some: Sequence[str], source: str | None = None) -> pd.DataFrame:
            return store.get_bars(
                some, since, now, Timeframe.D1, as_of_timestamp=now, adjustment=adjustment, source=source
            )

        several = {n: vendors for n, vendors in store.sources(names).items() if len(vendors) > 1}
        out = {str(n): part for n, part in read([n for n in names if n not in several]).groupby("symbol", sort=False)}
        for name, vendors in several.items():
            found = [read([name], v) for v in ([self.source] if self.source in vendors else vendors)]
            if found := [part for part in found if not part.empty]:
                out[name] = max(found, key=lambda part: part["bar_end"].iloc[-1])
        return out

    def daily(
        self, symbols: Sequence[str], now: datetime, days: int, adjustment: Adjustment = Adjustment.SPLITS
    ) -> dict[str, list[dict[str, Any]]]:
        """Up to ``days`` calendar days of bars per symbol, oldest first, known by ``now``: each by the day it is of,
        and ``until``, when it ended."""
        out: dict[str, list[dict[str, Any]]] = {}
        if self.root.is_dir() and symbols:
            store = PITStore(Lake(self.root))
            names, since = self._stored(store, symbols), now - timedelta(days=days)
            for name, part in self._bars(store, list(names), since, now, adjustment).items():
                out[names[name]] = [
                    {
                        "day": bar_day(end).isoformat(),
                        "until": end.isoformat(),
                        "open": o,
                        "high": h,
                        "low": lo,
                        "close": c,
                        "volume": v,
                    }
                    for end, o, h, lo, c, v in zip(
                        part["bar_end"],
                        part["open"],
                        part["high"],
                        part["low"],
                        part["close"],
                        part["volume"],
                        strict=True,
                    )
                ]
        for symbol in symbols:
            if symbol not in out and (quoted := self.radar.price_series(symbol, now - timedelta(days=days), now)):
                last = {market_day(t).isoformat(): (t, price) for t, price in quoted}
                out[symbol] = [
                    {"day": day, "until": at.isoformat(), "close": price} for day, (at, price) in last.items()
                ]
        return out


def chart(store: Any, prices: Prices, symbol: str, now: datetime, *, days: int, mode: str) -> dict[str, Any]:
    """One symbol's daily prices and the fills recorded in ``mode`` on it, both in the shares of now: after a split of 4
    for 1, a hundred bought at $400 are four hundred at $100. ``paid`` is what a price was then, where that differs."""
    with store.read() as conn:
        rows = conn.execute(
            "SELECT f.side, f.quantity, f.price, f.ts, o.asset_class FROM fills f JOIN orders o "
            "ON o.order_id = f.order_id WHERE f.symbol = ? AND f.mode = ? ORDER BY f.ts, f.rowid",
            (symbol, mode),
        ).fetchall()
    since = (now - timedelta(days=days)).isoformat()

    def day(r: Any) -> str:
        coin = r["asset_class"] == AssetClass.CRYPTO.value
        return market_day(datetime.fromisoformat(r["ts"]), always_open=coin).isoformat()

    bars = prices.daily([symbol], now, days).get(symbol, [])
    then = {b["day"]: b["close"] for b in prices.daily([symbol], now, days, Adjustment.RAW).get(symbol, [])}
    split = {b["day"]: b["close"] / then[b["day"]] for b in bars if then.get(b["day"])}

    def drawn(r: Any) -> dict[str, Any]:
        by = split.get(day(r), 1.0)
        now_, paid = {"quantity": float(r["quantity"]) / by, "price": float(r["price"]) * by}, _number(r["price"])
        return now_ | ({"paid": paid} if abs(by - 1.0) > 1e-9 else {})

    fills = [{"at": r["ts"], "day": day(r), "side": r["side"]} | drawn(r) for r in rows if r["ts"] >= since]
    return {"symbol": symbol, "bars": bars, "fills": fills}


def watching(
    radar: RadarStore, prices: Prices, held: Mapping[str, float], now: datetime, *, closes: int = 30
) -> list[dict[str, Any]]:
    """The symbols that are held, watched by the radar, or have stored prices: the newest price and when it was one, the
    change since the close before, recent closes, and the radar's newest view of each."""
    classes = prices.names() | {symbol: asset_class for asset_class, symbol in radar.watchlist()}
    symbols = sorted(set(held) | set(classes))
    history = prices.daily(symbols, now, closes * 2)
    out = []
    for symbol in symbols:
        rows = history.get(symbol, [])[-closes:]
        days = [b["close"] for b in rows]
        last, at = (days[-1], rows[-1]["until"]) if days else (None, None)
        since = now - WEEK if at is None else min(now - WEEK, datetime.fromisoformat(at))
        quoted = radar.price_series(symbol, since, now)
        if quoted and (at is None or quoted[-1][0] > datetime.fromisoformat(at)):  # newer than the last bar
            last, at = quoted[-1][1], quoted[-1][0].isoformat()
            days = [*days, last]
        view = next(iter(radar.query_signals(symbols=[symbol], limit=1)), None)
        out.append(
            {
                "symbol": symbol,
                "asset_class": classes.get(symbol, AssetClass.EQUITY.value),
                "last": last,
                "at": at,
                "change": days[-1] / days[-2] - 1 if len(days) > 1 and days[-2] else None,
                "closes": days,
                "quantity": held.get(symbol, 0.0),
                "view": None
                if view is None
                else {
                    "direction": view.direction.value,
                    "conviction": float(view.conviction),
                    "at": view.ts_event.isoformat(),
                },
            }
        )
    return out


# ---------------------------------------------------------------------- limits in use
def usage(book: PortfolioSnapshot, limits: RiskLimitsSettings) -> list[dict[str, Any]]:
    """How much of each standing limit the book uses: what the risk engine works out, before any new order."""
    found = in_use(book, MarketSnapshot(book.as_of), limits)
    return [{"rule": rule, "value": value, "limit": limit} for rule, (value, limit) in found.items()]


# ---------------------------------------------------------------------- after a halt, and before going live
def after_halt(rt: ExecutionRuntime) -> dict[str, Any] | None:
    """What the newest halt did, and what it left that is not settled yet (R5-05): orders that may still fill, positions
    that are still held, and whatever else did not work. None while nothing is halted, or nobody noted it. A position is
    settled once the account is known not to hold it, whatever our own book says; an order that filled after the halt
    is not (R5r2-01)."""
    reports = rt.kill_switch.reports()
    if not reports:
        return None
    report, places = reports[0], _places(reports)
    lines, settled, open_ = [], 0, False
    for place in places:
        where = _name(place)
        held = _held_after(rt, place, datetime.fromisoformat(place["at"]))
        for order_id, why in place["may_fill"].items():
            order = rt.oms.get(order_id)
            if order is None or order.status in OPEN:
                lines.append(f"{where}: order {order_id} may still fill ({why})")
            elif (more := order.filled_quantity - Decimal(place["filled"].get(order_id, "0"))) > 0 and (
                held is None or held.get(order.symbol)
            ):
                traded = f"{order.side.value} {plain(more)} {order.symbol}"
                lines.append(f"{where}: order {order_id} filled after the halt: {traded}")
                open_ = True
            else:
                settled += 1
        for symbol, why in place["why"].items():
            if held is not None and not held.get(symbol):
                settled += 1
            else:
                now_held = "was still held" if held is None else f"{plain(held[symbol])} still held"
                lines.append(f"{where}: {symbol}: {now_held}. When it was halted: {why}")
                open_ = True
        if place["not_ours"]:
            lines.append(f"{where}: open there and not ours, so not cancelled: {', '.join(place['not_ours'])}")
    lines += [f"{_name(p)}: {problem}" for p in places for problem in p["problems"]]
    about = tuple(f"{_name(p)}: " for p in report["places"])
    lines += [f for f in report["failed"] if not f.startswith(about)]
    return {
        "at": report["ts_event"],
        "cancelled": len({i for r in reports for i in r["cancelled_order_ids"]}),
        "flattened": not open_ and any(r["flattened"] for r in reports),
        "left": lines,
        "settled": settled,
    }


def _name(place: Mapping[str, Any]) -> str:
    return f"{place['mode']} {place['venue'] or place['broker']}"


def _places(reports: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """What several halts said of each place, as one, given the newest first. The newest that could ask its broker has
    the last word on each order and each position; one that could not, from a terminal without keys, only adds what
    nobody had said."""
    out: list[dict[str, Any]] = []
    for report in reversed(reports):
        for told in report["places"]:
            if told["broker"] == "order store" and report is not reports[0]:  # each halt reads it anew
                continue
            now = {**asdict(Place("", "")), **told, "at": report["ts_event"]}
            now["why"] = {**now["left"], **now["waiting"]}
            asked = bool(now["venue"]) or now["broker"] == "simulated"
            same = [p for p in out if (p["mode"], p["broker"]) == (now["mode"], now["broker"])]
            same = [p for p in same if not (p["venue"] and now["venue"]) or p["venue"] == now["venue"]]
            if not same:
                out.append(now)
                continue
            before = same[0]
            may_fill = {i: w for i, w in before["may_fill"].items() if i not in now["cancelled"]}
            for key, old in (("may_fill", may_fill), ("why", before["why"])):
                now[key] = {**old, **now[key]} if asked else {**now[key], **old}
            now["filled"] = {**now["filled"], **before["filled"]}  # before the first of them
            if not asked:
                problems = [p for p in now["problems"] if p not in before["problems"]]
                now |= {"venue": before["venue"], "not_ours": before["not_ours"]}
                now["problems"] = [*before["problems"], *problems]
            if now["there"] is None:
                now |= {k: before[k] for k in ("there", "fills", "at")}
            out[out.index(before)] = now
    return out


def _held_after(rt: ExecutionRuntime, place: Mapping[str, Any], at: datetime) -> dict[str, Decimal] | None:
    """What is held at a place that a halt was at, as far as anybody knows: the accounts as they were asked since, or
    else as the halt last saw them, and the fills booked after that. None: nobody has been able to ask."""
    mode = ExecutionMode(place["mode"])
    if place["broker"] == "simulated":
        return rt.oms.book.holdings(mode, "simulated")
    seen = seen_portfolio(rt.store, mode, rt.oms.clock.now(), {}, quote=rt.oms.book.quote)
    if seen is not None and seen.as_of > at and place["broker"] in seen_at(rt.store, mode):
        return {s: p.quantity for s, p in seen.positions.items()}
    if place.get("there") is None:
        return None
    held = {s: Decimal(q) for s, q in place["there"].items()}
    with rt.store.read() as conn:
        rows = conn.execute(
            """SELECT f.symbol, f.side, f.quantity, o.asset_class, o.purpose FROM fills f
               JOIN orders o ON o.order_id = f.order_id WHERE f.mode = ? AND o.broker = ? AND f.rowid > ?""",
            (mode.value, place["broker"], place.get("fills", 0)),
        ).fetchall()
    for r in rows:
        symbol = known_as(r["symbol"], AssetClass(r["asset_class"]), rt.oms.book.quote)
        before = held.get(symbol, Decimal(0))
        after = before + Decimal(r["quantity"]) * (1 if r["side"] == "buy" else -1)
        if r["purpose"] == "flatten" and before * after <= 0:  # past flat: the account had it before we booked it
            after = Decimal(0)
        held[symbol] = after
    return {s: q for s, q in held.items() if q != 0}


def last_order(store: Any, mode: ExecutionMode) -> dict[str, Any] | None:
    """The newest order that left for a broker in ``mode``."""
    with store.read() as conn:
        row = conn.execute(
            "SELECT symbol, side, quantity, status, sent_at FROM orders WHERE mode = ? AND sent_at IS NOT NULL "
            "ORDER BY sent_at DESC LIMIT 1",
            (mode.value,),
        ).fetchone()
    return None if row is None else {**dict(row), "quantity": _number(row["quantity"])}


# ---------------------------------------------------------------------- the record itself
def _about(record: AuditRecord) -> str:
    """What a record is about, in a few words of its own."""
    body = json.loads(record.payload)
    intent = body.get("intent") if isinstance(body.get("intent"), dict) else body
    parts = [intent.get(k) for k in ("side", "symbol")] + [body.get(k) for k in ("to", "reason", "direction")]
    return " ".join(str(p) for p in parts if p)[:120]


def records(vault: AuditVault, *, limit: int = 50, before: int | None = None) -> dict[str, Any]:
    """The newest records of the audit vault, newest first, with their hashes."""
    rows = vault.latest(limit=limit, before=before)
    return {
        "count": len(rows),
        "records": [
            {"seq": r.seq, "at": r.ts, "type": r.type, "about": _about(r), "hash": r.hash, "previous": r.prev_hash}
            for r in rows
        ],
        "next": rows[-1].seq if len(rows) == limit else None,
    }
