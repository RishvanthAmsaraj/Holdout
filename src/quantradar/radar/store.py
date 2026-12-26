"""Radar persistence: append-only migrations, content-hash dedupe, typed signals and a transactional alert outbox."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
from collections.abc import Iterable, Iterator, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from quantradar.core.clock import ensure_utc, utcnow
from quantradar.core.events import RadarAlertEvent, RadarSignalEvent
from quantradar.core.storage.sqlite import Migration, migrate, session

NAMESPACE = "radar"

MIGRATIONS = [
    Migration(
        1,
        "radar core tables",
        """
CREATE TABLE raw_items (
    id INTEGER PRIMARY KEY,
    collector TEXT NOT NULL,
    kind TEXT NOT NULL,
    symbol TEXT,
    content_hash TEXT NOT NULL UNIQUE,
    fetched_at TEXT NOT NULL,
    published_at TEXT,
    knowledge_ts TEXT NOT NULL,
    payload TEXT NOT NULL,
    injection_flags TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX raw_items_fetched ON raw_items(fetched_at);
CREATE INDEX raw_items_kind ON raw_items(kind, fetched_at);
CREATE TABLE signals (
    signal_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    as_of TEXT NOT NULL,
    symbol TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    direction TEXT NOT NULL,
    conviction REAL NOT NULL,
    horizon TEXT NOT NULL,
    entry REAL, stop REAL, target REAL,
    thesis TEXT NOT NULL,
    synthesizer TEXT NOT NULL,
    model TEXT,
    provenance TEXT NOT NULL,
    injection_flags TEXT NOT NULL DEFAULT '[]',
    event_json TEXT NOT NULL,
    legacy_id INTEGER UNIQUE
);
CREATE INDEX signals_symbol_created ON signals(symbol, created_at);
CREATE INDEX signals_created ON signals(created_at, signal_id);
CREATE TABLE alerts (
    alert_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    symbol TEXT,
    direction TEXT,
    signal_id TEXT REFERENCES signals(signal_id),
    event_json TEXT NOT NULL,
    legacy_id INTEGER UNIQUE
);
CREATE INDEX alerts_kind_created ON alerts(kind, created_at);
CREATE TABLE alert_deliveries (
    alert_id TEXT NOT NULL REFERENCES alerts(alert_id),
    sink TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL,
    last_error TEXT,
    delivered_at TEXT,
    PRIMARY KEY (alert_id, sink)
);
CREATE INDEX deliveries_due ON alert_deliveries(status, next_attempt_at);
CREATE TABLE alert_cursors (
    consumer_id TEXT PRIMARY KEY,
    last_created_at TEXT NOT NULL,
    last_alert_id TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE watchlist (
    symbol TEXT PRIMARY KEY,
    asset_class TEXT NOT NULL,
    added_at TEXT NOT NULL,
    source TEXT NOT NULL
);
CREATE TABLE mention_counts (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    ticker TEXT NOT NULL,
    count INTEGER NOT NULL,
    legacy_id INTEGER UNIQUE
);
CREATE INDEX mentions_ticker ON mention_counts(ticker, created_at);
CREATE TABLE trigger_fired (
    signal_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    fired_at TEXT NOT NULL,
    PRIMARY KEY (signal_id, kind)
);
CREATE TABLE context_fp (
    symbol TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    price REAL,
    updated_at TEXT NOT NULL
);
CREATE TABLE price_snapshots (
    symbol TEXT NOT NULL,
    ts TEXT NOT NULL,
    price REAL NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (symbol, ts, source)
);
CREATE TABLE evaluations (
    signal_id TEXT NOT NULL REFERENCES signals(signal_id),
    horizon_s INTEGER NOT NULL,
    entry_price REAL NOT NULL,
    exit_price REAL NOT NULL,
    ret REAL NOT NULL,
    net_ret REAL NOT NULL,
    evaluated_at TEXT NOT NULL,
    PRIMARY KEY (signal_id, horizon_s)
);
CREATE TABLE collector_runs (
    id INTEGER PRIMARY KEY,
    collector TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    status TEXT NOT NULL,
    items INTEGER NOT NULL,
    new_items INTEGER NOT NULL,
    latency_ms REAL NOT NULL,
    error TEXT
);
""",
    ),
    # Version 2 once created an order-proposal table here. Nothing ever wrote it and order-shaped data does not
    # belong in the radar plane (proposals live in the execution plane), so it was withdrawn before release.
    Migration(2, "reserved (withdrawn before release)", "SELECT 1;"),
    Migration(
        3,
        "alert feed cursors on the commit-ordered alert rowid",
        """
ALTER TABLE alert_cursors ADD COLUMN last_seq INTEGER NOT NULL DEFAULT 0;
UPDATE alert_cursors SET last_seq = COALESCE(
    (SELECT rowid FROM alerts WHERE alerts.alert_id = alert_cursors.last_alert_id), 0);
""",
    ),
    Migration(
        4,
        "delivery leases: a dispatcher claims rows before sending them",
        """
ALTER TABLE alert_deliveries ADD COLUMN lease_until TEXT;
ALTER TABLE alert_deliveries ADD COLUMN lease_owner TEXT;
""",
    ),
    Migration(
        5,
        "evaluation outcomes without a price are recorded, never dropped (review R3-01)",
        """
CREATE TABLE unscored_evaluations (
    signal_id TEXT NOT NULL REFERENCES signals(signal_id),
    horizon_s INTEGER NOT NULL,
    reason TEXT NOT NULL,
    evaluated_at TEXT NOT NULL,
    PRIMARY KEY (signal_id, horizon_s)
);
""",
    ),
    Migration(
        6,
        "price snapshots carry the time their price was quoted (review R4-01)",
        # ts stays the fetch time. Equity quotes recorded before this migration have no known quote time (an
        # after-hours fetch returns the previous close), so they are left without one and never used to score
        # or chart; every other source quotes live, at its fetch time.
        """
ALTER TABLE price_snapshots ADD COLUMN quoted_at TEXT;
UPDATE price_snapshots SET quoted_at = CASE WHEN source IN ('stooq_quote', 'alpaca_snapshot') THEN NULL ELSE ts END;
CREATE INDEX price_snapshots_quoted ON price_snapshots(symbol, quoted_at);
CREATE INDEX evaluations_signal ON evaluations(signal_id);
""",
    ),
    Migration(
        7,
        "stdio alert cursors keep their position under the owner-prefixed keys (round 4 N6)",
        # A stdio key used to be the bare consumer id (plus "#kinds"); consumer ids never contain ':' or '/',
        # so those rows are unambiguous and move to "stdio/<id>". HTTP keys were bound to a principal in a
        # format the new keys cannot be derived from safely: such a consumer starts again from its `start`.
        """
UPDATE alert_cursors SET consumer_id = 'stdio/' || consumer_id
WHERE instr(consumer_id, ':') = 0 AND instr(consumer_id, '/') = 0
  AND NOT EXISTS (SELECT 1 FROM alert_cursors n WHERE n.consumer_id = 'stdio/' || alert_cursors.consumer_id);
""",
    ),
    Migration(
        8,
        "price snapshots say what kind of asset they priced (R4r1-24)",
        # A coin and a share can have the same symbol. The collectors before this one each priced one kind.
        """
ALTER TABLE price_snapshots ADD COLUMN asset_class TEXT NOT NULL DEFAULT '';
UPDATE price_snapshots SET asset_class = CASE
    WHEN source = 'kraken_ticker' THEN 'crypto'
    WHEN source IN ('stooq_quote', 'alpaca_snapshot') THEN 'equity'
    ELSE '' END;
""",
    ),
]


BY_AGENT = "mcp"  # the source of a watchlist entry that an MCP client made


def _iso(ts: datetime) -> str:
    """Fixed-width UTC ISO-8601 so lexicographic order equals time order in SQL comparisons."""
    return ensure_utc(ts).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


iso_utc = _iso


class RadarStore:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._local = threading.local()  # a connection pinned by batch(), per thread
        migrate(self.path, MIGRATIONS, namespace=NAMESPACE)

    def _session(self) -> Any:
        pinned = getattr(self._local, "conn", None)
        return contextlib.nullcontext(pinned) if pinned is not None else session(self.path)

    @contextlib.contextmanager
    def batch(self) -> Iterator[None]:
        """Run many simple calls (lookups, evaluation upserts) on one connection, committed together at the end
        or rolled back on error: thousands of evaluations no longer open thousands of connections. Not for the
        methods that open their own transaction (``insert_signal``, the delivery and cursor writes)."""
        if getattr(self._local, "conn", None) is not None:
            yield  # already batched
            return
        with session(self.path) as conn:
            self._local.conn = conn
            try:
                yield
            finally:
                self._local.conn = None

    # -------------------------------------------------------------- raw items
    def insert_raw_items(self, items: Iterable[Any]) -> int:
        """Insert RawItems; duplicates (same content hash) are ignored. Returns the number of new rows."""
        new = 0
        with self._session() as conn:
            for it in items:
                cur = conn.execute(
                    """INSERT OR IGNORE INTO raw_items (collector, kind, symbol, content_hash, fetched_at, published_at,
                       knowledge_ts, payload, injection_flags) VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        it.collector,
                        it.kind,
                        it.symbol,
                        it.content_hash,
                        _iso(it.fetched_at),
                        _iso(it.published_at) if it.published_at else None,
                        _iso(it.knowledge_ts),
                        json.dumps(it.payload, sort_keys=True, default=str),
                        json.dumps(list(it.injection_flags)),
                    ),
                )
                new += cur.rowcount
        return new

    def record_collector_run(
        self,
        collector: str,
        started: datetime,
        finished: datetime,
        status: str,
        items: int,
        new_items: int,
        error: str | None = None,
        *,
        latency_ms: float | None = None,
    ) -> None:
        latency = latency_ms if latency_ms is not None else (finished - started).total_seconds() * 1000.0
        with self._session() as conn:
            conn.execute(
                """INSERT INTO collector_runs (collector, started_at, finished_at, status, items, new_items, latency_ms,
                   error) VALUES (?,?,?,?,?,?,?,?)""",
                (collector, _iso(started), _iso(finished), status, items, new_items, latency, error),
            )

    def collector_health(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._session() as conn:
            rows = conn.execute("SELECT * FROM collector_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # -------------------------------------------------------------- signals + outbox
    def insert_signal(
        self,
        signal: RadarSignalEvent,
        alert: RadarAlertEvent | None = None,
        sinks: Sequence[str] = (),
        *,
        legacy_id: int | None = None,
        dedupe_window: timedelta | None = None,
    ) -> bool:
        """Store a signal, and optionally its alert plus one delivery row per sink, in ONE write transaction.

        With ``dedupe_window`` the alert is skipped when another alert of the same kind, symbol and direction was
        created within the window; the check runs inside the transaction, so two processes cannot both alert.
        Returns whether the alert was stored."""
        with self._session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._insert_signal(conn, signal, legacy_id)
            if alert is None:
                return False
            if dedupe_window is not None and self._alert_recent(
                conn,
                alert.kind,
                alert.symbol,
                alert.direction.value if alert.direction else None,
                alert.ts_event - dedupe_window,
            ):
                return False
            self._insert_alert(conn, alert, sinks, signal_id=signal.signal_id)
            return True

    def _insert_signal(self, conn: sqlite3.Connection, s: RadarSignalEvent, legacy_id: int | None) -> None:
        conn.execute(
            """INSERT OR IGNORE INTO signals (signal_id, created_at, as_of, symbol, asset_class, direction, conviction,
               horizon, entry, stop, target, thesis, synthesizer, model, provenance, injection_flags, event_json,
               legacy_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                s.signal_id,
                _iso(s.ts_event),
                _iso(s.as_of),
                s.symbol,
                s.asset_class.value,
                s.direction.value,
                s.conviction,
                s.horizon,
                s.levels.entry,
                s.levels.stop,
                s.levels.target,
                s.thesis,
                s.provenance.synthesizer,
                s.provenance.model,
                s.provenance.model_dump_json(),
                json.dumps(s.injection_flags),
                s.model_dump_json(),
                legacy_id,
            ),
        )

    def insert_alert(self, alert: RadarAlertEvent, sinks: Sequence[str] = (), *, legacy_id: int | None = None) -> None:
        with self._session() as conn:
            self._insert_alert(conn, alert, sinks, signal_id=None, legacy_id=legacy_id)

    def insert_alert_unless_recent(self, alert: RadarAlertEvent, sinks: Sequence[str], since: datetime) -> bool:
        """Queue ``alert`` unless one of its kind was created after ``since``: check and insert in one write
        transaction, so two processes (the scheduler and a manual run) cannot both send the daily digest."""
        with self._session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT 1 FROM alerts WHERE kind = ? AND created_at > ? LIMIT 1", (alert.kind, _iso(since))
            ).fetchone()
            if row:
                return False
            self._insert_alert(conn, alert, sinks, signal_id=None)
            return True

    def insert_trigger_alert(self, alert: RadarAlertEvent, sinks: Sequence[str] = ()) -> bool:
        """Close a signal with its first STOP/TARGET event and queue the alert atomically. False if already closed."""
        if alert.trigger is None:
            raise ValueError("a trigger alert needs trigger info")
        with self._session() as conn:
            conn.execute("BEGIN IMMEDIATE")  # check-then-insert must not interleave with another process
            if conn.execute("SELECT 1 FROM trigger_fired WHERE signal_id = ?", (alert.trigger.signal_id,)).fetchone():
                return False
            if self._superseded(conn, alert.trigger.signal_id):  # R2b-09: a newer alerted signal replaced it
                return False
            conn.execute(
                "INSERT INTO trigger_fired (signal_id, kind, fired_at) VALUES (?,?,?)",
                (alert.trigger.signal_id, alert.trigger.trigger, _iso(alert.trigger.crossed_at)),
            )
            self._insert_alert(conn, alert, sinks, signal_id=alert.trigger.signal_id)
        return True

    def _insert_alert(
        self,
        conn: sqlite3.Connection,
        a: RadarAlertEvent,
        sinks: Sequence[str],
        *,
        signal_id: str | None,
        legacy_id: int | None = None,
    ) -> None:
        sid = signal_id or a.signal_id or (a.trigger.signal_id if a.trigger else None)
        conn.execute(
            """INSERT OR IGNORE INTO alerts (alert_id, created_at, kind, symbol, direction, signal_id, event_json,
               legacy_id) VALUES (?,?,?,?,?,?,?,?)""",
            (
                a.alert_id,
                _iso(a.ts_event),
                a.kind,
                a.symbol,
                a.direction.value if a.direction else None,
                sid,
                a.model_dump_json(),
                legacy_id,
            ),
        )
        for sink in sinks:
            conn.execute(
                "INSERT OR IGNORE INTO alert_deliveries (alert_id, sink, next_attempt_at) VALUES (?,?,?)",
                (a.alert_id, sink, _iso(a.ts_event)),
            )

    @staticmethod
    def _signal(row: sqlite3.Row) -> RadarSignalEvent:
        return RadarSignalEvent.model_validate_json(row["event_json"])

    def get_signal(self, signal_id: str) -> RadarSignalEvent | None:
        with self._session() as conn:
            row = conn.execute("SELECT event_json FROM signals WHERE signal_id = ?", (signal_id,)).fetchone()
        return self._signal(row) if row else None

    def latest_for_symbol(self, symbol: str) -> RadarSignalEvent | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT event_json FROM signals WHERE symbol = ? ORDER BY created_at DESC, signal_id DESC LIMIT 1",
                (symbol,),
            ).fetchone()
        return self._signal(row) if row else None

    def query_signals(
        self,
        *,
        symbols: Sequence[str] | None = None,
        asset_class: str | None = None,
        directions: Sequence[str] | None = None,
        min_conviction: float = 0.0,
        since: datetime | None = None,
        until: datetime | None = None,
        cursor: tuple[str, str] | None = None,
        limit: int = 20,
    ) -> list[RadarSignalEvent]:
        """Newest first. ``cursor`` is the (created_at, signal_id) of the last row of the previous page."""
        clauses: list[str] = ["conviction >= ?"]
        params: list[Any] = [min_conviction]
        if symbols:
            clauses.append(f"symbol IN ({','.join('?' for _ in symbols)})")
            params += [s.upper() for s in symbols]
        if asset_class:
            clauses.append("asset_class = ?")
            params.append(asset_class)
        if directions:
            clauses.append(f"direction IN ({','.join('?' for _ in directions)})")
            params += list(directions)
        if since:
            clauses.append("created_at >= ?")
            params.append(_iso(since))
        if until:
            clauses.append("created_at <= ?")
            params.append(_iso(until))
        if cursor:
            clauses.append("(created_at < ? OR (created_at = ? AND signal_id < ?))")
            params += [cursor[0], cursor[0], cursor[1]]
        where = " AND ".join(clauses)
        sql = f"SELECT event_json FROM signals WHERE {where} ORDER BY created_at DESC, signal_id DESC LIMIT ?"  # noqa: S608
        with self._session() as conn:
            rows = conn.execute(sql, [*params, limit]).fetchall()
        return [self._signal(r) for r in rows]

    def open_directional_signals(self, now: datetime, max_age: timedelta) -> list[RadarSignalEvent]:
        """The levels people were told about: directional signals that were ALERTED, younger than ``max_age``,
        whose stop/target has not fired yet, and that no newer alerted signal for the symbol has replaced.

        A later re-read that was not alerted (inside the dedupe window, or neutral) changes nothing here: the
        watcher keeps watching the alerted stop and target until one of them fires or the horizon ends."""
        with self._session() as conn:
            rows = conn.execute(
                """SELECT s.event_json FROM signals s
                   WHERE s.direction IN ('long','short') AND s.created_at >= ?
                     AND EXISTS (SELECT 1 FROM alerts a WHERE a.signal_id = s.signal_id AND a.kind = 'signal')
                     AND NOT EXISTS (SELECT 1 FROM trigger_fired f WHERE f.signal_id = s.signal_id)
                     AND NOT EXISTS (
                         SELECT 1 FROM signals n JOIN alerts na ON na.signal_id = n.signal_id AND na.kind = 'signal'
                         WHERE n.symbol = s.symbol
                           AND (n.created_at > s.created_at
                                OR (n.created_at = s.created_at AND n.signal_id > s.signal_id)))
                   ORDER BY s.created_at""",
                (_iso(now - max_age),),
            ).fetchall()
        return [self._signal(r) for r in rows]

    @staticmethod
    def _superseded(conn: sqlite3.Connection, signal_id: str) -> bool:
        row = conn.execute(
            """SELECT 1 FROM signals s WHERE s.signal_id = ? AND EXISTS (
                   SELECT 1 FROM signals n JOIN alerts na ON na.signal_id = n.signal_id AND na.kind = 'signal'
                   WHERE n.symbol = s.symbol
                     AND (n.created_at > s.created_at
                          OR (n.created_at = s.created_at AND n.signal_id > s.signal_id)))""",
            (signal_id,),
        ).fetchone()
        return row is not None

    def signal_count(self) -> int:
        with self._session() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0])

    # -------------------------------------------------------------- alerts / deliveries / cursors
    def alert_recent(
        self, kind: str, symbol: str | None, direction: str | None, window: timedelta, now: datetime | None = None
    ) -> bool:
        now = now or utcnow()
        with self._session() as conn:
            return self._alert_recent(conn, kind, symbol, direction, now - window)

    @staticmethod
    def _alert_recent(
        conn: sqlite3.Connection, kind: str, symbol: str | None, direction: str | None, since: datetime
    ) -> bool:
        row = conn.execute(
            """SELECT 1 FROM alerts WHERE kind = ? AND symbol IS ? AND direction IS ? AND created_at > ? LIMIT 1""",
            (kind, symbol, direction, _iso(since)),
        ).fetchone()
        return row is not None

    def alerts_for_kind_since(self, kind: str, since: datetime) -> int:
        with self._session() as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM alerts WHERE kind = ? AND created_at > ?", (kind, _iso(since))
                ).fetchone()[0]
            )

    def get_alert(self, alert_id: str) -> RadarAlertEvent | None:
        with self._session() as conn:
            row = conn.execute("SELECT event_json FROM alerts WHERE alert_id = ?", (alert_id,)).fetchone()
        return RadarAlertEvent.model_validate_json(row["event_json"]) if row else None

    def due_deliveries(
        self, now: datetime, sink: str | None = None, limit: int = 100, *, sinks: Sequence[str] | None = None
    ) -> list[tuple[str, str, int]]:
        """Pending deliveries due by ``now``; ``sinks`` restricts them to the sinks a dispatcher actually has."""
        sql = "SELECT alert_id, sink, attempts FROM alert_deliveries WHERE status = 'pending' AND next_attempt_at <= ?"
        params: list[Any] = [_iso(now)]
        if sink:
            sql += " AND sink = ?"
            params.append(sink)
        if sinks is not None:
            if not sinks:
                return []
            sql += f" AND sink IN ({','.join('?' for _ in sinks)})"
            params.extend(sinks)
        with self._session() as conn:
            rows = conn.execute(sql + " ORDER BY next_attempt_at LIMIT ?", [*params, limit]).fetchall()
        return [(r["alert_id"], r["sink"], int(r["attempts"])) for r in rows]

    def claim_deliveries(
        self, now: datetime, *, owner: str, sinks: Sequence[str], limit: int = 100, lease_s: float = 120.0
    ) -> list[tuple[str, str, int]]:
        """Claim due deliveries for one dispatcher: pending rows due by ``now`` plus rows whose lease expired (a
        dispatcher died mid-send). Claimed rows are ``sending`` until marked, so two dispatchers never send the
        same row at the same time."""
        if not sinks:
            return []
        marks = ",".join("?" for _ in sinks)
        with self._session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                f"""SELECT alert_id, sink, attempts, status FROM alert_deliveries
                    WHERE sink IN ({marks}) AND (
                        (status = 'pending' AND next_attempt_at <= ?)
                        OR (status = 'sending' AND lease_until <= ?))
                    ORDER BY next_attempt_at LIMIT ?""",  # noqa: S608 - only "?" placeholders are interpolated
                [*sinks, _iso(now), _iso(now), limit],
            ).fetchall()
            until = _iso(now + timedelta(seconds=lease_s))
            out = []
            for r in rows:
                # taking over an expired lease counts as an attempt: if the send itself kills the process, the
                # row must not be retried forever (N8)
                reclaimed = 1 if r["status"] == "sending" else 0
                conn.execute(
                    """UPDATE alert_deliveries SET status='sending', lease_until=?, lease_owner=?,
                       attempts=attempts+? WHERE alert_id=? AND sink=?""",
                    (until, owner, reclaimed, r["alert_id"], r["sink"]),
                )
                out.append((r["alert_id"], r["sink"], int(r["attempts"]) + reclaimed))
        return out

    def renew_lease(self, alert_id: str, sink: str, owner: str, now: datetime, lease_s: float) -> bool:
        """Extend this dispatcher's lease right before a send; False if the row is no longer ours."""
        with self._session() as conn:
            cur = conn.execute(
                """UPDATE alert_deliveries SET lease_until=? WHERE alert_id=? AND sink=? AND status='sending'
                   AND lease_owner=?""",
                (_iso(now + timedelta(seconds=lease_s)), alert_id, sink, owner),
            )
            return cur.rowcount == 1

    _OPEN = "status IN ('pending','sending') AND (lease_owner IS NULL OR lease_owner IS ?)"

    def mark_delivered(self, alert_id: str, sink: str, now: datetime, *, owner: str | None = None) -> bool:
        """Delivered, unless the row was already settled or another dispatcher holds it (returns False)."""
        with self._session() as conn:
            cur = conn.execute(
                f"""UPDATE alert_deliveries SET status='delivered', attempts=attempts+1, delivered_at=?,
                    last_error=NULL, lease_until=NULL, lease_owner=NULL
                    WHERE alert_id=? AND sink=? AND {self._OPEN}""",  # noqa: S608 - constant SQL text
                (_iso(now), alert_id, sink, owner),
            )
            return cur.rowcount == 1

    def mark_failed(
        self, alert_id: str, sink: str, error: str, next_attempt: datetime | None, *, owner: str | None = None
    ) -> bool:
        """Back to ``pending`` with a retry time, or ``dead``; never touches a settled (delivered/dead) row."""
        status, when = ("dead", None) if next_attempt is None else ("pending", _iso(next_attempt))
        with self._session() as conn:
            cur = conn.execute(
                f"""UPDATE alert_deliveries SET status=?, attempts=attempts+1, last_error=?,
                    next_attempt_at=COALESCE(?, next_attempt_at), lease_until=NULL, lease_owner=NULL
                    WHERE alert_id=? AND sink=? AND {self._OPEN}""",  # noqa: S608 - constant SQL text
                (status, error[:500], when, alert_id, sink, owner),
            )
            return cur.rowcount == 1

    def delivery_status(self, alert_id: str) -> dict[str, dict[str, Any]]:
        """Per-sink delivery state: status, attempts, next_attempt_at, delivered_at (datetimes) and last_error."""
        with self._session() as conn:
            rows = conn.execute("SELECT * FROM alert_deliveries WHERE alert_id = ?", (alert_id,)).fetchall()

        def ts(value: str | None) -> datetime | None:
            return datetime.fromisoformat(value) if value else None

        return {
            r["sink"]: {
                "status": r["status"],
                "attempts": int(r["attempts"]),
                "last_error": r["last_error"],
                "next_attempt_at": ts(r["next_attempt_at"]),
                "delivered_at": ts(r["delivered_at"]),
            }
            for r in rows
        }

    # The alert feed pages on the alert's rowid, which SQLite assigns at insert inside the single writer
    # transaction: it is the commit order. An alert stamped earlier but committed later (a slow sweep behind a
    # trigger) still gets a higher rowid, so a cursor can never skip it. Imported legacy alerts are history:
    # they are never served as new.
    def alerts_after(
        self, seq: int, *, kinds: Sequence[str] | None = None, limit: int = 50, include_imported: bool = False
    ) -> list[tuple[int, RadarAlertEvent]]:
        """(seq, alert) pairs with seq > ``seq``, in commit order."""
        clauses: list[str] = ["rowid > ?"] if include_imported else ["rowid > ?", "legacy_id IS NULL"]
        params: list[Any] = [seq]
        if kinds:
            clauses.append(f"kind IN ({','.join('?' for _ in kinds)})")
            params += list(kinds)
        sql = f"SELECT rowid AS seq, event_json FROM alerts WHERE {' AND '.join(clauses)} ORDER BY rowid LIMIT ?"  # noqa: S608
        with self._session() as conn:
            rows = conn.execute(sql, [*params, limit]).fetchall()
        return [(int(r["seq"]), RadarAlertEvent.model_validate_json(r["event_json"])) for r in rows]

    def alert_head(self) -> int:
        """The seq of the newest alert (0 if none)."""
        with self._session() as conn:
            return int(conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM alerts").fetchone()[0])

    def get_cursor(self, consumer_key: str) -> int | None:
        with self._session() as conn:
            row = conn.execute("SELECT last_seq FROM alert_cursors WHERE consumer_id = ?", (consumer_key,)).fetchone()
        return int(row[0]) if row else None

    def set_cursor(self, consumer_key: str, seq: int, alert_id: str = "") -> None:
        """Move a cursor forward only: two concurrent polls can finish in any order, and the slower one must
        not move the cursor back (which would serve alerts twice)."""
        now = _iso(utcnow())
        with self._session() as conn:
            conn.execute(
                """INSERT INTO alert_cursors (consumer_id, last_created_at, last_alert_id, updated_at, last_seq)
                   VALUES (?,?,?,?,?) ON CONFLICT(consumer_id) DO UPDATE SET
                   last_seq=MAX(COALESCE(alert_cursors.last_seq, 0), excluded.last_seq),
                   last_alert_id=CASE WHEN excluded.last_seq >= COALESCE(alert_cursors.last_seq, 0)
                                      THEN excluded.last_alert_id ELSE alert_cursors.last_alert_id END,
                   updated_at=excluded.updated_at""",
                (consumer_key, now, alert_id, now, seq),
            )

    def cursor_count(self, prefix: str) -> int:
        with self._session() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM alert_cursors WHERE substr(consumer_id, 1, ?) = ?", (len(prefix), prefix)
            ).fetchone()
        return int(row[0])

    # -------------------------------------------------------------- watchlist
    def watchlist(self) -> list[tuple[str, str]]:
        with self._session() as conn:
            rows = conn.execute("SELECT asset_class, symbol FROM watchlist ORDER BY asset_class, symbol").fetchall()
        return [(r[0], r[1]) for r in rows]

    def seed_watchlist(self, crypto: Sequence[str], equities: Sequence[str]) -> None:
        if self.watchlist():
            return
        for s in crypto:
            self.add_to_watchlist(s, "crypto", "config")
        for s in equities:
            self.add_to_watchlist(s, "equity", "config")

    def add_to_watchlist(self, symbol: str, asset_class: str, source: str) -> bool:
        with self._session() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO watchlist (symbol, asset_class, added_at, source) VALUES (?,?,?,?)",
                (symbol.upper(), asset_class, _iso(utcnow()), source),
            )
            return cur.rowcount > 0

    def operators_class(self, symbol: str) -> str | None:
        """What ``symbol`` is ("crypto" or "equity") by the operator's word: the configuration or the command line.
        None when it is not on the watchlist, or an agent put it there (R4r1-24)."""
        with self._session() as conn:
            row = conn.execute(
                "SELECT asset_class FROM watchlist WHERE symbol = ? AND source != ?", (symbol.upper(), BY_AGENT)
            ).fetchone()
        return str(row[0]) if row else None

    def remove_from_watchlist(self, symbol: str) -> bool:
        with self._session() as conn:
            return conn.execute("DELETE FROM watchlist WHERE symbol = ?", (symbol.upper(),)).rowcount > 0

    # -------------------------------------------------------------- mentions / triggers / fingerprints
    def record_mentions(self, counts: dict[str, int], now: datetime) -> None:
        with self._session() as conn:
            conn.executemany(
                "INSERT INTO mention_counts (created_at, ticker, count) VALUES (?,?,?)",
                [(_iso(now), t, c) for t, c in sorted(counts.items())],
            )

    def recent_items(self, kinds: Sequence[str], since: datetime, limit: int = 200) -> list[dict[str, Any]]:
        """Recently collected raw items of the given kinds, newest first (payloads are already sanitised)."""
        sql = (
            f"SELECT collector, kind, symbol, content_hash, fetched_at, published_at, payload, injection_flags "  # noqa: S608
            f"FROM raw_items WHERE kind IN ({','.join('?' for _ in kinds)}) AND fetched_at >= ? "
            f"ORDER BY fetched_at DESC, id DESC LIMIT ?"
        )
        with self._session() as conn:
            rows = conn.execute(sql, [*kinds, _iso(since), limit]).fetchall()
        return [
            dict(r) | {"payload": json.loads(r["payload"]), "injection_flags": json.loads(r["injection_flags"])}
            for r in rows
        ]

    def signals_for_symbol(self, symbol: str, limit: int = 20) -> list[RadarSignalEvent]:
        with self._session() as conn:
            rows = conn.execute(
                "SELECT event_json FROM signals WHERE symbol = ? ORDER BY created_at DESC, signal_id DESC LIMIT ?",
                (symbol.upper(), limit),
            ).fetchall()
        return [self._signal(r) for r in rows]

    def mention_avg_24h(self, ticker: str, now: datetime) -> float | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT AVG(count) FROM mention_counts WHERE ticker = ? AND created_at > ? AND created_at < ?",
                (ticker, _iso(now - timedelta(hours=24)), _iso(now - timedelta(minutes=10))),
            ).fetchone()
        return float(row[0]) if row and row[0] is not None else None

    def trigger_seen(self, signal_id: str, kind: str | None = None) -> bool:
        sql, params = "SELECT 1 FROM trigger_fired WHERE signal_id = ?", [signal_id]
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind)
        with self._session() as conn:
            return conn.execute(sql, params).fetchone() is not None

    def mark_trigger(self, signal_id: str, kind: str, now: datetime) -> bool:
        with self._session() as conn:
            return (
                conn.execute(
                    "INSERT OR IGNORE INTO trigger_fired (signal_id, kind, fired_at) VALUES (?,?,?)",
                    (signal_id, kind, _iso(now)),
                ).rowcount
                > 0
            )

    def fingerprint_get(self, symbol: str) -> tuple[str | None, float | None]:
        with self._session() as conn:
            row = conn.execute("SELECT fingerprint, price FROM context_fp WHERE symbol = ?", (symbol,)).fetchone()
        return (row[0], row[1]) if row else (None, None)

    def fingerprint_set(self, symbol: str, fingerprint: str, price: float | None, now: datetime) -> None:
        with self._session() as conn:
            conn.execute(
                """INSERT INTO context_fp (symbol, fingerprint, price, updated_at) VALUES (?,?,?,?)
                            ON CONFLICT(symbol) DO UPDATE SET fingerprint=excluded.fingerprint, price=excluded.price,
                            updated_at=excluded.updated_at""",
                (symbol, fingerprint, price, _iso(now)),
            )

    # -------------------------------------------------------------- prices + evaluations
    def record_price(
        self,
        symbol: str,
        ts: datetime,
        price: float,
        source: str,
        *,
        quoted_at: datetime | None = None,
        asset_class: str = "",
    ) -> None:
        """A price the radar fetched at ``ts``, quoted (last traded) at ``quoted_at``: a delayed or after-hours
        quote is older than its fetch (R4-01). Without a quote time the price is taken as quoted when fetched,
        which only a live market (crypto) justifies; a quote time after the fetch is clamped to it.
        ``asset_class``: what was priced ("": the source does not say)."""
        quoted = ts if quoted_at is None else min(ensure_utc(quoted_at), ensure_utc(ts))
        with self._session() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO price_snapshots (symbol, ts, price, source, quoted_at, asset_class)
                   VALUES (?,?,?,?,?,?)""",
                (symbol.upper(), _iso(ts), float(price), source, _iso(quoted), asset_class),
            )

    def price_series(
        self, symbol: str, since: datetime, until: datetime | None = None, *, asset_class: str | None = None
    ) -> list[tuple[datetime, float]]:
        """Prices by the time they were quoted, from ``since``, one per quote time (a stale quote fetched again
        and again is one observation), limited to what the radar had recorded by ``until`` (the caller's "now",
        which keeps replays and SimClock runs causal). ``asset_class``: not those known to be of the other kind."""
        sql, params = (
            "SELECT quoted_at, price, MIN(ts) FROM price_snapshots WHERE symbol = ? AND quoted_at >= ?",
            [symbol.upper(), _iso(since)],
        )
        if until is not None:
            sql += " AND ts <= ? AND quoted_at <= ?"
            params += [_iso(until), _iso(until)]
        if asset_class is not None:
            sql += " AND asset_class IN ('', ?)"
            params.append(asset_class)
        with self._session() as conn:
            rows = conn.execute(sql + " GROUP BY quoted_at ORDER BY quoted_at", params).fetchall()
        return [(datetime.fromisoformat(r[0]), float(r[1])) for r in rows]

    def latest_item(self, kind: str, symbol: str, now: datetime) -> dict[str, Any] | None:
        """The newest raw item of ``kind`` for ``symbol`` known by ``now`` (knowledge time, not fetch time)."""
        with self._session() as conn:
            row = conn.execute(
                """SELECT collector, kind, symbol, fetched_at, published_at, knowledge_ts, payload, injection_flags
                   FROM raw_items WHERE kind = ? AND symbol = ? AND knowledge_ts <= ?
                   ORDER BY knowledge_ts DESC, id DESC LIMIT 1""",
                (kind, symbol.upper(), _iso(now)),
            ).fetchone()
        if row is None:
            return None
        return dict(row) | {
            "payload": json.loads(row["payload"]),
            "injection_flags": json.loads(row["injection_flags"]),
        }

    def first_quote(
        self, symbol: str, start: datetime, end: datetime, *, known_by: datetime | None = None
    ) -> tuple[datetime, float] | None:
        """The first price quoted in [``start``, ``end``], with its quote time: the first price anyone could
        have dealt at once ``start`` had passed (a quote from before ``start`` never qualifies, however late it
        was fetched). Only snapshots recorded by ``known_by`` count, so an evaluation at a past "now" is causal."""
        sql = (  # a price that is not finite and positive is no quote (R5-04: a legacy 0 or Infinity)
            "SELECT quoted_at, price FROM price_snapshots WHERE symbol = ? AND quoted_at >= ? AND quoted_at <= ?"
            " AND price > 0 AND price <= 1.7976931348623157e308"
        )
        params: list[Any] = [symbol.upper(), _iso(start), _iso(end)]
        if known_by is not None:
            sql += " AND ts <= ?"
            params.append(_iso(known_by))
        with self._session() as conn:
            row = conn.execute(sql + " ORDER BY quoted_at, ts LIMIT 1", params).fetchone()
        return (datetime.fromisoformat(row[0]), float(row[1])) if row else None

    def unsettled_signals(
        self, horizons_s: Sequence[int], created_by: datetime, *, page: int = 500
    ) -> Iterator[list[tuple[RadarSignalEvent, frozenset[int]]]]:
        """Pages of directional signals created by ``created_by`` with a horizon not yet settled (neither scored
        nor recorded as unscored), each with the horizons already settled, in id order, paged through in SQL with
        no cap (R4-03): however many signals there are and however old the backlog, none is skipped."""
        wanted = sorted(set(horizons_s))
        marks = ",".join("?" for _ in wanted)
        after = ""
        while True:
            with self._session() as conn:
                rows = conn.execute(
                    f"""SELECT s.signal_id, s.event_json,
                          (SELECT group_concat(h) FROM (
                               SELECT e.horizon_s AS h FROM evaluations e WHERE e.signal_id = s.signal_id
                               UNION SELECT u.horizon_s FROM unscored_evaluations u
                               WHERE u.signal_id = s.signal_id)) AS settled
                        FROM signals s
                        WHERE s.direction IN ('long', 'short') AND s.created_at <= ? AND s.signal_id > ?
                          AND (SELECT COUNT(*) FROM evaluations e
                               WHERE e.signal_id = s.signal_id AND e.horizon_s IN ({marks}))
                            + (SELECT COUNT(*) FROM unscored_evaluations u
                               WHERE u.signal_id = s.signal_id AND u.horizon_s IN ({marks})) < ?
                        ORDER BY s.signal_id LIMIT ?""",  # noqa: S608 - placeholders only
                    [_iso(created_by), after, *wanted, *wanted, len(wanted), page],
                ).fetchall()
            if not rows:
                return
            yield [(self._signal(r), frozenset(int(h) for h in (r["settled"] or "").split(",") if h)) for r in rows]
            after = rows[-1]["signal_id"]

    def symbols_signalled_since(self, since: datetime) -> list[tuple[str, str]]:
        """(asset_class, symbol) of every directional signal created since ``since``: the symbols the evaluator
        still needs prices for, on the watchlist or not (R4-02)."""
        with self._session() as conn:
            rows = conn.execute(
                """SELECT DISTINCT asset_class, symbol FROM signals
                   WHERE direction IN ('long', 'short') AND created_at >= ?""",
                (_iso(since),),
            ).fetchall()
        return [(str(r[0]), str(r[1])) for r in rows]

    def upsert_evaluation(
        self, signal_id: str, horizon_s: int, entry: float, exit_: float, ret: float, net_ret: float, now: datetime
    ) -> None:
        with self._session() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO evaluations (signal_id, horizon_s, entry_price, exit_price, ret,
                            net_ret, evaluated_at) VALUES (?,?,?,?,?,?,?)""",
                (signal_id, horizon_s, entry, exit_, ret, net_ret, _iso(now)),
            )

    def upsert_unscored(self, signal_id: str, horizon_s: int, reason: str, now: datetime) -> None:
        """A signal whose horizon has elapsed without a recorded price to score it: counted, never dropped."""
        with self._session() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO unscored_evaluations (signal_id, horizon_s, reason, evaluated_at)
                   VALUES (?,?,?,?)""",
                (signal_id, horizon_s, reason, _iso(now)),
            )

    def evaluated(self, signal_id: str, horizon_s: int) -> bool:
        """Has this signal's horizon been settled (scored or recorded as unscored)? Outcomes are final."""
        with self._session() as conn:
            row = conn.execute(
                """SELECT 1 FROM evaluations WHERE signal_id = ? AND horizon_s = ? UNION ALL
                   SELECT 1 FROM unscored_evaluations WHERE signal_id = ? AND horizon_s = ? LIMIT 1""",
                (signal_id, horizon_s, signal_id, horizon_s),
            ).fetchone()
        return row is not None

    def unscored(self, horizon_s: int) -> list[dict[str, Any]]:
        with self._session() as conn:
            rows = conn.execute(
                """SELECT u.*, s.symbol FROM unscored_evaluations u JOIN signals s USING (signal_id)
                   WHERE horizon_s = ?""",
                (horizon_s,),
            ).fetchall()
        return [dict(r) for r in rows]

    def evaluations(self, horizon_s: int) -> list[dict[str, Any]]:
        with self._session() as conn:
            rows = conn.execute(
                """SELECT e.*, s.symbol, s.conviction, s.direction FROM evaluations e
                                   JOIN signals s USING (signal_id) WHERE horizon_s = ?""",
                (horizon_s,),
            ).fetchall()
        return [dict(r) for r in rows]
