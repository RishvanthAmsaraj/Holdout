"""The kill switch (SPEC 4.4, layer 4): the halt flags, and the steps of engaging and clearing.

Engaging it, from the CLI, the API, a dashboard hotkey or the drawdown breaker:

1. sets the halt flag: a sentinel file (written and fsynced, with its directory) and a row in the execution
   database. Either one present means halted, so a crash half-way, a full disk or a locked database still
   halts; and a flag that cannot be read counts as engaged. The file needs nothing but the data directory;
2. cancels every open order at every broker, and
3. flattens positions, if configured (``execution.kill_switch_flatten``, default false), with reduce-only
   orders that still pass the risk engine and the gate: ``execution.halting`` does both, at all brokers at the same
   time and within one deadline;
4. from then on the OMS refuses all routing, across restarts, until it is cleared.

No step is skipped because an earlier one failed, and none waits for the audit vault: what cannot be written there
now is kept with the orders and written later (``execution.records``). ``HaltReport`` says what was halted and what
was not: whatever may still fill, or is still held after a flatten, is named, and ``KillSwitchError`` raised. It is
kept in the order store until the switch is cleared (``reports``), so that whoever looks later can read it too.

Clearing needs ``quantradar kill-switch clear --operator NAME --reason ...`` from an interactive terminal.
It is not exposed over MCP or the remote API, and Claude Code is denied the command. Every engage and clear
is written to the audit vault, a clear before anything is cleared.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from quantradar.core.audit import AuditVault
from quantradar.core.clock import Clock, SystemClock
from quantradar.core.events import KillSwitchEvent
from quantradar.core.storage.sqlite import hurry
from quantradar.execution.records import RecordError, Records
from quantradar.execution.store import ExecutionStore

SENTINEL_NAME = "KILL_SWITCH_ENGAGED"
STORE_WAIT_S = 2.0  # a halt waits no longer than this for another process's transaction
VAULT_WAIT_S = 1.0  # nor for the vault, once everything else is done


@dataclass
class Place:
    """What a halt did at one broker (or in the simulation), and what it could not."""

    mode: str
    broker: str
    venue: str = ""
    cancelled: list[str] = field(default_factory=list)  # our orders whose cancel is confirmed
    may_fill: dict[str, str] = field(default_factory=dict)  # our orders that are not cancelled for certain, and why
    filled: dict[str, str] = field(default_factory=dict)  # how much of each of them had been filled before
    not_ours: list[str] = field(default_factory=list)  # open there, placed by somebody else, and left alone
    held: dict[str, str] = field(default_factory=dict)  # positions by our book, when nothing was to be closed
    closing: dict[str, str] = field(default_factory=dict)  # symbol -> the order that closes it
    waiting: dict[str, str] = field(default_factory=dict)  # symbol -> held until its close trades, which it has not yet
    left: dict[str, str] = field(default_factory=dict)  # symbol -> what is still held there, and why
    there: dict[str, str] | None = None  # what the account held when it was last asked (None: it was not, or cannot be)
    fills: int = 0  # the last fill booked before that
    problems: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return f"{self.mode} {self.venue or self.broker}"

    def failed(self) -> list[str]:
        out = [f"{self.name}: {p}" for p in self.problems]
        out += [f"{self.name}: order {i} may still fill ({why})" for i, why in self.may_fill.items()]
        out += [f"{self.name}: {sym} is not closed ({why})" for sym, why in self.left.items()]
        if self.broker != "simulated":
            out += [f"{self.name}: {sym} is still held ({why})" for sym, why in self.waiting.items()]
        if self.not_ours:
            out.append(f"{self.name}: open there and not ours, so not cancelled: {', '.join(self.not_ours)}")
        return out


@dataclass
class HaltReport:
    """What was halted: where, and with what left over."""

    data_dir: str
    mode: str
    event: KillSwitchEvent
    places: list[Place] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    records_waiting: int = 0  # for the audit vault: not lost, written later

    @property
    def cancelled_order_ids(self) -> list[str]:
        return list(self.event.cancelled_order_ids)

    @property
    def flattened(self) -> bool:
        return self.event.flattened

    @property
    def failed(self) -> list[str]:
        return [*self.problems, *(f for p in self.places for f in p.failed())]

    def as_dict(self) -> dict[str, Any]:
        return {
            "data_dir": self.data_dir,
            "mode": self.mode,
            **self.event.model_dump(mode="json"),
            "places": [asdict(p) for p in self.places],
            "failed": self.failed,
            "records_waiting": self.records_waiting,
        }


class KillSwitchError(RuntimeError):
    """A clear that is not allowed (no terminal, no operator or no reason), or an engage that could not do everything:
    then ``report`` says what was done and what was not."""

    def __init__(self, message: str, report: HaltReport | None = None) -> None:
        super().__init__(message)
        self.report = report


class Halter(Protocol):
    """What engaging needs from the order path: cancel everything everywhere, close the positions if asked to, and
    say what became of each. It raises nothing that it can say."""

    def stop(self, reason: str, *, flatten: bool) -> list[Place]: ...


@dataclass(frozen=True)
class KillSwitchState:
    engaged: bool
    since: str | None = None
    actor: str | None = None
    reason: str | None = None


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:  # pragma: no cover - platforms without directory fds
        return
    try:
        os.fsync(fd)
    except OSError:  # pragma: no cover
        pass
    finally:
        os.close(fd)


def write_halt_file(data_dir: Path | str, text: str) -> None:
    """The flag that needs no database: every process on ``data_dir`` stops routing once it is there."""
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    with open(Path(data_dir) / SENTINEL_NAME, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    _fsync_dir(Path(data_dir))


def halt_file_present(data_dir: Path | str) -> bool:
    """Is it there? Yes also when that cannot be told: an order waits rather than slips through."""
    try:
        os.stat(Path(data_dir) / SENTINEL_NAME)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


class KillSwitch:
    def __init__(
        self,
        data_dir: Path | str,
        store: ExecutionStore,
        audit: Records | AuditVault | Path | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        st = self.data_dir.resolve().stat()
        self.identity = (st.st_dev, st.st_ino)  # the directory this process holds; a swap is refused in LIVE (R8-06)
        self.sentinel = self.data_dir / SENTINEL_NAME
        self.store = store
        self.clock = clock or SystemClock()
        self.records = Records.over(store, audit, self.clock)

    # ------------------------------------------------------------------ state
    def _last(self) -> Any:
        with self.store.read() as conn:
            return conn.execute(
                "SELECT engaged, actor, reason, ts FROM kill_switch ORDER BY id DESC LIMIT 1"
            ).fetchone()

    def engaged(self) -> bool:
        """Halted? Yes when either flag says so, or cannot be read."""
        if halt_file_present(self.sentinel.parent):
            return True
        try:
            row = self._last()
        except sqlite3.Error:
            return True
        return bool(row is not None and row["engaged"])

    def state(self) -> KillSwitchState:
        try:
            row = self._last()
        except sqlite3.Error as exc:
            return KillSwitchState(True, None, None, f"the halt flag cannot be read: {exc}")
        if not self.engaged():
            return KillSwitchState(
                False, row["ts"] if row else None, row["actor"] if row else None, row["reason"] if row else None
            )
        if row is not None and row["engaged"]:
            return KillSwitchState(True, row["ts"], row["actor"], row["reason"])
        return KillSwitchState(True, None, None, "sentinel file present")

    # ------------------------------------------------------------------ engage / clear
    def engage(
        self, actor: str, reason: str, *, halter: Halter | None = None, flatten: bool = False, mode: str = ""
    ) -> HaltReport:
        now = self.clock.now()
        failed: list[str] = []

        def attempt(step: str, act: Callable[[], Any]) -> Any:
            try:
                return act()
            except Exception as exc:  # the next step matters more than this one's error
                failed.append(f"{step}: {type(exc).__name__}: {exc}"[:1000])
                return None

        with hurry(STORE_WAIT_S):
            attempt("halt file", lambda: self._write_sentinel(f"{now.isoformat()} {actor}: {reason}\n"))
            attempt("halt row", lambda: self._write_row(1, actor, reason, now.isoformat()))
            places: list[Place] = []
            if halter is not None:
                places = attempt("cancel", lambda: halter.stop(f"kill switch: {reason}", flatten=flatten)) or []
            closed = [p for p in places if p.closing and not p.left]
            event = KillSwitchEvent(
                ts_event=now,
                source="kill_switch",
                action="ENGAGE",
                actor=actor,
                reason=reason,
                cancelled_order_ids=[i for p in places for i in p.cancelled],
                flattened=flatten and bool(closed) and not any(p.left or p.waiting or p.problems for p in places),
            )
            report = HaltReport(str(self.data_dir), mode, event, places, failed)
            said = {**event.model_dump(mode="json"), "places": [asdict(p) for p in places], "failed": report.failed}
            attempt("record", lambda: self._keep(now.isoformat(), said))
            self.records.try_flush(wait_s=VAULT_WAIT_S)
            report.records_waiting = attempt("records", self.records.waiting) or 0
        if report.failed:
            state = "engaged" if self.engaged() else "NOT ENGAGED"
            raise KillSwitchError(
                f"the kill switch is {state}, but not everything is done: {'; '.join(report.failed)}", report
            )
        return report

    def _write_sentinel(self, text: str) -> None:
        write_halt_file(self.data_dir, text)

    def _write_row(self, engaged: int, actor: str, reason: str, ts: str) -> None:
        with self.store.write() as conn:
            conn.execute(
                "INSERT INTO kill_switch (engaged, actor, reason, ts) VALUES (?, ?, ?, ?)", (engaged, actor, reason, ts)
            )

    def _keep(self, at: str, said: Mapping[str, Any]) -> None:
        """The report, for the audit vault and for whoever looks at what was halted."""
        with self.store.write() as conn:
            self.records.add(conn, "killswitch.engage", said)
            conn.execute("INSERT INTO halt_reports (at, report) VALUES (?, ?)", (at, json.dumps(said, default=str)))

    def reports(self) -> list[dict[str, Any]]:
        """What each halt did since the switch was last cleared, and what it could not (``Place``, as plain values), the
        newest first. Empty while nothing is halted."""
        if not self.engaged():
            return []
        try:
            with self.store.read() as conn:
                rows = conn.execute(
                    """SELECT report FROM halt_reports WHERE at >= COALESCE(
                       (SELECT ts FROM kill_switch WHERE engaged = 0 ORDER BY id DESC LIMIT 1), '')
                       ORDER BY id DESC"""
                ).fetchall()
        except sqlite3.Error:
            return []
        return [dict(json.loads(r["report"])) for r in rows]

    def clear(self, operator: str, reason: str, *, interactive: bool) -> KillSwitchEvent:
        """Resume routing. Nothing is cleared that cannot be recorded (R4r1-31): who clears it and why is in the audit
        vault first."""
        if not interactive:
            raise KillSwitchError("the kill switch is cleared only from an interactive terminal (TTY)")
        operator, reason = operator.strip(), reason.strip()
        if not operator or not reason:
            raise KillSwitchError("clearing the kill switch needs an operator name and a reason")
        now = self.clock.now()
        event = KillSwitchEvent(ts_event=now, source="kill_switch", action="CLEAR", actor=operator, reason=reason)
        try:
            self.records.put("killswitch.clearing", event.model_dump(mode="json"))
            self.records.flush()
        except (RecordError, sqlite3.Error) as exc:
            raise KillSwitchError(f"it is not cleared, since that cannot be recorded: {exc}") from exc
        with self.store.write() as conn:
            conn.execute(
                "INSERT INTO kill_switch (engaged, actor, reason, ts) VALUES (0, ?, ?, ?)",
                (operator, reason, now.isoformat()),
            )
            self.records.add(conn, "killswitch.clear", event.model_dump(mode="json"))
        self.sentinel.unlink(missing_ok=True)  # last: a crash before this still leaves the switch engaged
        _fsync_dir(self.data_dir)
        self.records.try_flush()
        return event
