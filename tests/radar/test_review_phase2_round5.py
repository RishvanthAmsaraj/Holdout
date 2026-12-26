"""Regression tests for the Phase 2 cold review, round 5 (`.agent/reviews/phase2.md`): R5-02..R5-04.

R5-01 (IDNA 2008 host matching in the log redaction) touches ``core/logging.py`` and is tracked with the
Phase 1 work.
"""

from __future__ import annotations

import shutil
import sqlite3
import threading
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

import quantradar.radar.engine as engine_mod
import quantradar.radar.evaluate as evaluate_mod
from quantradar.core.audit import AuditVault
from quantradar.core.clock import SimClock
from quantradar.core.config import Settings
from quantradar.core.events import Levels, Provenance, RadarSignalEvent
from quantradar.core.types import AssetClass, Direction
from quantradar.radar.evaluate import evaluate_signals
from quantradar.radar.legacy_migrate import migrate_legacy
from quantradar.radar.offline import OfflineHandler
from quantradar.radar.runtime import Radar, build_radar
from quantradar.radar.store import RadarStore

NOW = datetime(2026, 3, 2, 15, 30, tzinfo=UTC)


class FakeVault:
    """An audit vault that can fail (``broken``) or hang (``gate`` not set) like a real one whose drop-copy
    file is unwritable or whose lock another process holds."""

    def __init__(self) -> None:
        self.records: list[tuple[str, dict[str, Any]]] = []
        self.broken = False
        self.gate = threading.Event()
        self.gate.set()
        self.calls = 0
        self.in_flight = 0
        self.max_in_flight = 0
        self._lock = threading.Lock()

    def append(self, record_type: str, payload: Any) -> None:
        with self._lock:
            self.calls += 1
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            self.gate.wait()
            if self.broken:
                raise OSError("drop-copy file is not writable")
            self.records.append((record_type, payload))
        finally:
            with self._lock:
                self.in_flight -= 1


async def offline_radar(tmp_path: Path, audit: Any) -> Radar:
    http = httpx.AsyncClient(transport=httpx.MockTransport(OfflineHandler(now=lambda: NOW)))
    return build_radar(
        Settings(data_dir=tmp_path), offline=True, clock=SimClock(NOW), http=http, data_dir=tmp_path, audit=audit
    )


@pytest.fixture
async def broken(tmp_path: Path) -> AsyncIterator[tuple[Radar, FakeVault]]:
    vault = FakeVault()
    radar = await offline_radar(tmp_path, vault)
    yield radar, vault
    vault.broken = False
    vault.gate.set()
    await radar.aclose()


# ---------------------------------------------------------------------- R5-02: the drop copy never costs a signal
async def test_a_failing_vault_costs_no_signal_and_its_records_wait(broken: tuple[Radar, FakeVault]) -> None:
    radar, vault = broken
    vault.broken = True
    report = await radar.engine.sweep()
    assert report.new_signals == 16 and not report.errors  # every signal stored
    assert radar.store.signal_count() == 16
    assert report.audit_pending == 16 and radar.engine.dropcopy_failures == 1 and vault.records == []
    vault.broken = False
    assert await radar.engine.flush_dropcopies() == 0
    ids = [p["signal_id"] for _, p in vault.records]
    assert len(ids) == 16 == len(set(ids)) and {t for t, _ in vault.records} == {"radar.signal"}


async def test_a_vault_held_elsewhere_does_not_stall_the_sweep(
    broken: tuple[Radar, FakeVault], monkeypatch: pytest.MonkeyPatch
) -> None:
    radar, vault = broken
    monkeypatch.setattr(engine_mod, "DROPCOPY_WAIT_S", 0.2)
    vault.gate.clear()  # the vault's lock is held by another process
    started = time.monotonic()
    report = await radar.engine.sweep()
    assert time.monotonic() - started < 5 and report.new_signals == 16
    assert report.audit_pending == 16
    assert await radar.engine.flush_dropcopies() == 1  # the first batch is still waiting: no second write starts
    assert vault.max_in_flight == 1
    vault.gate.set()
    for _ in range(100):
        if await radar.engine.flush_dropcopies() == 0:
            break
        time.sleep(0.02)
    assert len(vault.records) == 16 and vault.max_in_flight == 1


async def test_a_real_vault_with_an_unwritable_mirror(tmp_path: Path) -> None:
    vault = AuditVault(tmp_path / "audit.db")
    vault.jsonl_path.unlink(missing_ok=True)
    vault.jsonl_path.mkdir()  # the mirror cannot be written: every append fails
    radar = await offline_radar(tmp_path, vault)
    try:
        report = await radar.engine.sweep()
        assert report.new_signals == 16 and radar.store.signal_count() == 16 and report.audit_pending == 16
        shutil.rmtree(vault.jsonl_path)  # repaired
        assert await radar.engine.flush_dropcopies() == 0
    finally:
        await radar.aclose()
    assert len(vault.records("radar.signal")) == 16 and vault.verify().ok


async def test_closing_the_radar_makes_a_last_attempt(tmp_path: Path) -> None:
    vault = FakeVault()
    vault.broken = True
    radar = await offline_radar(tmp_path, vault)
    await radar.engine.sweep()
    vault.broken = False
    await radar.aclose()
    assert len(vault.records) == 16


def test_the_backlog_is_bounded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(engine_mod, "DROPCOPY_BACKLOG", 3)
    eng = engine_mod.RadarEngine(
        Settings().radar, RadarStore(tmp_path / "r.db"), http=httpx.AsyncClient(), collectors=[], audit=FakeVault()
    )  # type: ignore[arg-type]
    for k in range(5):
        eng._queue_dropcopy(_signal(f"S{k}"), None)
    assert [r["symbol"] for r in eng._dropcopy] == ["S2", "S3", "S4"] and eng.dropcopy_dropped == 2


def _signal(symbol: str = "BTC", *, at: datetime = NOW, direction: Direction = Direction.LONG) -> RadarSignalEvent:
    return RadarSignalEvent(
        ts_event=at,
        source="test",
        symbol=symbol,
        asset_class=AssetClass.CRYPTO,
        direction=direction,
        conviction=0.8,
        levels=Levels(),
        provenance=Provenance(synthesizer="rules"),
        as_of=at,
    )


# ---------------------------------------------------------------------- R5-03: a bad legacy row is skipped
def _legacy(tmp_path: Path, fixtures_dir: Path, *extra: str | tuple[str, tuple[Any, ...]]) -> Path:
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as conn:
        conn.executescript((fixtures_dir / "legacy_radar.sql").read_text())
        for item in extra:
            sql, params = (item, ()) if isinstance(item, str) else item
            conn.execute(sql, params)
    return db


@pytest.mark.parametrize(
    "bad",
    [
        "INSERT INTO mention_counts (id, created_at, ticker, count) VALUES (10, 1e18, 'BTC', 1)",
        "INSERT INTO mention_counts (id, created_at, ticker, count) VALUES (10, 'garbage', 'BTC', 1)",
        "INSERT INTO mention_counts (id, created_at, ticker, count) VALUES (10, 1772460000, 'BTC', 'many')",
        "INSERT INTO trigger_fired (signal_id, kind, fired_at) VALUES (2, 'target_1', 1e18)",
        "INSERT INTO trigger_fired (signal_id, kind, fired_at) VALUES ('x', 'stop_1', 1772470000)",
    ],
)
def test_one_bad_mention_or_trigger_row_does_not_abort_the_import(bad: str, tmp_path: Path, fixtures_dir: Path) -> None:
    legacy = _legacy(tmp_path, fixtures_dir, bad)
    store = RadarStore(tmp_path / "radar.db")
    for _ in range(2):  # every re-run completes too
        report = migrate_legacy(legacy, store)
        assert any(s.startswith(("mention #10", "trigger ")) for s in report.skipped), report.skipped
    assert len(store.alerts_after(0, limit=10, include_imported=True)) == 3  # the good rows all came across
    btc = store.latest_for_symbol("BTC")
    assert btc is not None and store.trigger_seen(btc.signal_id, "STOP")


# ---------------------------------------------------------------------- R5-04: one bad price stops nothing
@pytest.mark.parametrize("price", ["0", "-5", "Infinity", "1e400"])
def test_a_legacy_price_that_is_not_positive_and_finite_is_skipped(
    price: str, tmp_path: Path, fixtures_dir: Path
) -> None:
    row = (
        "INSERT INTO raw_items (id, source, fetched_at, payload) VALUES (9, 'kraken_ticker', 1772460060, ?)",
        ('{"symbol": "BTC", "last": ' + price + "}",),
    )
    report = migrate_legacy(_legacy(tmp_path, fixtures_dir, row), RadarStore(tmp_path / "radar.db"))
    assert report.prices == 2 and any(s.startswith("price BTC") for s in report.skipped)


def test_a_bad_stored_price_is_no_quote_and_evaluation_goes_on(tmp_path: Path) -> None:
    store = RadarStore(tmp_path / "radar.db")
    poisoned = _signal("BTC", at=NOW)
    store.insert_signal(poisoned)
    store.record_price("BTC", NOW + timedelta(minutes=1), 0.0, "kraken_ticker")  # what a legacy row could leave
    store.record_price("BTC", NOW + timedelta(minutes=2), 100.0, "kraken_ticker")
    healthy = [_signal("ETH", at=NOW + timedelta(minutes=k)) for k in range(3)]
    for k, sig in enumerate(healthy):
        store.insert_signal(sig)
        for h in (0, 1, 6, 24):
            store.record_price("ETH", sig.ts_event + timedelta(hours=h, minutes=1), 2000.0 + k + h, "kraken_ticker")
    for h in (1, 6, 24):
        store.record_price("BTC", NOW + timedelta(hours=h, minutes=3), 110.0, "kraken_ticker")
    later = NOW + timedelta(days=2)
    evaluate_signals(store, later)
    assert store.first_quote("BTC", NOW, NOW + timedelta(minutes=5)) == (NOW + timedelta(minutes=2), 100.0)
    with sqlite3.connect(store.path) as conn:
        scored = dict(conn.execute("SELECT signal_id, COUNT(*) FROM evaluations GROUP BY signal_id").fetchall())
    assert scored.get(poisoned.signal_id) == 3 and all(scored.get(s.signal_id) == 3 for s in healthy), scored


def test_a_signal_that_cannot_be_scored_is_recorded_and_the_rest_go_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = RadarStore(tmp_path / "radar.db")
    bad, good = _signal("BTC"), _signal("ETH")
    for sig in (bad, good):
        store.insert_signal(sig)
        for h in (0, 1, 6, 24):
            store.record_price(sig.symbol, NOW + timedelta(hours=h, minutes=1), 100.0 + h, "kraken_ticker")
    real = evaluate_mod._settle

    def flaky(store_: RadarStore, sig: RadarSignalEvent, *a: Any) -> None:
        if sig.signal_id == bad.signal_id:
            raise ZeroDivisionError("float division by zero")
        real(store_, sig, *a)

    monkeypatch.setattr(evaluate_mod, "_settle", flaky)
    evaluate_signals(store, NOW + timedelta(days=2))
    with sqlite3.connect(store.path) as conn:
        scored = dict(conn.execute("SELECT signal_id, COUNT(*) FROM evaluations GROUP BY signal_id").fetchall())
        unscored = conn.execute(
            "SELECT reason FROM unscored_evaluations WHERE signal_id = ?", (bad.signal_id,)
        ).fetchall()
    assert scored.get(good.signal_id) == 3 and bad.signal_id not in scored
    assert [r[0] for r in unscored] == ["evaluation error: ZeroDivisionError"] * 3
