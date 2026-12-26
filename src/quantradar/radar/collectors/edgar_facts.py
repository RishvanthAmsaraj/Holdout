"""SEC XBRL company facts: the reported numbers behind the dossier's fundamental ratios.

Keyless, but the SEC fair-access policy applies: a ``User-Agent`` that identifies you (``data.sec_identity``,
for example "Jane Doe jane@example.com") and fewer than 10 requests per second. Values are point in time:
only facts whose filing date is on or before the run are used, and the item is known from the latest
filing it uses.

Metrics (latest annual 10-K value unless noted): diluted EPS, revenue, total liabilities and stockholders'
equity (latest 10-K or 10-Q balance sheet), and shares outstanding (dei cover-page value).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from quantradar.core.clock import end_of_day
from quantradar.radar.collectors.base import BaseCollector, CollectorContext, RawItem, make_item

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"

# name -> (taxonomy, candidate tags, unit, annual only)
METRICS: dict[str, tuple[str, tuple[str, ...], str, bool]] = {
    "eps_diluted": ("us-gaap", ("EarningsPerShareDiluted", "EarningsPerShareBasic"), "USD/shares", True),
    "revenue": (
        "us-gaap",
        ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet"),
        "USD",
        True,
    ),
    "liabilities": ("us-gaap", ("Liabilities",), "USD", False),
    "equity": ("us-gaap", ("StockholdersEquity",), "USD", False),
    "shares_outstanding": ("dei", ("EntityCommonStockSharesOutstanding",), "shares", False),
}
ANNUAL_FORMS = ("10-K", "10-K/A", "20-F", "40-F")
QUARTERLY_FORMS = (*ANNUAL_FORMS, "10-Q", "10-Q/A")


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def parse_company_facts(facts: dict[str, Any], now: datetime) -> tuple[dict[str, dict[str, Any]], datetime | None]:
    """Latest usable value per metric among facts filed by ``now``; also the latest filing date used."""
    today = now.date()
    out: dict[str, dict[str, Any]] = {}
    latest_filed: date | None = None
    for name, (taxonomy, tags, unit, annual) in METRICS.items():
        best: tuple[date, date, dict[str, Any], str] | None = None
        for tag in tags:
            entries = (((facts.get("facts") or {}).get(taxonomy) or {}).get(tag) or {}).get("units", {}).get(unit, [])
            for e in entries:
                filed, end = _day(e.get("filed")), _day(e.get("end"))
                forms = ANNUAL_FORMS if annual else QUARTERLY_FORMS
                if filed is None or end is None or filed > today or e.get("form") not in forms:
                    continue
                if annual and e.get("fp") not in (None, "FY"):
                    continue
                try:
                    value = float(e["val"])
                except (KeyError, TypeError, ValueError):
                    continue
                if best is None or (end, filed) > (best[0], best[1]):
                    best = (end, filed, {"value": value, "form": e.get("form")}, tag)
            if best is not None:
                break  # the first tag that has data wins (tags are in order of preference)
        if best is None:
            continue
        end, filed, info, tag = best
        out[name] = {**info, "period_end": end.isoformat(), "filed": filed.isoformat(), "tag": f"{taxonomy}:{tag}"}
        latest_filed = filed if latest_filed is None or filed > latest_filed else latest_filed
    # A filing date is an Eastern business date and filings are accepted during the day: the facts are known
    # only by the end of that Eastern day (conservative, like congress disclosures; R2b-16).
    known = end_of_day(latest_filed) if latest_filed else None
    return out, known


class EdgarFactsCollector(BaseCollector):
    id = "edgar_facts"
    kind = "fundamentals"
    ttl_s = 24 * 3600
    requires = ("sec_identity",)
    rate_limit = (5.0, 1.0)
    terms_note = "SEC EDGAR XBRL company facts: public data; identify yourself (sec_identity), <10 requests/s."

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        tickers = ctx.symbols("equity")
        if not tickers:
            return []
        ua = {"User-Agent": ctx.credentials["sec_identity"]}
        mapping = await self.get_json(ctx, TICKERS_URL, headers=ua)
        rows = mapping.values() if isinstance(mapping, dict) else []
        cik_for = {str(r.get("ticker", "")).upper(): int(r["cik_str"]) for r in rows if r.get("cik_str")}
        items = []
        for symbol in tickers:
            cik = cik_for.get(symbol.upper())
            if cik is None:
                continue
            facts, fetched = await self.get_json_at(ctx, FACTS_URL.format(cik=cik), headers=ua)
            metrics, known = parse_company_facts(facts if isinstance(facts, dict) else {}, fetched)
            if metrics:
                items.append(
                    make_item(
                        self.id,
                        self.kind,
                        symbol,
                        {"cik": cik, "metrics": metrics},
                        fetched_at=fetched,
                        published_at=known,
                    )
                )
        return items
