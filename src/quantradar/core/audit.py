"""Tamper-evident, append-only audit vault: SQLite hash chain plus a JSONL drop copy.

Every record is hashed over ALL of its fields: ``hash = sha256(prev_hash + canonical({v, seq, ts, type,
payload}))``, so changing a record's type or timestamp breaks the chain just like changing its payload.
SQLite triggers refuse UPDATE and DELETE, and a BEFORE INSERT trigger only accepts the next record in the
chain (``seq = max + 1`` and ``prev_hash = head``), which also stops ``INSERT OR REPLACE`` from rewriting
history. ``verify()`` recomputes the chain from both stores and compares every field between them.

Crash safety: the database commits first, then the drop copy is written, both under an inter-process file
lock (so the JSONL order always matches the chain, even with several writer processes). A crash in
between leaves the JSONL behind; before every append (and on open) the missing lines are restored from the
database and an ``audit.recovered`` record says so. A torn last JSONL line (crash mid-write) is cut off.

Nobody waits for the lock without a limit: whoever can open the lock file can hold it, and a stopped process holds
it for as long as it is stopped. After ``wait_s`` the caller gets ``VaultBusy`` and decides (R4r1-02). ``verify()``
holds the lock only while it notes where the two copies end.

This is tamper-*evident*, not tamper-proof: anyone with write access to both files can drop the triggers
and rebuild a consistent chain, so anchor ``head()`` somewhere else (the daily digest prints it).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, BinaryIO

from pydantic import BaseModel

from quantradar.core.clock import utcnow
from quantradar.core.storage.sqlite import rollback_quietly

log = logging.getLogger(__name__)

GENESIS = "0" * 64
HASH_VERSION = 2
WAIT_S = 30.0  # how long a caller waits for the lock when it does not say
_RETRY_S = 0.02

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    seq INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    type TEXT NOT NULL,
    payload TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL UNIQUE
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_chain_only BEFORE INSERT ON audit_log
WHEN NEW.seq IS NOT COALESCE((SELECT MAX(seq) FROM audit_log), 0) + 1
  OR NEW.prev_hash IS NOT COALESCE(
       (SELECT hash FROM audit_log ORDER BY seq DESC LIMIT 1),
       '0000000000000000000000000000000000000000000000000000000000000000')
  OR EXISTS (SELECT 1 FROM audit_log WHERE hash = NEW.hash)
BEGIN SELECT RAISE(ABORT, 'audit_log only accepts the next record of the chain'); END;
"""
# A vault created before the hash-collision clause existed gets its chain trigger replaced on open: without it,
# a client that leaves recursive_triggers off could delete a row through INSERT OR REPLACE on the UNIQUE hash.
_CHAIN_TRIGGER_MARK = "WHERE hash = NEW.hash"
assert GENESIS in _SCHEMA  # the chain trigger hard-codes the genesis hash


def _clean_str(value: str) -> str:
    # lone surrogates (possible in scraped text) cannot be encoded as UTF-8; replace them, keep valid pairs
    return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _normalise(value: Any) -> Any:
    """Make any payload JSON-canonicalisable: stringified keys, no NaN/Infinity tokens, valid Unicode."""
    if isinstance(value, BaseModel):
        return _normalise(value.model_dump(mode="json"))
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = _clean_str(str(k))
            if key in out:
                raise ValueError(f"audit payload keys collide once stringified: {key!r}")
            out[key] = _normalise(v)
        return out
    if isinstance(value, list | tuple):
        return [_normalise(v) for v in value]
    if isinstance(value, set | frozenset):
        items = [_normalise(v) for v in value]
        return sorted(items, key=lambda v: json.dumps(v, sort_keys=True, ensure_ascii=False))
    if isinstance(value, bool) or value is None or isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return value
    if isinstance(value, str):
        return _clean_str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.hex()
    return _clean_str(str(value))


def canonical_json(payload: Any) -> str:
    return json.dumps(_normalise(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _value_of(payload: str, key: str) -> Any:
    given = json.loads(payload)
    return given.get(key) if isinstance(given, dict) else None


def chain_hash(prev_hash: str, canonical_payload: str) -> str:
    return hashlib.sha256((prev_hash + canonical_payload).encode("utf-8")).hexdigest()


def record_hash(seq: int, ts: str, record_type: str, payload: str, prev_hash: str) -> str:
    envelope = canonical_json({"v": HASH_VERSION, "seq": seq, "ts": ts, "type": record_type, "payload": payload})
    return chain_hash(prev_hash, envelope)


@dataclass(frozen=True)
class AuditRecord:
    seq: int
    ts: str
    type: str
    payload: str
    prev_hash: str
    hash: str

    def as_line(self) -> str:
        return json.dumps(
            {
                "seq": self.seq,
                "ts": self.ts,
                "type": self.type,
                "payload": self.payload,
                "prev_hash": self.prev_hash,
                "hash": self.hash,
            },
            ensure_ascii=False,
        )


class VaultBusy(TimeoutError):
    """The vault's lock was not free in time: another process is writing, or holds it."""


@dataclass
class VerifyReport:
    ok: bool
    records: int
    errors: list[str] = field(default_factory=list)


_FIELDS = ("seq", "ts", "type", "payload", "prev_hash", "hash")


class AuditVault:
    def __init__(
        self, db_path: Path, jsonl_path: Path | None = None, *, durable: bool = True, wait_s: float = WAIT_S
    ) -> None:
        self.db_path = Path(db_path)
        self.jsonl_path = Path(jsonl_path) if jsonl_path else self.db_path.with_suffix(".jsonl")
        self.durable = durable
        self._lock = threading.Lock()
        self.lock_path = self.db_path.with_name(self.db_path.name + ".lock")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        with self._writing(wait_s):
            conn = self._connect(wait_s)
            try:
                trigger = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'audit_chain_only'"
                ).fetchone()
                if trigger is not None and _CHAIN_TRIGGER_MARK not in trigger[0]:
                    conn.execute("DROP TRIGGER audit_chain_only")  # upgraded below by the schema script
                conn.executescript(_SCHEMA)
            finally:
                conn.close()
            self._reconcile(wait_s)

    @contextlib.contextmanager
    def _writing(self, wait_s: float) -> Iterator[None]:
        """Hold the vault, against this process's threads and other processes; ``VaultBusy`` after ``wait_s``."""
        until = time.monotonic() + wait_s
        if not self._lock.acquire(timeout=max(wait_s, 0.0)):
            raise VaultBusy(f"another thread held {self.db_path.name} for {wait_s:g} s")
        try:
            with self._file_lock(until, wait_s):
                yield
        finally:
            self._lock.release()

    @contextlib.contextmanager
    def _file_lock(self, until: float, wait_s: float) -> Iterator[None]:
        try:
            import fcntl
        except ImportError:  # pragma: no cover - Windows: single-process use only
            yield
            return
        # for the owner only: whoever can open this file can hold the lock
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() + _RETRY_S > until:
                        raise VaultBusy(f"another process held {self.lock_path.name} for {wait_s:g} s") from None
                    time.sleep(_RETRY_S)
            yield  # closing the file frees the lock
        finally:
            os.close(fd)

    def _connect(self, wait_s: float = WAIT_S) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=wait_s, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA busy_timeout={int(max(wait_s, 0.0) * 1000)}")
        conn.execute("PRAGMA recursive_triggers=ON")  # REPLACE must fire the delete trigger too
        conn.execute(f"PRAGMA synchronous={'FULL' if self.durable else 'NORMAL'}")
        return conn

    # ------------------------------------------------------------------ append
    def append(self, record_type: str, payload: Any, *, wait_s: float = WAIT_S) -> AuditRecord:
        [record] = self.extend([(record_type, payload)], wait_s=wait_s)
        return record

    def extend(
        self, records: Sequence[tuple[str, Any]], *, wait_s: float = WAIT_S, unless: str = "", since: int = 0
    ) -> list[AuditRecord]:
        """Append several records in one transaction: all of them, or none. With ``unless``, the name of a payload
        key, a record whose value of that key stands in the vault after ``since`` already is left out: a caller
        that died after writing, and before it could note that, writes nothing twice."""
        bodies = [(kind, canonical_json(payload)) for kind, payload in records]
        with self._writing(wait_s):
            self._reconcile(wait_s)  # cheap tail check; repairs a drop copy left behind by a crashed writer
            if unless:
                there = {_value_of(r.payload, unless) for r in self.records(since=since, wait_s=wait_s)}
                bodies = [(kind, body) for kind, body in bodies if _value_of(body, unless) not in there]
            made = self._commit(bodies, wait_s) if bodies else []
            self._write_jsonl(made)
        return made

    def _commit(self, bodies: Sequence[tuple[str, str]], wait_s: float = WAIT_S) -> list[AuditRecord]:
        made = []
        conn = self._connect(wait_s)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT seq, hash, ts FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
            seq, prev, last_ts = row if row else (0, GENESIS, "")
            for kind, body in bodies:
                seq += 1
                last_ts = max(utcnow().isoformat(timespec="microseconds"), last_ts)  # taken under the write lock
                digest = record_hash(seq, last_ts, kind, body, prev)
                conn.execute(
                    "INSERT INTO audit_log (seq, ts, type, payload, prev_hash, hash) VALUES (?,?,?,?,?,?)",
                    (seq, last_ts, kind, body, prev, digest),
                )
                made.append(AuditRecord(seq, last_ts, kind, body, prev, digest))
                prev = digest
            conn.execute("COMMIT")
        except BaseException:
            rollback_quietly(conn)
            raise
        finally:
            conn.close()
        return made

    def _write_jsonl(self, records: list[AuditRecord]) -> None:
        try:
            with open(self.jsonl_path, "a", encoding="utf-8") as fh:
                for rec in records:
                    fh.write(rec.as_line() + "\n")
                fh.flush()
                if self.durable:
                    os.fsync(fh.fileno())
        except OSError:  # committed in the database; the drop copy catches up on the next append
            log.exception("audit drop copy write failed; it will be reconciled from the database")

    # ------------------------------------------------------------------ recovery
    @staticmethod
    def _last_newline_before(fh: BinaryIO, end: int, block: int = 65536) -> int:
        """Offset of the last b"\\n" in [0, end), scanning backwards block by block (-1 if there is none)."""
        pos = end
        while pos > 0:
            start = max(0, pos - block)
            fh.seek(start)
            chunk = fh.read(pos - start)
            i = chunk.rfind(b"\n")
            if i >= 0:
                return start + i
            pos = start
        return -1

    def _jsonl_tail_seq(self) -> int:
        """Last complete record's seq (reads only as much of the tail as the last line needs, whatever its
        length); a torn final line is truncated away."""
        if not self.jsonl_path.exists():
            return 0
        with open(self.jsonl_path, "r+b") as fh:
            size = fh.seek(0, os.SEEK_END)
            if size == 0:
                return 0
            fh.seek(size - 1)
            if fh.read(1) != b"\n":
                cut = self._last_newline_before(fh, size) + 1  # 0 when the whole file is one torn line
                fh.truncate(cut)
                log.warning("audit drop copy had a torn last line; truncated %d bytes", size - cut)
                size = cut
            if size == 0:
                return 0
            begin = self._last_newline_before(fh, size - 1) + 1
            fh.seek(begin)
            raw = fh.read(size - begin)
        try:
            return int(json.loads(raw.decode("utf-8", "replace"))["seq"])
        except (ValueError, KeyError, TypeError):
            return -1  # unparseable tail: leave it for verify() to report

    def _reconcile(self, wait_s: float = WAIT_S) -> None:
        tail = self._jsonl_tail_seq()
        head_seq, _ = self.head(wait_s=wait_s)
        if 0 <= tail < head_seq:
            self._write_jsonl(self.records(since=tail, wait_s=wait_s))
            restored = {"jsonl_restored_from_seq": tail + 1, "jsonl_restored_to_seq": head_seq}
            self._write_jsonl(self._commit([("audit.recovered", canonical_json(restored))], wait_s))
            log.warning("audit drop copy was behind the database; restored seq %d..%d", tail + 1, head_seq)

    # ------------------------------------------------------------------ reads
    def head(self, *, wait_s: float = WAIT_S) -> tuple[int, str]:
        conn = self._connect(wait_s)
        try:
            row = conn.execute("SELECT seq, hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
        finally:
            conn.close()
        return (row[0], row[1]) if row else (0, GENESIS)

    def records(
        self, record_type: str | None = None, *, since: int = 0, until: int | None = None, wait_s: float = WAIT_S
    ) -> list[AuditRecord]:
        """The records after ``since`` (a sequence number), up to and with ``until``."""
        query = "SELECT seq, ts, type, payload, prev_hash, hash FROM audit_log WHERE seq > ?"
        params: list[Any] = [since]
        for clause, value in ((" AND seq <= ?", until), (" AND type = ?", record_type)):
            if value is not None:
                query += clause
                params.append(value)
        conn = self._connect(wait_s)
        try:
            rows = conn.execute(query + " ORDER BY seq", params).fetchall()
        finally:
            conn.close()
        return [AuditRecord(*r) for r in rows]

    def latest(
        self,
        record_type: str | None = None,
        *,
        limit: int = 50,
        before: int | None = None,
        containing: Sequence[str] = (),
    ) -> list[AuditRecord]:
        """The newest ``limit`` records, newest first; ``before`` (a sequence number) pages back. ``containing``: only
        payloads with each of these pieces of canonical JSON, such as ``"symbol":"SPY"``. A quote inside a text is
        escaped there, so no text can pass for one."""
        query = "SELECT seq, ts, type, payload, prev_hash, hash FROM audit_log WHERE seq < ?"
        params: list[Any] = [2**63 - 1 if before is None else before]
        if record_type is not None:
            query += " AND type = ?"
            params.append(record_type)
        for piece in containing:
            query += " AND instr(payload, ?) > 0"
            params.append(piece)
        conn = self._connect()
        try:
            rows = conn.execute(query + " ORDER BY seq DESC LIMIT ?", [*params, limit]).fetchall()
        finally:
            conn.close()
        return [AuditRecord(*r) for r in rows]

    def verify(self, *, wait_s: float = WAIT_S) -> VerifyReport:
        """Check both copies as they stand now. The writers' lock is held only while noting where each ends, so an
        append in flight is never reported as tampering, and no writer waits for the checking."""
        with self._writing(wait_s):
            head, _ = self.head(wait_s=wait_s)
            copy = open(self.jsonl_path, "rb") if self.jsonl_path.exists() else None  # noqa: SIM115
            size = 0 if copy is None else copy.seek(0, os.SEEK_END)
        try:
            if copy is not None:
                copy.seek(0)
            return self._verify(self.records(until=head), b"" if copy is None else copy.read(size))
        finally:
            if copy is not None:
                copy.close()

    @staticmethod
    def _verify(rows: list[AuditRecord], copy: bytes) -> VerifyReport:
        errors: list[str] = []
        prev = GENESIS
        for expected_seq, rec in enumerate(rows, start=1):
            if rec.seq != expected_seq:
                errors.append(f"db: sequence gap at {expected_seq} (found {rec.seq})")
                break
            if rec.prev_hash != prev:
                errors.append(f"db: seq {rec.seq} prev_hash does not link to seq {rec.seq - 1}")
            if record_hash(rec.seq, rec.ts, rec.type, rec.payload, rec.prev_hash) != rec.hash:
                errors.append(f"db: seq {rec.seq} hash mismatch (record modified)")
            prev = rec.hash
        lines: list[dict[str, Any]] = []
        for i, raw in enumerate(copy.splitlines(), start=1):
            try:
                line = json.loads(raw.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                line = None
            if isinstance(line, dict):
                lines.append(line)
            else:
                errors.append(f"jsonl: line {i} is not a record")
        if len(lines) != len(rows):
            errors.append(f"jsonl has {len(lines)} records, db has {len(rows)}")
        prev = GENESIS
        for i, (line, rec) in enumerate(zip(lines, rows, strict=False), start=1):
            if line.get("seq") != i:
                errors.append(f"jsonl: line {i} has seq {line.get('seq')} (reordered or missing)")
            try:
                recomputed = record_hash(
                    int(line["seq"]), str(line["ts"]), str(line["type"]), str(line["payload"]), prev
                )
            except (KeyError, TypeError, ValueError):
                recomputed = ""
            if line.get("prev_hash") != prev or recomputed != line.get("hash"):
                errors.append(f"jsonl: seq {line.get('seq')} breaks the hash chain")
            if any(line.get(f) != getattr(rec, f) for f in _FIELDS):
                errors.append(f"jsonl: seq {i} differs from the db record")
            prev = str(line.get("hash"))
        return VerifyReport(ok=not errors, records=len(rows), errors=errors)
