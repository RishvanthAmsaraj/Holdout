"""Reddit posts and comments via the Arctic Shift archive (no key). Opt-in (see SPEC decision D5)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from quantradar.radar.collectors.base import BaseCollector, CollectorContext, RawItem, make_item

POSTS_URL = "https://arctic-shift.photon-reddit.com/api/posts/search"
COMMENTS_URL = "https://arctic-shift.photon-reddit.com/api/comments/search"


def parse_posts(body: dict[str, Any], now_ts: float, hours: int = 24) -> list[dict[str, Any]]:
    cutoff = now_ts - hours * 3600
    return [
        {
            "title": p.get("title", ""),
            "score": p.get("score", 0),
            "num_comments": p.get("num_comments", 0),
            "url": p.get("url", ""),
            "text": (p.get("selftext") or "")[:220],
            "created_utc": p.get("created_utc", 0),
        }
        for p in body.get("data", [])
        if p.get("created_utc", 0) >= cutoff
    ]


def parse_comments(body: dict[str, Any], now_ts: float, hours: int = 24) -> list[dict[str, Any]]:
    cutoff = now_ts - hours * 3600
    return [
        {"body": (c.get("body") or "")[:200], "score": c.get("score", 0), "created_utc": c.get("created_utc", 0)}
        for c in body.get("data", [])
        if c.get("created_utc", 0) >= cutoff
    ]


def _ts(value: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(value), tz=UTC) if value else None
    except (TypeError, ValueError, OSError):
        return None


class RedditPostsCollector(BaseCollector):
    id = "reddit_posts"
    kind = "social"
    ttl_s = 900
    enabled_by_default = False
    terms_note = "Arctic Shift Reddit archive; Reddit's content policy applies."
    rate_limit = (1.0, 1.0)

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        items, now = [], ctx.now()
        for sub in ctx.settings.subreddits:
            body, fetched = await self.get_json_at(  # a cached body keeps its own fetch time (R3-10)
                ctx, POSTS_URL, params={"subreddit": sub, "limit": 25, "sort": "desc"}, timeout=20
            )
            for post in parse_posts(body, now.timestamp()):
                items.append(
                    make_item(
                        self.id,
                        self.kind,
                        None,
                        {**post, "subreddit": sub},
                        fetched_at=fetched,
                        published_at=_ts(post["created_utc"]),
                        text_fields={"title": 200, "text": 220},
                        numeric_fields=("score", "num_comments", "created_utc"),
                    )
                )
        return items


class RedditCommentsCollector(BaseCollector):
    id = "reddit_comments"
    kind = "social_comment"
    ttl_s = 900
    enabled_by_default = False
    terms_note = RedditPostsCollector.terms_note
    rate_limit = (1.0, 1.0)

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        items, now = [], ctx.now()
        for sub in ctx.settings.subreddits:
            body, fetched = await self.get_json_at(  # a cached body keeps its own fetch time (R3-10)
                ctx, COMMENTS_URL, params={"subreddit": sub, "limit": 100, "sort": "desc"}, timeout=20
            )
            for c in parse_comments(body, now.timestamp()):
                items.append(
                    make_item(
                        self.id,
                        self.kind,
                        None,
                        {**c, "subreddit": sub},
                        fetched_at=fetched,
                        published_at=_ts(c["created_utc"]),
                        text_fields={"body": 200},
                        numeric_fields=("score", "created_utc"),
                    )
                )
        return items
