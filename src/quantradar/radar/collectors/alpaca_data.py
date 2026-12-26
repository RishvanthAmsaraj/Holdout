"""Alpaca market data (needs paper or live data keys): hourly/daily bars and IEX snapshots for equities."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from quantradar.radar.collectors.base import (
    QUOTE_NUMBERS,
    BaseCollector,
    CollectorContext,
    RawItem,
    make_item,
    quote_time,
)

ALPACA_DATA = "https://data.alpaca.markets"


def parse_bars(body: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"t": b["t"], "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b["v"]} for b in body.get("bars") or []
    ]


def parse_snapshot(body: dict[str, Any]) -> dict[str, Any]:
    """The latest trade's price and time. The time is the price's own (an after-hours snapshot returns the
    last trade of the session), recorded with it so it is never taken for a price quoted at the fetch (R4-01)."""
    lt = body.get("latestTrade") or {}
    return {"price": lt.get("p"), "t": lt.get("t")}


class _AlpacaBase(BaseCollector):
    requires = ("alpaca_api_key", "alpaca_secret_key")
    terms_note = "Alpaca market data: subject to your Alpaca account agreement."
    rate_limit = (3.0, 1.0)  # free plan: 200 requests per minute

    @staticmethod
    def headers(ctx: CollectorContext) -> dict[str, str]:
        return {
            "APCA-API-KEY-ID": ctx.credentials["alpaca_api_key"],
            "APCA-API-SECRET-KEY": ctx.credentials["alpaca_secret_key"],
        }


class AlpacaBarsCollector(_AlpacaBase):
    id = "alpaca_bars"
    kind = "ohlc"
    ttl_s = 600

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        items = []
        for symbol in ctx.symbols("equity"):
            for timeframe, limit in (("1Hour", 5), ("1Day", 2)):
                body, at = await self.get_json_at(
                    ctx,
                    f"{ALPACA_DATA}/v2/stocks/{quote(symbol, safe='')}/bars",
                    headers=self.headers(ctx),
                    params={"timeframe": timeframe, "limit": limit, "adjustment": "raw"},
                )
                bars = parse_bars(body)
                if bars:
                    items.append(
                        make_item(self.id, self.kind, symbol, {"timeframe": timeframe, "bars": bars}, fetched_at=at)
                    )
        return items


class AlpacaSnapshotCollector(_AlpacaBase):
    id = "alpaca_snapshot"
    kind = "price"
    prices = "equity"
    ttl_s = 0  # never cached: a cached quote would be recorded as a fresh price

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        items = []
        for symbol in ctx.symbols("equity"):
            body = await self.get_json(
                ctx,
                f"{ALPACA_DATA}/v2/stocks/{quote(symbol, safe='')}/snapshot",
                headers=self.headers(ctx),
                params={"feed": "iex"},
            )
            snap = parse_snapshot(body)
            quoted = quote_time(snap["t"])
            if snap["price"] and quoted is not None:  # a trade without its time cannot be placed: skipped
                items.append(
                    make_item(
                        self.id,
                        self.kind,
                        symbol,
                        {"last": snap["price"], "t": snap["t"], "quoted_at": quoted.isoformat()},
                        fetched_at=ctx.now(),
                        numeric_fields=QUOTE_NUMBERS,
                    )
                )
        return items
