"""The Lab: backtests with the end of the data held back, and the certification of what looks good. It computes and it
counts what was tried; it places no orders."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from quantradar.app import lab
from quantradar.app.api.main import AppContext
from quantradar.app.api.security import require_action
from quantradar.app.jobs import Busy

router = APIRouter(prefix="/lab", tags=["lab"])
ACTION = "research"
Name = Annotated[str, Field(min_length=1, max_length=64)]
Value = int | float | str


class Test(BaseModel):
    """A strategy, its parameters, and the stored prices to run it on."""

    __test__ = False  # not one of pytest's
    model_config = ConfigDict(extra="forbid")
    strategy: Name
    params: dict[Name, Value] = Field(default_factory=dict, max_length=32)
    symbols: list[Name] = Field(min_length=1, max_length=12)
    days: int = Field(3650, ge=90, le=7300, description="calendar days of prices")
    held_back: float = Field(0.25, ge=0.0, le=0.5, description="the share of them that is not shown, at the end")

    def setup(self) -> lab.Setup:
        symbols = tuple(dict.fromkeys(s.strip().upper() for s in self.symbols))
        return lab.Setup(self.strategy, dict(self.params), symbols, self.days, self.held_back)


class Run(Test):
    look: bool = Field(False, description="also at the part that is held back")


class Sweep(Test):
    vary: Name
    values: list[Value] = Field(min_length=2, max_length=12)


class Judge(Test):
    vary: Name | None = None
    values: list[Value] = Field(default_factory=list, max_length=12)


def _ctx(request: Request) -> AppContext:
    ctx: AppContext = request.app.state.ctx
    return ctx


def _known(strategy: str) -> None:
    if strategy not in {s["id"] for s in lab.catalogue()}:
        raise HTTPException(status_code=404, detail=f"there is no strategy called {strategy}")


@router.get("/strategies")
def strategies() -> dict[str, Any]:
    """Every strategy that can be tested on stored prices, with its parameters."""
    return {"strategies": lab.catalogue()}


@router.get("/prices")
def prices(
    request: Request,
    symbols: Annotated[list[Name], Query(min_length=1, max_length=12)],
    days: Annotated[int, Query(ge=90, le=7300)] = 3650,
    held_back: Annotated[float, Query(ge=0.0, le=0.5)] = 0.25,
) -> dict[str, Any]:
    """The prices that a run would be on, up to the part that is held back. Nothing is run, and nothing counted."""
    ctx, asked = _ctx(request), Test(strategy="none", symbols=symbols, days=days, held_back=held_back).setup()
    try:
        return lab.prices(ctx.settings_here, asked, ctx.clock.now())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=_short(exc)) from exc


@router.post("/run", dependencies=[require_action(ACTION)])
def run(request: Request, body: Run) -> dict[str, Any]:
    """One backtest. Without ``look`` it covers the prices before the part that is held back, and says nothing of that
    part's outcome. It is counted as a trial. 409 while another run is not done: none waits here."""
    _known(body.strategy)
    ctx = _ctx(request)
    try:
        return lab.run(ctx.settings_here, body.setup(), ctx.clock.now(), look=body.look)
    except Busy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=_short(exc)) from exc


@router.post("/sweep", dependencies=[require_action(ACTION)])
def sweep(request: Request, body: Sweep) -> dict[str, Any]:
    """One backtest for each value of one parameter, on the prices before the part that is held back; each counts."""
    _known(body.strategy)
    ctx = _ctx(request)
    try:
        return lab.sweep(ctx.settings_here, body.setup(), body.vary, body.values, ctx.clock.now())
    except Busy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=_short(exc)) from exc


@router.post("/judge", dependencies=[require_action(ACTION)])
def judge(request: Request, body: Judge) -> dict[str, Any]:
    """Start a certification on all of the prices; ``GET /lab/judging`` says how it goes. One at a time."""
    _known(body.strategy)
    ctx, asked, now = _ctx(request), body.setup(), _ctx(request).clock.now()
    grid = [{**asked.params, body.vary: v} for v in body.values] if body.vary and body.values else [dict(asked.params)]
    try:
        return ctx.judging.start(asked.strategy, lambda: lab.judge(ctx.settings_here, asked, grid, now), now)
    except Busy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/judging")
def judging(request: Request) -> dict[str, Any]:
    """The certification that runs, or how the last one asked for here ended."""
    return _ctx(request).judging.state()


def _short(exc: Exception) -> str:
    return str(exc)[:500]
