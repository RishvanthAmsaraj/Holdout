"""Daily prices from a vendor into the lake: what ``quantradar data fetch`` and the dashboard do. Vendors have terms:
see docs/data-terms.md."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

VENDORS = ("yahoo", "stooq")


def connector(source: str, store: Any) -> Any:
    """The connector behind a source: a vendor of stocks, or a crypto exchange by its ccxt name."""
    from quantradar.data_hub.connectors.ccxt_public import CCXTPublicConnector
    from quantradar.data_hub.connectors.stooq import StooqConnector
    from quantradar.data_hub.connectors.yahoo import YahooConnector

    if source in VENDORS:
        return {"yahoo": YahooConnector, "stooq": StooqConnector}[source](store)
    return CCXTPublicConnector(store, source)


def fetch(data_dir: Path, symbols: Sequence[str], source: str, days: int, now: datetime) -> dict[str, Any]:
    """Fetch and keep them. What was added, what failed and why, and what is stored of each now."""
    from quantradar.data_hub.connectors.base import IngestError
    from quantradar.quant.frames import price_lake, stored

    store = price_lake(data_dir)
    from_there = connector(source, store)
    failed: dict[str, str] = {}
    try:
        added = from_there.ingest(symbols, now - timedelta(days=days), now, "1d")
    except IngestError as exc:
        added, failed = exc.rows, exc.failed
    names = {from_there.store_symbol(s) for s in symbols}
    return {"added": added, "failed": failed, "stored": [row for row in stored(store) if row["symbol"] in names]}
