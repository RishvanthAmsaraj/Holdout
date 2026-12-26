"""The book: what is held and what it is worth, the P&L of the recorded fills, and the episodic trade journal."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request

from quantradar.app.api.main import AppContext
from quantradar.app.portfolio import ZERO, account_curve, account_view, equity_curve, portfolio_view
from quantradar.core.types import AssetClass

router = APIRouter(tags=["book"])


def _ctx(request: Request) -> AppContext:
    ctx: AppContext = request.app.state.ctx
    return ctx


@router.get("/portfolio")
def portfolio(request: Request) -> dict[str, Any]:
    """Positions (average cost, mark, unrealised P&L), cash, realised P&L, fees and equity. The P&L is that of our
    fills. In PAPER and LIVE, positions, cash and equity are the account's, as whoever trades last asked it
    (``seen_at``; null, with no figures, when nobody has)."""
    ctx = _ctx(request)
    store, mode = ctx.runtime.store, ctx.settings.execution.mode
    with store.read() as conn:
        rows = conn.execute("SELECT DISTINCT symbol, asset_class FROM orders WHERE mode = ?", (mode.value,))
        symbols = {str(r[0]): AssetClass(r[1]) for r in rows}
    marks = {s: (q.reference, q.ts) for s, q in ctx.quotes(symbols).items()}
    view = portfolio_view(store, ctx.initial_cash, ctx.clock.now(), marks, mode=mode).as_dict()
    if ctx.simulated:
        return {"mode": mode.value, "account": False, "seen_at": None, **view}
    return {"mode": mode.value, "account": True, **account_view(ctx.book(), view)}


@router.get("/portfolio/equity")
def equity(request: Request) -> dict[str, Any]:
    """Equity at the end of each day: in the simulation of each day with a fill, positions at their last traded price;
    in PAPER and LIVE of each day on which the account was asked. ``start``: what the line began with."""
    ctx = _ctx(request)
    store, mode = ctx.runtime.store, ctx.settings.execution.mode
    if ctx.simulated:
        start, curve = ctx.initial_cash, equity_curve(store, ctx.initial_cash, mode=mode)
    else:
        curve = account_curve(store, mode)
        start = curve[0][1] if curve else ZERO
    return {"start": float(start), "points": [{"day": d.isoformat(), "equity": float(v)} for d, v in curve]}


@router.get("/journal")
def journal(
    request: Request,
    symbol: str | None = Query(None, max_length=32),
    strategy: str | None = Query(None, max_length=64),
    limit: int = Query(50, ge=1, le=500),
) -> dict[str, Any]:
    """Journal episodes, newest first: outcome, regime at entry and exit, radar context, hypothesis, exit reason."""
    eps = _ctx(request).journal.episodes(symbol=symbol, strategy_id=strategy, limit=limit)
    return {"count": len(eps), "episodes": [e.as_dict() for e in eps]}


@router.get("/journal/similar")
def similar(
    request: Request,
    regime: str | None = Query(None, max_length=64),
    direction: str | None = Query(None, pattern="^(LONG|SHORT|NEUTRAL|long|short|neutral)$"),
    conviction: float | None = Query(None, ge=0.0, le=1.0),
    symbol: str | None = Query(None, max_length=32),
    limit: int = Query(10, ge=1, le=100),
) -> dict[str, Any]:
    """Past episodes whose entry looked like this regime and radar state, best match first, with outcomes."""
    report = _ctx(request).journal.similar(
        regime=regime, radar_direction=direction, radar_conviction=conviction, symbol=symbol, limit=limit
    )
    return {
        "count": report.n,
        "win_rate": report.win_rate,
        "mean_return_pct": report.mean_return_pct,
        "matches": [{"score": m.score, **m.episode.as_dict()} for m in report.matches],
    }
