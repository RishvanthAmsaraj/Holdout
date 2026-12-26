"""Radar signals and the market regime, through the same views the MCP tools use (external text flagged)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request

from quantradar.app.api.main import AppContext
from quantradar.radar.mcp.tools import ToolInputError

router = APIRouter(prefix="/radar", tags=["radar"])


@router.get("/signals")
def signals(
    request: Request,
    symbol: Annotated[list[str] | None, Query(max_length=20)] = None,
    direction: str | None = Query(None, pattern="^(long|short|neutral)$"),
    min_conviction: float = Query(0.0, ge=0.0, le=1.0),
    since_hours: float | None = Query(None, gt=0, le=24 * 365),
    detailed: bool = False,
    limit: int = Query(20, ge=1, le=100),
    cursor: str | None = Query(None, max_length=200),
) -> dict[str, Any]:
    """Newest first; ``next_cursor`` pages on. Text from the internet is in ``external_text`` fields."""
    ctx: AppContext = request.app.state.ctx
    try:
        return ctx.tools.query_signals(
            symbols=symbol,
            direction=direction,
            min_conviction=min_conviction,
            since_hours=since_hours,
            response_format="detailed" if detailed else "concise",
            limit=limit,
            cursor=cursor,
        )
    except ToolInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/signals/{signal_id}")
def signal(request: Request, signal_id: str) -> dict[str, Any]:
    """One signal with everything it rests on."""
    ctx: AppContext = request.app.state.ctx
    found = ctx.radar.get_signal(signal_id)
    if found is None:
        raise HTTPException(status_code=404, detail="no such signal")
    return ctx.tools.signal_view(found, detailed=True)


@router.get("/regime")
def regime(request: Request, asset_class: str = Query("crypto", pattern="^(crypto|equity)$")) -> dict[str, Any]:
    ctx: AppContext = request.app.state.ctx
    return ctx.tools.market_regime(asset_class, response_format="detailed")
