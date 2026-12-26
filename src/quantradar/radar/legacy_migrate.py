"""Import a legacy Sentiment-Radar ``radar.db`` into the radar store (idempotent: re-running is a no-op).

Imported: signals (as typed RadarSignalEvents with deterministic ids), alerts (historical: no delivery
rows, so nothing is re-sent), mention_counts, trigger_fired and the price snapshots that the legacy
evaluator used. ``context_fp`` is a cache and is skipped. The legacy file is opened read-only.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from quantradar.core.events import Levels, Provenance, RadarAlertEvent, RadarSignalEvent, TriggerInfo
from quantradar.core.ids import ulid_for
from quantradar.core.storage.sqlite import session
from quantradar.core.types import AssetClass, Direction
from quantradar.radar.collectors.base import quote_time
from quantradar.radar.sanitize import sanitize_text
from quantradar.radar.store import RadarStore
from quantradar.radar.store import iso_utc as _iso
from quantradar.radar.synthesizer.base import consistent_levels
from quantradar.radar.triggers import canonical_horizon

_SIGNAL_TITLE = re.compile(r"^Signal: (?P<sym>[A-Z0-9.\-]+) (?P<dir>LONG|SHORT)(?: \(conviction (?P<conv>\d+)%\))?")
_TRIGGER_TITLE = re.compile(r"^(?P<kind>Stop touched|Target reached): (?P<sym>[A-Z0-9.\-]+)")
_TRIGGER_BODY = re.compile(
    r"Price (?P<price>[-\d.eE]+) crossed (?:stop|target) (?P<level>[-\d.eE]+) "
    r"from signal #(?P<sid>\d+)"
)
_PRICE_SOURCES = {"kraken_ticker": "kraken_ticker", "alpaca_snap": "alpaca_snapshot"}


@dataclass
class LegacyImportReport:
    signals: int = 0
    alerts: int = 0
    mentions: int = 0
    triggers: int = 0
    prices: int = 0
    skipped: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "signals": self.signals,
            "alerts": self.alerts,
            "mentions": self.mentions,
            "triggers": self.triggers,
            "prices": self.prices,
            "skipped": self.skipped[:50],
        }


# datetime covers years 1..9999; the platform's converter fails differently outside it (OverflowError, or OSError
# EOVERFLOW on Linux for ~1e17-1e18 s), so the range is checked first and every failure is a ValueError (R4-05).
_EPOCH_MIN = datetime(1, 1, 2, tzinfo=UTC).timestamp()
_EPOCH_MAX = datetime(9999, 12, 30, tzinfo=UTC).timestamp()


def _ts(epoch: float) -> datetime:
    value = float(epoch)
    if not (_EPOCH_MIN <= value <= _EPOCH_MAX):  # NaN fails this too
        raise ValueError(f"timestamp out of range: {epoch!r}")
    try:
        return datetime.fromtimestamp(value, tz=UTC)
    except (OverflowError, OSError) as exc:
        raise ValueError(f"timestamp out of range: {epoch!r}") from exc


def legacy_signal_id(row: sqlite3.Row) -> str:
    return ulid_for(_ts(row["created_at"]), f"legacy-signal:{row['id']}")


def _direction(action: str) -> Direction:
    return {"long": Direction.LONG, "short": Direction.SHORT}.get(str(action), Direction.NEUTRAL)


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def convert_signal(row: sqlite3.Row) -> RadarSignalEvent:
    direction = _direction(row["action"])
    conviction = float(row["conviction"])
    if not 0.0 <= conviction <= 1.0:
        raise ValueError(f"conviction {conviction} out of range")
    levels = consistent_levels(direction, _num(row["entry"]), _num(row["stop"]), _num(row["target"]))
    thesis, flags = sanitize_text(row["thesis"] or "", max_len=2000)
    ts = _ts(row["created_at"])
    asset = AssetClass.CRYPTO if row["asset_class"] == "crypto" else AssetClass.EQUITY
    return RadarSignalEvent(
        event_id=ulid_for(ts, f"legacy-signal-event:{row['id']}"),
        signal_id=legacy_signal_id(row),
        ts_event=ts,
        ts_ingest=ts,
        source="radar.legacy_import",
        symbol=str(row["symbol"]).upper(),
        asset_class=asset,
        direction=direction,
        conviction=conviction if direction is not Direction.NEUTRAL else min(conviction, 0.5),
        horizon=canonical_horizon(row["hold_window"]),
        levels=levels if levels.entry is not None else Levels(),
        thesis=thesis,
        provenance=Provenance(synthesizer="legacy_llm", model=row["model"] or None),
        as_of=ts,
        injection_flags=[f"thesis:{f}" for f in flags],
    )


def convert_alert(row: sqlite3.Row, id_map: dict[int, tuple[str, str]]) -> RadarAlertEvent:
    ts = _ts(row["created_at"])
    title, body = str(row["title"]), str(row["body"])
    common: dict[str, Any] = {
        "alert_id": ulid_for(ts, f"legacy-alert:{row['id']}"),
        "ts_event": ts,
        "ts_ingest": ts,
        "source": "radar.legacy_import",
        "as_of": ts,
    }
    clean_body, _ = sanitize_text(body.split("\n", 1)[0], max_len=2000)
    if row["kind"] == "signal" and (m := _SIGNAL_TITLE.match(title)):
        conv = float(m["conv"]) / 100 if m["conv"] else None
        return RadarAlertEvent(
            kind="signal",
            symbol=m["sym"],
            direction=Direction(m["dir"].lower()),
            conviction=conv,
            thesis=clean_body,
            **common,
        )
    if row["kind"] == "trigger" and (m := _TRIGGER_TITLE.match(title)):
        info, signal_id, direction = None, None, None
        if (b := _TRIGGER_BODY.search(body)) and int(b["sid"]) in id_map:
            signal_id, dir_value = id_map[int(b["sid"])]
            direction = Direction(dir_value)
            info = TriggerInfo(
                signal_id=signal_id,
                trigger="STOP" if m["kind"].startswith("Stop") else "TARGET",
                level=float(b["level"]),
                observed_price=float(b["price"]),
                crossed_at=ts,
            )
        return RadarAlertEvent(
            kind="trigger",
            signal_id=signal_id,
            symbol=m["sym"],
            direction=direction,
            trigger=info,
            thesis=clean_body,
            **common,
        )
    lines = [sanitize_text(ln, max_len=300)[0] for ln in body.splitlines() if ln.strip()]
    return RadarAlertEvent(kind="digest", sections={"legacy": lines[:60]}, thesis=title[:200], **common)


BAD_ROW = (ValueError, TypeError, OverflowError, ArithmeticError, OSError)  # what a corrupt legacy row raises


def migrate_legacy(legacy_db: Path | str, store: RadarStore) -> LegacyImportReport:
    path = Path(legacy_db)
    if not path.is_file():
        raise FileNotFoundError(f"legacy database not found: {path}")
    report = LegacyImportReport()
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        id_map: dict[int, tuple[str, str]] = {}
        if "signals" in tables:
            for row in src.execute("SELECT * FROM signals ORDER BY id"):
                try:
                    sig = convert_signal(row)
                except BAD_ROW as exc:
                    report.skipped.append(f"signal #{row['id']}: {exc}")
                    continue
                id_map[int(row["id"])] = (sig.signal_id, sig.direction.value)
                before = store.signal_count()
                store.insert_signal(sig, legacy_id=int(row["id"]))
                report.signals += store.signal_count() - before
        with session(store.path) as dst:
            if "alerts" in tables:
                for row in src.execute("SELECT * FROM alerts ORDER BY id"):
                    try:
                        alert = convert_alert(row, id_map)
                    except BAD_ROW as exc:  # (N1, R4-05)
                        report.skipped.append(f"alert #{row['id']}: {exc}")
                        continue
                    cur = dst.execute(
                        """INSERT OR IGNORE INTO alerts (alert_id, created_at, kind, symbol, direction, signal_id,
                           event_json, legacy_id) VALUES (?,?,?,?,?,?,?,?)""",
                        (
                            alert.alert_id,
                            _iso(alert.ts_event),
                            alert.kind,
                            alert.symbol,
                            alert.direction.value if alert.direction else None,
                            alert.signal_id,
                            alert.model_dump_json(),
                            int(row["id"]),
                        ),
                    )
                    report.alerts += cur.rowcount
            if "mention_counts" in tables:
                for row in src.execute("SELECT * FROM mention_counts ORDER BY id"):
                    try:  # one bad row is skipped, never the whole import (R5-03)
                        values = (_iso(_ts(row["created_at"])), str(row["ticker"]), int(row["count"]), int(row["id"]))
                    except BAD_ROW as exc:
                        report.skipped.append(f"mention #{row['id']}: {exc}")
                        continue
                    cur = dst.execute(
                        "INSERT OR IGNORE INTO mention_counts (created_at, ticker, count, legacy_id) VALUES (?,?,?,?)",
                        values,
                    )
                    report.mentions += cur.rowcount
            if "trigger_fired" in tables:
                for row in src.execute("SELECT * FROM trigger_fired"):
                    kind = str(row["kind"]).partition("_")[0]
                    try:
                        mapped = id_map.get(int(row["signal_id"]))
                        fired_at = _iso(_ts(row["fired_at"]))
                    except BAD_ROW as exc:
                        report.skipped.append(f"trigger {row['kind']}: {exc}")
                        continue
                    if mapped is None or kind not in ("stop", "target"):
                        report.skipped.append(f"trigger {row['kind']}: unknown signal")
                        continue
                    cur = dst.execute(
                        "INSERT OR IGNORE INTO trigger_fired (signal_id, kind, fired_at) VALUES (?,?,?)",
                        (mapped[0], kind.upper(), fired_at),
                    )
                    report.triggers += cur.rowcount
            if "raw_items" in tables:
                for row in src.execute(
                    "SELECT source, fetched_at, payload FROM raw_items WHERE source IN "
                    "('kraken_ticker', 'alpaca_snap') ORDER BY id"
                ):
                    try:
                        p = json.loads(row["payload"])
                        price = p.get("last") if row["source"] == "kraken_ticker" else p.get("price")
                        if not p.get("symbol") or not isinstance(price, int | float) or isinstance(price, bool):
                            continue
                        if not math.isfinite(price) or price <= 0:  # as the live collectors require (R5-04)
                            report.skipped.append(f"price {p.get('symbol')}: {price!r} is not a positive price")
                            continue
                    except (ValueError, AttributeError):
                        continue
                    try:
                        fetched = _ts(row["fetched_at"])
                    except BAD_ROW:
                        continue
                    # the price's own time (R4-01): a crypto ticker quotes live; an equity snapshot only with
                    # its trade time, else it is kept without one and never used to score or chart
                    if row["source"] == "kraken_ticker":
                        quoted: datetime | None = fetched
                    else:
                        traded = quote_time(p.get("t"))
                        quoted = min(traded, fetched) if traded is not None else None
                    cur = dst.execute(
                        """INSERT OR IGNORE INTO price_snapshots (symbol, ts, price, source, quoted_at)
                           VALUES (?,?,?,?,?)""",
                        (
                            str(p["symbol"]).upper(),
                            _iso(fetched),
                            float(price),
                            _PRICE_SOURCES[row["source"]],
                            _iso(quoted) if quoted is not None else None,
                        ),
                    )
                    report.prices += cur.rowcount
    finally:
        src.close()
    return report
