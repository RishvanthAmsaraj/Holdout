"""Google News RSS search (no key). Google's terms apply: opt-in (see SPEC decision D5)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from typing import Any

from quantradar.radar.collectors.base import BaseCollector, CollectorContext, RawItem, make_item

GNEWS_URL = "https://news.google.com/rss/search"


def parse_rss(content: bytes, limit: int = 6) -> list[dict[str, Any]]:
    root = ET.fromstring(content)  # noqa: S314
    return [
        {
            "title": (it.findtext("title") or "").strip(),
            "link": it.findtext("link", ""),
            "pubDate": it.findtext("pubDate", ""),
            "source": (it.findtext("source") or "").strip(),
        }
        for it in root.findall(".//item")[:limit]
    ]


class GoogleNewsCollector(BaseCollector):
    id = "gnews"
    kind = "news"
    ttl_s = 600
    enabled_by_default = False
    terms_note = "Google News RSS: Google's terms of service apply."
    rate_limit = (1.0, 1.0)

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        items = []
        for kw in ctx.settings.news_keywords:
            resp = await self.get(ctx, GNEWS_URL, params={"q": kw, "hl": "en-US", "gl": "US", "ceid": "US:en"})
            fetched = resp.extensions.get("qr_fetched_at") or ctx.now()  # a cached body keeps its time (R3-10)
            for entry in parse_rss(resp.content):
                try:
                    published = parsedate_to_datetime(entry["pubDate"]) if entry["pubDate"] else None
                except (TypeError, ValueError):
                    published = None
                items.append(
                    make_item(
                        self.id,
                        self.kind,
                        None,
                        {**entry, "keyword": kw},
                        fetched_at=fetched,
                        published_at=published,
                        text_fields={"title": 200, "source": 80},
                    )
                )
        return items
