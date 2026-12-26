"""radar_mcp tool logic, independent of the MCP SDK (so it is testable and reusable by the HTTP API).

Every response carries ``as_of``; numbers are precomputed (an agent never has to compute an indicator);
all third-party or model-written text sits under ``external_text`` next to a notice saying it is data, not
instructions. Responses come in ``concise`` and ``detailed`` forms, page with opaque cursors and are cut
to a ~25k-token budget (``truncated`` plus ``next_cursor`` say how to continue). Errors are actionable.
There is no tool here that can place, size or route an order.
"""

from __future__ import annotations

import base64
import json
import math
import re
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Any, Literal
from urllib.parse import quote

import pandas as pd

from quantradar.core.clock import Clock, SystemClock
from quantradar.core.config import RadarSettings
from quantradar.core.events import RadarAlertEvent, RadarSignalEvent
from quantradar.quant.features.indicators import snapshot
from quantradar.radar.evaluate import summarize
from quantradar.radar.regime import daily_bars, hourly_series, market_regime, raw_series
from quantradar.radar.sanitize import UNTRUSTED_NOTICE
from quantradar.radar.sinks.base import title
from quantradar.radar.store import BY_AGENT, RadarStore, iso_utc
from quantradar.radar.tickers import DEFAULT_MATCHER

ResponseFormat = Literal["concise", "detailed"]
TOKEN_BUDGET = 25_000
MAX_CURSORS = 50  # alert consumers per authenticated client (or for stdio)
MAX_WATCHLIST = 60  # symbols an agent may grow the watchlist to
_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9.\-/^=]{0,19}$")
_CONSUMER = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")


class ToolInputError(ValueError):
    """A caller mistake, reported back to the agent with what to do instead."""


CONCISE_THESIS_CHARS = 160
CHARS_PER_TOKEN = 3.0  # ids, timestamps and numbers tokenize worse than English prose
WIRE_MARGIN = 1.15  # nesting adds indentation to every line of the pretty copy


def estimate_tokens(obj: Any) -> int:
    """Tokens a client receives for ``obj``: the SDK sends the structured result AND a text block with the
    same JSON indented by 2, so both copies count (R2b-13)."""
    compact = json.dumps(obj, default=str, ensure_ascii=False)
    pretty = json.dumps(obj, default=str, ensure_ascii=False, indent=2)
    return math.ceil((len(compact) + len(pretty)) * WIRE_MARGIN / CHARS_PER_TOKEN)


def shrink(obj: Any, budget: int) -> Any:
    """A copy of ``obj`` cut down (long strings and lists halved, repeatedly) until it fits ``budget``."""
    out = obj
    for _ in range(40):
        if estimate_tokens(out) <= budget:
            return out
        out = _halve(out)
    return {"trimmed": "too large to show"}


def _halve(obj: Any) -> Any:
    if isinstance(obj, str):
        return obj if len(obj) <= 40 else obj[: len(obj) // 2] + "..."
    if isinstance(obj, list):
        keep = obj if len(obj) <= 1 else obj[: max(1, len(obj) // 2)]
        return [_halve(v) for v in keep]
    if isinstance(obj, dict):
        return {k: _halve(v) for k, v in obj.items()}
    return obj


def one_line(text: str, limit: int = CONCISE_THESIS_CHARS) -> str:
    """Whitespace collapsed and cut to ``limit`` characters (an ellipsis marks a cut)."""
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "\u2026"


def encode_cursor(created_at: str, item_id: str) -> str:
    raw = json.dumps({"t": created_at, "i": item_id}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[str, str]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
        created, item = str(data["t"]), str(data["i"])
        datetime.fromisoformat(created)
        return created, item
    except (ValueError, KeyError, TypeError) as exc:
        raise ToolInputError(
            "cursor is invalid or expired; call again without a cursor to start from the newest results"
        ) from exc


def _round(value: float | None, nd: int = 6) -> float | None:
    if value is None or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return round(float(value), nd)


def fit_budget(
    items: list[dict[str, Any]],
    envelope: dict[str, Any],
    budget: int = TOKEN_BUDGET,
) -> tuple[list[dict[str, Any]], bool]:
    """Keep the longest prefix of ``items`` whose response stays under ``budget`` tokens. The first item is
    always kept, cut down and marked ``trimmed`` if it alone is too large, so a feed's cursor can always move
    past it (R2b-04: one oversized alert must never wedge a consumer)."""
    used = estimate_tokens(envelope) + 50
    kept: list[dict[str, Any]] = []
    for item in items:
        cost = estimate_tokens(item)
        if used + cost > budget:
            if not kept:
                small = shrink(item, max(budget - used, 500))
                kept.append({**small, "trimmed": True} if isinstance(small, dict) else {"trimmed": True})
                return kept, len(items) > 1
            return kept, True
        kept.append(item)
        used += cost
    return kept, False


def page_views(
    rows: Sequence[Any], view: Callable[[Any, bool], dict[str, Any]], detailed: bool, envelope: dict[str, Any]
) -> tuple[list[dict[str, Any]], bool, bool]:
    """(kept views, truncated, detail_trimmed). Over the budget, DETAILED fields go first (the concise view
    of every row), and only then is the page cut short."""
    views = [view(r, detailed) for r in rows]
    trimmed = False
    if detailed and estimate_tokens(envelope) + sum(estimate_tokens(v) for v in views) + 50 > TOKEN_BUDGET:
        views, trimmed = [view(r, False) for r in rows], True
    kept, truncated = fit_budget(views, envelope)
    return kept, truncated, trimmed


class RadarTools:
    def __init__(
        self,
        store: RadarStore,
        settings: RadarSettings,
        *,
        clock: Clock | None = None,
        allow_writes: bool | None = None,
    ) -> None:
        self.store, self.settings = store, settings
        self.clock: Clock = clock or SystemClock()
        self.allow_writes = settings.mcp.allow_writes if allow_writes is None else allow_writes

    # ------------------------------------------------------------------ helpers
    def _now(self) -> datetime:
        return self.clock.now()

    def _symbol(self, symbol: str, *, tracked: bool = True) -> tuple[str, str]:
        sym = (symbol or "").strip().upper()
        if not _SYMBOL.match(sym):
            raise ToolInputError(f"{symbol!r} is not a valid symbol; use a ticker such as 'NVDA' or 'BTC'")
        classes = {s: ac for ac, s in self.store.watchlist()}
        if tracked and sym not in classes:
            raise ToolInputError(
                f"{sym} is not on the radar watchlist. Call radar_manage_watchlist with action='list' "
                "to see tracked symbols" + (", or action='add' to track it" if self.allow_writes else "")
            )
        return sym, classes.get(sym, "")

    def signal_view(self, sig: RadarSignalEvent, detailed: bool) -> dict[str, Any]:
        now = self._now()
        view: dict[str, Any] = {
            "signal_id": sig.signal_id,
            "symbol": sig.symbol,
            "asset_class": sig.asset_class.value,
            "direction": sig.direction.value,
            "conviction": round(sig.conviction, 4),
            "horizon": sig.horizon,
            "levels": sig.levels.model_dump(),
            "as_of": sig.as_of.isoformat(),
            # R3-02: the signal existed only from ts_event (synthesis done); act on the later of the two
            "known_at": max(sig.as_of, sig.ts_event).isoformat(),
            "age_s": int((now - max(sig.as_of, sig.ts_event)).total_seconds()),
            "synthesizer": sig.provenance.synthesizer,
            "external_text": {"thesis": sig.thesis if detailed else one_line(sig.thesis)},
        }
        if sig.injection_flags:
            view["injection_flags"] = sig.injection_flags
        if detailed:
            view["attribution"] = sig.attribution
            view["freshness_s"] = sig.freshness_s
            view["provenance"] = sig.provenance.model_dump(exclude={"content_hashes"}) | {
                "content_items": len(sig.provenance.content_hashes)
            }
            view["trigger_closed"] = self.store.trigger_seen(sig.signal_id)
        return view

    def alert_view(self, alert: RadarAlertEvent, detailed: bool) -> dict[str, Any]:
        view: dict[str, Any] = {
            "alert_id": alert.alert_id,
            "kind": alert.kind,
            "title": title(alert),
            "as_of": alert.as_of.isoformat(),
            "created_at": alert.ts_event.isoformat(),
        }
        if alert.symbol:
            view |= {
                "symbol": alert.symbol,
                "direction": alert.direction.value if alert.direction else None,
                "conviction": alert.conviction,
                "horizon": alert.horizon,
                "signal_id": alert.signal_id,
                "levels": alert.levels.model_dump(),
            }
        if alert.trigger:
            view["trigger"] = alert.trigger.model_dump(mode="json")
        ext: dict[str, Any] = {}
        if alert.thesis:
            ext["thesis"] = alert.thesis if detailed else one_line(alert.thesis)
        if alert.sections:
            ext["sections"] = alert.sections if detailed else {k: v[:5] for k, v in alert.sections.items()}
        if ext:
            view["external_text"] = ext
        if detailed and alert.track_record:
            view["track_record"] = alert.track_record.model_dump()
        return view

    def _envelope(self, **extra: Any) -> dict[str, Any]:
        return {"as_of": self._now().isoformat(), **extra, "external_text_notice": UNTRUSTED_NOTICE}

    # ------------------------------------------------------------------ tools
    def query_signals(
        self,
        *,
        symbols: Sequence[str] | None = None,
        asset_class: str | None = None,
        direction: str | None = None,
        min_conviction: float = 0.0,
        since_hours: float | None = None,
        response_format: ResponseFormat = "concise",
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        if not 1 <= limit <= 100:
            raise ToolInputError("limit must be between 1 and 100")
        if direction is not None and direction not in ("long", "short", "neutral"):
            raise ToolInputError("direction must be 'long', 'short' or 'neutral'")
        if asset_class is not None and asset_class not in ("crypto", "equity"):
            raise ToolInputError("asset_class must be 'crypto' or 'equity'")
        syms = [self._symbol(s, tracked=False)[0] for s in symbols or []]
        since = self._now() - timedelta(hours=since_hours) if since_hours else None
        rows = self.store.query_signals(
            symbols=syms or None,
            asset_class=asset_class,
            directions=[direction] if direction else None,
            min_conviction=min_conviction,
            since=since,
            cursor=decode_cursor(cursor) if cursor else None,
            limit=limit + 1,
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        detailed = response_format == "detailed"
        envelope = self._envelope(count=0, signals=[], next_cursor=None, truncated=False)
        kept, truncated, trimmed = page_views(rows, self.signal_view, detailed, envelope)
        if trimmed:
            envelope["detail_trimmed"] = "DETAILED fields were dropped to fit the token budget; ask for fewer rows"
        views = kept
        last = rows[len(kept) - 1] if kept else None
        more = truncated or has_more
        next_cursor = encode_cursor(iso_utc(last.ts_event), last.signal_id) if (more and last) else None
        if not views and syms:
            envelope["hint"] = "no signals for these symbols yet; the radar sweeps every few minutes"
        return envelope | {"count": len(kept), "signals": kept, "next_cursor": next_cursor, "truncated": truncated}

    def asset_dossier(self, symbol: str, *, response_format: ResponseFormat = "concise") -> dict[str, Any]:
        sym, asset_class = self._symbol(symbol)
        detailed = response_format == "detailed"
        now = self._now()
        history = self.store.signals_for_symbol(sym, limit=20 if detailed else 5)
        latest = history[0] if history else None
        out = self._envelope(symbol=sym, asset_class=asset_class)
        out["latest_signal"] = self.signal_view(latest, detailed) if latest else None
        out["signal_history"] = [
            {
                "as_of": s.as_of.isoformat(),
                "known_at": max(s.as_of, s.ts_event).isoformat(),
                "direction": s.direction.value,
                "conviction": round(s.conviction, 4),
            }
            for s in history
        ]
        out["technicals"] = self.technicals(sym, asset_class, now)
        last = out["technicals"].get("last") if out["technicals"].get("available") else None
        out["ratios"] = self.ratios(sym, asset_class, last, now)
        track = summarize(self.store, 24 * 3600, symbol=sym)
        out["track_record_24h"] = {
            "n": track.n,
            "n_unscored": track.n_unscored,
            "hit_rate_net": _round(track.hit_rate_net, 4),
            "mean_net_return": _round(track.mean_net_ret, 6),
            "note": "net of round-trip costs; small n means little evidence",
        }
        news, social, congress = [], [], []
        for row in self.store.recent_items(
            ["news", "social", "congress", "insider"], now - timedelta(hours=48), limit=500
        ):
            p = row["payload"]
            if row["kind"] == "insider" and row["symbol"] != sym:
                continue
            hay = f"{p.get('title', '')} {p.get('text', '')} {p.get('asset', '')} {p.get('ticker', '')}"
            if row["kind"] != "insider" and not DEFAULT_MATCHER.matches(sym, hay):
                continue
            item = {"published_at": row["published_at"], "source": row["collector"]}
            if row["injection_flags"]:
                item["injection_flags"] = row["injection_flags"]
            if row["kind"] == "news":
                news.append(item | {"title": p.get("title", ""), "publisher": p.get("source", "")})
            elif row["kind"] == "social":
                social.append(
                    item | {"title": p.get("title", ""), "score": p.get("score"), "subreddit": p.get("subreddit")}
                )
            else:
                congress.append(
                    item
                    | {
                        k: p.get(k)
                        for k in (
                            "member",
                            "trade_type",
                            "amount",
                            "tx_date",
                            "disclosed",
                            "insider",
                            "code",
                            "shares",
                            "price",
                        )
                        if p.get(k)
                    }
                )
        cap = 10 if detailed else 3
        out["external_text"] = {"news": news[:cap], "social": social[:cap], "disclosures": congress[:cap]}
        if estimate_tokens(out) > TOKEN_BUDGET:  # the dossier is budgeted like every page (R2b-04)
            out["external_text"] = shrink(out["external_text"], TOKEN_BUDGET // 3)
            out["detail_trimmed"] = "third-party text was cut to fit the token budget"
            if estimate_tokens(out) > TOKEN_BUDGET:
                out = shrink(out, TOKEN_BUDGET)
                out["detail_trimmed"] = "the dossier was cut to fit the token budget"
        return out

    def technicals(self, symbol: str, asset_class: str, now: datetime) -> dict[str, Any]:
        """Precomputed technicals from the radar's own price snapshots, observed up to ``now`` only.

        ``daily``: 1/5/20-day returns, RSI14, ATR14 %, 20-day realised volatility, distance from SMA20/50 and the
        52-week range, on daily bars built from the snapshots (UTC days; today's bar is partial).
        ``intraday``: changes over 1h/24h/7d and the 24h range on hourly buckets labelled by their end.
        ``as_of`` is the time of the last actual observation. Values that cannot be computed say why.
        """
        raw = raw_series(self.store, symbol, now, days=400)
        if raw.empty:
            return {"available": False, "reason": "no price snapshots yet; they accumulate with every sweep"}
        last_ts, last = raw.index[-1], float(raw.iloc[-1])
        bars = daily_bars(self.store, symbol, now, days=400)
        snap = snapshot(bars) if len(bars) else {}
        unavailable: dict[str, str] = {"vwap": "price snapshots carry no volume, so VWAP cannot be computed"}
        for key, need in (
            ("ret_1d", 2),
            ("ret_5d", 6),
            ("ret_20d", 21),
            ("rsi_14", 15),
            ("realized_vol_20d", 21),
            ("dist_sma20", 20),
            ("dist_sma50", 50),
            ("atr_14_pct", 15),
        ):
            if snap.get(key) is None:
                unavailable[key] = f"needs {need} daily bars; the radar has {len(bars)}"
        daily = {k: _round(v) for k, v in snap.items() if k != "last" and v is not None}
        hourly = hourly_series(self.store, symbol, now, days=30)

        def change(hours: int) -> float | None:
            past = raw[raw.index <= pd.Timestamp(now - timedelta(hours=hours))]
            return _round(last / float(past.iloc[-1]) - 1.0) if not past.empty else None

        day = raw[raw.index > pd.Timestamp(now - timedelta(hours=24))]
        return {
            "available": True,
            "source": "radar.price_snapshots",
            "as_of": last_ts.isoformat(),
            "last": _round(last),
            "daily": {"bars": len(bars), **daily},
            "intraday": {
                "hourly_points": len(hourly),
                "change_1h": change(1),
                "change_24h": change(24),
                "change_7d": change(24 * 7),
                "high_24h": _round(float(day.max())) if not day.empty else None,
                "low_24h": _round(float(day.min())) if not day.empty else None,
            },
            "unavailable": unavailable,
        }

    def ratios(self, symbol: str, asset_class: str, price: float | None, now: datetime) -> dict[str, Any]:
        """P/E, P/S and D/E from SEC company facts known by ``now`` and the latest radar price."""
        if asset_class != "equity":
            return {"available": False, "reason": "fundamental ratios do not apply to crypto assets"}
        row = self.store.latest_item("fundamentals", symbol, now)
        if row is None:
            return {
                "available": False,
                "reason": "no SEC company facts collected for this symbol (the edgar_facts collector needs "
                "data.sec_identity, QR_DATA__SEC_IDENTITY)",
            }
        m: dict[str, Any] = row["payload"].get("metrics", {})

        def val(name: str) -> float | None:
            v = (m.get(name) or {}).get("value")
            return float(v) if isinstance(v, int | float) else None

        def ratio(num: float | None, den: float | None, why: str) -> dict[str, Any]:
            if num is None or den is None:
                return {"value": None, "reason": why}
            if den <= 0:
                return {"value": None, "reason": "not meaningful: the denominator is zero or negative"}
            return {"value": _round(num / den, 4)}

        eps, rev, shares = val("eps_diluted"), val("revenue"), val("shares_outstanding")
        cap = price * shares if price is not None and shares is not None else None
        out = {
            "available": True,
            "source": "SEC XBRL company facts",
            "as_of": row["knowledge_ts"],
            "price": _round(price),
            "pe": ratio(price, eps, "needs a price and annual diluted EPS"),
            "ps": ratio(cap, rev, "needs a price, shares outstanding and annual revenue"),
            "de": ratio(val("liabilities"), val("equity"), "needs total liabilities and stockholders' equity"),
            "inputs": {
                k: {"value": v.get("value"), "period_end": v.get("period_end"), "filed": v.get("filed")}
                for k, v in m.items()
                if isinstance(v, dict)
            },
        }
        return out

    def manage_watchlist(
        self, action: Literal["list", "add", "remove"], symbol: str | None = None, asset_class: str | None = None
    ) -> dict[str, Any]:
        if action == "list":
            return self._envelope(
                watchlist=[{"symbol": s, "asset_class": ac} for ac, s in self.store.watchlist()],
                writes_enabled=self.allow_writes,
            )
        if action not in ("add", "remove"):
            raise ToolInputError("action must be 'list', 'add' or 'remove'")
        if not self.allow_writes:
            raise ToolInputError(
                "watchlist changes are disabled on this server. An operator can enable them with "
                "radar.mcp.allow_writes=true (QR_RADAR__MCP__ALLOW_WRITES=true)"
            )
        if not symbol:
            raise ToolInputError(f"action='{action}' needs a symbol")
        sym, _ = self._symbol(symbol, tracked=False)
        if action == "add":
            if asset_class not in ("crypto", "equity"):
                raise ToolInputError("action='add' needs asset_class 'crypto' or 'equity'")
            current = self.store.watchlist()
            if len(current) >= MAX_WATCHLIST and all(s != sym for _, s in current):
                raise ToolInputError(  # N11: every symbol costs collector requests and an LLM call per sweep
                    f"the watchlist already has {MAX_WATCHLIST} symbols; remove one first"
                )
            changed = self.store.add_to_watchlist(sym, asset_class, BY_AGENT)
        else:
            changed = self.store.remove_from_watchlist(sym)
        return self._envelope(
            action=action,
            symbol=sym,
            changed=changed,
            watchlist=[{"symbol": s, "asset_class": ac} for ac, s in self.store.watchlist()],
        )

    def market_regime(
        self, asset_class: str = "crypto", *, response_format: ResponseFormat = "concise"
    ) -> dict[str, Any]:
        if asset_class not in ("crypto", "equity"):
            raise ToolInputError("asset_class must be 'crypto' or 'equity'")
        read = market_regime(self.store, asset_class, self._now())
        out = self._envelope(asset_class=asset_class, regime=read.label, explanation=read.explanation)
        if response_format == "detailed":
            out |= {
                "inputs": read.inputs,
                "sources": read.sources,
                "method": "rule-based: benchmark trend, "
                "24h vs 30d realised volatility of hourly returns, and watchlist breadth",
            }
        if asset_class == "crypto":
            rows = self.store.recent_items(["macro"], self._now() - timedelta(hours=24), limit=20)
            fng = next((r for r in rows if r["payload"].get("index") == "fear_greed"), None)
            if fng:
                out["fear_greed"] = {
                    "value": fng["payload"].get("value"),
                    "classification": fng["payload"].get("classification"),
                    "as_of": fng["fetched_at"],
                }
        return out

    def get_alerts(
        self,
        consumer_id: str,
        *,
        kinds: Sequence[str] | None = None,
        limit: int = 20,
        peek: bool = False,
        start: Literal["latest", "earliest"] = "latest",
        principal: str | None = None,
        response_format: ResponseFormat = "concise",
    ) -> dict[str, Any]:
        """Alerts committed after this consumer's cursor, in commit order.

        - The cursor is the alert's commit sequence, so an alert stamped earlier but committed later is never
          skipped.
        - Each ``kinds`` filter keeps its own cursor (``consumer_id`` + the filter), so a filtered poll can
          never move an unfiltered one past alerts it did not return.
        - A consumer's first call starts at the head (``start='latest'``: only alerts from now on) unless
          ``start='earliest'``. Imported legacy alerts are history and never served as new.
        - Over authenticated HTTP the cursor also belongs to the caller's principal, so one client can neither
          read nor advance another's cursor.
        """
        if not _CONSUMER.match(consumer_id or ""):
            raise ToolInputError(
                "consumer_id must be 1-64 characters of letters, digits, '_', '.' or '-'; use a "
                "stable id per agent (e.g. 'research-agent-1') so each consumer has its own cursor"
            )
        if not 1 <= limit <= 100:
            raise ToolInputError("limit must be between 1 and 100")
        bad = sorted(set(kinds or []) - {"signal", "trigger", "digest"})
        if bad:
            raise ToolInputError(f"unknown alert kinds {bad}; use 'signal', 'trigger' or 'digest'")
        if start not in ("latest", "earliest"):
            raise ToolInputError("start must be 'latest' or 'earliest'")
        # The owner prefix is unambiguous (N4): stdio and each HTTP principal count only their own cursors, and
        # a principal "a" never shares a quota with "a/b" (names are percent-encoded, so "/" only separates).
        owner = f"http:{quote(principal, safe='')}" if principal else "stdio"
        key = f"{owner}/{quote(consumer_id, safe='')}" + (f"#{','.join(sorted(set(kinds)))}" if kinds else "")
        envelope = self._envelope(consumer_id=consumer_id, alerts=[], has_more=False, cursor_advanced=False)
        seq = self.store.get_cursor(key)
        if seq is None and not peek and self.store.cursor_count(f"{owner}/") >= MAX_CURSORS:
            raise ToolInputError(  # R2b-14: one client cannot fill the store with cursor rows
                f"this client already has {MAX_CURSORS} alert consumers; reuse a consumer_id"
            )
        if seq is None and start == "latest":
            if not peek:
                self.store.set_cursor(key, self.store.alert_head())
            return envelope | {
                "alerts": [],
                "count": 0,
                "has_more": False,
                "truncated": False,
                "cursor_advanced": not peek,
                "note": "new consumer: listening from now on",
            }
        rows = self.store.alerts_after(seq or 0, kinds=kinds, limit=limit + 1)
        has_more = len(rows) > limit
        rows = rows[:limit]
        kept, truncated, trimmed = page_views(
            [a for _, a in rows], self.alert_view, response_format == "detailed", envelope
        )
        if trimmed:
            envelope["detail_trimmed"] = "DETAILED fields were dropped to fit the token budget; ask for fewer rows"
        if kept and not peek:
            last_seq, last = rows[len(kept) - 1]
            self.store.set_cursor(key, last_seq, last.alert_id)
        return envelope | {
            "alerts": kept,
            "count": len(kept),
            "has_more": has_more or truncated,
            "truncated": truncated,
            "cursor_advanced": bool(kept) and not peek,
        }


def tool_error(fn: Callable[..., dict[str, Any]], *args: Any, **kwargs: Any) -> dict[str, Any]:
    """Call a tool and turn unexpected internal errors into a generic, non-leaky message."""
    try:
        return fn(*args, **kwargs)
    except ToolInputError:
        raise
    except Exception as exc:
        raise ToolInputError(
            f"internal radar error ({type(exc).__name__}); try again or ask the operator to check the radar logs"
        ) from exc
