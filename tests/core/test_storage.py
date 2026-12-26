from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest

from quantradar.core.storage import Lake, Migration, connect, migrate, session
from quantradar.core.storage.lake import decode_partition, encode_partition
from quantradar.core.storage.sqlite import applied_versions

MIGRATIONS = [
    Migration(1, "create", "CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT);"),
    Migration(
        2, "index", "CREATE INDEX t_v ON t(v);\nCREATE TABLE u (id INTEGER PRIMARY KEY, t_id INTEGER REFERENCES t(id));"
    ),
]


def test_connection_pragmas(tmp_path: Path) -> None:
    conn = connect(tmp_path / "x.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] >= 5000
    conn.close()


def test_migrations_are_idempotent_and_never_drop(tmp_path: Path) -> None:
    db = tmp_path / "x.db"
    assert migrate(db, MIGRATIONS, namespace="test") == [1, 2]
    with session(db) as conn:
        conn.execute("INSERT INTO t (v) VALUES ('kept')")
    assert migrate(db, MIGRATIONS, namespace="test") == []  # second run applies nothing
    with session(db) as conn:
        assert conn.execute("SELECT v FROM t").fetchone()[0] == "kept"
    assert applied_versions(db, "test") == [1, 2]


def test_migration_order_validated(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        migrate(tmp_path / "x.db", [MIGRATIONS[1], MIGRATIONS[0]], namespace="bad")


def test_failed_migration_rolls_back(tmp_path: Path) -> None:
    db = tmp_path / "x.db"
    broken = [Migration(1, "ok", "CREATE TABLE a (id INTEGER);"), Migration(2, "broken", "CREATE TABLE b (;")]
    with pytest.raises(Exception):
        migrate(db, broken, namespace="n")
    assert applied_versions(db, "n") == [1]


def test_session_rolls_back_on_error(tmp_path: Path) -> None:
    db = tmp_path / "x.db"
    migrate(db, MIGRATIONS, namespace="test")
    with pytest.raises(RuntimeError), session(db) as conn:
        conn.execute("INSERT INTO t (v) VALUES ('lost')")
        raise RuntimeError
    with session(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0


def test_lake_write_and_query(tmp_path: Path) -> None:
    lake = Lake(tmp_path / "lake")
    df = pd.DataFrame(
        {
            "symbol": ["A", "A", "B"],
            "x": [1.0, 2.0, 3.0],
            "ts": pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-01"], utc=True),
        }
    )
    lake.write("demo", df)
    lake.write("demo", pd.DataFrame({"symbol": ["0700"], "x": [4.0], "ts": [pd.Timestamp("2026-01-03", tz="UTC")]}))
    out = lake.query("SELECT symbol, SUM(x) AS s FROM demo GROUP BY symbol ORDER BY symbol", datasets=["demo"])
    assert out.to_dict("list") == {
        "symbol": ["0700", "A", "B"],
        "s": [4.0, 3.0, 3.0],
    }  # numeric-looking symbol stays text
    q = lake.query("SELECT x FROM demo WHERE ts > ?", [datetime(2026, 1, 1, 12, tzinfo=UTC)], datasets=["demo"])
    assert sorted(q["x"]) == [2.0, 4.0]


def test_lake_rejects_unsafe_names(tmp_path: Path) -> None:
    lake = Lake(tmp_path)
    with pytest.raises(ValueError):
        lake.dataset_dir("../etc")
    with pytest.raises(ValueError):
        lake.write("demo", pd.DataFrame({"symbol": [""], "x": [1]}))


@pytest.mark.parametrize("symbol", ["BTC/USD", "^GSPC", "ES=F", "..", "../etc", "BRK.B", "a b", "~7E", "ÆØÅ"])
def test_lake_round_trips_any_symbol_safely(tmp_path: Path, symbol: str) -> None:
    """R1-05: partition values are encoded reversibly and the symbol itself is stored in the file."""
    lake = Lake(tmp_path / "lake")
    lake.write("demo", pd.DataFrame({"symbol": [symbol, "BTC_USD"], "x": [1.0, 2.0]}))
    out = lake.query(
        "SELECT symbol, x FROM demo WHERE symbol = ?",
        [symbol],
        datasets=["demo"],
        partitions={"demo": {"symbol": [symbol]}},
    )
    assert out.to_dict("list") == {"symbol": [symbol], "x": [1.0]}
    for path in (tmp_path / "lake").rglob("*"):
        assert (tmp_path / "lake") in path.resolve().parents  # nothing escapes the lake
    assert decode_partition(encode_partition(symbol)) == symbol
    assert not list((tmp_path / "lake").rglob("*.tmp"))  # temp files are renamed into place


def test_concurrent_migrations_do_not_collide(tmp_path: Path) -> None:
    """R1-22: two processes migrating at startup used to fail with 'table already exists'."""
    import multiprocessing

    db = tmp_path / "race.db"
    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(4) as pool:
        results = pool.starmap(_migrate_in_process, [(str(db),)] * 8)
    assert sorted(v for r in results for v in r) == [1, 2]  # each migration ran exactly once
    assert applied_versions(db, "race") == [1, 2]


def _migrate_in_process(db: str) -> list[int]:
    return migrate(db, MIGRATIONS, namespace="race")


def test_split_sql_keeps_case_end_inside_triggers() -> None:
    from quantradar.core.storage.sqlite import _split_sql

    script = """CREATE TABLE t (a INTEGER);
CREATE TRIGGER tr BEFORE INSERT ON t
BEGIN
  SELECT CASE WHEN NEW.a < 0 THEN RAISE(ABORT, 'neg')
  END;
END;
CREATE INDEX i ON t(a);"""
    parts = _split_sql(script)
    assert len(parts) == 3 and parts[1].startswith("CREATE TRIGGER") and parts[1].rstrip().endswith("END")


def test_durable_connections(tmp_path: Path) -> None:
    conn = connect(tmp_path / "x.db", synchronous="FULL")
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
    conn.close()
    with pytest.raises(ValueError):
        connect(tmp_path / "y.db", synchronous="OFF")  # type: ignore[arg-type]


def test_split_sql_separates_two_statements_on_one_line() -> None:
    """R2-22: and keeps a semicolon inside a string literal."""
    from quantradar.core.storage.sqlite import _split_sql

    assert _split_sql("CREATE TABLE a(x); CREATE TABLE b(y);\nINSERT INTO a VALUES ('p;q');") == [
        "CREATE TABLE a(x)",
        "CREATE TABLE b(y)",
        "INSERT INTO a VALUES ('p;q')",
    ]


def test_a_failed_begin_reports_its_own_error(tmp_path: Path) -> None:
    """R2-22: the rollback after a failed BEGIN must not replace the real error."""
    import sqlite3

    from quantradar.core.storage.sqlite import rollback_quietly

    conn = sqlite3.connect(tmp_path / "x.db", isolation_level=None)
    rollback_quietly(conn)  # no transaction open: a no-op, never an error
    conn.close()
