"""Market-wide sentiment: crypto Fear & Greed (alternative.me) and CoinGecko global market data (no keys)."""

from __future__ import annotations

from typing import Any

from quantradar.radar.collectors.base import BaseCollector, CollectorContext, RawItem, make_item
from quantradar.radar.sanitize import to_number

FNG_URL = "https://api.alternative.me/fng/?limit=2"
CG_GLOBAL_URL = "https://api.coingecko.com/api/v3/global"


# The index publishes one of five labels. Anything else is third-party text we do not need (R2b-03): the
# label is derived from the number instead, so no source-chosen string reaches a prompt or an MCP field.
FNG_LABELS = ((25, "Extreme Fear"), (46, "Fear"), (55, "Neutral"), (76, "Greed"), (101, "Extreme Greed"))


def fng_label(value: float | None) -> str | None:
    if value is None or not 0 <= value <= 100:
        return None
    return next(label for bound, label in FNG_LABELS if value < bound)


def _dict(x: Any) -> dict[str, Any]:
    return x if isinstance(x, dict) else {}


def parse_fng(body: dict[str, Any]) -> dict[str, Any] | None:
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        return None
    cur, prev = data[0], (data[1] if len(data) > 1 and isinstance(data[1], dict) else None)
    value = to_number(cur.get("value"))
    if value is None or not 0 <= value <= 100:
        return None
    previous = to_number(prev.get("value")) if prev else None
    return {"value": value, "classification": fng_label(value), "prev_value": previous}


def parse_global(body: dict[str, Any]) -> dict[str, Any]:
    d = _dict(body.get("data")) if isinstance(body, dict) else {}
    return {
        "mcap_usd": to_number(_dict(d.get("total_market_cap")).get("usd")),
        "mcap_24h_pct": to_number(d.get("market_cap_change_percentage_24h_usd")),
        "btc_dominance": to_number(_dict(d.get("market_cap_percentage")).get("btc")),
    }


class FearGreedCollector(BaseCollector):
    id = "fear_greed"
    kind = "macro"
    ttl_s = 600
    terms_note = "alternative.me Crypto Fear & Greed Index API (free; attribution requested)."

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        body, fetched = await self.get_json_at(ctx, FNG_URL)  # a cached body keeps its own fetch time (R3-10)
        parsed = parse_fng(body)
        return (
            [
                make_item(
                    self.id,
                    self.kind,
                    None,
                    {"index": "fear_greed", **parsed},
                    fetched_at=fetched,
                    text_fields={"classification": 40},
                    numeric_fields=("value", "prev_value"),
                )
            ]
            if parsed
            else []
        )


class CoinGeckoGlobalCollector(BaseCollector):
    id = "coingecko_global"
    kind = "macro"
    ttl_s = 600
    terms_note = "CoinGecko public API (free tier, attribution required)."

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        body, fetched = await self.get_json_at(ctx, CG_GLOBAL_URL)  # a cached body keeps its own fetch time
        return [
            make_item(
                self.id,
                self.kind,
                None,
                {"index": "crypto_global", **parse_global(body)},
                fetched_at=fetched,
                numeric_fields=("mcap_usd", "mcap_24h_pct", "btc_dominance"),
            )
        ]
