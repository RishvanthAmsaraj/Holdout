"""Kenneth R. French data library: daily Fama-French factors (zip of CSV, no key).

Returned values are decimals (the source publishes percent). Each row is knowable at the publication
of the file; we stamp ``knowledge_ts`` with the download time unless told otherwise.
"""

from __future__ import annotations

import io
import zipfile
from datetime import datetime

import httpx
import pandas as pd

from quantradar.core.clock import utcnow
from quantradar.data_hub.connectors.base import RateLimiter

FF3_DAILY_URL = "https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/ftp/F-F_Research_Data_Factors_daily_CSV.zip"


def parse_french_csv(text: str) -> pd.DataFrame:
    """Parse the first data block of a French-library CSV (header row, YYYYMMDD rows, then a blank line)."""
    lines = text.splitlines()
    header_idx = next(i for i, ln in enumerate(lines) if ln.strip().startswith(",") and "RF" in ln)
    header = [h.strip() for h in lines[header_idx].split(",")[1:]]
    records = []
    for ln in lines[header_idx + 1 :]:
        parts = [p.strip() for p in ln.split(",")]
        if not parts[0] or not parts[0].isdigit():
            break
        records.append([parts[0], *[float(x) / 100.0 for x in parts[1 : 1 + len(header)]]])
    df = pd.DataFrame(records, columns=["date", *header])
    df["date"] = pd.to_datetime(df["date"], format="%Y%m%d", utc=True)
    return df.set_index("date")


class FrenchFactorsConnector:
    id = "french"
    terms_note = "Kenneth R. French Data Library: free academic data; cite the source."

    def __init__(self, client: httpx.Client | None = None, rate_limiter: RateLimiter | None = None) -> None:
        self.client = client or httpx.Client(timeout=30, headers={"User-Agent": "quantradar/0.1"})
        self.rate_limiter = rate_limiter or RateLimiter(1, per=2.0)

    def daily_factors(self, url: str = FF3_DAILY_URL, knowledge_ts: datetime | None = None) -> pd.DataFrame:
        self.rate_limiter.acquire()
        resp = self.client.get(url, follow_redirects=True)
        resp.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            name = next(n for n in zf.namelist() if n.lower().endswith(".csv"))
            text = zf.read(name).decode("latin-1")
        df = parse_french_csv(text)
        df["knowledge_ts"] = pd.Timestamp(knowledge_ts or utcnow())
        return df
