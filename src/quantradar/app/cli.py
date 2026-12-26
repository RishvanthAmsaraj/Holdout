"""The ``quantradar`` command line.

Radar commands work offline (``--offline``/``--fixtures``: bundled fixtures, no network, no keys).
Live trading and kill-switch clearing are deliberately absent from anything an agent can reach over MCP.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import signal
import sys
from pathlib import Path
from typing import Annotated, Any

import typer

from quantradar import NAME, __version__
from quantradar.app.cli_data import data_app
from quantradar.app.cli_exec import approvals_app, audit_app, kill_app, trade_app
from quantradar.app.cli_quant import backtest_app
from quantradar.core.config import Settings, load_settings
from quantradar.core.logging import configure_logging, secret_values

app = typer.Typer(
    help=f"{NAME}: an open-source quant desk. Nothing trades until it has worked on data it was never shown.",
    no_args_is_help=True,
    add_completion=False,
)
radar_app = typer.Typer(help="Market-intelligence radar (signal-only).", no_args_is_help=True)
mcp_app = typer.Typer(help="radar_mcp, the radar's MCP server.", no_args_is_help=True)
web_app = typer.Typer(help="The API and the dashboard.", no_args_is_help=True)
app.add_typer(radar_app, name="radar")
app.add_typer(mcp_app, name="mcp")
app.add_typer(web_app, name="app")
app.add_typer(data_app, name="data")
app.add_typer(backtest_app, name="backtest")
app.add_typer(trade_app, name="trade")
app.add_typer(approvals_app, name="approvals")
app.add_typer(kill_app, name="kill-switch")
app.add_typer(audit_app, name="audit")

ConfigOpt = Annotated[Path | None, typer.Option("--config", "-c", help="YAML config file", exists=True, dir_okay=False)]
OfflineOpt = Annotated[bool, typer.Option("--offline", help="No network: use the bundled fixtures")]
FixturesOpt = Annotated[bool, typer.Option("--fixtures", help="Use the bundled fixtures (implies --offline)")]
log = logging.getLogger("quantradar.cli")


def _settings(config: Path | None, level: str = "INFO") -> Settings:
    settings = load_settings(config)
    configure_logging(level, secrets=secret_values(settings))
    return settings


def _print(obj: Any) -> None:
    typer.echo(json.dumps(obj, indent=2, default=str, sort_keys=True))


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(__version__)


@app.command()
def demo(
    out: Annotated[Path, typer.Option("--out", help="A new or empty directory: everything the demo makes goes there")],
    offline: Annotated[bool, typer.Option("--offline", help="Always on: the demo needs no network and no keys")] = True,
    seed: Annotated[int | None, typer.Option(help="Seed of the synthetic bars and signals")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the full report as JSON")] = False,
) -> None:
    """The whole pipeline on bundled fixtures and synthetic data: radar, research, risk engine, simulated broker,
    audit trail, dashboard. No network, no API key, no money."""
    from quantradar.app.demo import SEED, run_demo

    configure_logging("WARNING")
    try:
        report = run_demo(out, seed=SEED if seed is None else seed)
    except ValueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc
    if as_json:
        _print(report.as_dict())
    else:
        typer.echo(report.text())
    if not report.audit_ok:
        raise typer.Exit(1)


@web_app.command("serve")
def web_serve(
    host: Annotated[str, typer.Option(help="Loopback unless QR_API_TOKEN is set")] = "127.0.0.1",
    port: Annotated[int, typer.Option(min=1, max=65535)] = 8000,
    data_dir: Annotated[
        Path | None, typer.Option(help="The data directory to show (default: the configured one)", file_okay=False)
    ] = None,
    config: ConfigOpt = None,
) -> None:
    """Serve the API and the dashboard: portfolio, radar, certifications, risk and journal. It can halt trading; it
    cannot place, approve or resume anything."""
    from quantradar.app.api.main import serve

    try:
        serve(load_settings(config), host=host, port=port, data_dir=data_dir)
    except ValueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc


async def _with_radar(settings: Settings, offline: bool, fn: Any, data_dir: Path | None = None) -> Any:
    """Offline runs get their own data directory (``data_dir``, default a fresh temporary one) and no sinks,
    so they never touch the operator's radar database, queue file or pending deliveries."""
    from quantradar.radar.runtime import audit_vault, build_radar

    radar = build_radar(
        settings,
        offline=offline,
        audit=None if offline else audit_vault(settings),
        data_dir=data_dir if offline else None,
    )
    try:
        return await fn(radar)
    finally:
        await radar.aclose()


@radar_app.command("sweep")
def radar_sweep(
    config: ConfigOpt = None,
    offline: OfflineOpt = False,
    fixtures: FixturesOpt = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Write nothing at all (no items, signals or alerts)")
    ] = False,
    dispatch: Annotated[bool, typer.Option("--dispatch/--no-dispatch", help="Deliver alerts")] = True,
    data_dir: Annotated[
        Path | None, typer.Option("--data-dir", help="Offline only: where to keep the isolated fixture radar")
    ] = None,
) -> None:
    """Run one full sweep: collect, synthesize, store signals and queue alerts.

    With --offline the sweep runs on bundled fixtures in an isolated data directory (printed), with no sinks:
    the operator's radar is never touched."""
    settings = _settings(config)
    if data_dir is not None and not (offline or fixtures):  # never a live sweep in place of an isolated one (R3-11)
        raise typer.BadParameter("--data-dir needs --offline (or --fixtures): it is for an isolated fixture radar")
    if data_dir is not None and Path(data_dir).resolve() == Path(settings.data_dir).resolve():
        raise typer.BadParameter("--data-dir is for an isolated fixture radar, not the operator's data directory")

    async def run(radar: Any) -> dict[str, Any]:
        report = await radar.engine.sweep(dry_run=dry_run)
        out = report.summary() | {
            "offline": radar.offline,
            "data_dir": str(radar.data_dir),
            "signals_by_direction": _count(s.direction.value for s in report.signals),
        }
        if dispatch and not dry_run:
            d = await radar.dispatcher.dispatch_once()
            out["delivered"] = len(d.delivered)
        return out

    _print(asyncio.run(_with_radar(settings, offline or fixtures, run, data_dir)))


def _count(values: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return out


@radar_app.command("triggers")
def radar_triggers(config: ConfigOpt = None, offline: OfflineOpt = False, fixtures: FixturesOpt = False) -> None:
    """Check open signals against fresh prices and fire stop/target alerts."""
    settings = _settings(config)

    async def run(radar: Any) -> dict[str, Any]:
        alerts = await radar.engine.check_triggers()
        await radar.dispatcher.dispatch_once()
        return {"triggers": [a.model_dump(mode="json", include={"symbol", "trigger"}) for a in alerts]}

    _print(asyncio.run(_with_radar(settings, offline or fixtures, run)))


@radar_app.command("digest")
def radar_digest(
    config: ConfigOpt = None,
    offline: OfflineOpt = False,
    fixtures: FixturesOpt = False,
    force: Annotated[bool, typer.Option("--force", help="Ignore the once-a-day guard")] = False,
) -> None:
    """Build and queue the daily digest now."""
    settings = _settings(config)

    async def run(radar: Any) -> dict[str, Any]:
        alert = await radar.engine.run_digest(force=force)
        await radar.dispatcher.dispatch_once()
        return {"digest": alert.sections if alert else None}

    _print(asyncio.run(_with_radar(settings, offline or fixtures, run)))


@radar_app.command("dispatch")
def radar_dispatch(config: ConfigOpt = None, offline: OfflineOpt = False) -> None:
    """Deliver queued alerts to the configured sinks once."""
    settings = _settings(config)

    async def run(radar: Any) -> dict[str, Any]:
        rep = await radar.dispatcher.dispatch_once()
        return {"delivered": rep.delivered, "retrying": rep.retrying, "dead": rep.dead}

    _print(asyncio.run(_with_radar(settings, offline, run)))


@radar_app.command("evaluate")
def radar_evaluate(config: ConfigOpt = None) -> None:
    """Score past directional signals against recorded prices, net of costs."""
    from quantradar.radar.evaluate import evaluate_signals, tolerance_for
    from quantradar.radar.runtime import radar_db
    from quantradar.radar.store import RadarStore

    settings = _settings(config)
    tolerance = tolerance_for(settings.radar.trigger_interval_s)
    _print([vars(s) for s in evaluate_signals(RadarStore(radar_db(settings)), tolerance=tolerance)])


@radar_app.command("migrate")
def radar_migrate(
    source: Annotated[
        Path, typer.Option("--from", exists=True, dir_okay=False, help="The legacy Sentiment-Radar data/radar.db")
    ],
    config: ConfigOpt = None,
) -> None:
    """Import a legacy Sentiment-Radar database (idempotent; the legacy file is opened read-only)."""
    from quantradar.radar.legacy_migrate import migrate_legacy
    from quantradar.radar.runtime import radar_db
    from quantradar.radar.store import RadarStore

    settings = _settings(config)
    _print(migrate_legacy(source, RadarStore(radar_db(settings))).as_dict())


@radar_app.command("drain-queue")
def radar_drain_queue(
    path: Annotated[Path | None, typer.Option("--path", help="Queue file")] = None, config: ConfigOpt = None
) -> None:
    """Read and clear the legacy-compatible alerts_queue.txt (takes the writers' lock; nothing is lost)."""
    from quantradar.radar.sinks.jsonl_compat import drain_queue

    settings = _settings(config, level="WARNING")
    for record in drain_queue(path or Path(settings.data_dir) / "alerts_queue.txt"):
        typer.echo(json.dumps(record, ensure_ascii=False, sort_keys=True))


@radar_app.command("start")
def radar_start(config: ConfigOpt = None, offline: OfflineOpt = False, fixtures: FixturesOpt = False) -> None:
    """Run the radar scheduler: sweeps, trigger checks, the daily digest (in its timezone) and delivery."""
    settings = _settings(config)
    asyncio.run(_scheduler(settings, offline or fixtures))


async def _scheduler(settings: Settings, offline: bool) -> None:
    from zoneinfo import ZoneInfo

    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.cron import CronTrigger

    from quantradar.radar.evaluate import evaluate_signals, tolerance_for
    from quantradar.radar.runtime import audit_vault, build_radar

    radar = build_radar(settings, offline=offline, audit=None if offline else audit_vault(settings))
    rs = settings.radar
    sched = AsyncIOScheduler(timezone=ZoneInfo("UTC"))
    common = {"max_instances": 1, "coalesce": True, "misfire_grace_time": 60}
    sched.add_job(radar.engine.sweep, "interval", seconds=rs.sweep_interval_s, id="sweep", **common)
    sched.add_job(radar.engine.check_triggers, "interval", seconds=rs.trigger_interval_s, id="triggers", **common)
    sched.add_job(
        radar.engine.run_digest,
        CronTrigger(hour=rs.digest_hour, minute=0, timezone=ZoneInfo(rs.digest_timezone)),
        id="digest",
        **common,
    )
    sched.add_job(radar.dispatcher.dispatch_once, "interval", seconds=30, id="dispatch", **common)
    tolerance = tolerance_for(rs.trigger_interval_s)
    sched.add_job(
        evaluate_signals,
        "interval",
        hours=1,
        args=[radar.store],
        kwargs={"tolerance": tolerance},
        id="evaluate",
        **common,
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError):  # Windows has no loop signal handlers
            loop.add_signal_handler(sig, stop.set)
    log.info(
        "radar scheduler starting (sweep %ss, triggers %ss, digest %02d:00 %s, offline=%s)",
        rs.sweep_interval_s,
        rs.trigger_interval_s,
        rs.digest_hour,
        rs.digest_timezone,
        offline,
    )
    try:
        await radar.engine.sweep()
    except Exception:  # an initial failure must not stop the schedule
        log.exception("initial sweep failed")
    sched.start()
    try:
        await stop.wait()
    finally:
        sched.shutdown(wait=False)
        await radar.aclose()


@radar_app.command("status")
def radar_status(config: ConfigOpt = None) -> None:
    """Collector health and signal counts."""
    from quantradar.radar.runtime import radar_db
    from quantradar.radar.store import RadarStore

    settings = _settings(config, level="WARNING")
    store = RadarStore(radar_db(settings))
    _print(
        {
            "signals": store.signal_count(),
            "watchlist": store.watchlist(),
            "collector_runs": store.collector_health(limit=20),
        }
    )


@radar_app.command("watchlist")
def radar_watchlist(
    action: Annotated[str, typer.Argument(help="list, add or remove")] = "list",
    symbol: Annotated[str, typer.Argument(help="The ticker or coin to add or remove")] = "",
    kind: Annotated[str, typer.Option("--as", help="What it is, when adding: crypto or equity")] = "",
    config: ConfigOpt = None,
) -> None:
    """Show or change what the radar follows. What a symbol is (a coin or a share) decides the prices and the risk rules
    an order in it is checked by: agents can propose orders only for symbols added here or in the configuration."""
    from quantradar.radar.runtime import radar_db
    from quantradar.radar.store import RadarStore

    settings = _settings(config, level="WARNING")
    store = RadarStore(radar_db(settings))
    store.seed_watchlist(settings.radar.crypto, settings.radar.equities)
    if action == "add" and symbol and kind in ("crypto", "equity"):
        done = store.add_to_watchlist(symbol, kind, "operator")
        if not done:
            typer.echo(f"{symbol.upper()} is on the watchlist already: remove it first to change it", err=True)
            raise typer.Exit(1)
    elif action == "remove" and symbol:
        if not store.remove_from_watchlist(symbol):
            typer.echo(f"{symbol.upper()} is not on the watchlist", err=True)
            raise typer.Exit(1)
    elif action != "list":
        raise typer.BadParameter("say list, add SYMBOL --as crypto|equity, or remove SYMBOL")
    _print(
        [{"symbol": s, "asset_class": ac, "by_operator": bool(store.operators_class(s))} for ac, s in store.watchlist()]
    )


@mcp_app.command("serve")
def mcp_serve(
    config: ConfigOpt = None,
    transport: Annotated[str, typer.Option(help="stdio (default) or http")] = "stdio",
    host: Annotated[str, typer.Option(help="HTTP bind address (loopback by default)")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="HTTP port")] = 8000,
    read_only: Annotated[
        bool, typer.Option("--read-only", help="Hide the tools that change anything (watchlist, proposals)")
    ] = False,
) -> None:
    """Serve radar_mcp over stdio or Streamable HTTP (bearer auth required)."""
    from quantradar.radar.mcp.__main__ import serve

    settings = load_settings(config)
    configure_logging("WARNING", secrets=secret_values(settings))  # stdout is the protocol channel in stdio mode
    try:
        asyncio.run(serve(settings, transport=transport, host=host, port=port, read_only=read_only))
    except ValueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc


def main() -> None:
    try:
        app()
    except KeyboardInterrupt:  # pragma: no cover
        sys.exit(130)


if __name__ == "__main__":
    main()
