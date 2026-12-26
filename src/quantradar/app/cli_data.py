"""``quantradar data ...``: the daily prices that backtests, certifications, paper trading and the charts read."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

from quantradar.app import fetch
from quantradar.core.clock import utcnow
from quantradar.core.config import load_settings
from quantradar.core.logging import configure_logging, secret_values

data_app = typer.Typer(help="Daily prices: fetch them once, then everything reads the same.", no_args_is_help=True)
ConfigOpt = Annotated[Path | None, typer.Option("--config", "-c", help="YAML config file", exists=True, dir_okay=False)]


def _data_dir(config: Path | None) -> Path:
    settings = load_settings(config)
    configure_logging("WARNING", secrets=secret_values(settings))
    return settings.data_dir


@data_app.command("fetch")
def data_fetch(
    symbols: Annotated[list[str], typer.Argument(help="Such as AAPL MSFT, or BTC/USD from an exchange")],
    source: Annotated[
        str, typer.Option(help="yahoo or stooq for stocks and funds; an exchange such as kraken for coins")
    ] = "yahoo",
    days: Annotated[int, typer.Option(min=1, help="How many calendar days back")] = 3650,
    config: ConfigOpt = None,
) -> None:
    """Fetch daily prices and keep them. Asking again adds what is new; a price that a vendor changed later is kept
    beside the old one, with the day it was changed. Vendors have terms: see docs/data-terms.md."""
    said = fetch.fetch(_data_dir(config), symbols, source, days, utcnow())
    typer.echo(json.dumps(said, indent=2, default=str))
    raise typer.Exit(1 if said["failed"] else 0)


@data_app.command("show")
def data_show(config: ConfigOpt = None) -> None:
    """What is stored: every symbol, how many days of it, and from whom."""
    from quantradar.quant.frames import price_lake, stored

    typer.echo(json.dumps(stored(price_lake(_data_dir(config))), indent=2, default=str))
