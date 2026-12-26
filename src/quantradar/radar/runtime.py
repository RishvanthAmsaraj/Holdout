"""Wiring: build the radar (store, collectors, synthesizer, sinks, engine) from ``Settings``.

``offline=True`` swaps the HTTP client for the bundled fixture transport, injects placeholder data-API
credentials so every fixture-backed collector runs, uses the fixture RSS feeds, and forces the
deterministic RuleSynthesizer. An offline radar cannot reach the network at all.
"""

from __future__ import annotations

import atexit
import logging
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr

from quantradar.core.audit import AuditVault
from quantradar.core.bus import EventBus
from quantradar.core.clock import Clock, SystemClock
from quantradar.core.config import Settings
from quantradar.radar.collectors.base import (
    USER_AGENT,
    AsyncTokenBucket,
    BaseCollector,
    builtin_collectors,
    select_collectors,
)
from quantradar.radar.engine import RadarEngine
from quantradar.radar.offline import OFFLINE_CREDENTIALS, offline_rss_feeds, offline_transport
from quantradar.radar.outbox import Dispatcher
from quantradar.radar.sinks import Sink, build_sinks
from quantradar.radar.store import RadarStore
from quantradar.radar.synthesizer.base import SignalSynthesizer
from quantradar.radar.synthesizer.lexicon import Lexicon
from quantradar.radar.synthesizer.llm import LLMSynthesizer
from quantradar.radar.synthesizer.providers import build_provider
from quantradar.radar.synthesizer.rules import RuleSynthesizer

log = logging.getLogger(__name__)

OFFLINE_COLLECTORS = (
    "kraken_ticker",
    "kraken_ohlc",
    "edgar_facts",
    "congress",
    "gnews",
    "reddit_posts",
    "reddit_comments",
    "alpaca_bars",
    "alpaca_snapshot",
    "fear_greed",
    "coingecko_global",
    "polymarket",
    "rss",
)


def radar_db(settings: Settings) -> Path:
    return Path(settings.data_dir) / "radar.db"


def audit_vault(settings: Settings) -> AuditVault:
    return AuditVault(Path(settings.data_dir) / "audit.db")


def credentials(settings: Settings) -> dict[str, str]:
    d = settings.data
    out = {}
    if d.alpaca_api_key and d.alpaca_secret_key:
        out["alpaca_api_key"] = d.alpaca_api_key.get_secret_value()
        out["alpaca_secret_key"] = d.alpaca_secret_key.get_secret_value()
    if d.sec_identity:
        out["sec_identity"] = d.sec_identity
    if d.stocktwits_token:
        out["stocktwits_token"] = d.stocktwits_token.get_secret_value()
    return out


@dataclass
class Radar:
    settings: Settings
    store: RadarStore
    http: httpx.AsyncClient
    engine: RadarEngine
    sinks: dict[str, Sink]
    dispatcher: Dispatcher
    offline: bool
    data_dir: Path | None = None  # where this radar's database lives (an isolated directory when offline)
    extras: dict[str, Any] = field(default_factory=dict)
    temp_dir: Path | None = None  # an offline radar's own temporary directory, removed at exit (N3)

    async def aclose(self) -> None:
        try:
            await self.engine.flush_dropcopies()  # a last attempt at what the audit vault has not taken yet
        finally:
            await self.http.aclose()  # an offline radar's temporary directory is removed at interpreter exit


def build_synthesizer(
    settings: Settings, http: httpx.AsyncClient, *, offline: bool, audit: AuditVault | None
) -> SignalSynthesizer:
    path = settings.radar.lexicon_path
    rules = RuleSynthesizer(lexicon=Lexicon.from_csv(path) if path else None)
    if settings.radar.synthesizer == "llm" and not offline:
        llm = settings.radar.llm
        return LLMSynthesizer(
            build_provider(llm, http),
            fallback=rules,
            audit=audit,
            max_tokens=llm.max_tokens,
            max_retries=llm.max_retries,
        )
    if settings.radar.synthesizer == "llm":
        log.info("offline mode: using the deterministic rule synthesizer instead of the LLM")
    return rules


def build_radar(
    settings: Settings,
    *,
    offline: bool = False,
    clock: Clock | None = None,
    bus: EventBus | None = None,
    http: httpx.AsyncClient | None = None,
    collectors: list[BaseCollector] | None = None,
    sinks: dict[str, Sink] | None = None,
    audit: AuditVault | None = None,
    data_dir: Path | None = None,
) -> Radar:
    """Wire a radar. Offline (bundled fixtures, mock transport) is fully isolated from the operator's radar:
    it uses its own data directory (``data_dir``, default a fresh temporary directory) and no sinks unless
    the caller passes some, so a check run can never touch real signals, alerts or pending deliveries."""
    clock = clock or SystemClock()
    radar_settings = settings.radar
    temp_dir: Path | None = None
    if offline:
        if data_dir is None:
            temp_dir = data_dir = Path(tempfile.mkdtemp(prefix="quantradar-offline-"))
            atexit.register(shutil.rmtree, str(temp_dir), True)  # removed at exit even if never closed
        data_dir = Path(data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        sinks = sinks if sinks is not None else {}
        radar_settings = radar_settings.model_copy(update={"rss_feeds": [SecretStr(u) for u in offline_rss_feeds()]})
        http = http or httpx.AsyncClient(transport=offline_transport(now=clock.now), headers=USER_AGENT)
        creds = dict(OFFLINE_CREDENTIALS)
        if collectors is None:
            available = builtin_collectors()
            # fixtures are local: no reason to pace requests like a polite network client
            collectors = [available[c](AsyncTokenBucket(1000.0, 1.0)) for c in OFFLINE_COLLECTORS if c in available]
    else:
        http = http or httpx.AsyncClient(headers=USER_AGENT, timeout=30, follow_redirects=False)
        creds = credentials(settings)
        collectors = collectors if collectors is not None else select_collectors(radar_settings)
        data_dir = Path(data_dir) if data_dir is not None else Path(settings.data_dir)
    store = RadarStore(data_dir / "radar.db")
    sinks = sinks if sinks is not None else build_sinks(radar_settings.sinks, http, data_dir=data_dir)
    synthesizer = build_synthesizer(settings, http, offline=offline, audit=audit)
    engine = RadarEngine(
        radar_settings,
        store,
        http=http,
        collectors=collectors,
        synthesizer=synthesizer,
        clock=clock,
        sinks=sorted(sinks),
        bus=bus,
        credentials=creds,
        audit=audit,
    )
    return Radar(
        settings=settings,
        store=store,
        http=http,
        engine=engine,
        sinks=sinks,
        dispatcher=Dispatcher(store, sinks, clock=clock),
        offline=offline,
        data_dir=data_dir,
        temp_dir=temp_dir,
    )
