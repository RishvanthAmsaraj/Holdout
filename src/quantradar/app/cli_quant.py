"""``quantradar backtest ...``: research commands. They run offline, on stored prices (``--symbol``) or on seeded
synthetic data; nothing here can place an order."""

from __future__ import annotations

import itertools
import json
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any

import typer


class Mode(StrEnum):
    event = "event"
    vectorized = "vectorized"


backtest_app = typer.Typer(help="Backtests, the look-ahead audit and strategy certification.", no_args_is_help=True)


def _print(obj: Any) -> None:
    typer.echo(json.dumps(obj, indent=2, default=str, sort_keys=True))


SymbolsOpt = Annotated[
    list[str] | None,
    typer.Option("--symbol", help="A symbol with stored daily prices, repeatable: quantradar data"),
]
DaysOpt = Annotated[int, typer.Option(min=30, help="Calendar days of stored prices to use")]
ConfigOpt = Annotated[Path | None, typer.Option("--config", "-c", help="YAML config file", exists=True, dir_okay=False)]


def stored_bars(settings: Any, symbols: Sequence[str], days: int, *, coins: bool = False) -> Any:
    """The stored daily bars of ``symbols`` (``quant.frames.StoredPrices``), which are coins or are not."""
    from quantradar.app.lab import stored_prices
    from quantradar.core.clock import utcnow
    from quantradar.quant.frames import NoBars

    try:
        return stored_prices(settings, symbols, days, utcnow(), coins=coins)
    except NoBars as exc:
        raise typer.BadParameter(str(exc)) from exc


def _registry(settings: Any) -> Any:
    """Where trials are counted: beside the prices and the certificates, whichever configuration said where."""
    from quantradar.quant.audit.trials import DEFAULT_FILE, TrialRegistry

    return TrialRegistry(settings.data_dir / DEFAULT_FILE)


def _grid(params: dict[str, Any]) -> list[dict[str, Any]]:
    """Every combination: a list of values is a search over them."""
    tried = [[(k, x) for x in (v if isinstance(v, list) else [v])] for k, v in params.items()]
    return [dict(one) for one in itertools.product(*tried)]


def _params(pairs: list[str] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for pair in pairs or []:
        if "=" not in pair:
            raise typer.BadParameter(f"expected key=value, got {pair!r}")
        key, raw = pair.split("=", 1)
        try:
            out[key] = json.loads(raw)
        except json.JSONDecodeError:
            out[key] = raw
    return out


@backtest_app.command("audit")
def backtest_audit(
    lookahead: Annotated[
        bool, typer.Option("--lookahead", help="Run the look-ahead (perturb the future) audit")
    ] = False,
    cuts: Annotated[int, typer.Option(help="Random cut points (plus bars 1, 10 and 100, the middle and the last)")] = 5,
    seed: Annotated[int, typer.Option(help="Seed for the synthetic data and the perturbations")] = 0,
    strategy: Annotated[list[str] | None, typer.Option("--strategy", "-s", help="Audit only these strategies")] = None,
) -> None:
    """Check that nothing decided at a bar depends on a later one, for every registered strategy (default and
    variant parameters), feature pipeline and the fold scaler. At a few cuts, change the future and require every
    value before it to stay bit-identical, on both paths, radar signals included. At every bar, require decisions to
    come from the features `prepare` returned, and those to be what the bars up to that bar give. Both paths must
    agree, and no run may depend on an earlier one. Exit code 1 on any finding."""
    if not lookahead:
        raise typer.BadParameter("choose an audit: --lookahead")
    from quantradar.quant.audit.lookahead import audit_all, strategy_factories
    from quantradar.quant.strategies import strategy_classes

    classes = strategy_classes()
    unknown = sorted(set(strategy or []) - set(classes))
    if unknown:
        raise typer.BadParameter(f"unknown strategies: {unknown}; registered: {sorted(classes)}")
    chosen = strategy_factories({k: v for k, v in classes.items() if not strategy or k in strategy})
    report = audit_all(strategies=chosen, cuts=cuts, seed=seed)
    _print(report.summary())
    raise typer.Exit(0 if report.passed else 1)


@backtest_app.command("run")
def backtest_run(
    strategy: Annotated[str, typer.Option("--strategy", "-s", help="A registered strategy id")] = "momentum",
    param: Annotated[list[str] | None, typer.Option("--param", "-p", help="key=value (JSON values allowed)")] = None,
    bars: Annotated[int, typer.Option(help="Synthetic bars")] = 1500,
    seed: Annotated[int, typer.Option(help="Synthetic data seed")] = 0,
    data: Annotated[str, typer.Option(help="Synthetic dataset: gbm | regime | planted")] = "gbm",
    mode: Annotated[Mode, typer.Option(help="event | vectorized")] = Mode.event,
    symbol: SymbolsOpt = None,
    days: DaysOpt = 3650,
    config: ConfigOpt = None,
) -> None:
    """Backtest one strategy with the default (non-zero) costs, on stored prices or on seeded synthetic data. The run
    is recorded as a trial in the data directory's trial registry, like every evaluation made through the runner, so a
    later certification counts it."""
    from quantradar.core.config import load_settings
    from quantradar.data_hub.synthetic import gbm, planted_signal, regime_switching
    from quantradar.quant.runner import run_grid

    makers: dict[str, Any] = {"gbm": gbm, "regime": regime_switching, "planted": planted_signal}
    if data not in makers:
        raise typer.BadParameter(f"--data must be one of {sorted(makers)}")
    settings = load_settings(config)
    registry = _registry(settings)
    if symbol:
        prices = stored_bars(settings, symbol, days)
        frame, label = prices.frames, prices.dataset
        bars = len(next(iter(frame.values())))
    else:
        frame, label = makers[data](bars, seed=seed), f"synthetic:{data}"
    try:
        (result,) = run_grid(
            strategy,
            [_params(param)],
            frame,
            seed=seed,
            registry=registry,
            dataset=label,
            mode=mode.value,
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if result.error is not None:
        typer.echo(f"error: {result.error}", err=True)
        raise typer.Exit(1)
    _print(
        {
            "strategy": strategy,
            "params": result.params,
            "data": label,
            "seed": seed,
            "bars": bars,
            "trial_registry": str(registry.path),
            **result.metrics,
        }
    )


@backtest_app.command("certify")
def backtest_certify(
    symbol: Annotated[list[str], typer.Option("--symbol", help="A symbol with stored daily prices (repeatable)")],
    strategy: Annotated[str, typer.Option("--strategy", "-s", help="A registered strategy id")] = "momentum",
    param: Annotated[
        list[str] | None,
        typer.Option(
            "--param",
            "-p",
            help="key=value; a list such as lookback=[20,40,60] tries each of its values (for a parameter that is a "
            "list itself, give a list of lists)",
        ),
    ] = None,
    asset_class: Annotated[str, typer.Option(help="equity | crypto: what the certificate is for")] = "equity",
    days: DaysOpt = 3650,
    config: ConfigOpt = None,
) -> None:
    """Judge a strategy on blocks of the data held back from the choice of its parameters, and keep the certificate:
    PASS, WARN or FAIL, and why. Every combination tried is counted against it. Only a PASS may trade in LIVE. It takes
    the symbols as given: choosing today's winners flatters any strategy, and nothing here can see that. Exit code 1
    for a FAIL."""
    from datetime import UTC, datetime

    from quantradar.core.config import load_settings
    from quantradar.core.types import AssetClass
    from quantradar.quant.audit.certify import CertificationStore, certify
    from quantradar.quant.runner import run_grid
    from quantradar.radar.store import RadarStore

    settings = load_settings(config)
    kind = AssetClass(asset_class)
    prices = stored_bars(settings, symbol, days, coins=kind is AssetClass.CRYPTO)
    frames, label = prices.frames, prices.dataset
    registry, grid = _registry(settings), _grid(_params(param))
    first = next(iter(frames.values())).index[0].to_pydatetime()
    radar_db, radar = settings.data_dir / "radar.db", []
    if radar_db.is_file():  # for a strategy that reads the radar: what it had said by then
        radar = RadarStore(radar_db).query_signals(symbols=symbol, since=min(first, datetime.now(UTC)), limit=100_000)
    common: dict[str, Any] = {"registry": registry, "dataset": label, "radar": radar}
    try:
        run_grid(strategy, grid, frames, **common)
        report = certify(
            strategy,
            frames,
            grid=grid,
            asset_class=kind,
            missing=prices.missing,
            adjusted=prices.adjusted,
            data_flags=prices.flags(datetime.now(UTC)),
            **common,
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    CertificationStore(settings.data_dir / "research" / "certifications.db").save(report)
    _print(
        {
            "verdict": report.verdict, "reasons": report.reasons, "strategy": report.strategy_id,
            "version": report.strategy_version, "params": report.params, "data": report.dataset, "bars": report.n_bars,
            "variants_tried": report.n_trials, "dsr": report.dsr, "pbo": report.pbo,
            "held_out_sharpe": report.median_oos_sharpe, "sharpe": report.metrics.get("sharpe"),
        }
    )  # fmt: skip
    raise typer.Exit(1 if report.verdict == "FAIL" else 0)
