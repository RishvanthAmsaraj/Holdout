"""Risk status, the rehearsal of an order, and the one action on trading that the API has: engaging the kill switch.
There is deliberately no route that clears it, approves an order or places one."""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal
from typing import Any

import anyio
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from quantradar.app import desk, rehearsal
from quantradar.app.api.main import AppContext
from quantradar.app.api.security import require_action
from quantradar.core.types import AssetClass, Side
from quantradar.data_hub.provider import Adjustment
from quantradar.execution.killswitch import KillSwitchError
from quantradar.execution.runtime import halt_everything
from quantradar.execution.snapshots import radar_market

router = APIRouter(tags=["controls"])
_HALTING = anyio.CapacityLimiter(4)  # threads that nothing else can take: a halt waits for no other request (R5f-01)


@router.get("/risk")
def risk(request: Request) -> dict[str, Any]:
    """Mode and route, the kill switch and what the last halt left undone, the risk limits, pending approvals, the open
    orders of this mode, and the newest order that went to a broker. Whether an order for real money may go out is not
    known here: only the terminal that trades has its confirmation (R5-04)."""
    ctx: AppContext = request.app.state.ctx
    rt, ex = ctx.runtime, ctx.settings.execution
    now = ctx.clock.now()
    out: dict[str, Any] = {
        "mode": ex.mode.value,
        "route": rt.gate.route,
        "confirm_required": ex.confirm_required,
        "kill_switch": vars(rt.kill_switch.state()),
        "halt": desk.after_halt(rt),
        "limits": ex.risk.model_dump(mode="json"),
        "pending_approvals": [a.summary() for a in rt.approvals.pending(now) if a.intent.mode is ex.mode],
        "open_orders": [
            {"order_id": o.order_id, "symbol": o.symbol, "side": o.side.value, "quantity": str(o.quantity),
             "status": o.status.value, "broker": o.broker}
            for o in rt.oms.open_orders() if o.mode is ex.mode
        ],
        "last_order": None if ctx.simulated else desk.last_order(rt.store, ex.mode),
    }  # fmt: skip
    return out


class EngageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=3, max_length=500)
    actor: str = Field("api", min_length=1, max_length=64)


@router.post("/kill-switch/engage", dependencies=[require_action("engage-kill-switch")])
async def engage(request: Request, body: EngageRequest) -> dict[str, Any]:
    """Halt all routing now: cancel open orders, flatten if configured. Says what became of each. Clearing is only
    possible from the CLI at a terminal (``quantradar kill-switch clear``)."""
    ctx: AppContext = request.app.state.ctx

    def halt() -> dict[str, Any]:  # the halt file first: whatever cannot be opened, routing is halted (R4r1-10)
        return halt_everything(
            ctx.data_dir, f"api:{body.actor}", body.reason, lambda: ctx.settings, runtime=ctx.opened_runtime
        ).as_dict()

    try:
        return await anyio.to_thread.run_sync(halt, limiter=_HALTING)
    except KillSwitchError as exc:  # every step was tried; the message says whether routing is halted
        raise HTTPException(status_code=500, detail=str(exc)) from exc


class Rehearsal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(min_length=1, max_length=32)
    side: Side
    quantity: Decimal | None = Field(None, gt=0, le=Decimal(10) ** 12)
    share: Decimal | None = Field(None, gt=0, le=10, description="of equity, instead of a quantity")
    limit_price: Decimal | None = Field(None, gt=0, le=Decimal(10) ** 12)

    @model_validator(mode="after")
    def _one_size(self) -> Rehearsal:
        if (self.quantity is None) == (self.share is None):
            raise ValueError("give a quantity or a share of equity, not both")
        return self


@router.post("/risk/rehearse", dependencies=[require_action("rehearse")])
def rehearse(request: Request, body: Rehearsal) -> dict[str, Any]:
    """What the risk engine would say of an order now, rule by rule. Nothing is stored or sent, and no limit counts the
    question. 409 when the account has not been asked, or nobody has quoted the symbol for a week."""
    ctx: AppContext = request.app.state.ctx
    now, book, symbol = ctx.clock.now(), ctx.book(), body.symbol.strip().upper()
    if book is None:
        raise HTTPException(status_code=409, detail="the account has not been asked yet, so its worth is not known")
    held = {s: p.asset_class for s, p in book.positions.items()}
    known = ctx.prices.names() | {s: a for a, s in ctx.radar.watchlist()}  # stock or coin: the operator's word
    kind = held.get(symbol) or AssetClass(known.get(symbol, AssetClass.EQUITY.value))
    market = radar_market(ctx.radar, {**held, symbol: kind}, now)
    quote = market.quotes.get(symbol)
    price = body.limit_price or (quote.reference if quote is not None else None)
    if price is None:
        raise HTTPException(status_code=409, detail=f"nobody has quoted {symbol} in the last week")
    step = Decimal("0.00000001") if kind is AssetClass.CRYPTO else Decimal("0.0001")
    quantity = body.quantity or (Decimal(str(body.share)) * book.equity / price).quantize(step, ROUND_DOWN)
    if quantity <= 0:
        raise HTTPException(status_code=422, detail="that is less than the smallest quantity")
    ex = ctx.settings.execution
    asked = rehearsal.order(symbol, body.side, quantity, body.limit_price, kind, ex.mode, now)
    market = rehearsal.with_history(
        market, symbol, ctx.prices.daily([symbol], now, 365, Adjustment.TOTAL_RETURN).get(symbol, [])
    )
    return rehearsal.rehearse(ctx.runtime, asked, book, market, ex.risk, now)
