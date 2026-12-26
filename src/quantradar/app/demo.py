"""``quantradar demo --offline --out DIR``: the whole pipeline on bundled fixtures and seeded synthetic data,
with no API key, no network and no money (SPEC VR-5; P5-05).

Stages, each leaving records under ``DIR`` (the e2e test checks every one):

1. **Radar.** An offline sweep over the bundled fixtures (collectors, the rule synthesizer, the store) writes
   radar signals and a drop copy of each into the audit vault. Earlier, seeded synthetic signals for the same
   symbols (clearly labelled, ``synthesizer="demo-synthetic"``) give the strategy a history to act on.
2. **Research.** A seeded search of a radar overlay over momentum, on synthetic daily bars for eight of the
   radar's equities, through the runner (every evaluation a recorded trial, the base family's search too),
   then a certification of that grid, stored where the execution plane reads verdicts.
3. **Execution.** The certified choice replayed bar by bar in SHADOW through the order path:
   ``StrategyIntentEvent`` -> ``RiskEngine`` (the default limits, with shorting allowed; orders of 1.5% of
   equity per symbol) -> mode gate -> OMS -> simulated paper broker. Every evaluation, transition and fill
   goes into the audit vault.
4. **Journal.** Round trips from the fills, with the regime and the radar context at entry and the hypothesis.
5. **Dashboard snapshot.** What each dashboard view shows, read through the API (``dashboard.json``).

The audit chain is verified at the end. Nothing here uses the operator's data directory: ``DIR`` must be new
or empty, and everything (radar, research, execution, journal, audit) lives there.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from quantradar.core.config import Settings

# equities the fixture radar speaks of: how much each moves with the market and with the chip makers, and its sector
TRADED = {
    "NVDA": (1.3, 1.0, "Semiconductors"), "PLTR": (1.4, 0.0, "Software"), "VRT": (1.2, 0.4, "Industrials"),
    "SMCI": (1.3, 0.9, "Hardware"), "AMD": (1.2, 1.1, "Semiconductors"), "AVGO": (1.0, 0.8, "Semiconductors"),
    "TSM": (0.9, 0.8, "Semiconductors"), "LMT": (0.3, 0.0, "Defence"),
}  # fmt: skip
SYMBOLS = tuple(TRADED)
SYNTHETIC = "demo-synthetic"
SEED = 14  # with it the book ends with positions, long and short; what they earned did not choose it


@dataclass
class DemoReport:
    out: str
    radar_signals: int
    fixture_signals: int
    synthetic_signals: int
    trials: int
    certification: dict[str, Any]
    decisions: dict[str, int]
    failed_rules: dict[str, int]
    fills: int
    episodes: int
    audit_records: int
    audit_ok: bool
    dashboard: str
    stages: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def text(self) -> str:
        """The report for a person: what each stage did, and where to look next."""
        made, refused = self.decisions.get("APPROVE", 0), self.decisions.get("REJECT", 0)
        asked = self.decisions.get("REQUIRE_CONFIRMATION", 0)
        c = self.certification
        why = f" ({c['reasons'][0]})" if c["reasons"] else ""
        chain = "verified" if self.audit_ok else "BROKEN"
        return "\n".join(
            [
                f"radar       {self.fixture_signals} signals from fixtures, {self.synthetic_signals} synthetic ones",
                f"research    {self.trials} trials recorded; {c['strategy']} certified: {c['verdict']}{why}",
                f"risk        {made} orders approved, {refused} refused, {asked} waiting for a human",
                f"execution   {self.fills} fills at the simulated broker (SHADOW: nothing left this machine)",
                f"journal     {self.episodes} round trips with their context",
                f"audit       {self.audit_records} records, hash chain {chain}",
                "",
                "Synthetic data and fixtures: none of this says anything about real markets.",
                f"See it: quantradar app serve --data-dir {self.out}   then open http://127.0.0.1:8000",
            ]
        )


def _settings(out: Path) -> Settings:
    """SHADOW, the default risk limits except shorting (off by default), so both of the strategy's sides trade."""
    sectors = {symbol: sector for symbol, (_, _, sector) in TRADED.items()}
    return Settings(data_dir=out, execution={"mode": "SHADOW", "risk": {"allow_shorting": True, "sectors": sectors}})


def _sessions(end: pd.Timestamp, n: int, *, coins: bool = False) -> pd.DatetimeIndex:
    """The ends of the last ``n`` daily bars before ``end``: after the US close (21:00 UTC), or a coin's midnight."""
    if coins:
        return pd.date_range(end=end.normalize(), periods=n, tz="UTC")
    return pd.bdate_range(end=end.normalize(), periods=n, tz="UTC") + pd.Timedelta(hours=21)


def _path(index: pd.DatetimeIndex, seed: int, sigma: float, mu: float = 0.0) -> pd.DataFrame:
    from quantradar.data_hub.synthetic import gbm

    frame = gbm(len(index), seed=seed, s0=1.0, mu=mu, sigma=sigma)
    frame.index = index
    return frame


def _moved(own: pd.DataFrame, by: Sequence[tuple[pd.DataFrame, float]], symbol: str, last: float) -> pd.DataFrame:
    """A symbol's bars: its ``own`` path times what others made it move, scaled to end at ``last``."""
    out = own.copy()
    push = {c: np.prod([other[c].to_numpy() ** much for other, much in by], axis=0) for c in ("open", "close")}
    top, bottom = own[["open", "close"]].max(axis=1), own[["open", "close"]].min(axis=1)
    out["open"], out["close"] = own["open"] * push["open"], own["close"] * push["close"]
    out["high"] = out[["open", "close"]].max(axis=1) * (own["high"] / top)
    out["low"] = out[["open", "close"]].min(axis=1) * (own["low"] / bottom)
    prices = ["open", "high", "low", "close"]
    out[prices] *= last / float(out["close"].iloc[-1])
    out.attrs["symbol"] = symbol
    return out


def _bars(end: pd.Timestamp, n: int, seed: int, quotes: dict[str, tuple[str, float]]) -> dict[str, pd.DataFrame]:
    """Seeded daily bars for every symbol that the radar has quoted (what it is, the price), ending near that price.
    The stocks move with one market, the chip makers with one another, and the coins by themselves."""
    days, nights = _sessions(end, n), _sessions(end, n, coins=True)
    market, chips = _path(days, seed + 500, 0.008, 0.0004), _path(days, seed + 501, 0.009)
    crowd = _path(nights, seed + 502, 0.02)
    out = {}
    for k, (symbol, (kind, quoted)) in enumerate(quotes.items()):
        if kind == "crypto":
            own, by = _path(nights, seed + 600 + k, 0.022), [(crowd, 1.0)]
        elif symbol in TRADED:
            beta, chip, _ = TRADED[symbol]
            own, by = _path(days, seed + k, 0.013), [(market, beta), (chips, chip)]
        else:
            own, by = _path(days, seed + 600 + k, 0.002), [(market, 1.0), (chips, 0.3 if symbol == "QQQ" else 0.0)]
        out[symbol] = _moved(own, by, symbol, quoted * (1 + 0.01 * (k % 5 - 2)))
    return out


def _as_bars(symbol: str, frame: pd.DataFrame, *, coin: bool = False) -> pd.DataFrame:
    """The synthetic frame as rows for the price lake, labelled as synthetic."""
    ends = pd.Series(frame.index)
    prices = frame[["open", "high", "low", "close", "volume"]].reset_index(drop=True)
    return prices.assign(
        symbol=f"kraken:{symbol}/USD" if coin else symbol,
        timeframe="1d",
        bar_start=ends - pd.Timedelta(hours=24 if coin else 6.5),
        bar_end=ends,
        knowledge_ts=ends,
        source=SYNTHETIC,
    )


def _synthetic_radar(frames: dict[str, pd.DataFrame], seed: int, until: datetime) -> list[Any]:
    """An informative synthetic radar (right about the next week's direction 60% of the time), every 6 to 12
    bars, known three hours before the bar's close. Demo data, labelled as such: not market intelligence."""
    from quantradar.core.events import Provenance, RadarSignalEvent
    from quantradar.core.types import AssetClass, Direction

    rng = np.random.default_rng(seed + 100)
    out = []
    for sym, frame in frames.items():
        close = frame["close"].to_numpy()
        t = int(rng.integers(20, 40))
        while t < len(frame) - 6:
            when = frame.index[t].to_pydatetime() - timedelta(hours=3)
            if when >= until:
                break
            ahead = 1 if close[t + 5] > close[t] else -1
            sign = ahead if rng.random() < 0.6 else -ahead
            out.append(
                RadarSignalEvent(
                    ts_event=when,
                    source="demo",
                    symbol=sym,
                    asset_class=AssetClass.EQUITY,
                    direction=Direction.LONG if sign > 0 else Direction.SHORT,
                    conviction=round(float(rng.uniform(0.55, 0.95)), 3),
                    horizon="5d",
                    thesis="Synthetic demo signal (seeded; not market intelligence).",
                    provenance=Provenance(synthesizer=SYNTHETIC),
                    as_of=when,
                )
            )
            t += int(rng.integers(6, 13))
    return out


def _dropcopy(vault: Any, sig: Any) -> None:
    import hashlib

    vault.append(
        "radar.signal",
        {
            "signal_id": sig.signal_id,
            "symbol": sig.symbol,
            "direction": sig.direction.value,
            "conviction": sig.conviction,
            "ts_event": sig.ts_event.isoformat(),
            "as_of": sig.as_of.isoformat(),
            "synthesizer": sig.provenance.synthesizer,
            "model": sig.provenance.model,
            "rationale_hash": hashlib.sha256(sig.thesis.encode()).hexdigest(),
            "content_hashes": [],
            "alert_id": None,
        },
    )


def _quoted(store: Any, at: datetime) -> dict[str, tuple[str, float]]:
    """What the radar watches, and the price it last saw of each: the traded symbols first."""
    out = {}
    for kind, symbol in sorted(store.watchlist(), key=lambda w: (w[1] not in TRADED, w[1])):
        if seen := store.price_series(symbol, at - timedelta(days=7), at, asset_class=kind):
            out[symbol] = (kind, float(seen[-1][1]))
    return out


async def _sweep(settings: Settings, out: Path, vault: Any, at: datetime) -> list[Any]:
    from quantradar.core.clock import SimClock
    from quantradar.radar.runtime import build_radar

    radar = build_radar(settings, offline=True, audit=vault, data_dir=out, clock=SimClock(at))
    try:
        report = await radar.engine.sweep()
        await radar.engine.flush_dropcopies()
        return list(report.signals)
    finally:
        await radar.aclose()


def run_demo(out: Path | str, *, seed: int = SEED, bars: int = 440, now: datetime | None = None) -> DemoReport:
    """Run every stage into ``out`` (new or empty) and return what each produced."""
    from fastapi.testclient import TestClient

    from quantradar.app.api import create_app
    from quantradar.app.journal import Journal, RadarContext, episodes_from_fills, fills_from_store
    from quantradar.core.audit import AuditVault
    from quantradar.core.clock import SimClock, utcnow
    from quantradar.core.storage.lake import LAKE_DIR, Lake
    from quantradar.core.types import AssetClass
    from quantradar.data_hub.pit_store import PITStore
    from quantradar.execution.runner import ReplayRunner
    from quantradar.execution.runtime import build_runtime
    from quantradar.quant.audit.certify import CertificationStore, certify
    from quantradar.quant.audit.trials import TrialRegistry
    from quantradar.quant.regime import labels
    from quantradar.quant.runner import run_grid
    from quantradar.quant.strategies import build_strategy
    from quantradar.quant.strategies.base import known_at
    from quantradar.quant.strategies.radar_overlay import RadarOverlay
    from quantradar.radar.store import RadarStore

    root = Path(out).expanduser().resolve()
    if root.exists() and any(root.iterdir()):
        raise ValueError(f"{root} is not empty: the demo writes a fresh data directory (choose a new one)")
    root.mkdir(parents=True, exist_ok=True)
    settings = _settings(root)
    vault = AuditVault(root / "audit.db")
    end = pd.Timestamp(now or utcnow()).tz_convert("UTC") - pd.Timedelta(days=1)
    last = _sessions(end, bars)[-1].to_pydatetime()

    # 1. radar: the fixture sweep a few sessions before the last bar, and a synthetic history before that
    sweep_at = (_sessions(end, bars)[-4] - pd.Timedelta(hours=6)).to_pydatetime()
    fixture = asyncio.run(_sweep(settings, root, vault, sweep_at))
    store = RadarStore(root / "radar.db")
    everything = _bars(end, bars, seed, _quoted(store, sweep_at))
    frames = {symbol: everything[symbol] for symbol in SYMBOLS}
    synthetic = _synthetic_radar(frames, seed, until=sweep_at)
    for sig in synthetic:
        store.insert_signal(sig)
        _dropcopy(vault, sig)
    prices, coins = PITStore(Lake(root / LAKE_DIR)), {s for kind, s in store.watchlist() if kind == "crypto"}
    for sym, frame in everything.items():  # the dashboard's price charts, and quotes for its marks and the regime
        prices.ingest_bars(_as_bars(sym, frame, coin=sym in coins), fetched_at=last)
        kind = "crypto" if sym in coins else "equity"
        for ts, close in frame["close"].iloc[-30:].items():
            if ts > sweep_at:
                store.record_price(sym, ts.to_pydatetime(), float(close), "demo", asset_class=kind)
    radar = sorted([s for s in fixture if s.symbol in SYMBOLS] + synthetic, key=lambda s: (known_at(s), s.signal_id))

    # 2. research: the base family's search on the bars, the overlay's on the bars and the radar, then certify
    registry = TrialRegistry(root / "research" / "trials.db")
    base_grid = [{"lookback": lb} for lb in (20, 40, 60)]
    run_grid("momentum", base_grid, frames, registry=registry, dataset="demo:synthetic", seed=seed)
    grid = [{"base": "momentum", "base_params": b, "mode": m} for b in base_grid for m in ("gate", "tilt")]
    run_grid("radar_overlay", grid, frames, radar=radar, registry=registry, dataset="demo:synthetic", seed=seed)
    report = certify(
        "radar_overlay", frames, grid=grid, radar=radar, registry=registry, dataset="demo:synthetic", seed=seed
    )
    CertificationStore(root / "research" / "certifications.db").save(report)

    # 3. execution: the certified choice through the order path, in SHADOW
    runtime = build_runtime(settings, data_dir=root, audit=vault)
    overlay = build_strategy("radar_overlay", **report.params)
    assert isinstance(overlay, RadarOverlay)
    strategy = overlay.with_radar(radar)
    replay = ReplayRunner(runtime.service, asset_class=AssetClass.EQUITY).run(
        strategy, frames, allocation=dict.fromkeys(SYMBOLS, 0.015)
    )

    # 4. journal: round trips with their context
    regimes = {sym: pd.Series(labels(f), index=f.index) for sym, f in frames.items()}
    hypotheses = {
        str(intent.get("intent_id")): str(intent.get("hypothesis") or "")
        for rec in vault.records("risk.evaluation")
        if isinstance(intent := json.loads(rec.payload).get("intent"), dict)
    }

    def regime_at(symbol: str, ts: datetime) -> str | None:
        series = regimes.get(symbol)
        if series is None:
            return None
        known = series[series.index <= pd.Timestamp(ts)]
        return None if known.empty else known.iloc[-1]

    def radar_at(symbol: str, ts: datetime) -> Sequence[RadarContext]:
        seen = [s for s in radar if s.symbol == symbol and known_at(s) <= ts]
        return [
            RadarContext(s.signal_id, s.direction.value.upper(), float(s.conviction), s.as_of.isoformat())
            for s in reversed(seen[-3:])
        ]

    fills = fills_from_store(runtime.store)
    episodes = episodes_from_fills(
        fills, hypotheses=lambda i: hypotheses.get(i, ""), regime_at=regime_at, radar_at=radar_at
    )
    Journal(root / "journal.db").record_all(episodes)

    # 5. the dashboard as it reads now, through the API
    app = create_app(settings, data_dir=root, clock=SimClock(last + timedelta(hours=1)))
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        snapshot = {
            name: client.get(path).json()
            for name, path in {
                "portfolio": "/api/portfolio",
                "risk": "/api/risk",
                "radar": "/api/radar/signals?limit=50",
                "certifications": "/api/certifications",
                "journal": "/api/journal",
            }.items()
        }
    dashboard = root / "dashboard.json"
    dashboard.write_text(json.dumps(snapshot, indent=1, sort_keys=True, default=str) + "\n")

    verified = vault.verify()
    return DemoReport(
        out=str(root),
        radar_signals=len(fixture) + len(synthetic),
        fixture_signals=len(fixture),
        synthetic_signals=len(synthetic),
        trials=registry.count_all(report.families),
        certification={
            "strategy": report.strategy_id,
            "version": report.strategy_version,
            "params": report.params,
            "verdict": report.verdict,
            "reasons": report.reasons,
        },
        decisions=dict(replay.decisions),
        failed_rules=dict(replay.failed_rules),
        fills=len(fills),
        episodes=len(episodes),
        audit_records=verified.records,
        audit_ok=verified.ok,
        dashboard=str(dashboard),
        stages={
            "radar.signal": len(vault.records("radar.signal")),
            "risk.evaluation": len(vault.records("risk.evaluation")),
            "order.transition": len(vault.records("order.transition")),
            "order.fill": len(vault.records("order.fill")),
        },
    )
