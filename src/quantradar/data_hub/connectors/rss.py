"""Generic RSS/Atom feeds (macro and news).

An entry is knowable from its latest publication or update time (we fetched the updated version), never
earlier, and never later than the fetch.
"""

from __future__ import annotations

import calendar
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import feedparser
import httpx

from quantradar.core.clock import utcnow
from quantradar.data_hub.connectors.base import RateLimiter


def _ts(struct: Any) -> datetime | None:
    return datetime.fromtimestamp(calendar.timegm(struct), tz=UTC) if struct else None


def feed_label(feed_url: str) -> str:
    """A feed's name when it has no title: its host only. Feed URLs can carry tokens in their paths, so the
    URL itself never becomes a label that reaches prompts or MCP output (review R3-03)."""
    return (urlsplit(feed_url).hostname or "rss").lower()


def parse_feed(content: bytes, *, feed_url: str, fetched_at: datetime | None = None) -> list[dict[str, Any]]:
    fetched_at = fetched_at or utcnow()
    parsed = feedparser.parse(content)
    source = str(parsed.feed.get("title", "")) if getattr(parsed, "feed", None) else ""
    items = []
    for entry in parsed.entries:
        # dict.get bypasses feedparser's deprecated updated->published fallback mapping
        published = _ts(dict.get(entry, "published_parsed"))
        updated = _ts(dict.get(entry, "updated_parsed"))
        latest = max((t for t in (published, updated) if t is not None), default=None)
        items.append(
            {
                "title": str(entry.get("title", "")).strip(),
                "link": str(entry.get("link", "")),
                "summary": str(entry.get("summary", ""))[:500],
                "published_at": published or updated,
                "updated_at": updated,
                "source": source or feed_label(feed_url),
                "feed_url": feed_url,
                "knowledge_ts": min(latest, fetched_at) if latest else fetched_at,
            }
        )
    return items


class RSSConnector:
    id = "rss"
    terms_note = "Publisher terms apply to each feed."

    def __init__(self, client: httpx.Client | None = None, rate_limiter: RateLimiter | None = None) -> None:
        self.client = client or httpx.Client(timeout=15, headers={"User-Agent": "quantradar/0.1"})
        self.rate_limiter = rate_limiter or RateLimiter(2, per=1.0)

    def fetch(self, url: str) -> list[dict[str, Any]]:
        self.rate_limiter.acquire()
        resp = self.client.get(url, follow_redirects=True)
        resp.raise_for_status()
        return parse_feed(resp.content, feed_url=url)
