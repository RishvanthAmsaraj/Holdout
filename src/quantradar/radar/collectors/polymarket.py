"""Polymarket gamma API (no key): the most active open prediction markets."""

from __future__ import annotations

from typing import Any

from quantradar.radar.collectors.base import BaseCollector, CollectorContext, RawItem, make_item

POLY_URL = "https://gamma-api.polymarket.com/events"


def parse_events(body: list[dict[str, Any]], limit: int = 3) -> list[dict[str, Any]]:
    return [{"title": (e.get("title") or "")[:140], "volume24hr": e.get("volume24hr")} for e in body[:limit]]


class PolymarketCollector(BaseCollector):
    id = "polymarket"
    kind = "prediction"
    ttl_s = 900
    terms_note = "Polymarket public gamma API; market data only."

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        body, fetched = await self.get_json_at(  # a cached body keeps its own fetch time (R3-10)
            ctx, POLY_URL, params={"closed": "false", "order": "volume24hr", "ascending": "false", "limit": 3}
        )
        return [
            make_item(
                self.id,
                self.kind,
                None,
                e,
                fetched_at=fetched,
                text_fields={"title": 140},
                numeric_fields=("volume24hr",),
            )
            for e in parse_events(body)
        ]
