"""P4-11: the drop copy. Every radar signal (with a hash of its rationale), every risk evaluation, approval,
order transition, fill and kill-switch action lands in the one tamper-evident audit vault, and
``quantradar audit verify`` passes on such a run and fails once anything in it is edited."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from quantradar.app.cli import app
from quantradar.core.audit import AuditVault
from quantradar.core.clock import SimClock
from quantradar.core.config import Settings
from quantradar.core.types import Decision, Origin
from quantradar.radar.offline import OfflineHandler
from quantradar.radar.runtime import build_radar
from tests.execution.helpers import NOW, intent, market, portfolio, runtime

RADAR_NOW = datetime(2026, 3, 2, 15, 30, tzinfo=UTC)


async def demo(data_dir: Path) -> dict[str, int]:
    """A small end-to-end run in one data directory: a radar sweep, then orders through every path."""
    vault = AuditVault(data_dir / "audit.db")
    clock = SimClock(RADAR_NOW)
    http = httpx.AsyncClient(transport=httpx.MockTransport(OfflineHandler(now=lambda: RADAR_NOW)))
    radar = build_radar(
        Settings(data_dir=data_dir), offline=True, clock=clock, http=http, data_dir=data_dir, audit=vault
    )
    try:
        report = await radar.engine.sweep()
    finally:
        await radar.aclose()
    rt = runtime(
        data_dir, risk={"max_order_notional_pct": 0.5, "max_position_weight": 0.5, "market_order_max_notional_pct": 0.5}
    )
    approved = rt.service.submit_intent(intent(quantity=10), portfolio(), market(), NOW)  # APPROVE
    asked = rt.service.submit_intent(intent(origin=Origin.AGENT, quantity=11), portfolio(), market(), NOW)
    asked2 = rt.service.submit_intent(intent(origin=Origin.AGENT, quantity=12), portfolio(), market(), NOW)
    refused = rt.service.submit_intent(intent(quantity=5_000), portfolio(), market(), NOW)  # REJECT
    assert approved.decision.decision is Decision.APPROVE and refused.decision.decision is Decision.REJECT
    assert asked.approval_id and asked2.approval_id
    rt.service.approve(asked.approval_id, "alice", portfolio(), market(), NOW)  # a second evaluation
    rt.service.reject(asked2.approval_id, "bob", "not now", NOW)
    later = NOW + timedelta(days=1)
    rt.oms.on_bar("AAPL", later, 100.0, 101.0, 99.0, 0.02, 1_000_000.0)  # fills
    rt.service.submit_intent(intent(quantity=13), portfolio(as_of=later), market(now=later), later)  # rests
    halted = rt.kill_switch.engage("api", "end of demo", halter=rt.service)
    assert len(halted.cancelled_order_ids) == 1
    rt.kill_switch.clear("ops", "demo over", interactive=True)
    with rt.store.read() as conn:
        transitions = conn.execute("SELECT COUNT(*) FROM order_transitions").fetchone()[0]
        fills = conn.execute("SELECT COUNT(*) FROM fills").fetchone()[0]
    return {"signals": report.new_signals, "evaluations": 6, "transitions": transitions, "fills": fills}


async def test_everything_that_decides_or_moves_money_is_in_the_chain(tmp_path: Path) -> None:
    counts = await demo(tmp_path)
    vault = AuditVault(tmp_path / "audit.db")
    kinds: dict[str, int] = {}
    for rec in vault.records():
        kinds[rec.type] = kinds.get(rec.type, 0) + 1
    assert counts["signals"] > 0 and kinds["radar.signal"] == counts["signals"]
    assert kinds["risk.evaluation"] == counts["evaluations"]
    assert kinds["hitl.request"] == 2 and kinds["hitl.approve"] == 1 and kinds["hitl.reject"] == 1
    assert kinds["order.transition"] == counts["transitions"] and kinds["order.fill"] == counts["fills"] == 2
    assert kinds["killswitch.engage"] == 1 and kinds["killswitch.clear"] == 1
    assert vault.verify().ok


async def test_each_signal_record_hashes_its_rationale(tmp_path: Path) -> None:
    await demo(tmp_path)
    from quantradar.radar.store import RadarStore

    store = RadarStore(tmp_path / "radar.db")
    for rec in AuditVault(tmp_path / "audit.db").records("radar.signal"):
        payload = json.loads(rec.payload)
        [signal] = [
            s for s in store.signals_for_symbol(payload["symbol"], limit=50) if s.signal_id == payload["signal_id"]
        ]
        assert payload["rationale_hash"] == hashlib.sha256(signal.thesis.encode()).hexdigest()
        assert payload["synthesizer"] == signal.provenance.synthesizer
        assert payload["content_hashes"] == list(signal.provenance.content_hashes)


async def test_audit_verify_passes_then_fails_after_tampering(tmp_path: Path) -> None:
    await demo(tmp_path)
    runner = CliRunner()
    ok = runner.invoke(app, ["audit", "verify", "--data-dir", str(tmp_path)])
    assert ok.exit_code == 0, ok.output
    body = json.loads(ok.output)
    assert body["ok"] is True and body["records"] > 20
    with sqlite3.connect(tmp_path / "audit.db") as conn:  # an edit of one decision in the database
        seq = conn.execute("SELECT seq FROM audit_log WHERE type = 'risk.evaluation' ORDER BY seq LIMIT 1").fetchone()[
            0
        ]
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE audit_log SET payload = payload || ' ' WHERE seq = ?", (seq,))
        conn.execute("DROP TRIGGER audit_no_update")  # a determined editor removes the guard first
        conn.execute("UPDATE audit_log SET payload = payload || ' ' WHERE seq = ?", (seq,))
    edited = runner.invoke(app, ["audit", "verify", "--data-dir", str(tmp_path)])
    assert edited.exit_code == 1 and any("hash mismatch" in e for e in json.loads(edited.output)["errors"])


async def test_editing_only_the_mirror_is_caught_too(tmp_path: Path) -> None:
    await demo(tmp_path)
    mirror = tmp_path / "audit.jsonl"
    lines = mirror.read_text().splitlines()
    lines.pop(3)  # a record removed from the append-only copy
    mirror.write_text("\n".join(lines) + "\n")
    out = CliRunner().invoke(app, ["audit", "verify", "--data-dir", str(tmp_path)])
    assert out.exit_code == 1 and not json.loads(out.output)["ok"]
