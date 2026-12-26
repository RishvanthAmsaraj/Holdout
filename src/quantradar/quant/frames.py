"""Bars from the price lake as research and trading read them: one frame per symbol, adjusted for splits and dividends,
on one calendar, and labelled with where they came from.

An adjusted series ends at the price that really traded, so an order can be sized on its last close. Before that its
levels know of splits and dividends still to come: ``quant.audit.levels`` tells whether a strategy reads them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from quantradar.core.clock import bar_day
from quantradar.core.storage.lake import LAKE_DIR, Lake
from quantradar.data_hub.pit_store import BARS, PITStore
from quantradar.data_hub.provider import Adjustment, Timeframe
from quantradar.data_hub.universe import MissingDataReport
from quantradar.quant.backtest.align import align

OHLCV = ["open", "high", "low", "close", "volume"]
ADJUSTED_ALREADY = frozenset({"stooq"})  # vendors that send prices adjusted, and no corporate actions
MOST_MISSING = 0.1  # share of the days: more, and it is another calendar, or half a history
OLD = timedelta(days=14)
ODD_DAYS = 0.005  # a halt, or a holiday that only one of two exchanges keeps


class NoBars(ValueError):
    """The lake has no bars for a symbol, or none that are recent enough."""


def price_lake(data_dir: Path) -> PITStore:
    return PITStore(Lake(Path(data_dir) / LAKE_DIR))


def stored(store: PITStore) -> list[dict[str, Any]]:
    """What the lake holds: per symbol and bar length, how many bars, from when to when, and from whom."""
    if not store.lake.exists(BARS):
        return []
    found = store.lake.query(
        f"SELECT symbol, timeframe, count(DISTINCT bar_end) AS bars, min(bar_end) AS first, max(bar_end) AS last, "  # noqa: S608
        f"string_agg(DISTINCT source, ', ' ORDER BY source) AS source FROM {BARS} GROUP BY 1, 2 ORDER BY 1, 2",
        datasets=[BARS],
    )

    def day(row: Mapping[str, Any], end: datetime) -> str:
        return (bar_day(end) if row["timeframe"] == Timeframe.D1.value else end.date()).isoformat()

    return [{**row, "first": day(row, row["first"]), "last": day(row, row["last"])} for row in found.to_dict("records")]


@dataclass(frozen=True)
class StoredPrices:
    """Stored daily prices, ready to be tested or traded on."""

    frames: dict[str, pd.DataFrame]  # on one calendar; a day a symbol lacks is flat, and nothing fills there
    dataset: str  # what to call them: where they came from
    newest: dict[str, datetime]  # when each symbol's own last bar ended, whatever the calendar goes on to
    adjusted: bool  # for splits or dividends that came later: then a price level knows of them (R3r8-04)
    missing: MissingDataReport

    def flags(self, now: datetime) -> tuple[str, ...]:
        """What a certification has to be told of them (its ``data_flags``): that they stop well before ``now``."""
        return ("old_prices",) if min(self.newest.values()) < now - OLD else ()


def daily_frames(
    store: PITStore, symbols: Mapping[str, str], now: datetime, *, days: int, source: str = ""
) -> StoredPrices:
    """The daily bars of ``symbols`` (what each is called here, and in the lake) known by ``now``, from up to ``days``
    calendar days back. Each symbol's come from one vendor (R3r8-03): ``source`` where it sent some, else the only one
    there is. ``NoBars`` names a symbol without any, one that several vendors sent, and one that lacks more than
    ``MOST_MISSING`` of the days; symbols of markets whose days end at different hours are refused too (``align``)."""
    sent = store.sources(list(symbols.values()))
    frames, adjusted = {}, False
    for symbol, name in symbols.items():
        vendor = _vendor(name, sent.get(name, []), source)
        part = store.get_bars(
            [name],
            now - timedelta(days=days),
            now,
            Timeframe.D1,
            as_of_timestamp=now,
            adjustment=Adjustment.TOTAL_RETURN,
            source=vendor,
        )
        if part.empty:
            raise NoBars(f"no daily bars of {name} are stored for these days: fetch them with quantradar data fetch")
        frame = part.set_index(pd.DatetimeIndex(part["bar_end"], name="bar_end"))[OHLCV].astype(float)
        dataset = f"{'synthetic' if 'synthetic' in vendor else 'lake'}:{vendor}:1d"
        frame.attrs = {"symbol": symbol, "dataset": dataset}
        frames[symbol] = frame
        later = store.get_actions([name], as_of_timestamp=now, source=vendor)
        adjusted = adjusted or vendor in ADJUSTED_ALREADY or bool((later["ex_date"] > part["bar_start"].iloc[0]).any())
    try:
        whole = align(frames)
    except ValueError as exc:
        raise NoBars(str(exc)) from exc
    return StoredPrices(
        whole,
        " + ".join(sorted({str(f.attrs["dataset"]) for f in frames.values()})),
        {s: f.index[-1].to_pydatetime() for s, f in frames.items()},
        adjusted,
        _gaps(frames, whole),
    )


def _vendor(name: str, sent: list[str], wanted: str) -> str:
    if not sent:
        raise NoBars(f"no daily bars of {name} are stored: fetch them with quantradar data fetch")
    if wanted in sent:
        return wanted
    if len(sent) > 1:
        raise NoBars(
            f"{name} was fetched from {' and '.join(sent)}, which do not make their prices alike: say whose to read "
            "with data.price_source in the configuration, or QR_DATA__PRICE_SOURCE"
        )
    return sent[0]


def _gaps(frames: Mapping[str, pd.DataFrame], whole: Mapping[str, pd.DataFrame]) -> MissingDataReport:
    """The days that others traded and a symbol did not, where they are more than the odd one."""
    report = MissingDataReport()
    for symbol, frame in whole.items():
        lacks = frame.index[~frame.index.isin(frames[symbol].index)]
        share = len(lacks) / len(frame)
        if share > MOST_MISSING:
            raise NoBars(
                f"{symbol} lacks {share:.0%} of the days the others traded on: fetch the rest, or test it by itself"
            )
        if share > ODD_DAYS:
            first, last = lacks[0].to_pydatetime(), lacks[-1].to_pydatetime()
            report.add(symbol, first, last, f"{len(lacks)} days that others traded on")
    return report
