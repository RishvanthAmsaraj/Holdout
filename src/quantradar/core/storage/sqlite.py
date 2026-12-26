"""SQLite helpers: WAL, busy timeout, foreign keys, deterministic close, and append-only migrations.

``migrate()`` is idempotent: running it twice applies nothing the second time. Migrations never DROP
data on boot (the legacy radar wiped its fingerprint cache on every start).
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from quantradar.core.clock import utcnow

Synchronous = Literal["NORMAL", "FULL"]
WAIT_S = 30.0  # how long a statement waits for another process's transaction
_patience: ContextVar[float] = ContextVar("patience", default=WAIT_S)


@contextmanager
def hurry(wait_s: float) -> Iterator[None]:
    """Within it, this thread's database calls wait no longer than ``wait_s`` for other processes: a halt has no time
    for them."""
    token = _patience.set(wait_s)
    try:
        yield
    finally:
        _patience.reset(token)


def connect(
    path: Path | str, *, timeout_s: float | None = None, synchronous: Synchronous = "NORMAL"
) -> sqlite3.Connection:
    """``synchronous="FULL"`` for state that must survive power loss (orders, approvals, kill switch)."""
    if synchronous not in ("NORMAL", "FULL"):
        raise ValueError("synchronous must be NORMAL or FULL")
    timeout_s = _patience.get() if timeout_s is None else timeout_s
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=timeout_s)
    conn.row_factory = sqlite3.Row
    # Switching the journal mode needs an exclusive lock SQLite does not wait for, so several processes
    # opening a fresh database at once can lose that race with "database is locked" (R1-22). Retry it
    # briefly; after the switch, the busy timeout set on connect covers every later wait.
    for attempt in range(1, 21):
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            break
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == 20:
                raise
            time.sleep(0.05 * attempt)
    conn.execute(f"PRAGMA busy_timeout={int(timeout_s * 1000)}")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(f"PRAGMA synchronous={synchronous}")
    return conn


@contextmanager
def session(path: Path | str, *, synchronous: Synchronous = "NORMAL") -> Iterator[sqlite3.Connection]:
    """Open a connection, commit on success, roll back on error, and always close."""
    conn = connect(path, synchronous=synchronous)
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str


_VERSION_TABLE = """
CREATE TABLE IF NOT EXISTS schema_version (
    namespace TEXT NOT NULL,
    version INTEGER NOT NULL,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL,
    PRIMARY KEY (namespace, version)
)
"""


def applied_versions(path: Path | str, namespace: str) -> list[int]:
    with session(path) as conn:
        conn.execute(_VERSION_TABLE)
        rows = conn.execute(
            "SELECT version FROM schema_version WHERE namespace = ? ORDER BY version", (namespace,)
        ).fetchall()
    return [int(r[0]) for r in rows]


def migrate(path: Path | str, migrations: Sequence[Migration], *, namespace: str) -> list[int]:
    """Apply pending migrations in order inside one transaction each. Returns the versions applied.

    Safe when several processes start at once: the applied check is repeated inside ``BEGIN IMMEDIATE``
    (which serialises writers), so a migration another process just applied is skipped, not re-run.
    """
    versions = [m.version for m in migrations]
    if versions != sorted(versions) or len(set(versions)) != len(versions):
        raise ValueError(f"{namespace}: migration versions must be unique and increasing")
    done = set(applied_versions(path, namespace))
    applied: list[int] = []
    for m in migrations:
        if m.version in done:
            continue
        conn = connect(path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute(
                "SELECT 1 FROM schema_version WHERE namespace = ? AND version = ?", (namespace, m.version)
            ).fetchone():
                conn.execute("ROLLBACK")
                continue
            for statement in _split_sql(m.sql):
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_version (namespace, version, name, applied_at) VALUES (?,?,?,?)",
                (namespace, m.version, m.name, utcnow().isoformat()),
            )
            conn.execute("COMMIT")
        except BaseException:
            rollback_quietly(conn)  # never let a failed ROLLBACK hide the error that caused it
            raise
        finally:
            conn.close()
        applied.append(m.version)
    return applied


def rollback_quietly(conn: sqlite3.Connection) -> None:
    """ROLLBACK if a transaction is open; a failure here (e.g. BEGIN itself failed) is not the error to report."""
    try:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def _split_sql(sql: str) -> list[str]:
    """Split a script into complete statements using SQLite's own parser (``sqlite3.complete_statement``).

    The script is cut at every ``;`` and a statement ends only where SQLite says it is complete, so trigger
    bodies, ``CASE ... END;`` and semicolons inside string literals stay intact, and two statements on one
    line are still two statements."""
    statements, buf = [], ""
    pieces = sql.split(";")
    for i, piece in enumerate(pieces):
        buf += piece + (";" if i < len(pieces) - 1 else "")
        if buf.strip() and sqlite3.complete_statement(buf):
            stmt = buf.strip().rstrip(";").strip()
            if stmt:
                statements.append(stmt)
            buf = ""
    tail = buf.strip().rstrip(";").strip()
    if tail:
        statements.append(tail)
    return statements
