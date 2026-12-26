"""Orders that an agent proposes, waiting for the execution plane (SPEC 4.4 and 4.7, D8).

An MCP client may file a ``ProposedOrder`` when the operator allows it (``radar.mcp.allow_proposals``, off by
default). Filing is all it can do: the inbox is a file of its own, and the MCP server's process holds no execution
module. The execution plane takes proposals in (``execution.intake``) as agent-origin intents, which the risk engine
refuses or puts before a human. None becomes an order by itself.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from quantradar.core.ids import new_ulid
from quantradar.core.storage.sqlite import Migration, connect, migrate, rollback_quietly
from quantradar.core.types import AssetClass, Side

DEFAULT_FILE = "proposals.db"  # in the configured data directory
MAX_WAITING = 20  # an agent cannot bury the operator
VALID_FOR = timedelta(minutes=15)  # nobody looked in time: the reason to trade is gone
MIGRATIONS = [
    Migration(
        1,
        "proposed orders",
        """
CREATE TABLE proposals (
    proposal_id TEXT PRIMARY KEY,
    proposed_at TEXT NOT NULL,
    body_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('waiting', 'taken', 'refused', 'with_human', 'expired')),
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX proposals_status ON proposals(status);
""",
    )
]


class ProposedOrder(BaseModel):
    """What an agent would like a human to order, and why. ``quantity`` or ``target_weight`` (the share of equity the
    position should have), not both; without a ``limit_price`` it is a market order."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    proposal_id: str = Field(default_factory=new_ulid)
    proposed_at: datetime
    proposed_by: str = Field(min_length=1, max_length=200)
    symbol: str = Field(pattern=r"^[A-Z0-9][A-Z0-9.\-/]{0,19}$")
    asset_class: AssetClass
    side: Side
    quantity: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    target_weight: Decimal | None = Field(default=None, ge=-1, le=1, allow_inf_nan=False)
    limit_price: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    why: str = Field(min_length=10, max_length=500)

    @model_validator(mode="after")
    def _sized_once(self) -> ProposedOrder:
        if (self.quantity is None) == (self.target_weight is None):
            raise ValueError("give a quantity or a target_weight, not both")
        return self


class InboxFull(RuntimeError):
    """``MAX_WAITING`` proposals already wait for a human."""


class ProposalInbox:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        migrate(self.path, MIGRATIONS, namespace="proposals")

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        conn = connect(self.path)
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            rollback_quietly(conn)
            raise
        finally:
            conn.close()

    @staticmethod
    def _expire(conn: sqlite3.Connection, now: datetime) -> None:
        conn.execute(
            "UPDATE proposals SET status = 'expired' WHERE status = 'waiting' AND proposed_at <= ?",
            ((now - VALID_FOR).isoformat(),),
        )

    def file(self, proposal: ProposedOrder) -> None:
        with self._write() as conn:
            self._expire(conn, proposal.proposed_at)
            waiting = conn.execute("SELECT COUNT(*) FROM proposals WHERE status = 'waiting'").fetchone()[0]
            if waiting >= MAX_WAITING:
                raise InboxFull(f"{waiting} proposals already wait for a human")
            conn.execute(
                "INSERT INTO proposals (proposal_id, proposed_at, body_json, status) VALUES (?, ?, ?, 'waiting')",
                (proposal.proposal_id, proposal.proposed_at.isoformat(), proposal.model_dump_json()),
            )

    def take(self, now: datetime, limit: int) -> list[ProposedOrder]:
        """The oldest ``limit`` proposals still waiting, each handed out once, whoever asks."""
        with self._write() as conn:
            self._expire(conn, now)
            rows = conn.execute(
                """SELECT proposal_id, body_json FROM proposals WHERE status = 'waiting'
                   ORDER BY proposed_at, rowid LIMIT ?""",
                (max(limit, 0),),
            ).fetchall()
            conn.executemany(
                "UPDATE proposals SET status = 'taken' WHERE proposal_id = ?", [(r["proposal_id"],) for r in rows]
            )
        return [ProposedOrder.model_validate_json(r["body_json"]) for r in rows]

    def settle(self, proposal_id: str, status: str, detail: str) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE proposals SET status = ?, detail = ? WHERE proposal_id = ?", (status, detail, proposal_id)
            )

    def status(self, proposal_id: str) -> tuple[str, str] | None:
        conn = connect(self.path)
        try:
            row = conn.execute("SELECT status, detail FROM proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()
        finally:
            conn.close()
        return (row["status"], row["detail"]) if row else None
