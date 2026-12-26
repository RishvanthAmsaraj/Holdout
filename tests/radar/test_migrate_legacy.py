"""P2-01: `quantradar radar migrate --from <legacy radar.db>` (idempotent, read-only on the source)."""

import hashlib
import json
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from quantradar.app.cli import app
from quantradar.core.types import Direction
from quantradar.radar.legacy_migrate import migrate_legacy
from quantradar.radar.store import RadarStore


@pytest.fixture
def legacy_db(tmp_path: Path, fixtures_dir: Path) -> Path:
    db = tmp_path / "legacy" / "radar.db"
    db.parent.mkdir()
    with sqlite3.connect(db) as conn:
        conn.executescript((fixtures_dir / "legacy_radar.sql").read_text())
    return db


def test_migration_imports_everything_and_is_idempotent(tmp_path: Path, legacy_db: Path) -> None:
    before = hashlib.sha256(legacy_db.read_bytes()).hexdigest()
    store = RadarStore(tmp_path / "radar.db")
    first = migrate_legacy(legacy_db, store)
    assert (first.signals, first.alerts, first.mentions, first.triggers, first.prices) == (3, 3, 3, 1, 2)
    assert any("signal #4" in s for s in first.skipped)  # conviction 1.5 is not a valid signal
    second = migrate_legacy(legacy_db, store)
    assert (second.signals, second.alerts, second.mentions, second.triggers, second.prices) == (0, 0, 0, 0, 0)
    assert store.signal_count() == 3
    assert hashlib.sha256(legacy_db.read_bytes()).hexdigest() == before  # opened read-only


def test_migrated_records_are_typed_and_sanitised(tmp_path: Path, legacy_db: Path) -> None:
    store = RadarStore(tmp_path / "radar.db")
    migrate_legacy(legacy_db, store)
    btc = store.latest_for_symbol("BTC")
    assert btc and btc.direction is Direction.LONG and btc.levels.stop == 94000 and btc.provenance.model == "llama3.1"
    nvda = store.latest_for_symbol("NVDA")
    assert nvda and nvda.levels.entry is None  # a short with stop < entry is inconsistent: levels dropped
    assert any(f.startswith("thesis:") for f in nvda.injection_flags)
    assert store.trigger_seen(btc.signal_id, "STOP")  # trigger_fired maps legacy ids to the new signal ids
    kinds = sorted((a for _, a in store.alerts_after(0, limit=10, include_imported=True)), key=lambda a: a.ts_event)
    assert store.alerts_after(0, limit=10) == []  # imported history is never served as new alerts
    assert [a.kind for a in kinds] == ["signal", "trigger", "digest"]
    trigger = kinds[1]
    assert trigger.trigger and trigger.trigger.signal_id == btc.signal_id and trigger.trigger.level == 94000.0
    assert "Suggested max risk" not in json.dumps([a.model_dump(mode="json") for a in kinds])
    assert store.due_deliveries(kinds[-1].ts_event, limit=10) == []  # history is never re-sent
    assert store.mention_avg_24h("BTC", btc.ts_event + timedelta(hours=1)) is not None  # mention rows came across


def test_cli_migrate(tmp_path: Path, legacy_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QR_DATA_DIR", str(tmp_path / "data"))
    result = CliRunner().invoke(app, ["radar", "migrate", "--from", str(legacy_db)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["signals"] == 3
    again = CliRunner().invoke(app, ["radar", "migrate", "--from", str(legacy_db)])
    assert json.loads(again.output)["signals"] == 0
