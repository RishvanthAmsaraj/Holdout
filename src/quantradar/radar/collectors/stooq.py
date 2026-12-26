"""Stooq delayed quotes for equities (no key): a keyless price source when no Alpaca keys are configured.

Each quote carries its own time (``Date``/``Time``, in Stooq's Polish local time): after the close, and for
the ~15 minutes Stooq delays a quote in session, it is older than the fetch. The radar records that time with
the price, so no evaluation or trigger treats an old price as one quoted after a signal existed (R4-01).
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from quantradar.radar.collectors.base import (
    QUOTE_NUMBERS,
    BaseCollector,
    CollectorContext,
    PartialFetch,
    RawItem,
    make_item,
)

STOOQ_QUOTE_URL = "https://stooq.com/q/l/"
STOOQ_TZ = ZoneInfo("Europe/Warsaw")  # Stooq stamps quotes in Polish time: a 16:00 New York close reads 22:00


class UnexpectedQuote(ValueError):
    """The answer is not Stooq's quote CSV (an error or rate-limit page): an error, never "no data" (N7)."""


def parse_quote(content: bytes) -> dict[str, Any] | None:
    """Parse the ``f=sd2t2ohlcv&h&e=csv`` light quote: one row, or ``N/D`` (None) when Stooq has no data for
    the symbol. A row whose numbers or quote time do not parse is skipped (None): one malformed symbol never
    blanks the cycle (R3-09). Raises ``UnexpectedQuote`` when the body is not the quote CSV at all."""
    text = content.decode("utf-8", "replace")
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows or not {"Date", "Time", "Close"} <= set(rows[0]):
        raise UnexpectedQuote(f"not a Stooq quote: {text[:60]!r}")
    r = rows[0]
    if r.get("Close") in (None, "", "N/D"):
        return None
    try:
        local = datetime.strptime(f"{r['Date']} {r['Time']}", "%Y-%m-%d %H:%M:%S")
        return {
            "last": float(r["Close"]),
            "open_24h": float(r["Open"]),
            "high_24h": float(r["High"]),
            "low_24h": float(r["Low"]),
            "volume": float(r.get("Volume") or 0.0),
            "date": r["Date"],
            "time": r["Time"],
            "quoted_at": local.replace(tzinfo=STOOQ_TZ).astimezone(UTC).isoformat(),
        }
    except (KeyError, TypeError, ValueError):
        return None


class StooqQuoteCollector(BaseCollector):
    id = "stooq_quote"
    kind = "price"
    prices = "equity"
    ttl_s = 0  # never cached: a cached quote would be recorded as a fresh price
    enabled_by_default = True  # SPEC 4.3: the zero-key radar still sees US equity prices (review R3-04)
    terms_note = "Stooq free delayed quotes; personal, non-commercial use."
    rate_limit = (1.0, 1.0)

    def available(self, ctx: CollectorContext) -> bool:
        """The fallback price source: it runs only when Alpaca's keys are not configured."""
        return not (ctx.credentials.get("alpaca_api_key") and ctx.credentials.get("alpaca_secret_key"))

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        items: list[RawItem] = []
        unexpected: list[str] = []
        symbols = ctx.symbols("equity")
        for symbol in symbols:
            resp = await self.get(
                ctx, STOOQ_QUOTE_URL, params={"s": f"{symbol.lower()}.us", "f": "sd2t2ohlcv", "h": "", "e": "csv"}
            )
            try:
                quote = parse_quote(resp.content)
            except UnexpectedQuote as exc:
                unexpected.append(f"{symbol}: {exc}")
                continue
            if quote:
                items.append(
                    make_item(self.id, self.kind, symbol, quote, fetched_at=ctx.now(), numeric_fields=QUOTE_NUMBERS)
                )
        if unexpected:
            raise PartialFetch(
                items, f"{len(unexpected)} of {len(symbols)} answers were not quotes; first: {unexpected[0]}"
            )
        return items
