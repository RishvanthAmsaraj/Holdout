"""Generic RSS/Atom collector for the feeds listed in ``radar.rss_feeds`` (publisher terms apply)."""

from __future__ import annotations

import httpx

from quantradar.data_hub.connectors.rss import feed_label, parse_feed
from quantradar.radar.collectors.base import BaseCollector, CollectorContext, RawItem, make_item

MAX_REDIRECTS = 3


class RSSCollector(BaseCollector):
    id = "rss"
    kind = "news"
    ttl_s = 900
    terms_note = "Each feed publisher's terms apply."

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        items = []
        for secret_url in ctx.settings.rss_feeds:
            url = secret_url.get_secret_value()
            resp = await self._get_feed(ctx, url)
            fetched_at = resp.extensions.get("qr_fetched_at") or ctx.now()  # a cached body keeps its time
            for entry in parse_feed(resp.content, feed_url=url, fetched_at=fetched_at):
                payload = {
                    "title": entry["title"],
                    "link": entry["link"],
                    "source": entry["source"],
                    "summary": entry["summary"],
                    "feed": feed_label(url),  # the host only: a feed URL can carry a token in its path (R3-03)
                }
                items.append(
                    make_item(
                        self.id,
                        self.kind,
                        None,
                        payload,
                        fetched_at=fetched_at,
                        published_at=entry["published_at"],
                        text_fields={"title": 200, "summary": 400, "source": 80},
                    )
                )
        return items

    async def _get_feed(self, ctx: CollectorContext, url: str) -> httpx.Response:
        """GET a feed, following at most three redirects, and only on the feed's own host and port with the same
        scheme or an http-to-https upgrade: a feed host must not send the radar to another, possibly internal,
        address (N6), downgrade it to plain http or point it at another service on the host (round 4 N2)."""
        first = httpx.URL(url)
        host, current = (first.host or "").lower(), url
        for _ in range(MAX_REDIRECTS + 1):
            try:
                return await self.get(ctx, current, follow_redirects=False)
            except httpx.HTTPStatusError as exc:
                if not exc.response.has_redirect_location:
                    raise
                here = httpx.URL(current)
                nxt = here.join(exc.response.headers["location"])
                if (nxt.host or "").lower() != host or nxt.scheme not in ("http", "https"):
                    raise ValueError(
                        f"a feed on {host} redirected to {nxt.host or 'another host'}; not followed"
                    ) from None
                if here.scheme == "https" and nxt.scheme != "https":
                    raise ValueError(f"a feed on {host} redirected from https to http; not followed") from None
                if _port(nxt) != _port(here) and not (
                    here.scheme == "http" and nxt.scheme == "https" and _port(nxt) == 443 and _port(here) == 80
                ):
                    raise ValueError(f"a feed on {host} redirected to another port; not followed") from None
                current = str(nxt)
        raise ValueError(f"a feed on {host} redirected more than {MAX_REDIRECTS} times")


def _port(url: httpx.URL) -> int:
    return url.port or (443 if url.scheme == "https" else 80)
