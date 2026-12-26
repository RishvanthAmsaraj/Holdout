"""What happened, on its way to the audit vault (SPEC 4.4, layer 5; R4r1-02, R4r1-27).

A record is stored in ``execution.db`` in the transaction of what it describes (``add``), so neither exists without the
other, whatever fails next. ``flush`` moves the records to the vault, in their order and each once, and waits for the
vault only so long. A flush that could not be made, by a process that died or in a halt, is made by the next one.

- An order is sent only once the records before it are in the vault (``OMS.submit``): nothing is ordered that cannot
  be recorded. Everything else, a halt above all, leaves its records here and goes on (``try_flush``). In a halt not
  one step tries: it flushes once, when everything is done (``later``; R4r2-07).
- ``compare`` finds what the two do not agree on: ``quantradar audit verify`` asks it.
"""

from __future__ import annotations

import contextvars
import json
import logging
import sqlite3
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from quantradar.core.audit import AuditVault, canonical_json
from quantradar.core.clock import Clock, SystemClock
from quantradar.core.ids import new_ulid
from quantradar.core.storage.sqlite import hurry
from quantradar.execution.store import ExecutionStore

log = logging.getLogger(__name__)

FLUSH_WAIT_S = 5.0
ID, AT = "_id", "_at"  # what the vault's payload has beside the record's own: which one, and when it was made
TRANSITIONS, FILL = ("order.transition", "order.corrected"), "order.fill"
_LATER: contextvars.ContextVar[bool] = contextvars.ContextVar("records_later", default=False)


@contextmanager
def later() -> Iterator[None]:
    """In here ``try_flush`` does nothing, on this thread: whoever began flushes once, at the end."""
    token = _LATER.set(True)
    try:
        yield
    finally:
        _LATER.reset(token)


class RecordError(RuntimeError):
    """Records wait in ``execution.db`` and cannot be written to the audit vault now."""


class Records:
    """``vault``: the vault, or where it is (opened when it is first needed), or None: nothing is recorded."""

    def __init__(self, store: ExecutionStore, vault: AuditVault | Path | None, clock: Clock | None = None) -> None:
        self.store = store
        self._vault = vault
        self.clock = clock or SystemClock()

    @classmethod
    def over(
        cls, store: ExecutionStore, audit: Records | AuditVault | Path | None, clock: Clock | None = None
    ) -> Records:
        return audit if isinstance(audit, Records) else cls(store, audit, clock)

    # ------------------------------------------------------------------ storing
    def add(self, conn: sqlite3.Connection, kind: str, payload: Mapping[str, Any]) -> None:
        """Store a record in the transaction of what it describes."""
        if self._vault is None:
            return
        conn.execute(
            "INSERT INTO outbox (record_id, at, kind, payload) VALUES (?, ?, ?, ?)",
            (new_ulid(), self.clock.now().isoformat(), kind, canonical_json(dict(payload))),
        )

    def put(self, kind: str, payload: Mapping[str, Any]) -> None:
        """Store a record of something that changed nothing here."""
        if self._vault is not None:
            with self.store.write() as conn:
                self.add(conn, kind, payload)

    def try_put(self, kind: str, payload: Mapping[str, Any]) -> None:
        """``put``, by a caller that goes on whatever becomes of it."""
        try:
            self.put(kind, payload)
        except sqlite3.Error as exc:
            log.warning("a record was lost: %s: %s", kind, exc)

    # ------------------------------------------------------------------ moving to the vault
    def waiting(self) -> int:
        with self.store.read() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0])

    def flush(self, *, wait_s: float = FLUSH_WAIT_S) -> None:
        """Move every waiting record to the vault, or raise ``RecordError`` within about ``wait_s``.

        Several processes may do so at once. Each writes what is not in the vault yet, and since the outbox gives its
        numbers in the order of the transactions, a process that sees a record sees all before it: the vault keeps
        their order. ``vault_mark.seq`` says after which entry of the vault a waiting record may stand already."""
        if self._vault is None:
            return
        until = time.monotonic() + wait_s
        try:
            with hurry(wait_s), self.store.read() as conn:
                rows = conn.execute(
                    "SELECT record_id, at, kind, payload, (SELECT seq FROM vault_mark) AS mark FROM outbox ORDER BY id"
                ).fetchall()
            if not rows:
                return
            if isinstance(self._vault, Path):
                self._vault = AuditVault(self._vault, wait_s=wait_s)
            batch = [(r["kind"], {**json.loads(r["payload"]), ID: r["record_id"], AT: r["at"]}) for r in rows]
            left = max(until - time.monotonic(), 0.1)
            made = self._vault.extend(batch, wait_s=left, unless=ID, since=rows[0]["mark"])
        except Exception as exc:
            raise RecordError(f"{type(exc).__name__}: {exc}"[:300]) from exc
        try:
            with hurry(wait_s), self.store.write() as conn:
                conn.executemany("DELETE FROM outbox WHERE record_id = ?", [(r["record_id"],) for r in rows])
                if made:
                    conn.execute("UPDATE vault_mark SET seq = MAX(seq, ?)", (made[-1].seq,))
        except sqlite3.Error as exc:  # they are in the vault, where the next flush finds them
            log.warning("the outbox was not emptied: %s", exc)

    def try_flush(self, *, wait_s: float = FLUSH_WAIT_S) -> bool:
        """``flush``, by a caller that goes on without: did it succeed?"""
        if _LATER.get():
            return False
        try:
            self.flush(wait_s=wait_s)
        except RecordError as exc:
            log.warning("records wait in %s for the audit vault: %s", self.store.path.name, exc)
            return False
        return True


@dataclass(frozen=True)
class _Held:
    """What the store holds at one moment, and which of it still waits for its record to reach the vault."""

    moves: frozenset[str]
    fills: frozenset[str]
    waiting: frozenset[str]

    @classmethod
    def by(cls, store: ExecutionStore) -> _Held:
        with store.read() as conn:
            conn.execute("BEGIN")
            moves = conn.execute("SELECT id FROM order_transitions WHERE id > (SELECT transitions FROM vault_mark)")
            found = frozenset(f"transition {r[0]}" for r in moves)
            fills = conn.execute("SELECT fill_id FROM fills WHERE rowid > (SELECT fills FROM vault_mark)")
            booked = frozenset(f"fill {r[0]}" for r in fills)
            waiting = frozenset(_about(r["kind"], r["payload"]) for r in conn.execute("SELECT * FROM outbox"))
        return cls(found, booked, waiting)


def _about(kind: str, payload: str) -> str:
    """Which transition or fill a record is about ("" for any other)."""
    said = json.loads(payload)
    if kind in TRANSITIONS and "transition" in said:
        return f"transition {said['transition']}"
    return f"fill {said['fill_id']}" if kind == FILL else ""


def compare(store: ExecutionStore, vault: AuditVault) -> list[str]:
    """What the vault does not say of the orders in ``store``, or says and the store does not hold. Rows from before
    records were stored with them are left out, and so is what another process writes meanwhile."""
    before = _Held.by(store)
    told = {_about(r.type, r.payload) for kind in (*TRANSITIONS, FILL) for r in vault.records(kind)} - {""}
    after = _Held.by(store)
    out = []
    if stuck := before.waiting & after.waiting:
        out.append(f"{len(stuck)} record(s) or more wait in {store.path.name}: the vault could not be written")
    if missing := sorted((before.moves | before.fills) - before.waiting - told):
        out.append(f"{len(missing)} change(s) in {store.path.name} have no record in the vault: {missing[0]}")
    if strange := sorted(told - after.moves - after.fills):
        out.append(f"{len(strange)} record(s) in the vault are about nothing {store.path.name} holds: {strange[0]}")
    return out
