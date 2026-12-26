"""``quantradar trade | approvals | kill-switch | audit``: the execution plane's command line.

Nothing here can bypass the order path: every order is a ``StrategyIntentEvent`` evaluated by the risk
engine, checked by the execution-mode gate and routed by the OMS. Clearing the kill switch and approving an order
need an interactive terminal, an operator and a one-time code shown on the terminal and typed back on it; whatever
sends an order in LIVE needs ``ALLOW_LIVE_TRADING``, ``--confirm-live``, the typed account id and the same code.

Halting needs none of it, nor a configuration that is right: ``kill-switch engage`` writes the halt file before it
reads anything but where the data directory is.

The terminal and the code are friction against automation, not proof of a human: a program can give a child a
pseudo-terminal (``script``) and read the code from it (``expect``). Against an agent that runs as the operator's
OS user they only add steps (the hooks refuse those wrappers, as a tripwire); the boundary is running the agent
as its own user or in a sandbox, without the operator's environment (``ALLOW_LIVE_TRADING``, live credentials)
(Phase 1 review R6-04).
"""

from __future__ import annotations

import asyncio
import hmac
import json
import secrets
import sys
import tempfile
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

import typer

from quantradar.core.clock import utcnow
from quantradar.core.config import (
    Settings,
    halting_data_dir,
    load_settings,
    plain_settings,
    settings_for_halting,
)
from quantradar.core.logging import configure_logging, secret_values
from quantradar.core.types import AssetClass, ExecutionMode, Origin
from quantradar.execution.modes import broker_for

trade_app = typer.Typer(help="Trade in the simulation, on paper or live; open orders.", no_args_is_help=True)
approvals_app = typer.Typer(help="Orders waiting for a human (REQUIRE_CONFIRMATION).", no_args_is_help=True)
kill_app = typer.Typer(help="The kill switch: halt all order routing.", no_args_is_help=True)
audit_app = typer.Typer(help="The tamper-evident audit vault.", no_args_is_help=True)

ConfigOpt = Annotated[Path | None, typer.Option("--config", "-c", help="YAML config file", exists=True, dir_okay=False)]
AnyConfigOpt = Annotated[Path | None, typer.Option("--config", "-c", help="YAML config file, right or wrong")]
DataDirOpt = Annotated[Path | None, typer.Option("--data-dir", help="The trading process's data directory")]
ConfirmLiveOpt = Annotated[bool, typer.Option("--confirm-live", help="In LIVE: you mean real money")]
OperatorOpt = Annotated[str, typer.Option("--operator", help="Who is deciding (recorded in the audit vault)")]
CashOpt = Annotated[float, typer.Option(help="Starting cash of the book the fills are booked against")]


def _settings(config: Path | None) -> Settings:
    settings = load_settings(config)
    configure_logging("WARNING", secrets=secret_values(settings))
    return settings


def _print(obj: Any) -> None:
    typer.echo(json.dumps(obj, indent=2, default=str, sort_keys=True))


def _params(values: list[str] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in values or []:
        key, sep, raw = item.partition("=")
        if not sep:
            raise typer.BadParameter(f"--param takes key=value, got {item!r}")
        try:
            out[key] = json.loads(raw)
        except json.JSONDecodeError:
            out[key] = raw
    return out


def _runtime(settings: Settings, data_dir: Path | None = None, **kw: Any) -> Any:
    from quantradar.execution.runtime import build_runtime

    return build_runtime(settings, data_dir=data_dir, **kw)


# ---------------------------------------------------------------------- trade
@trade_app.command("shadow")
def trade_shadow(
    strategy: Annotated[str, typer.Option(help="Registered strategy id")] = "momentum",
    param: Annotated[list[str] | None, typer.Option(help="Strategy parameter as key=value (repeatable)")] = None,
    bars: Annotated[int, typer.Option(help="Synthetic daily bars to replay (seeded, offline)")] = 600,
    seed: Annotated[int, typer.Option(help="Seed of the synthetic series")] = 0,
    weight: Annotated[float, typer.Option(help="Fraction of equity a full target puts in the symbol")] = 0.005,
    data_dir: Annotated[
        Path | None, typer.Option(help="Where the replay's orders and audit go (default: a new temp dir)")
    ] = None,
    symbol: Annotated[
        list[str] | None, typer.Option("--symbol", help="Replay the stored daily prices of these instead (repeatable)")
    ] = None,
    config: ConfigOpt = None,
) -> None:
    """Replay bars through the whole order path in SHADOW mode (risk engine, gate, OMS, simulated broker)."""
    from quantradar.app.cli_quant import stored_bars
    from quantradar.data_hub.synthetic import gbm
    from quantradar.execution.runner import ReplayRunner
    from quantradar.quant.strategies import build_strategy

    settings = _settings(config)
    if settings.execution.mode not in (ExecutionMode.SHADOW, ExecutionMode.BACKTEST):
        raise typer.BadParameter(f"trade shadow replays in SHADOW; execution.mode is {settings.execution.mode.value}")
    root = data_dir or Path(tempfile.mkdtemp(prefix="quantradar-shadow-"))
    runtime = _runtime(settings, root)
    if symbol:
        frames = {s: f.tail(bars) for s, f in stored_bars(settings, symbol, 3650).frames.items()}
    else:
        frames = {"SYN": gbm(bars, seed=seed)}
    strat = build_strategy(strategy, **_params(param))
    result = ReplayRunner(runtime.service).run(strat, frames, allocation=dict.fromkeys(frames, weight))
    _print(
        {
            "data_dir": str(root),
            "mode": settings.execution.mode.value,
            "decisions": result.decisions,
            "failed_rules": result.failed_rules,
            "fills": len(result.fills),
            "pending_approvals": len(result.approvals),
            "final_equity": float(result.equity[-1]),
            "kill_switch": runtime.kill_switch.engaged(),
        }
    )


@trade_app.command("status")
def trade_status(config: ConfigOpt = None) -> None:
    """The mode, where orders would go, the kill switch, open orders, pending approvals and LIVE blockers."""
    from quantradar.execution.modes import broker_for

    settings = _settings(config)
    rt = _runtime(settings)
    now = utcnow()
    out: dict[str, Any] = {
        "data_dir": str(settings.data_dir.resolve()),
        "mode": settings.execution.mode.value,
        "route": rt.gate.route,
        "kill_switch": vars(rt.kill_switch.state()),
        "records_waiting_for_the_vault": rt.records.waiting(),
        "open_orders": len(rt.oms.open_orders()),
        "pending_approvals": len(rt.approvals.pending(now)),
    }
    if settings.execution.mode is ExecutionMode.LIVE:
        out["live_blockers"] = rt.gate.live_blockers(broker_for(AssetClass.EQUITY, settings))
    _print(out)


def _order(rec: Any) -> dict[str, Any]:
    keys = (
        "order_id",
        "symbol",
        "asset_class",
        "side",
        "quantity",
        "filled_quantity",
        "order_type",
        "limit_price",
        "stop_price",
        "tif",
        "status",
        "purpose",
        "strategy_id",
        "mode",
        "broker",
        "venue",
        "reason",
        "created_at",
        "sent_at",
    )
    return {k: getattr(rec, k) for k in keys}


@trade_app.command("orders")
def trade_orders(config: ConfigOpt = None) -> None:
    """The open orders, as this data directory last heard of them (`trade reconcile` asks the brokers)."""
    _print([_order(r) for r in _runtime(_settings(config)).oms.open_orders()])


@trade_app.command("cancel")
def trade_cancel(
    order_id: str,
    reason: Annotated[str, typer.Option(help="Why (recorded)")] = "cancelled by the operator",
    write_off: Annotated[
        bool, typer.Option("--write-off", help="Its broker does not know the order any more: close it here")
    ] = False,
    operator: Annotated[str, typer.Option("--operator", help="Who says so (for --write-off)")] = "",
    config: ConfigOpt = None,
) -> None:
    """Cancel one open order. Exit code 1 while its broker has not confirmed: it may still fill. An order that the
    broker had and does not know any more (a reset paper account) stays open, and counts, until somebody writes it
    off."""
    from quantradar.execution.orders import OPEN

    oms = _runtime(_settings(config)).oms
    if write_off:
        try:
            rec = oms.write_off(order_id, operator, reason)
        except ValueError as exc:
            typer.echo(f"refused: {exc}", err=True)
            raise typer.Exit(2) from exc
    else:
        rec = oms.cancel(order_id, reason)
    if rec is None:
        typer.echo(f"no order {order_id}", err=True)
        raise typer.Exit(2)
    _print(_order(rec))
    if rec.status in OPEN:
        raise typer.Exit(1)


@trade_app.command("reconcile")
def trade_reconcile(config: ConfigOpt = None) -> None:
    """Ask every broker with credentials, or ever used here, what became of our orders, and book their fills; list what
    differs: orders unknown on either side, and positions. Exit code 1 when a broker could not be asked."""
    reports = _runtime(_settings(config)).oms.reconcile()
    _print([vars(r) for r in reports])
    if any(r.error or r.unreachable for r in reports):
        raise typer.Exit(1)


@trade_app.command("flatten")
def trade_flatten(
    operator: OperatorOpt,
    symbols: Annotated[list[str] | None, typer.Argument(help="The positions to close (default: all)")] = None,
    reason: Annotated[str, typer.Option(help="Why (recorded)")] = "closed by the operator",
    confirm_live: ConfirmLiveOpt = False,
    config: ConfigOpt = None,
) -> None:
    """Close positions now with reduce-only market orders, also while the kill switch is engaged. They pass the risk
    engine and the gate, and never go past flat. Other orders stay as they are: one that could still open a position
    again is named. Exit code 1 when something is left: the output says what, and why."""
    from quantradar.execution.symbols import known_as

    settings = _settings(config)
    rt = _runtime(settings, confirmation=_live_confirmation(settings, operator, confirm_live, "close positions"))
    names = {s: {known_as(s, ac, settings.execution.ccxt_quote) for ac in AssetClass} for s in symbols or ()}
    only = set().union(*names.values()) or None
    places = rt.service.close_positions(f"{operator.strip()}: {reason}", only=only)
    found = {s for p in places for s in (*p.closing, *p.waiting, *p.left)}
    absent = [s for s, called in names.items() if not called & found]
    open_ = [
        {"order_id": o.order_id, "side": o.side.value, "quantity": str(o.quantity), "symbol": o.symbol}
        for o in rt.oms.open_orders()
        if o.mode is settings.execution.mode and o.purpose != "flatten" and (only is None or o.symbol in only)
    ]
    _print(
        {
            "mode": settings.execution.mode.value,
            "places": [vars(p) for p in places],
            "not_held": absent,
            "still_open": open_,  # quantradar trade cancel ORDER
        }
    )
    if absent or open_ or any(p.failed() for p in places):
        raise typer.Exit(1)


def _typed_code(action: str) -> bool:
    """Show a one-time code on the controlling terminal and read it back from there (not from stdin, which a
    pipe or a file can feed): True only when it was typed back exactly."""
    code = secrets.token_hex(4).upper()
    try:
        with open("/dev/tty", "r+", encoding="utf-8") as tty:
            tty.write(f"To {action}, type this code: {code}\n> ")
            tty.flush()
            typed = tty.readline().strip().upper()
    except OSError:
        return False
    return hmac.compare_digest(typed, code)


def _live_confirmation(settings: Settings, operator: str, confirm_live: bool, action: str) -> Any:
    """In LIVE, what every order for real money needs beside its approval: the flag, the account id typed at a terminal,
    and the code. None in the other modes."""
    from quantradar.execution.modes import LiveConfirmation

    if settings.execution.mode is not ExecutionMode.LIVE:
        return None
    if not confirm_live:
        typer.echo("refused: LIVE trading needs --confirm-live", err=True)
        raise typer.Exit(2)
    if not sys.stdin.isatty():
        typer.echo("refused: the live account id must be typed at an interactive terminal", err=True)
        raise typer.Exit(2)
    typed = typer.prompt("Type the live account id to confirm")
    if not _typed_code(f"{action} in LIVE"):
        typer.echo("refused: the confirmation code was not typed back", err=True)
        raise typer.Exit(2)
    return LiveConfirmation(operator.strip(), typed.strip(), utcnow())


SymbolsOpt = Annotated[list[str] | None, typer.Option("--symbol", help="What to trade (repeatable)")]
WeightOpt = Annotated[float, typer.Option(min=0.0, max=1.0, help="Share of equity a full target puts in one symbol")]
DriftOpt = Annotated[
    list[str] | None, typer.Option("--accept-drift", help="A position our fills do not explain, to be taken as it is")
]
RefreshOpt = Annotated[bool, typer.Option("--refresh/--no-refresh", help="Ask the price sources for quotes first")]
OverrideOpt = Annotated[
    str, typer.Option(metavar="REASON", help="Trade without a PASS certification; the reason is recorded")
]


async def _fresh_quotes(settings: Settings, symbols: dict[str, AssetClass]) -> None:
    from quantradar.radar.engine import PRICE_KINDS
    from quantradar.radar.runtime import build_radar

    radar = build_radar(settings)
    try:
        await radar.engine.collect(kinds=PRICE_KINDS, watchlist=[(kind.value, s) for s, kind in symbols.items()])
    finally:
        await radar.aclose()


def _refresh(settings: Settings, rt: Any, traded: dict[str, AssetClass]) -> None:
    """Ask for the price of what is traded, and of everything the accounts hold: each limit is a share of the whole
    (R4r2-10)."""
    held = {s: a.asset_class for a in rt.oms.accounts().values() for s in a.positions}
    asyncio.run(_fresh_quotes(settings, {**held, **traded}))


def _step(
    settings: Settings,
    rt: Any,
    strat: Any,
    symbols: list[str],
    weight: float,
    asset_class: AssetClass,
    accept_drift: list[str] | None,
    refresh: bool,
) -> list[Any]:
    """One step of ``strat`` on the account: compare the books, get quotes, order what differs from what it wants."""
    from quantradar.app.cli_quant import stored_bars
    from quantradar.execution.session import StepRunning, one_at_a_time, step
    from quantradar.execution.symbols import known_as
    from quantradar.radar.runtime import radar_db
    from quantradar.radar.store import RadarStore

    ex, traded = settings.execution, dict.fromkeys(symbols, asset_class)
    if not rt.oms.can_ask(ex.mode, broker := broker_for(asset_class, settings)):
        typer.echo(f"refused: this terminal has no credentials for {broker}", err=True)
        raise typer.Exit(2)
    prices = stored_bars(settings, symbols, 3650, coins=asset_class is AssetClass.CRYPTO)
    if "synthetic" in prices.dataset:
        typer.echo(f"refused: these prices are made up ({prices.dataset})", err=True)
        raise typer.Exit(2)
    known = tuple(RadarStore(radar_db(settings)).query_signals(symbols=symbols, limit=100_000))

    def look() -> tuple[Any, Any, datetime]:
        now = utcnow()
        return (*_look(settings, rt, traded, Decimal(0), now), now)

    try:
        with one_at_a_time(settings.data_dir, ex.mode):
            reports = [r for r in rt.oms.reconcile() if r.mode == ex.mode.value]
            _refuse_unless_the_books_agree(reports, {s.upper() for s in accept_drift or ()})
            if refresh:
                _refresh(settings, rt, traded)
            theirs = {known_as(s, asset_class, ex.ccxt_quote) for r in reports for s in r.unknown_symbols}
            busy = dict.fromkeys(theirs, "an order that was not placed here is open there: trade reconcile")
            moves = step(
                rt.service,
                strat,
                prices.frames,
                dict.fromkeys(symbols, weight),
                look,
                newest=prices.newest,
                asset_class=asset_class,
                radar=known,
                busy=busy,
            )
    except (StepRunning, ValueError) as exc:  # a symbol by another name than its market's, an unsuitable strategy
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(2) from exc
    rt.service.hold()
    return moves


_SHOWN = ("order_id", "side", "quantity", "order_type", "limit_price", "status")


def _told(m: Any) -> dict[str, Any]:
    """One move of a step, for a reader."""
    out: dict[str, Any] = {"symbol": m.symbol, "bar": m.day and m.day.isoformat()}
    out |= {k: None if x is None else round(x, 6) for k, x in (("wants", m.wants), ("holds", m.holds))}
    if m.outcome is None:
        return {**out, "ordered": None, "why": m.why}
    order, decision = m.outcome.order, m.outcome.decision
    why = ["it waits for a person: quantradar approvals list"] if m.outcome.approval_id else []
    why += [f"{r.rule}: {r.message or r.value}" for r in decision.failed]
    if order is not None and (order.reason or m.failed):
        why.append(order.reason or f"it was {order.status.value.lower()} at once, and no reason was given")
    why += [m.why] if m.why else []
    out |= {"decision": decision.decision.value, "why": "; ".join(why)}
    out["ordered"] = None if order is None else {k: order.model_dump(mode="json")[k] for k in _SHOWN}
    return out | ({"approval_id": m.outcome.approval_id} if m.outcome.approval_id else {})


def _done(moves: list[Any]) -> None:
    """Exit code 1 when something was wanted and did not happen: whoever runs a step unattended has to hear of it."""
    if stuck := [m.symbol for m in moves if m.failed]:
        typer.echo(f"not done: {', '.join(stuck)} (see why above)", err=True)
        raise typer.Exit(1)


@trade_app.command("paper")
def trade_paper(
    symbol: Annotated[list[str], typer.Option("--symbol", help="What to trade (repeatable)")],
    strategy: Annotated[str, typer.Option(help="Registered strategy id")] = "momentum",
    param: Annotated[list[str] | None, typer.Option(help="Strategy parameter as key=value (repeatable)")] = None,
    weight: WeightOpt = 0.02,
    asset_class: Annotated[AssetClass, typer.Option(help="equity | crypto")] = AssetClass.EQUITY,
    accept_drift: DriftOpt = None,
    refresh: RefreshOpt = True,
    config: ConfigOpt = None,
) -> None:
    """One step on your broker's practice account: what the strategy wants to hold after the newest stored bar, and
    orders for what differs, each through the risk engine. Run it once a day after fetching prices (cron will do). Needs
    execution.mode PAPER and the broker's paper keys. Exit code 1 when something it wanted was not ordered."""
    from quantradar.quant.strategies import build_strategy

    settings = _settings(config)
    if settings.execution.mode is not ExecutionMode.PAPER:
        typer.echo(f"refused: execution.mode is {settings.execution.mode.value}, not PAPER", err=True)
        raise typer.Exit(2)
    strat = build_strategy(strategy, **_params(param))
    moves = _step(settings, _runtime(settings), strat, symbol, weight, asset_class, accept_drift, refresh)
    _print({"mode": "PAPER", "strategy": strat.id, "steps": [_told(m) for m in moves]})
    _done(moves)


@trade_app.command("live")
def trade_live(
    strategy: Annotated[str, typer.Option(help="The strategy to trade (it needs a PASS certification)")],
    operator: OperatorOpt,
    confirm_live: Annotated[bool, typer.Option("--confirm-live", help="Required: you mean real money")] = False,
    param: Annotated[list[str] | None, typer.Option(help="Strategy parameter as key=value (repeatable)")] = None,
    asset_class: Annotated[
        AssetClass, typer.Option(help="What it trades: a certification covers one asset class")
    ] = AssetClass.EQUITY,
    override_certification: OverrideOpt = "",
    symbol: SymbolsOpt = None,
    weight: WeightOpt = 0.02,
    accept_drift: DriftOpt = None,
    refresh: RefreshOpt = True,
    config: ConfigOpt = None,
) -> None:
    """Trade with real money: every LIVE condition is checked and each unmet one is listed; with all of them met and
    ``--symbol`` given, one step like that of ``trade paper``. Needs ALLOW_LIVE_TRADING=true, execution.mode LIVE, this
    flag and the live account id typed at a terminal. The strategy needs a PASS certification of its exact version and
    parameters, on real data, for this asset class. Exit code 1 when something it wanted was not ordered."""
    from quantradar.execution.admission import CertificationOverride, plain_params
    from quantradar.quant.audit.trials import params_hash
    from quantradar.quant.strategies import build_strategy

    if not confirm_live:
        typer.echo("refused: LIVE trading needs --confirm-live", err=True)
        raise typer.Exit(2)
    settings = _settings(config)  # refuses execution.mode LIVE without ALLOW_LIVE_TRADING=true
    if settings.execution.mode is not ExecutionMode.LIVE:
        typer.echo(f"refused: execution.mode is {settings.execution.mode.value}, not LIVE", err=True)
        raise typer.Exit(2)
    rt = _runtime(settings, confirmation=_live_confirmation(settings, operator, confirm_live, "trade"))
    strat = build_strategy(strategy, **_params(param))
    params = plain_params(strat)
    override = None
    if override_certification.strip():
        override = CertificationOverride(
            strat.id, strat.version, params_hash(params), operator.strip(), override_certification.strip()
        )
    blockers = rt.gate.admit(strat, asset_class, override=override)
    blockers += rt.gate.live_blockers(broker_for(asset_class, settings))
    what = {"strategy": strat.id, "version": strat.version, "params": params, "asset_class": asset_class.value}
    rt.records.put("trade.live_confirmation", {"operator": operator, **what, "blockers": blockers})
    rt.records.flush()
    if blockers:
        _print({"live": False, "blockers": blockers})
        raise typer.Exit(1)
    moves = _step(settings, rt, strat, symbol, weight, asset_class, accept_drift, refresh) if symbol else []
    _print({"live": True, **what, "operator": operator, "steps": [_told(m) for m in moves]})
    _done(moves)


# ---------------------------------------------------------------------- approvals
def _look(settings: Settings, rt: Any, traded: dict[str, AssetClass], cash: Decimal, now: datetime) -> tuple[Any, Any]:
    """The book, and the market as the radar last saw it, now. In PAPER and LIVE the book is what the accounts say
    (R4r1-26); in the simulation, what the recorded fills leave of ``cash``."""
    from quantradar.execution.snapshots import account_portfolio, book_portfolio, radar_market
    from quantradar.radar.runtime import radar_db
    from quantradar.radar.store import RadarStore

    mode, quote, radar = settings.execution.mode, settings.execution.ccxt_quote, RadarStore(radar_db(settings))
    if rt.gate.route == "simulated":
        held = book_portfolio(rt.store, cash, now, mode=mode, quote=quote).positions
        market = radar_market(radar, {**{s: p.asset_class for s, p in held.items()}, **traded}, now)
        return book_portfolio(rt.store, cash, now, market.quotes, mode=mode, quote=quote), market
    fills, accounts = rt.service.last_fill(), rt.oms.accounts()
    symbols = {s: a.asset_class for a in accounts.values() for s in a.positions}
    market = radar_market(radar, {**symbols, **traded}, now)
    return account_portfolio(rt.store, accounts, fills, now, market.quotes, mode=mode), market


def _by_operator(settings: Settings) -> Any:
    """What a symbol is, by the operator's word: the configuration's, or the watchlist's where no agent wrote it."""
    from quantradar.radar.runtime import radar_db
    from quantradar.radar.store import RadarStore

    crypto, equities = ({s.upper() for s in names} for names in (settings.radar.crypto, settings.radar.equities))

    def class_of(symbol: str) -> AssetClass | None:
        if (symbol in crypto) != (symbol in equities):
            return AssetClass.CRYPTO if symbol in crypto else AssetClass.EQUITY
        said = RadarStore(radar_db(settings)).operators_class(symbol)
        return AssetClass(said) if said else None

    return class_of


@approvals_app.command("list")
def approvals_list(cash: CashOpt = 100_000.0, config: ConfigOpt = None) -> None:
    """Pending approvals with everything there is to decide on (expired ones are marked expired). Orders that agents
    proposed are taken in first: each is refused by the risk engine or waits here."""
    from quantradar.core.proposals import DEFAULT_FILE, ProposalInbox
    from quantradar.execution.intake import take_in

    settings = _settings(config)
    rt, now, inbox = _runtime(settings), utcnow(), settings.data_dir / DEFAULT_FILE
    if inbox.exists():
        start, class_of = Decimal(str(cash)), _by_operator(settings)

        def look(symbol: str) -> tuple[Any, Any]:
            return _look(settings, rt, {symbol: class_of(symbol)}, start, now)

        for t in take_in(rt.service, ProposalInbox(inbox), look, now, class_of=class_of):
            if t.approval_id is None:
                who, what = t.proposal.proposed_by, f"{t.proposal.side.value} {t.proposal.symbol}"
                typer.echo(f"refused a proposal by {who} ({what}): {'; '.join(t.refused)}", err=True)
    _print([a.summary() for a in rt.approvals.pending(now)])


@approvals_app.command("approve")
def approvals_approve(
    approval_id: str,
    operator: OperatorOpt,
    accept_drift: Annotated[
        list[str] | None,
        typer.Option("--accept-drift", help="A position that our fills do not explain, to be taken as it is"),
    ] = None,
    confirm_live: ConfirmLiveOpt = False,
    override_certification: OverrideOpt = "",
    refresh: RefreshOpt = True,
    cash: CashOpt = 100_000.0,
    config: ConfigOpt = None,
) -> None:
    """Approve: the risk engine re-evaluates on a fresh snapshot (soft rules satisfied as far as they were shown, hard
    rules binding). Needs a terminal and a one-time code: whoever may run commands here is not yet somebody who may
    approve. The brokers are asked first: when one does not answer, or an account holds what our fills do not explain,
    nothing is decided. In LIVE a strategy's order needs that strategy's certification here too."""
    from quantradar.execution.admission import CertificationOverride
    from quantradar.execution.hitl import ApprovalError
    from quantradar.execution.killswitch import KillSwitchError

    settings = _settings(config)
    try:
        pending = _runtime(settings).approvals.open_for_decision(approval_id, utcnow())
        typer.echo(json.dumps(pending.summary(), indent=2, default=str), err=True)
        if not _typed_code(f"approve {approval_id} (what it orders is shown above)"):
            typer.echo("refused: approving needs a terminal, and the code shown there typed back", err=True)
            raise typer.Exit(2)
        rt = _runtime(settings, confirmation=_live_confirmation(settings, operator, confirm_live, "order"))
        intent, override = pending.intent, None
        if intent.origin is Origin.STRATEGY:  # admitted in this process, on what is known now (R4r2-09)
            if why := override_certification.strip():
                who = (intent.strategy_id, intent.strategy_version, intent.strategy_params_hash)
                override = CertificationOverride(*who, operator.strip(), why)
            if blockers := rt.gate.admit_as_ordered(intent, override=override):
                typer.echo(f"refused, and it still waits: {'; '.join(blockers)}", err=True)
                raise typer.Exit(2)
        broker, simulated = broker_for(intent.asset_class, settings), rt.gate.route == "simulated"
        if not simulated and not rt.oms.can_ask(settings.execution.mode, broker):
            typer.echo(f"refused: this terminal has no credentials for {broker}, so its account is not known", err=True)
            raise typer.Exit(2)
        reports = [r for r in rt.oms.reconcile() if r.mode == settings.execution.mode.value]
        _refuse_unless_the_books_agree(reports, {s.upper() for s in accept_drift or ()})
        traded = {intent.symbol: intent.asset_class}
        if refresh and not simulated:
            _refresh(settings, rt, traded)
        now = utcnow()
        portfolio, market = _look(settings, rt, traded, Decimal(str(cash)), now)
        outcome = rt.service.approve(approval_id, operator, portfolio, market, now)
    except ApprovalError as exc:  # unknown, already decided, expired, or not to be ordered from here
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(2) from exc
    except KillSwitchError as exc:  # the drawdown breaker tripped, and a step of halting failed
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    _print(
        {
            "decision": outcome.decision.decision.value,
            "equity": str(portfolio.equity),
            "order": outcome.order.model_dump(mode="json") if outcome.order else None,
            "failed": [r.model_dump() for r in outcome.decision.failed],
            "new_approval_id": outcome.approval_id,  # the order changed since it was shown: look at it again
            "orders_that_differ": {
                r.broker: {"unknown_to_us": r.unknown_to_us, "missing_at_broker": r.missing_at_broker}
                for r in reports
                if r.unknown_to_us or r.missing_at_broker
            },
        }
    )


def _refuse_unless_the_books_agree(reports: list[Any], accepted: set[str]) -> None:
    """Limits checked on a book that is known to be wrong protect nothing (R4r1-26)."""
    silent = [f"{r.broker}: {r.error or r.unreachable}" for r in reports if r.error or r.unreachable]
    if silent:
        typer.echo(f"refused: the book may be out of date, a broker does not answer ({'; '.join(silent)})", err=True)
        raise typer.Exit(2)
    drift = {s: held for r in reports for s, held in r.position_drift.items() if s not in accepted}
    if drift:
        said = "; ".join(f"{s}: our fills leave {a}, the account holds {b}" for s, (a, b) in drift.items())
        how = " ".join(f"--accept-drift {s}" for s in drift)
        typer.echo(f"refused: the books differ ({said}). Find out why, or take the account's word: {how}", err=True)
        raise typer.Exit(2)


@approvals_app.command("reject")
def approvals_reject(
    approval_id: str,
    operator: OperatorOpt,
    reason: Annotated[str, typer.Option(help="Why")] = "rejected by the operator",
    config: ConfigOpt = None,
) -> None:
    """Turn an order down. It is never sent, and the reason is recorded."""
    from quantradar.execution.hitl import ApprovalError

    rt = _runtime(_settings(config))
    try:
        rt.service.reject(approval_id, operator, reason, utcnow())
    except ApprovalError as exc:
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(2) from exc
    _print({"approval_id": approval_id, "status": "rejected"})


# ---------------------------------------------------------------------- kill switch
@kill_app.command("engage")
def kill_engage(
    reason: Annotated[str, typer.Option(help="Why (recorded)")],
    actor: Annotated[str, typer.Option(help="Who or what engages it")] = "cli",
    data_dir: DataDirOpt = None,
    config: AnyConfigOpt = None,
) -> None:
    """Halt: cancel every open order at every broker, flatten if configured, refuse all routing until cleared. The
    output says which directory and mode were halted, and what became of every order and position. Exit code 1 when
    something was not: an order that may still fill, a position still held, or no trading process's directory."""
    from quantradar.execution.killswitch import KillSwitchError
    from quantradar.execution.runtime import halt_everything

    where, failed = (data_dir or halting_data_dir(config)).absolute(), []

    def settings() -> Settings:
        try:
            return settings_for_halting(config)
        except Exception as exc:  # wrong or missing: it may not keep anything from being halted
            said = f"the configuration cannot be read ({type(exc).__name__}: {exc})"[:500]
            if said not in failed:
                failed.append(f"{said}: halted with the defaults, which do not flatten")
            return plain_settings(where)

    try:
        report = halt_everything(where, actor, reason, settings)
    except KillSwitchError as exc:
        report, failed = exc.report, [str(exc), *failed]  # type: ignore[assignment]
    _print(report.as_dict() if report is not None else {"data_dir": str(where), "failed": failed})
    if failed:
        typer.echo("; ".join(failed), err=True)
        raise typer.Exit(1)


@kill_app.command("status")
def kill_status(data_dir: DataDirOpt = None, config: AnyConfigOpt = None) -> None:
    """Is routing halted, where, and what is open there? Needs nothing but the data directory."""
    from quantradar.execution.killswitch import KillSwitch, halt_file_present
    from quantradar.execution.store import FILE_NAME, ExecutionStore

    where = (data_dir or halting_data_dir(config)).absolute()
    out: dict[str, Any] = {"data_dir": str(where), "engaged": halt_file_present(where)}
    if not (where / FILE_NAME).exists():
        out["note"] = f"there is no {FILE_NAME}: no trading process has used this directory"
    else:
        try:
            store = ExecutionStore(where / FILE_NAME)
            out |= vars(KillSwitch(where, store).state())
            with store.read() as conn:
                rows = conn.execute(
                    """SELECT mode, COUNT(*) FROM orders WHERE status IN ('NEW', 'SUBMITTED', 'ACCEPTED',
                       'PARTIALLY_FILLED') GROUP BY mode"""
                ).fetchall()
            out["open_orders"] = {r[0]: r[1] for r in rows}
        except Exception as exc:
            out |= {"engaged": True, "reason": f"{FILE_NAME} cannot be read: {type(exc).__name__}: {exc}"}
    _print(out)


@kill_app.command("clear")
def kill_clear(
    operator: OperatorOpt,
    reason: Annotated[str, typer.Option(help="Why it is safe to resume")],
    data_dir: DataDirOpt = None,
    config: AnyConfigOpt = None,
) -> None:
    """Resume routing. Interactive terminals only (a one-time code is shown and must be typed back); not available
    over MCP or the API."""
    from quantradar.core.audit import AuditVault
    from quantradar.execution.killswitch import KillSwitch, KillSwitchError
    from quantradar.execution.runtime import VAULT_NAME
    from quantradar.execution.store import FILE_NAME, ExecutionStore

    where = (data_dir or halting_data_dir(config)).absolute()
    if not where.is_dir():
        typer.echo(f"refused: there is no directory {where}", err=True)
        raise typer.Exit(2)
    try:
        switch = KillSwitch(where, ExecutionStore(where / FILE_NAME), AuditVault(where / VAULT_NAME))
    except Exception as exc:
        typer.echo(f"refused: it could not be recorded, or not be read ({type(exc).__name__}: {exc})", err=True)
        raise typer.Exit(2) from exc
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if interactive and not _typed_code(f"clear the kill switch in {where}"):
        typer.echo("refused: the confirmation code was not typed back", err=True)
        raise typer.Exit(2)
    try:
        event = switch.clear(operator, reason, interactive=interactive)
    except KillSwitchError as exc:
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(2) from exc
    _print({"data_dir": str(where), **event.model_dump(mode="json")})


# ---------------------------------------------------------------------- audit
@audit_app.command("verify")
def audit_verify(data_dir: DataDirOpt = None, config: ConfigOpt = None) -> None:
    """Re-check the hash chain and its JSONL mirror, and that every order transition and fill in execution.db has its
    record there and the other way round. Exit 1 on any difference."""
    from quantradar.core.audit import AuditVault
    from quantradar.execution.records import Records, compare
    from quantradar.execution.runtime import VAULT_NAME
    from quantradar.execution.store import FILE_NAME, ExecutionStore

    where = Path(data_dir or _settings(config).data_dir)
    vault, errors = AuditVault(where / VAULT_NAME), []
    if (where / FILE_NAME).exists():
        store = ExecutionStore(where / FILE_NAME)
        Records(store, vault).try_flush()  # what a process could not write any more
        errors = compare(store, vault)
    report = vault.verify()
    errors = [*report.errors, *errors]
    _print({"ok": not errors, "records": report.records, "errors": errors})
    if errors:
        raise typer.Exit(1)
