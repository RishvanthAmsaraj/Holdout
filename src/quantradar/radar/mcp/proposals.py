"""Filing a proposed order for the operator (SPEC 4.7, D8): the one thing an agent can do toward a trade, and only
where the operator set ``radar.mcp.allow_proposals``. It writes to an inbox that the execution plane reads in its own
process; nothing here can size, check, approve or route an order.

The symbol must be one the operator put on the watchlist. What it is, a share or a coin, decides the rules and the
prices it is checked by, so an agent that may write to the watchlist cannot propose what it added itself (R4r1-24).
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from quantradar.core.proposals import VALID_FOR, InboxFull, ProposalInbox, ProposedOrder
from quantradar.core.types import AssetClass
from quantradar.radar.mcp.tools import RadarTools, ToolInputError
from quantradar.radar.sanitize import sanitize_text

PROPOSE_SCOPE = "orders:propose"
NOTE = "Nothing was ordered. A human decides, after the risk engine has checked it."


def propose(
    tools: RadarTools, inbox: ProposalInbox, proposed_by: str, *, symbol: str, why: str, **wanted: Any
) -> dict[str, Any]:
    """File one proposal."""
    sym, _ = tools._symbol(symbol)
    asset_class = tools.store.operators_class(sym)
    if asset_class is None:
        raise ToolInputError(
            f"{sym} was put on the watchlist by an agent. Orders can be proposed only for symbols that the operator "
            f"added: they can run `quantradar radar watchlist remove {sym}` and then `... add {sym} --as equity`"
        )
    text, flags = sanitize_text(why, max_len=500)
    if flags:
        raise ToolInputError(f"'why' was refused ({', '.join(flags)}): give the reason in plain words")
    now = tools._now()
    try:
        proposal = ProposedOrder(
            proposed_at=now,
            proposed_by=proposed_by,
            symbol=sym,
            asset_class=AssetClass(asset_class),
            why=text,
            **wanted,
        )
        inbox.file(proposal)
    except ValidationError as exc:
        raise ToolInputError("; ".join(f"{_where(e)}{e['msg']}" for e in exc.errors())) from exc
    except InboxFull as exc:
        raise ToolInputError(f"{exc}; do not retry until they have looked") from exc
    return {
        "as_of": now.isoformat(),
        "proposal_id": proposal.proposal_id,
        "status": "waiting",
        "expires_at": (now + VALID_FOR).isoformat(),
        "note": NOTE,
    }


def _where(error: Any) -> str:
    return "".join(f"{part}: " for part in error["loc"])
