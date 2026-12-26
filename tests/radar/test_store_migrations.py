"""P2-01: the radar schema."""

import sqlite3
from pathlib import Path

import pytest

from quantradar.core.storage.sqlite import applied_versions
from quantradar.radar.store import MIGRATIONS, NAMESPACE, RadarStore


def columns(db: Path, table: str) -> set[str]:
    with sqlite3.connect(db) as conn:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def test_schema_has_every_table_and_column(tmp_path: Path) -> None:
    db = tmp_path / "radar.db"
    RadarStore(db)
    assert {"content_hash", "collector", "kind", "fetched_at", "knowledge_ts", "injection_flags"} <= columns(
        db, "raw_items"
    )
    assert {"signal_id", "as_of", "provenance", "synthesizer", "injection_flags", "event_json"} <= columns(
        db, "signals"
    )
    assert {"alert_id", "signal_id", "event_json"} <= columns(db, "alerts")
    assert {"alert_id", "sink", "status", "attempts", "next_attempt_at"} <= columns(db, "alert_deliveries")
    for table in (
        "watchlist",
        "evaluations",
        "collector_runs",
        "alert_cursors",
        "trigger_fired",
        "price_snapshots",
        "mention_counts",
    ):
        assert columns(db, table), table
    assert not columns(db, "order_proposals")  # order-shaped data never lives in the radar plane
    assert applied_versions(db, NAMESPACE) == [m.version for m in MIGRATIONS]


def test_content_hash_is_unique(tmp_path: Path) -> None:
    db = tmp_path / "radar.db"
    RadarStore(db)
    with sqlite3.connect(db) as conn:
        row = (
            "c",
            "news",
            None,
            "h1",
            "2026-01-01T00:00:00.000000+00:00",
            "2026-01-01T00:00:00.000000+00:00",
            None,
            "{}",
            "[]",
        )
        conn.execute(
            "INSERT INTO raw_items (collector, kind, symbol, content_hash, fetched_at, knowledge_ts, "
            "published_at, payload, injection_flags) VALUES (?,?,?,?,?,?,?,?,?)",
            row,
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO raw_items (collector, kind, symbol, content_hash, fetched_at, knowledge_ts, "
                "published_at, payload, injection_flags) VALUES (?,?,?,?,?,?,?,?,?)",
                row,
            )


def test_opening_twice_is_idempotent(tmp_path: Path) -> None:
    db = tmp_path / "radar.db"
    RadarStore(db)
    RadarStore(db)
    assert applied_versions(db, NAMESPACE) == [m.version for m in MIGRATIONS]
