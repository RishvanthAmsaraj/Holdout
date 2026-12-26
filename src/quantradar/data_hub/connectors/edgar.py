"""SEC EDGAR via edgartools (``[data]`` extra): Form 4 insider trades and 13F holdings.

The SEC fair-access policy requires a declared identity ("Name email") and at most 10 requests/second;
we stay at 8. Point-in-time rule: insider data is knowable when the filing is *accepted*, not on the
trade date. ``knowledge_ts`` is EDGAR's acceptance timestamp when the client exposes it; otherwise it is the
conservative end of the filing day in US/Eastern (Section 16 forms are accepted until 22:00 ET and keep
that day's filing date, so midnight of the filing date would leak up to a day into the past).
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from quantradar.core.clock import end_of_day
from quantradar.data_hub.connectors.base import RateLimiter

INSIDER_COLUMNS = [
    "ticker",
    "insider",
    "transaction_date",
    "code",
    "shares",
    "price",
    "acquired_disposed",
    "filing_date",
    "knowledge_ts",
    "accession",
]
HOLDING_COLUMNS = [
    "filer",
    "issuer",
    "cusip",
    "value",
    "shares",
    "report_period",
    "filing_date",
    "knowledge_ts",
    "accession",
]


def filing_knowledge_ts(filing: Any) -> pd.Timestamp:
    """When a filing became public: SEC's acceptance time from the filing's own header (``accepted_at``, an
    America/New_York timestamp) when the client provides it, else the conservative end of the filing day in
    US/Eastern. ``acceptance_datetime``/``reported_acceptance_datetime`` are deliberately NOT used: edgartools
    documents them as served hours off for whole companies."""
    try:
        accepted = getattr(filing, "accepted_at", None)
    except Exception:
        accepted = None
    if accepted:
        ts = pd.Timestamp(accepted)
        return (ts.tz_localize("America/New_York") if ts.tzinfo is None else ts).tz_convert("UTC")
    return pd.Timestamp(end_of_day(pd.Timestamp(str(filing.filing_date)[:10]).date()))


def _pick(row: dict[str, Any], *names: str) -> Any:
    lowered = {str(k).lower().replace(" ", "").replace("_", ""): v for k, v in row.items()}
    for name in names:
        key = name.lower().replace(" ", "").replace("_", "")
        if key in lowered:
            return lowered[key]
    return None


class EdgarConnector:
    id = "edgar"
    terms_note = "SEC EDGAR: public data; declared User-Agent identity and <=10 req/s required."

    def __init__(self, identity: str, *, client: Any | None = None, rate_limiter: RateLimiter | None = None) -> None:
        if not identity or "@" not in identity:
            raise ValueError("SEC EDGAR requires an identity like 'Jane Doe jane@example.com'")
        self.identity = identity
        self.rate_limiter = rate_limiter or RateLimiter(8, per=1.0)
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            import edgar

            edgar.set_identity(self.identity)
            self._client = edgar
        return self._client

    def insider_transactions(self, ticker: str, *, limit: int = 20) -> pd.DataFrame:
        self.rate_limiter.acquire()
        filings = self.client.Company(ticker).get_filings(form="4").head(limit)
        rows: list[dict[str, Any]] = []
        for filing in filings:
            self.rate_limiter.acquire()
            form = filing.obj()
            frame = form.to_dataframe() if hasattr(form, "to_dataframe") else pd.DataFrame()
            filed = pd.Timestamp(str(filing.filing_date)[:10], tz="UTC")
            known = filing_knowledge_ts(filing)
            insider = getattr(form, "insider_name", None)
            for rec in frame.to_dict("records"):
                rows.append(
                    {
                        "ticker": ticker.upper(),
                        "insider": insider or _pick(rec, "insider", "reporting owner", "owner"),
                        "transaction_date": _pick(rec, "date", "transaction date"),
                        "code": _pick(rec, "code", "transaction code", "transactioncode"),
                        "shares": _pick(rec, "shares", "amount"),
                        "price": _pick(rec, "price", "price per share"),
                        "acquired_disposed": _pick(rec, "acquireddisposed", "acquired/disposed", "ad"),
                        "filing_date": filed,
                        "knowledge_ts": known,
                        "accession": str(getattr(filing, "accession_no", getattr(filing, "accession_number", ""))),
                    }
                )
        return pd.DataFrame(rows, columns=INSIDER_COLUMNS)

    def holdings_13f(self, filer: str, *, limit: int = 1) -> pd.DataFrame:
        self.rate_limiter.acquire()
        filings = self.client.Company(filer).get_filings(form="13F-HR").head(limit)
        rows: list[dict[str, Any]] = []
        for filing in filings:
            self.rate_limiter.acquire()
            report = filing.obj()
            table = getattr(report, "infotable", None)
            if table is None:
                continue
            filed = pd.Timestamp(str(filing.filing_date)[:10], tz="UTC")
            known = filing_knowledge_ts(filing)
            period = getattr(report, "report_period", None)
            for rec in table.to_dict("records"):
                rows.append(
                    {
                        "filer": filer,
                        "issuer": _pick(rec, "issuer", "name of issuer", "nameofissuer"),
                        "cusip": _pick(rec, "cusip"),
                        "value": _pick(rec, "value"),
                        "shares": _pick(rec, "shares", "sharesprnamount", "ssh prnamt"),
                        "report_period": period,
                        "filing_date": filed,
                        "knowledge_ts": known,
                        "accession": str(getattr(filing, "accession_no", getattr(filing, "accession_number", ""))),
                    }
                )
        return pd.DataFrame(rows, columns=HOLDING_COLUMNS)
