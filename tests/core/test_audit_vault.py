import json
import multiprocessing
import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from quantradar.core.audit import GENESIS, AuditVault, VaultBusy, canonical_json, record_hash


def make(tmp_path: Path) -> AuditVault:
    return AuditVault(tmp_path / "audit.db", tmp_path / "audit.jsonl", durable=False)


def test_chain_links_and_verifies(tmp_path: Path) -> None:
    v = make(tmp_path)
    a = v.append("signal", {"symbol": "BTC", "conviction": 0.7})
    b = v.append("order", {"id": "o1"})
    assert a.prev_hash == GENESIS and b.prev_hash == a.hash
    assert b.hash == record_hash(b.seq, b.ts, "order", canonical_json({"id": "o1"}), a.hash)
    rep = v.verify()
    assert rep.ok and rep.records == 2
    assert v.head() == (2, b.hash)


def test_update_and_delete_are_refused(tmp_path: Path) -> None:
    v = make(tmp_path)
    v.append("x", {"a": 1})
    conn = sqlite3.connect(v.db_path)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE audit_log SET payload = '{}'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM audit_log")
    conn.close()


def _tamper_db(v: AuditVault, sql: str) -> None:
    conn = sqlite3.connect(v.db_path)
    conn.execute("DROP TRIGGER audit_no_update")
    conn.execute("DROP TRIGGER audit_no_delete")
    conn.execute(sql)
    conn.commit()
    conn.close()


def test_modified_db_record_detected(tmp_path: Path) -> None:
    v = make(tmp_path)
    for i in range(3):
        v.append("x", {"i": i})
    _tamper_db(v, "UPDATE audit_log SET payload = '{\"i\":99}' WHERE seq = 2")
    rep = v.verify()
    assert not rep.ok and any("hash mismatch" in e for e in rep.errors)


def test_deleted_db_record_detected(tmp_path: Path) -> None:
    v = make(tmp_path)
    for i in range(3):
        v.append("x", {"i": i})
    _tamper_db(v, "DELETE FROM audit_log WHERE seq = 2")
    assert not v.verify().ok


def test_reordered_or_edited_jsonl_detected(tmp_path: Path) -> None:
    v = make(tmp_path)
    for i in range(3):
        v.append("x", {"i": i})
    lines = v.jsonl_path.read_text().splitlines()
    v.jsonl_path.write_text("\n".join([lines[1], lines[0], lines[2]]) + "\n")
    assert not v.verify().ok
    rec = json.loads(lines[1])
    rec["payload"] = '{"i":42}'
    v.jsonl_path.write_text("\n".join([lines[0], json.dumps(rec), lines[2]]) + "\n")
    assert not v.verify().ok


def test_concurrent_appends_keep_a_gapless_chain(tmp_path: Path) -> None:
    v = make(tmp_path)

    def worker(n: int) -> None:
        for i in range(25):
            v.append("t", {"w": n, "i": i})

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    rep = v.verify()
    assert rep.ok and rep.records == 100
    assert [r.seq for r in v.records()] == list(range(1, 101))


def test_replace_cannot_rewrite_history(tmp_path: Path) -> None:
    """R1-13: INSERT OR REPLACE used to delete+reinsert without firing the delete trigger."""
    v = make(tmp_path)
    first = v.append("kill_switch.engage", {"by": "ops"})
    v.append("x", {"i": 1})
    conn = sqlite3.connect(v.db_path)
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute(
            "INSERT OR REPLACE INTO audit_log (seq, ts, type, payload, prev_hash, hash) VALUES (?,?,?,?,?,?)",
            (1, first.ts, "note", first.payload, GENESIS, first.hash),
        )
    with pytest.raises(sqlite3.DatabaseError):  # a forged record that does not extend the head
        conn.execute(
            "INSERT INTO audit_log (seq, ts, type, payload, prev_hash, hash) VALUES (?,?,?,?,?,?)",
            (3, first.ts, "x", "{}", GENESIS, "f" * 64),
        )
    conn.close()
    rep = v.verify()
    assert rep.ok and v.records()[0].type == "kill_switch.engage"


def test_type_and_timestamp_are_covered_by_the_hash(tmp_path: Path) -> None:
    v = make(tmp_path)
    for i in range(3):
        v.append("risk.decision", {"i": i})
    lines = v.jsonl_path.read_text().splitlines()
    for field_name, value in (("type", "note"), ("ts", "2020-01-01T00:00:00+00:00")):
        rec = json.loads(lines[1])
        rec[field_name] = value
        v.jsonl_path.write_text("\n".join([lines[0], json.dumps(rec), lines[2]]) + "\n")
        assert not v.verify().ok, field_name
    v.jsonl_path.write_text("\n".join(lines) + "\n")
    _tamper_db(v, "UPDATE audit_log SET type = 'note' WHERE seq = 2")
    assert any("hash mismatch" in e for e in v.verify().errors)


def test_crash_between_commit_and_drop_copy_is_recovered(tmp_path: Path) -> None:
    """R1-14: a record committed to the db but missing from the JSONL is restored, not reported as tampering."""
    v = make(tmp_path)
    v.append("x", {"i": 0})
    v._commit([("x", canonical_json({"i": 1}))])  # what a crash right after COMMIT leaves behind
    with open(v.jsonl_path, "a", encoding="utf-8") as fh:
        fh.write('{"seq": 3, "ts": "torn')  # and a torn line from a second crash mid-write
    reopened = make(tmp_path)
    rep = reopened.verify()
    assert rep.ok, rep.errors
    assert [r.type for r in reopened.records()] == ["x", "x", "audit.recovered"]
    reopened.append("x", {"i": 2})
    assert reopened.verify().ok


def test_awkward_payloads_are_canonicalised(tmp_path: Path) -> None:
    """R1-24: NaN/Infinity, mixed key types and lone surrogates must not break or corrupt the chain."""
    v = make(tmp_path)
    v.append("x", {"nan": float("nan"), "inf": float("-inf"), 1: "int key", "a": "\ud800 lone surrogate"})
    payload = json.loads(v.records()[0].payload)
    assert payload["nan"] == "NaN" and payload["inf"] == "-Infinity" and payload["1"] == "int key"
    assert v.verify().ok


def _proc_append(db: str, n: int) -> None:
    vault = AuditVault(Path(db), Path(db).with_suffix(".jsonl"), durable=False)
    for i in range(20):
        vault.append("t", {"proc": n, "i": i})


def test_multi_process_appends_keep_order_and_timestamps(tmp_path: Path) -> None:
    db = tmp_path / "audit.db"
    AuditVault(db, durable=False)
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_proc_append, args=(str(db), n)) for n in range(4)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    v = AuditVault(db, durable=False)
    rep = v.verify()
    assert rep.ok and rep.records == 80, rep.errors
    stamps = [r.ts for r in v.records()]
    assert stamps == sorted(stamps)  # timestamps never go backwards relative to seq


# ---------------------------------------------------------------- Phase 1 review, round 2
def test_torn_tail_after_a_record_longer_than_64k_is_recovered(tmp_path: Path) -> None:
    """R2-14: recovery must find the last newline however long the last complete record is."""
    v = make(tmp_path)
    v.append("big", {"blob": "x" * 200_000})
    v.append("big", {"blob": "y" * 150_000})
    with open(v.jsonl_path, "ab") as fh:
        fh.write(b'{"seq": 3, "torn')
    reopened = AuditVault(v.db_path)
    assert reopened.verify().ok
    assert reopened._jsonl_tail_seq() == 2


def test_verify_never_reports_tampering_while_a_writer_appends(tmp_path: Path) -> None:
    """R2-15: verify notes under the writers' lock where the two copies end, and checks what stood there."""
    v = make(tmp_path)
    stop = threading.Event()

    def writer() -> None:
        w = AuditVault(v.db_path)
        while not stop.is_set():
            w.append("tick", {"n": 1})
            time.sleep(0.001)

    t = threading.Thread(target=writer)
    t.start()
    try:
        reports = [v.verify() for _ in range(15)]
    finally:
        stop.set()
        t.join()
    assert all(r.ok for r in reports), [r.errors for r in reports if not r.ok][:1]


def test_replace_on_the_hash_column_cannot_delete_a_row(tmp_path: Path) -> None:
    """R2-16: a client with recursive_triggers off must not delete a row via INSERT OR REPLACE on `hash`."""
    v = make(tmp_path)
    first = v.append("a", {"i": 1})
    v.append("a", {"i": 2})
    conn = sqlite3.connect(v.db_path)  # a plain client: recursive_triggers is OFF by default
    try:
        with pytest.raises(sqlite3.DatabaseError, match="next record"):
            conn.execute(
                "INSERT OR REPLACE INTO audit_log (seq, ts, type, payload, prev_hash, hash) VALUES (3,?,?,?,?,?)",
                (first.ts, first.type, first.payload, v.head()[1], first.hash),
            )
    finally:
        conn.close()
    assert v.verify().ok and len(v.records()) == 2


def test_old_vaults_get_the_collision_clause_on_open(tmp_path: Path) -> None:
    v = make(tmp_path)
    conn = sqlite3.connect(v.db_path)
    conn.execute("DROP TRIGGER audit_chain_only")
    conn.execute(
        "CREATE TRIGGER audit_chain_only BEFORE INSERT ON audit_log WHEN NEW.seq IS NOT "
        "COALESCE((SELECT MAX(seq) FROM audit_log), 0) + 1 BEGIN SELECT RAISE(ABORT, 'x'); END"
    )
    conn.commit()
    conn.close()
    AuditVault(v.db_path)
    sql = (
        sqlite3.connect(v.db_path)
        .execute("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'audit_chain_only'")
        .fetchone()[0]
    )
    assert "WHERE hash = NEW.hash" in sql


def test_colliding_payload_keys_are_refused() -> None:
    with pytest.raises(ValueError, match="collide"):
        canonical_json({1: "a", "1": "b"})


# ---------------------------------------------------------------------- nobody waits without a limit (R4r1-02)
def _hold(lock: str, ready: str) -> None:
    import fcntl
    import time

    with open(lock) as fh:  # to read it is enough
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        Path(ready).touch()
        time.sleep(60)


@pytest.fixture
def held(tmp_path: Path) -> Iterator[AuditVault]:
    """A vault whose lock another process holds, and never frees."""
    v = make(tmp_path)
    v.append("x", {"i": 0})
    ready = tmp_path / "ready"
    other = multiprocessing.get_context("spawn").Process(target=_hold, args=(str(v.lock_path), str(ready)))
    other.start()
    try:
        until = time.monotonic() + 30
        while not ready.exists() and time.monotonic() < until:
            time.sleep(0.01)
        assert ready.exists()
        yield v
    finally:
        other.kill()
        other.join()


def test_a_vault_that_another_process_holds_is_waited_for_so_long_and_no_longer(held: AuditVault) -> None:
    for wait in (
        lambda: held.append("x", {"i": 1}, wait_s=0.2),
        lambda: held.verify(wait_s=0.2),
        lambda: AuditVault(held.db_path, held.jsonl_path, wait_s=0.2),
    ):
        began = time.monotonic()
        with pytest.raises(VaultBusy, match=r"another process held audit\.db\.lock for 0\.2 s"):
            wait()
        assert time.monotonic() - began < 5
    assert [r.seq for r in held.records()] == [1]  # reading needs no lock


def test_a_thread_waits_no_longer_either(tmp_path: Path) -> None:
    v = make(tmp_path)
    with v._writing(1.0):
        seen: list[BaseException] = []

        def append() -> None:
            try:
                v.append("x", {}, wait_s=0.1)
            except VaultBusy as exc:
                seen.append(exc)

        t = threading.Thread(target=append)
        t.start()
        t.join(10)
    assert len(seen) == 1 and "another thread" in str(seen[0])
    assert v.append("x", {}).seq == 1  # and it is free again


def test_the_lock_is_for_the_owner_alone(tmp_path: Path) -> None:
    assert make(tmp_path).lock_path.stat().st_mode & 0o777 == 0o600


def test_verifying_holds_no_writer_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    v = make(tmp_path)
    v.append("x", {"i": 0})
    check = AuditVault._verify

    def and_an_append(rows: Any, copy: Any) -> Any:
        make(tmp_path).append("x", {"i": 1}, wait_s=1.0)  # another writer, while the checking goes on
        return check(rows, copy)

    monkeypatch.setattr(AuditVault, "_verify", staticmethod(and_an_append))
    report = v.verify()
    assert report.ok and report.records == 1, report.errors  # what stood there when it was asked
    assert len(v.records()) == 2


def test_several_records_are_written_together_or_not_at_all(tmp_path: Path) -> None:
    v = make(tmp_path)
    made = v.extend([("a", {"id": 1}), ("b", {"id": 2})])
    assert [r.seq for r in made] == [1, 2] and v.verify().ok
    with pytest.raises(ValueError, match="collide"):
        v.extend([("a", {"id": 3}), ("b", {1: "x", "1": "y"})])
    assert len(v.records()) == 2 and v.extend([]) == []


def test_a_batch_written_again_after_a_crash_adds_only_what_is_missing(tmp_path: Path) -> None:
    v = make(tmp_path)
    batch = [("a", {"_id": "1"}), ("b", {"_id": "2"})]
    v.extend(batch[:1], unless="_id")
    v.append("other", ["not", "a", "mapping"])
    assert [r.type for r in v.extend(batch, unless="_id")] == ["b"]
    assert v.extend(batch, unless="_id") == []
    assert [r.type for r in v.extend(batch, unless="_id", since=4)] == ["a", "b"]  # after ``since`` there is neither
    assert v.verify().ok


def test_a_copy_that_holds_something_else_is_reported(tmp_path: Path) -> None:
    v = make(tmp_path)
    v.append("x", {"i": 0})
    v.jsonl_path.write_text("5\n")
    report = v.verify()
    assert not report.ok and "jsonl: line 1 is not a record" in report.errors
