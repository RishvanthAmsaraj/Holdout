"""CongressInvests STOCK Act disclosures. Unofficial third-party endpoint: opt-in (see SPEC decision D5)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from quantradar.core.clock import end_of_day
from quantradar.radar.collectors.base import BaseCollector, CollectorContext, RawItem, make_item

CONGRESS_URL = "https://congressinfor-production.up.railway.app/trades/recent"
FIELDS = ("member", "chamber", "trade_type", "amount", "tx_date", "disclosed", "asset")


def parse_trades(body: dict[str, Any], limit: int = 50) -> list[dict[str, Any]]:
    """Legacy fields, plus ``ticker`` when the source provides it (better matching than the asset name)."""
    return [
        {**{k: t.get(k, "") for k in FIELDS}, "ticker": t.get("ticker", "")} for t in body.get("trades", [])[:limit]
    ]


def disclosed_at(value: str) -> datetime | None:
    """Date-only disclosure -> the end of that US/Eastern day (conservative: never earlier than reality)."""
    try:
        return end_of_day(date.fromisoformat(str(value)[:10]))
    except ValueError:
        return None


class CongressCollector(BaseCollector):
    id = "congress"
    kind = "congress"
    ttl_s = 6 * 3600
    enabled_by_default = False
    terms_note = "Unofficial third-party aggregation of STOCK Act filings (rate limit ~500 req/day)."
    rate_limit = (1.0, 2.0)

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        body, now = await self.get_json_at(ctx, CONGRESS_URL, timeout=20)  # a cached body keeps its time
        trades = parse_trades(body)
        # point in time: a trade is knowable when it was disclosed, not when it was made
        return [
            make_item(
                self.id,
                self.kind,
                None,
                t,
                fetched_at=now,
                published_at=disclosed_at(t["disclosed"]),
                text_fields={"member": 120, "asset": 160, "amount": 60, "trade_type": 20, "chamber": 20, "ticker": 12},
            )
            for t in trades
        ]
