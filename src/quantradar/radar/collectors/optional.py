"""Optional collectors promised by the legacy README; disabled by default.

StockTwits needs an API token (``QR_DATA__STOCKTWITS_TOKEN``), sent as a bearer header, never in the
URL. Google Trends needs the separately
installed ``pytrends`` package and is unofficial; both are off unless you enable them explicitly.
"""

from __future__ import annotations

import asyncio
import importlib.util
from typing import Any
from urllib.parse import quote

from quantradar.radar.collectors.base import BaseCollector, CollectorContext, RawItem, make_item

STOCKTWITS_URL = "https://api.stocktwits.com/api/2/streams/symbol/{symbol}.json"


def parse_stocktwits(body: dict[str, Any], limit: int = 30) -> list[dict[str, Any]]:
    out = []
    for m in body.get("messages", [])[:limit]:
        sentiment = ((m.get("entities") or {}).get("sentiment") or {}).get("basic")
        out.append({"text": m.get("body", ""), "sentiment": sentiment, "created_at": m.get("created_at")})
    return out


class StockTwitsCollector(BaseCollector):
    id = "stocktwits"
    kind = "social"
    enabled_by_default = False
    requires = ("stocktwits_token",)
    terms_note = "StockTwits API terms apply; requires an access token."
    rate_limit = (1.0, 1.0)

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        items = []
        for symbol in ctx.symbols("equity") + ctx.symbols("crypto"):
            body = await self.get_json(
                ctx,
                STOCKTWITS_URL.format(symbol=quote(symbol, safe="")),
                headers={"Authorization": f"Bearer {ctx.credentials['stocktwits_token']}"},
            )
            for msg in parse_stocktwits(body):
                items.append(
                    make_item(self.id, self.kind, symbol, msg, fetched_at=ctx.now(), text_fields={"text": 280})
                )
        return items


class GoogleTrendsCollector(BaseCollector):
    id = "google_trends"
    kind = "macro"
    enabled_by_default = False
    terms_note = "Unofficial Google Trends access via pytrends; Google's terms apply."
    uses_ctx_http = False

    def available(self, ctx: CollectorContext) -> bool:
        return importlib.util.find_spec("pytrends") is not None

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        from pytrends.request import TrendReq  # type: ignore[import-not-found]  # optional, user-installed

        keywords = ctx.settings.news_keywords[:5]

        def pull() -> dict[str, float]:
            client = TrendReq(hl="en-US", tz=0)
            client.build_payload(keywords, timeframe="now 7-d")
            frame = client.interest_over_time()
            return {k: float(frame[k].iloc[-1]) for k in keywords if k in frame}

        values = await asyncio.to_thread(pull)
        return [
            make_item(self.id, self.kind, None, {"index": "google_trends", "interest": values}, fetched_at=ctx.now())
        ]
