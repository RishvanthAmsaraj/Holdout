"""The execution plane's durable state, one SQLite file (``<data_dir>/execution.db``, WAL, ``synchronous=FULL``):
the kill-switch log, orders and their transitions, fills, pending approvals, the risk engine's history, and the
records on their way to the audit vault.

Every read-modify-write runs inside ``BEGIN IMMEDIATE`` (``write()``), so two processes cannot both move an
order or both claim an approval. A transaction waits for another process's, but not for ever, and in a halt
(``core.storage.sqlite.hurry``) only for a moment. Inside one, nothing waits for a broker or for the vault.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from quantradar.core.storage.sqlite import Migration, connect, migrate, rollback_quietly

NAMESPACE = "execution"
FILE_NAME = "execution.db"  # in the data directory
MIGRATIONS = [
    Migration(
        1,
        "execution plane",
        """
CREATE TABLE kill_switch (
    id INTEGER PRIMARY KEY,
    engaged INTEGER NOT NULL CHECK (engaged IN (0, 1)),
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    ts TEXT NOT NULL
);
CREATE TABLE orders (
    order_id TEXT PRIMARY KEY,
    client_order_id TEXT NOT NULL UNIQUE,
    intent_id TEXT NOT NULL,
    decision_id TEXT NOT NULL,
    strategy_id TEXT NOT NULL,
    strategy_version TEXT NOT NULL,
    origin TEXT NOT NULL,
    broker TEXT NOT NULL,
    broker_order_id TEXT,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity TEXT NOT NULL,
    order_type TEXT NOT NULL,
    limit_price TEXT,
    stop_price TEXT,
    tif TEXT NOT NULL,
    status TEXT NOT NULL,
    filled_quantity TEXT NOT NULL DEFAULT '0',
    avg_fill_price TEXT,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX orders_status ON orders(status);
CREATE TABLE order_transitions (
    id INTEGER PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(order_id),
    from_status TEXT,
    to_status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    ts TEXT NOT NULL
);
CREATE TABLE fills (
    fill_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(order_id),
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity TEXT NOT NULL,
    price TEXT NOT NULL,
    fees TEXT NOT NULL,
    ts TEXT NOT NULL
);
CREATE TABLE approvals (
    approval_id TEXT PRIMARY KEY,
    intent_json TEXT NOT NULL,
    decision_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'expired')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    decided_at TEXT,
    operator TEXT,
    reason TEXT,
    order_id TEXT
);
CREATE INDEX approvals_status ON approvals(status);
CREATE TABLE risk_history (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    history_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
""",
    ),
    Migration(
        2,
        "which parameter set decided an order, the price it was checked at, and what it is for",
        """
ALTER TABLE orders ADD COLUMN strategy_params_hash TEXT NOT NULL DEFAULT '';
ALTER TABLE orders ADD COLUMN reference_price TEXT;
ALTER TABLE orders ADD COLUMN purpose TEXT NOT NULL DEFAULT 'trade';
""",
    ),
    Migration(
        3,
        "where and when an order was sent, records stored with what they record, and an account's equity by day",
        """
ALTER TABLE orders ADD COLUMN venue TEXT NOT NULL DEFAULT '';
ALTER TABLE orders ADD COLUMN account TEXT NOT NULL DEFAULT '';
ALTER TABLE orders ADD COLUMN approved_at TEXT NOT NULL DEFAULT '';
ALTER TABLE orders ADD COLUMN sent_at TEXT;
ALTER TABLE fills ADD COLUMN mode TEXT NOT NULL DEFAULT '';
UPDATE fills SET mode = (SELECT o.mode FROM orders o WHERE o.order_id = fills.order_id);
CREATE INDEX fills_mode ON fills(mode);
CREATE INDEX fills_order ON fills(order_id);
CREATE TABLE outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id TEXT NOT NULL UNIQUE,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE vault_mark (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    seq INTEGER NOT NULL,
    transitions INTEGER NOT NULL,
    fills INTEGER NOT NULL
);
INSERT INTO vault_mark (id, seq, transitions, fills) VALUES (
    1, 0, (SELECT COALESCE(MAX(id), 0) FROM order_transitions), (SELECT COALESCE(MAX(rowid), 0) FROM fills)
);
CREATE TABLE equity_days (
    mode TEXT NOT NULL,
    day TEXT NOT NULL,
    first TEXT NOT NULL,
    last TEXT NOT NULL,
    high TEXT NOT NULL,
    PRIMARY KEY (mode, day)
);
""",
    ),
    Migration(
        4,
        "equity by account, the book as it was last seen, and what a halt left undone",
        """
ALTER TABLE equity_days RENAME COLUMN mode TO account;
CREATE TABLE books_seen (
    mode TEXT PRIMARY KEY,
    at TEXT NOT NULL,
    book TEXT NOT NULL
);
CREATE TABLE halt_reports (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    report TEXT NOT NULL
);
""",
    ),
]


class ExecutionStore:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        migrate(self.path, MIGRATIONS, namespace=NAMESPACE)

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """A write transaction taken up front (``BEGIN IMMEDIATE``), durable on commit."""
        conn = connect(self.path, synchronous="FULL")
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            rollback_quietly(conn)
            raise
        finally:
            conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = connect(self.path)
        try:
            yield conn
        finally:
            conn.close()
