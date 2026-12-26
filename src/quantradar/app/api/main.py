"""``create_app(settings)``: the FastAPI app (SPEC 4.3 ``app``; P5-02).

Routes (all under ``/api``; none places, approves or resumes an order):

| Route | What |
|---|---|
| ``GET /api/portfolio`` | positions, cash and equity (in PAPER and LIVE the account's), and the P&L of our fills |
| ``GET /api/portfolio/equity`` | equity at the end of each day |
| ``GET /api/proposals`` | every proposed order and what became of it, newest first; ``/{seq}`` one in full |
| ``GET /api/market/symbols`` | what is held or watched: last price, change, recent closes, the radar's view |
| ``GET /api/market/chart`` | a symbol's daily bars and our fills on it |
| ``GET /api/radar/signals`` | radar signals, newest first, paginated with an opaque cursor (external text flagged) |
| ``GET /api/radar/regime`` | the radar's market regime read |
| ``GET /api/certifications`` | the latest certification reports; ``/{id}/tearsheet`` renders one (sandboxed) |
| ``GET /api/risk`` | mode, route, kill switch and what a halt left, limits, pending approvals and open orders |
| ``GET /api/risk/usage`` | how much of each standing limit the book uses now |
| ``GET /api/risk/exposure`` | the book as shares of equity, and how it would have moved over the past year |
| ``POST /api/risk/rehearse`` | what the risk engine would say of an order; nothing is stored or sent |
| ``GET /api/lab/strategies`` | what can be tested; ``POST /lab/run`` and ``/sweep`` backtest, ``/judge`` certifies |
| ``GET /api/data`` | the daily prices that are stored; ``POST /api/data/fetch`` gets more from a vendor |
| ``GET /api/audit`` | the audit vault's newest records; ``/verify`` recomputes the hash chain |
| ``GET /api/journal`` | journal episodes; ``/similar`` ranks past episodes by regime and radar state |
| ``POST /api/kill-switch/engage`` | halt routing (there is no clear route: clearing is CLI-only, from a terminal) |
| ``WS /ws/radar`` | new radar signals as they are stored |

``GET /healthz`` answers without a token (for container health checks) and says nothing else. The dashboard is
served from ``/`` (static files only). There are no interactive docs (they would load a CDN); the OpenAPI
schema is at ``/api/openapi.json``, behind the token like everything else. The MCP server is never mounted here:
this process holds the execution plane, so the radar's MCP tools run in their own process (``quantradar mcp serve``).
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from quantradar import NAME
from quantradar.app.api.security import TOKEN_ENV, SecurityHeaders, allowed_hosts, is_loopback_host, require_token
from quantradar.app.desk import Prices
from quantradar.app.jobs import Job
from quantradar.app.journal import Journal
from quantradar.core.audit import AuditVault
from quantradar.core.clock import Clock, SystemClock
from quantradar.core.config import Settings
from quantradar.core.types import AssetClass
from quantradar.execution.risk import PortfolioSnapshot, Quote
from quantradar.execution.runtime import VAULT_NAME, ExecutionRuntime, build_runtime
from quantradar.execution.snapshots import book_portfolio, seen_portfolio
from quantradar.radar.mcp.tools import RadarTools
from quantradar.radar.store import RadarStore

LONG_AGO = 3650  # days: as far back as a last price is looked for
WEB_DIR = Path(__file__).resolve().parents[1] / "web"
API_VERSION = "1"


@dataclass
class AppContext:
    """What the routes read. Stores are opened lazily, once per app."""

    settings: Settings
    data_dir: Path
    initial_cash: Decimal = Decimal(100_000)
    clock: Clock = field(default_factory=SystemClock)
    _runtime: ExecutionRuntime | None = None
    _radar: RadarStore | None = None
    _journal: Journal | None = None
    _vault: AuditVault | None = None
    _prices: Prices | None = None
    judging: Job = field(default_factory=lambda: Job("the judging of"))
    fetching: Job = field(default_factory=lambda: Job("the fetching of"))

    @property
    def settings_here(self) -> Settings:
        """The settings with the data directory this app reads."""
        return self.settings.model_copy(update={"data_dir": self.data_dir})

    @property
    def runtime(self) -> ExecutionRuntime:
        if self._runtime is None:
            self._runtime = build_runtime(self.settings, data_dir=self.data_dir, clock=self.clock)
        return self._runtime

    @property
    def opened_runtime(self) -> Callable[[], ExecutionRuntime] | None:
        """The runtime if a request has opened it already. A halt does not open one like this: it could wait for the
        audit vault."""
        opened = self._runtime
        return None if opened is None else lambda: opened

    @property
    def radar(self) -> RadarStore:
        if self._radar is None:
            self._radar = RadarStore(self.data_dir / "radar.db")
        return self._radar

    @property
    def vault(self) -> AuditVault:
        """The audit vault, to read."""
        if self._vault is None:
            self._vault = AuditVault(self.data_dir / VAULT_NAME)
        return self._vault

    @property
    def prices(self) -> Prices:
        if self._prices is None:
            ex = self.settings.execution
            coins = (ex.ccxt_exchange, ex.ccxt_quote)
            self._prices = Prices(self.data_dir, self.radar, self.settings.data.price_source, coins)
        return self._prices

    @property
    def tools(self) -> RadarTools:
        return RadarTools(self.radar, self.settings.radar, clock=self.clock)

    @property
    def journal(self) -> Journal:
        if self._journal is None:
            self._journal = Journal(self.data_dir / "journal.db")
        return self._journal

    @property
    def certifications_db(self) -> Path:
        return self.data_dir / "research" / "certifications.db"

    def quotes(self, symbols: Mapping[str, AssetClass]) -> dict[str, Quote]:
        """The latest recorded quote per symbol in the last week, at its quote time. Where there is none, the last price
        there was, at its time: what is held is worth that, and not what was paid for it (R5g-03)."""
        now = self.clock.now()
        out = {}
        for sym, asset_class in symbols.items():
            series = self.radar.price_series(sym, now - timedelta(days=7), now, asset_class=asset_class.value)
            if series:
                ts, price = series[-1]
                out[sym] = Quote(Decimal(repr(float(price))), ts)
        older = [s for s in symbols if s not in out]
        for sym, rows in self.prices.daily(older, now, LONG_AGO).items():
            out[sym] = Quote(Decimal(repr(float(rows[-1]["close"]))), datetime.fromisoformat(rows[-1]["until"]))
        for sym in older:  # an old quote can be newer than the last bar that is stored (R5h-03)
            since = out[sym].ts if sym in out else now - timedelta(days=LONG_AGO)
            if series := self.radar.price_series(sym, since, now, asset_class=symbols[sym].value):
                out[sym] = Quote(Decimal(repr(float(series[-1][1]))), series[-1][0])
        return out

    @property
    def simulated(self) -> bool:
        return self.runtime.gate.route == "simulated"

    def book(self) -> PortfolioSnapshot | None:
        """The book as the risk engine would be given it now, with the orders on their way (R5-01, R5-02). In the
        simulation it is what the recorded fills leave of ``initial_cash``. In PAPER and LIVE it is the accounts as
        whoever trades last asked them, moved on by what was booked and quoted since: this process need not have their
        keys. None: nobody has asked them yet."""
        store, ex, now = self.runtime.store, self.settings.execution, self.clock.now()

        def at(quotes: Mapping[str, Quote]) -> PortfolioSnapshot | None:
            if self.simulated:
                return book_portfolio(store, self.initial_cash, now, quotes, mode=ex.mode, quote=ex.ccxt_quote)
            return seen_portfolio(store, ex.mode, now, quotes, quote=ex.ccxt_quote)

        held = at({})
        book = None if held is None else at(self.quotes({s: p.asset_class for s, p in held.positions.items()}))
        return None if book is None else self.runtime.service.with_orders(book)


def create_app(
    settings: Settings,
    *,
    data_dir: Path | str | None = None,
    token: str | None = None,
    bind: str = "127.0.0.1",
    initial_cash: Decimal | float = Decimal(100_000),
    clock: Clock | None = None,
    web_dir: Path | None = None,
) -> FastAPI:
    """The app. ``token`` (else none) is required as a bearer token by every ``/api`` route and the WebSocket;
    ``bind`` decides which Host headers are accepted (see ``security``)."""
    from quantradar.app.api.routes import book, controls, desk, lab, radar, research
    from quantradar.app.api.ws import router as ws_router

    ctx = AppContext(
        settings,
        Path(data_dir if data_dir is not None else settings.data_dir),
        Decimal(str(initial_cash)),
        clock or SystemClock(),
    )
    app = FastAPI(
        title=NAME,
        version=API_VERSION,
        debug=False,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.ctx = ctx
    app.state.token = token
    app.state.allowed_hosts = allowed_hosts(bind)
    auth = [Depends(require_token(token))]
    for module in (book, desk, radar, research, lab, controls):
        app.include_router(module.router, prefix="/api", dependencies=auth)
    app.include_router(ws_router)
    app.add_middleware(SecurityHeaders, hosts=app.state.allowed_hosts)

    @app.get("/api/openapi.json", include_in_schema=False, dependencies=auth)
    def openapi() -> JSONResponse:
        return JSONResponse(app.openapi())

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> JSONResponse:
        return JSONResponse({"ok": True})

    web = web_dir or WEB_DIR
    if (web / "index.html").is_file():

        @app.get("/", include_in_schema=False)
        def index() -> FileResponse:
            return FileResponse(web / "index.html", media_type="text/html")

        app.mount("/static", StaticFiles(directory=web / "static"), name="static")
    return app


def serve(
    settings: Settings,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    token: str | None = None,
    data_dir: Path | None = None,
) -> None:
    """Run the app with uvicorn: loopback unless a token is set, never with debug or reload."""
    import uvicorn

    from quantradar.core.logging import configure_logging, secret_values

    token = token or os.environ.get(TOKEN_ENV) or None
    if not is_loopback_host(host) and not token:
        raise ValueError(f"binding to {host} (not loopback) needs a bearer token: set {TOKEN_ENV}")
    if token is not None and len(token) < 24:
        raise ValueError(f"{TOKEN_ENV} must be at least 24 characters")
    redact = list(secret_values(settings)) + ([token] if token else [])
    configure_logging("INFO", secrets=redact)
    app = create_app(settings, data_dir=data_dir, token=token, bind=host)
    uvicorn.run(app, host=host, port=port, reload=False, access_log=False, server_header=False, proxy_headers=False)


def openapi_snapshot(app: FastAPI) -> str:
    """The OpenAPI schema, normalised for a snapshot test."""
    return json.dumps(app.openapi(), indent=1, sort_keys=True) + "\n"
