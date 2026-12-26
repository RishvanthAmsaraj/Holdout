"""SEC EDGAR Form 4 insider trades and 13F holdings via the data_hub EDGAR connector (needs ``sec_identity``)."""

from __future__ import annotations

import asyncio
from typing import Any

import pandas as pd

from quantradar.data_hub.connectors.edgar import EdgarConnector
from quantradar.radar.collectors.base import BaseCollector, CollectorContext, RawItem, make_item


def _row(rec: dict[str, Any]) -> dict[str, Any]:
    return {
        k: (None if (isinstance(v, float) and pd.isna(v)) else (str(v) if isinstance(v, pd.Timestamp) else v))
        for k, v in rec.items()
    }


class EdgarInsiderCollector(BaseCollector):
    id = "edgar_insider"
    kind = "insider"
    ttl_s = 6 * 3600
    requires = ("sec_identity",)
    terms_note = EdgarConnector.terms_note
    uses_ctx_http = False  # edgartools has its own HTTP client
    connector: EdgarConnector | None = None

    def _connector(self, ctx: CollectorContext) -> EdgarConnector:
        if self.connector is None:
            self.connector = EdgarConnector(ctx.credentials["sec_identity"])
        return self.connector

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        conn, items = self._connector(ctx), []
        for symbol in ctx.symbols("equity"):
            frame = await asyncio.to_thread(conn.insider_transactions, symbol, limit=5)
            for rec in frame.to_dict("records"):
                filed = pd.Timestamp(rec["knowledge_ts"]).to_pydatetime()
                items.append(
                    make_item(
                        self.id,
                        self.kind,
                        symbol,
                        _row(rec),
                        fetched_at=ctx.now(),
                        published_at=filed,
                        text_fields={"insider": 120},
                        numeric_fields=("shares", "price", "value", "shares_after"),
                    )
                )
        return items


class Edgar13FCollector(BaseCollector):
    id = "edgar_13f"
    kind = "holdings"
    ttl_s = 24 * 3600
    requires = ("sec_identity",)
    enabled_by_default = False  # follows the 13F managers listed in radar.edgar_13f_filers
    terms_note = EdgarConnector.terms_note
    uses_ctx_http = False
    filers: tuple[str, ...] | None = None  # None: radar.edgar_13f_filers
    connector: EdgarConnector | None = None

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        if self.connector is None:
            self.connector = EdgarConnector(ctx.credentials["sec_identity"])
        items = []
        filers = self.filers if self.filers is not None else tuple(ctx.settings.edgar_13f_filers)
        for filer in filers:
            frame = await asyncio.to_thread(self.connector.holdings_13f, filer)
            for rec in frame.to_dict("records"):
                filed = pd.Timestamp(rec["knowledge_ts"]).to_pydatetime()
                items.append(
                    make_item(
                        self.id,
                        self.kind,
                        None,
                        _row(rec),
                        fetched_at=ctx.now(),
                        published_at=filed,
                        text_fields={"issuer": 160, "filer": 120},
                        numeric_fields=("shares", "value"),
                    )
                )
        return items
