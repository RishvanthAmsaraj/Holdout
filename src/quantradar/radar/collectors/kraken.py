"""Kraken public REST (no key): spot ticker and hourly OHLC for crypto watchlist symbols."""

from __future__ import annotations

from typing import Any

from quantradar.radar.collectors.base import QUOTE_NUMBERS, BaseCollector, CollectorContext, RawItem, make_item

KRAKEN = "https://api.kraken.com/0/public"
KNOWN_PAIRS = {"BTC": "XXBTZUSD", "ETH": "XETHZUSD", "SOL": "SOLUSD", "XRP": "XXRPZUSD", "DOGE": "XDGUSD"}


def pair_result(result: dict[str, Any], pair: str) -> Any:
    """Kraken answers with X-prefixed full names (XXBTZUSD for XBTUSD etc.)."""
    for key in (pair, "X" + pair, "XX" + pair):
        if key in result:
            return result[key]
    return None


def parse_ticker(body: dict[str, Any], pair: str) -> dict[str, Any] | None:
    """One pair's quote, or None when the pair is missing or malformed: a bad value for one pair never blanks
    every other pair's quote in the same cycle (review R3-09)."""
    t = pair_result(body.get("result", {}), pair)
    if not t:
        return None
    try:
        return {
            "pair": pair,
            "last": float(t["c"][0]),
            "open_24h": float(t["o"]),
            "high_24h": float(t["h"][0]),
            "low_24h": float(t["l"][0]),
            "volume_24h": float(t["v"][1]),
        }
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def parse_ohlc(body: dict[str, Any], pair: str, limit: int = 6) -> list[dict[str, Any]] | None:
    """One pair's last ``limit`` hourly bars, or None when the pair is missing or a bar is malformed: one bad
    value never costs the other pairs their bars in the same run (round 4 N1, the R3-09 class)."""
    rows = pair_result(body.get("result", {}), pair)
    if not rows:
        return None
    try:
        return [
            {
                "time": int(r[0]),
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
                "volume": float(r[6]),
            }
            for r in rows[-limit:]
        ]
    except (IndexError, KeyError, TypeError, ValueError):
        return None


class _KrakenBase(BaseCollector):
    terms_note = "Kraken public market data API."
    rate_limit = (1.0, 1.0)  # Kraken asks public REST clients to stay near one call per second
    _pairs: dict[str, Any] | None = None

    async def resolve_pair(self, ctx: CollectorContext, symbol: str) -> str | None:
        if symbol in KNOWN_PAIRS:
            return KNOWN_PAIRS[symbol]
        if self._pairs is None:
            self._pairs = (await self.get_json(ctx, f"{KRAKEN}/AssetPairs")).get("result", {})
        for cand in (f"{symbol}USD", f"X{symbol}USD", f"XX{symbol}USD"):
            if cand in self._pairs:
                return cand
        return None


class KrakenTickerCollector(_KrakenBase):
    id = "kraken_ticker"
    kind = "price"
    prices = "crypto"
    ttl_s = 0  # never cached: a cached quote would be recorded as a fresh price

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        items = []
        for symbol in ctx.symbols("crypto"):
            pair = await self.resolve_pair(ctx, symbol)
            if not pair:
                continue
            body, at = await self.get_json_at(ctx, f"{KRAKEN}/Ticker", params={"pair": pair})
            snap = parse_ticker(body, pair)
            if snap:
                # a 24/7 market's last trade is as of the answer: the quote time is when it was received
                snap["quoted_at"] = at.isoformat()
                items.append(make_item(self.id, self.kind, symbol, snap, fetched_at=at, numeric_fields=QUOTE_NUMBERS))
        return items


class KrakenOHLCCollector(_KrakenBase):
    id = "kraken_ohlc"
    kind = "ohlc"
    ttl_s = 300

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        items = []
        for symbol in ctx.symbols("crypto"):
            pair = await self.resolve_pair(ctx, symbol)
            if not pair:
                continue
            body, at = await self.get_json_at(ctx, f"{KRAKEN}/OHLC", params={"pair": pair, "interval": 60})
            bars = parse_ohlc(body, pair)
            if bars:
                items.append(make_item(self.id, self.kind, symbol, {"timeframe": "1h", "bars": bars}, fetched_at=at))
        return items
