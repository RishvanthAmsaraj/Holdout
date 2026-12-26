"""Human-in-the-loop approvals (SPEC 4.4): REQUIRE_CONFIRMATION decisions wait here for a person.

- A pending approval stores the intent and the risk decision with its ``ContextBundle`` (everything the broker
  would be told and where it would go, the rules that tripped, current exposure, a radar summary, a worst-case loss
  estimate and the regime) and expires at the bundle's ``expires_at`` (``execution.approval_ttl_s``, 5 minutes by
  default). ``summary`` shows all of it.
- Approving re-runs the risk engine on a **fresh** snapshot with a ``Confirmation`` of what was shown: the
  approval satisfies those soft rules only, for that order, so anything that has since tripped a hard rule is
  rejected and anything that changed is asked again. An expired approval is never executed.
- Resolving is atomic (``UPDATE ... WHERE status = 'pending'``): two operators cannot both approve. An approval and
  the order it becomes are stored in one transaction (``resolve_in``), so neither exists without the other.
- Every request, approval, rejection and expiry is recorded, together with the change, for the audit vault.

``quantradar approvals list|approve|reject`` is the CLI. The dashboard shows what waits and decides nothing.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from quantradar.core.audit import AuditVault
from quantradar.core.clock import Clock, SystemClock, ensure_utc
from quantradar.core.events import ContextBundle, RiskDecisionEvent, StrategyIntentEvent
from quantradar.execution.records import Records
from quantradar.execution.store import ExecutionStore

APPROVED_BUT = "approved, but "  # begins the reason where a person said yes and the risk engine did not let it go


class ApprovalError(RuntimeError):
    """Unknown, already decided or expired."""


@dataclass(frozen=True)
class Approval:
    approval_id: str
    intent: StrategyIntentEvent
    decision: RiskDecisionEvent
    status: str
    created_at: datetime
    expires_at: datetime
    decided_at: datetime | None = None
    operator: str | None = None
    reason: str | None = None
    order_id: str | None = None

    @property
    def bundle(self) -> ContextBundle | None:
        return self.decision.context_bundle

    def summary(self) -> dict[str, Any]:
        b = self.bundle
        return {
            "approval_id": self.approval_id,
            "status": self.status,
            "expires_at": self.expires_at.isoformat(),
            "order": b.proposed_order if b else {},
            "tripped": [_tripped(r) for r in (b.tripped_rules if b else [])],
            "exposure": b.current_exposure if b else {},
            "radar": b.radar_sentiment_summary if b else [],
            "worst_case_loss": b.worst_case_loss_estimate if b else None,
            "worst_case_basis": b.worst_case_basis if b else None,
            "regime": b.regime if b else None,
        }


def _tripped(r: Any) -> str:
    """A rule, by how much it is broken, and why."""
    measure = "" if r.value is None or r.limit is None else f"{r.value:.4g} against {r.limit:.4g}"
    return f"{r.rule}: {'; '.join(x for x in (measure, r.message) if x) or 'not met'}"


def _dt(x: str | None) -> datetime | None:
    return None if x is None else datetime.fromisoformat(x)


def _iso(now: datetime) -> str:
    """Times are compared as text, so all are written in one zone (R4r1-34)."""
    return ensure_utc(now).isoformat()


class ApprovalBook:
    def __init__(
        self,
        store: ExecutionStore,
        *,
        audit: Records | AuditVault | Path | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.store = store
        self.clock = clock or SystemClock()
        self.records = Records.over(store, audit, self.clock)

    @staticmethod
    def _from_row(row: Any) -> Approval:
        return Approval(
            row["approval_id"],
            StrategyIntentEvent.model_validate_json(row["intent_json"]),
            RiskDecisionEvent.model_validate_json(row["decision_json"]),
            row["status"],
            datetime.fromisoformat(row["created_at"]),
            datetime.fromisoformat(row["expires_at"]),
            _dt(row["decided_at"]),
            row["operator"],
            row["reason"],
            row["order_id"],
        )

    def request(self, intent: StrategyIntentEvent, decision: RiskDecisionEvent, now: datetime) -> Approval:
        if decision.context_bundle is None:
            raise ValueError("only a decision with a ContextBundle can wait for approval")
        approval_id = "ap-" + decision.event_id.removeprefix("rd-")
        with self.store.write() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO approvals
                   (approval_id, intent_json, decision_json, status, created_at, expires_at)
                   VALUES (?, ?, ?, 'pending', ?, ?)""",
                (
                    approval_id,
                    intent.model_dump_json(),
                    decision.model_dump_json(),
                    _iso(now),
                    _iso(decision.context_bundle.expires_at),
                ),
            )
            found = self._from_row(
                conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            )
            about = {"intent_id": intent.intent_id, "decision_id": decision.event_id}
            self.records.add(conn, "hitl.request", {**found.summary(), **about})
        self.records.try_flush()
        return found

    def get(self, approval_id: str) -> Approval | None:
        with self.store.read() as conn:
            row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        return self._from_row(row) if row else None

    def expire_overdue(self, now: datetime) -> list[str]:
        with self.store.write() as conn:
            rows = conn.execute(
                "SELECT approval_id FROM approvals WHERE status = 'pending' AND expires_at <= ?", (_iso(now),)
            ).fetchall()
            ids = [r["approval_id"] for r in rows]
            for i in ids:
                conn.execute(
                    "UPDATE approvals SET status = 'expired', decided_at = ?, reason = 'expired' WHERE approval_id = ?",
                    (_iso(now), i),
                )
                self.records.add(conn, "hitl.expire", {"approval_id": i, "at": _iso(now)})
        if ids:
            self.records.try_flush()
        return ids

    def pending(self, now: datetime) -> list[Approval]:
        self.expire_overdue(now)
        with self.store.read() as conn:
            rows = conn.execute("SELECT * FROM approvals WHERE status = 'pending' ORDER BY created_at").fetchall()
        return [self._from_row(r) for r in rows]

    def open_for_decision(self, approval_id: str, now: datetime) -> Approval:
        """The pending approval, or ``ApprovalError`` (unknown, decided, or expired: expiring it now)."""
        self.expire_overdue(now)
        found = self.get(approval_id)
        if found is None:
            raise ApprovalError(f"no approval {approval_id}")
        if found.status != "pending":
            raise ApprovalError(f"approval {approval_id} is {found.status}")
        return found

    def resolve(
        self,
        approval_id: str,
        status: str,
        operator: str,
        reason: str,
        now: datetime,
        *,
        order_id: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        """Atomically move a pending approval to ``approved`` or ``rejected``; ``ApprovalError`` if it is no
        longer pending (another operator decided, or it expired)."""
        with self.store.write() as conn:
            self.resolve_in(conn, approval_id, status, operator, reason, now, order_id=order_id, details=details)
        self.records.try_flush()

    def resolve_in(
        self,
        conn: sqlite3.Connection,
        approval_id: str,
        status: str,
        operator: str,
        reason: str,
        now: datetime,
        *,
        order_id: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        """``resolve`` in the caller's transaction, which an ``ApprovalError`` undoes."""
        if status not in ("approved", "rejected"):
            raise ValueError("status must be approved or rejected")
        if not operator.strip():
            raise ApprovalError("an approval decision needs an operator")
        changed = conn.execute(
            """UPDATE approvals SET status = ?, decided_at = ?, operator = ?, reason = ?, order_id = ?
               WHERE approval_id = ? AND status = 'pending' AND expires_at > ?""",
            (status, _iso(now), operator.strip(), reason, order_id, approval_id, _iso(now)),
        ).rowcount
        if not changed:
            raise ApprovalError(f"approval {approval_id} is no longer pending")
        about = {"approval_id": approval_id, "operator": operator.strip(), "reason": reason, "order_id": order_id}
        overruled = "hitl.overruled" if reason.startswith(APPROVED_BUT) else "hitl.reject"
        kind = "hitl.approve" if status == "approved" else overruled
        self.records.add(conn, kind, {**about, **(details or {})})

    @staticmethod
    def dumps(approval: Approval) -> str:
        return json.dumps(approval.summary(), indent=2, default=str)
