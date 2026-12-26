"""The desk: proposals and what became of them, prices, the watchlist, limits in use and the audit record. It only
reads, but for the daily prices it can be asked to fetch."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from quantradar.app import desk, fetch
from quantradar.app.api.main import AppContext
from quantradar.app.api.security import require_action
from quantradar.app.exposure import exposure as weigh
from quantradar.app.jobs import Busy
from quantradar.quant.frames import price_lake, stored

router = APIRouter(tags=["desk"])
LAST = 2**63 - 1  # the largest number a record can have


def _ctx(request: Request) -> AppContext:
    ctx: AppContext = request.app.state.ctx
    return ctx


@router.get("/proposals")
def proposals(
    request: Request,
    limit: int = Query(50, ge=1, le=200),
    before: int | None = Query(None, ge=1, le=LAST),
    symbol: str | None = Query(None, max_length=32),
    decision: str | None = Query(None, pattern="^(APPROVE|REJECT|REQUIRE_CONFIRMATION)$"),
) -> dict[str, Any]:
    """Every order that was proposed in this mode, newest first, with the risk engine's decision, the rules it broke and
    the order's state. ``next`` is the ``before`` of the page after this one."""
    ctx = _ctx(request)
    mode = ctx.settings.execution.mode.value
    return desk.proposals(
        ctx.runtime.store, ctx.vault, limit=limit, before=before, symbol=symbol, decision=decision, mode=mode
    )


@router.get("/proposals/{seq}")
def ticket(request: Request, seq: int = Path(ge=1, lt=LAST)) -> dict[str, Any]:
    """One proposal's whole path: each rule with its value and limit, each step of its order, its fills, and the audit
    record it stands in."""
    ctx = _ctx(request)
    found = desk.ticket(ctx.runtime.store, ctx.vault, seq)
    if found is None:
        raise HTTPException(status_code=404, detail="no such proposal")
    return found


@router.get("/market/symbols")
def symbols(request: Request) -> dict[str, Any]:
    """What is held, watched or has stored prices: last price, change, recent closes, the radar's newest view."""
    ctx = _ctx(request)
    now, book = ctx.clock.now(), ctx.book()
    held = {} if book is None else {s: float(p.quantity) for s, p in book.positions.items()}
    return {"as_of": now.isoformat(), "symbols": desk.watching(ctx.radar, ctx.prices, held, now)}


@router.get("/market/chart")
def chart(
    request: Request,
    symbol: str = Query(min_length=1, max_length=32),
    days: int = Query(400, ge=5, le=4000),
) -> dict[str, Any]:
    """A symbol's daily bars (or, without any, the radar's quotes by day) and our fills on it."""
    ctx = _ctx(request)
    return desk.chart(
        ctx.runtime.store, ctx.prices, symbol, ctx.clock.now(), days=days, mode=ctx.settings.execution.mode.value
    )


@router.get("/risk/usage")
def usage(request: Request) -> dict[str, Any]:
    """How much of each standing limit the book uses, as the risk engine works it out: orders on their way included, at
    the newest prices. ``seen_at``: when the account was last asked, null in the simulation. ``usage`` is null when
    nobody has asked it, and empty for a book that is worth nothing."""
    ctx = _ctx(request)
    now, book = ctx.clock.now(), ctx.book()
    out = {"as_of": now.isoformat(), "account": not ctx.simulated, "seen_at": None, "usage": None}
    if book is None:
        return out
    if not ctx.simulated:
        out["seen_at"] = book.as_of.isoformat()
    return {**out, "usage": desk.usage(book, ctx.settings.execution.risk)}


@router.get("/risk/exposure")
def exposure(request: Request) -> dict[str, Any]:
    """What is held as shares of equity, and how that book would have moved over the past year of stored prices: its bad
    days, where its swings come from, and which positions move together. ``history`` is null without enough prices."""
    ctx = _ctx(request)
    book = ctx.book()
    if book is None:
        return {"equity": None, "positions": [], "history": None}
    return weigh(book, ctx.prices, ctx.settings.execution.risk.sectors, ctx.clock.now())


@router.get("/data")
def data(request: Request) -> dict[str, Any]:
    """The daily prices that are stored: each symbol's days, from when to when, and who sent them. And who can be asked
    for more: vendors of stocks, and the crypto exchange, whose coins are priced in ``quote``."""
    ctx = _ctx(request)
    ex = ctx.settings.execution
    asked = {"stocks": list(fetch.VENDORS), "coins": [ex.ccxt_exchange], "quote": ex.ccxt_quote}
    return {"as_of": ctx.clock.now().isoformat(), "stored": stored(price_lake(ctx.data_dir)), "sources": asked}


class Fetch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbols: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9.^=/_-]{1,20}$")]] = Field(min_length=1, max_length=20)
    source: str = Field("yahoo", max_length=32, description="yahoo, stooq, or the configured crypto exchange")
    days: int = Field(3650, ge=1, le=7300)


@router.post("/data/fetch", dependencies=[require_action("fetch-prices")])
def fetch_prices(request: Request, body: Fetch) -> dict[str, Any]:
    """Get daily prices from a vendor and keep them; ``GET /data/fetching`` says how it goes. One at a time."""
    ctx = _ctx(request)
    known = (*fetch.VENDORS, ctx.settings.execution.ccxt_exchange)
    if body.source not in known:
        raise HTTPException(status_code=422, detail=f"prices come from one of {', '.join(known)}")
    symbols, now = list(dict.fromkeys(s.upper() for s in body.symbols)), ctx.clock.now()
    try:
        return ctx.fetching.start(
            ", ".join(symbols), lambda: fetch.fetch(ctx.data_dir, symbols, body.source, body.days, now), now
        )
    except Busy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/data/fetching")
def fetching(request: Request) -> dict[str, Any]:
    """The prices that are being fetched, or how the last fetch asked for here ended."""
    return _ctx(request).fetching.state()


@router.get("/audit")
def audit(
    request: Request, limit: int = Query(50, ge=1, le=200), before: int | None = Query(None, ge=1, le=LAST)
) -> dict[str, Any]:
    """The newest records of the hash-chained audit vault."""
    return desk.records(_ctx(request).vault, limit=limit, before=before)


@router.get("/audit/verify")
def verify(request: Request) -> dict[str, Any]:
    """Recompute the whole chain, in both copies. Read-only."""
    report = _ctx(request).vault.verify()
    return {"ok": report.ok, "records": report.records, "errors": report.errors[:20]}
