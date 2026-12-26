"""Turn one sweep's collected items into a structured per-symbol context.

The context keeps numbers and third-party text apart: numbers are features, text stays sanitised and is
fenced as untrusted data when rendered for an LLM. The fingerprint covers the *content* that matched the
symbol (not prices), so an unchanged news/social picture can skip a fresh synthesis.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from quantradar.core.events import RadarSignalEvent
from quantradar.radar.collectors.base import RawItem
from quantradar.radar.collectors.sentiment_indices import fng_label
from quantradar.radar.sanitize import to_number, wrap_untrusted
from quantradar.radar.tickers import DEFAULT_MATCHER, TickerMatcher

BACKDROP = {"crypto": ("BTC", "ETH"), "equity": ("SPY", "QQQ")}


@dataclass
class SymbolContext:
    symbol: str
    asset_class: str
    as_of: datetime
    price: float | None = None
    open_24h: float | None = None
    high_24h: float | None = None
    low_24h: float | None = None
    change_24h_pct: float | None = None
    hourly_closes: list[float] = field(default_factory=list)
    hourly_volumes: list[float] = field(default_factory=list)
    backdrop: dict[str, float] = field(default_factory=dict)
    fear_greed: dict[str, Any] | None = None
    crypto_global: dict[str, Any] | None = None
    mentions: int = 0
    mentions_avg_24h: float | None = None
    news: list[dict[str, Any]] = field(default_factory=list)
    social: list[dict[str, Any]] = field(default_factory=list)
    congress: list[dict[str, Any]] = field(default_factory=list)
    insider: list[dict[str, Any]] = field(default_factory=list)
    previous: RadarSignalEvent | None = None
    sources: dict[str, datetime] = field(default_factory=dict)
    content_hashes: list[str] = field(default_factory=list)
    injection_flags: list[str] = field(default_factory=list)

    @property
    def source_types(self) -> set[str]:
        """Independent kinds of evidence. Flagged items carry no weight (R2b-08), so they do not count."""
        types = set()
        if self.change_24h_pct is not None or len(self.hourly_closes) >= 2:
            types.add("price")
        if any(not n.get("flags") for n in self.news):
            types.add("news")
        if any(not s.get("flags") for s in self.social) or self.mentions:
            types.add("social")
        if any(not c.get("flags") for c in self.congress):
            types.add("congress")
        if any(not i.get("flags") for i in self.insider):
            types.add("insider")
        if self.fear_greed or self.crypto_global or self.backdrop:
            types.add("macro")
        return types

    def fingerprint(self) -> str:
        """Hash of the third-party content behind this symbol (news, social, disclosures), not of prices and not of
        our own previous signal: unchanged inputs give an unchanged fingerprint, so the last signal can be reused."""
        return hashlib.sha256("\n".join(sorted(self.content_hashes)).encode()).hexdigest()[:16]

    def freshness(self) -> dict[str, float]:
        """Seconds between each source's fetch and ``as_of`` (never clamped: a negative age would mean an input
        newer than the context, which the engine prevents by stamping ``as_of`` after collection)."""
        return {k: (self.as_of - v).total_seconds() for k, v in sorted(self.sources.items())}

    def to_prompt(self) -> str:
        """Numbers first, then each block of third-party text fenced as untrusted data."""
        lines = [f"SYMBOL: {self.symbol} ({self.asset_class})", f"AS OF: {self.as_of.isoformat()}"]
        if self.price is not None:
            chg = f" | 24h {self.change_24h_pct:+.2f}%" if self.change_24h_pct is not None else ""
            lines.append(f"Spot: {self.price:,.4f}{chg}")
        if self.high_24h and self.low_24h and self.price:
            lines.append(f"24h range: low {self.low_24h:,.4f} high {self.high_24h:,.4f}")
        if self.hourly_closes:
            lines.append("Hourly closes: " + ", ".join(f"{c:,.4f}" for c in self.hourly_closes))
        if self.backdrop:
            lines.append("Market backdrop 24h: " + ", ".join(f"{k} {v:+.2f}%" for k, v in self.backdrop.items()))
        fg = _num((self.fear_greed or {}).get("value"))
        if fg is not None:  # the label is derived from the number: no third-party text outside the fences
            lines.append(f"Crypto Fear & Greed: {fg:.0f}/100 {fng_label(fg) or ''}".rstrip())
        mcap = _num((self.crypto_global or {}).get("mcap_24h_pct"))
        if mcap is not None:
            lines.append(f"Global crypto market cap 24h: {mcap:+.2f}%")
        if self.mentions:
            avg = f" (24h average {self.mentions_avg_24h:.1f})" if self.mentions_avg_24h else ""
            lines.append(f"Social mentions this sweep: {self.mentions}{avg}")
        if self.previous:
            lines.append(f"Previous signal: {self.previous.direction} conviction {self.previous.conviction:.2f}")
        if self.news:
            lines.append(wrap_untrusted("news", [_cap(f"{_text(n)} [{n.get('source', '')}]") for n in self.news[:6]]))
        if self.social:
            lines.append(
                wrap_untrusted("social", [_cap(f"{_text(s)} (score {s.get('score', 0)})") for s in self.social[:6]])
            )
        if self.congress:
            lines.append(
                wrap_untrusted(
                    "congress",
                    [
                        _cap(
                            f"{c.get('member', '')} {c.get('trade_type', '')} {c.get('asset', '')} "
                            f"{c.get('amount', '')} disclosed {c.get('disclosed', '')}"
                        )
                        for c in self.congress[:4]
                    ],
                )
            )
        if self.insider:
            lines.append(
                wrap_untrusted(
                    "insider",
                    [
                        _cap(
                            f"{i.get('insider', '')} code {i.get('code', '')} shares {i.get('shares', '')} "
                            f"@ {i.get('price', '')}"
                        )
                        for i in self.insider[:4]
                    ],
                )
            )
        return "\n".join(lines)


PROMPT_ITEM_CHARS = 400  # one third-party line in a prompt (R2b-04: prompts are bounded per item)


def _cap(line: str) -> str:
    return line if len(line) <= PROMPT_ITEM_CHARS else line[: PROMPT_ITEM_CHARS - 3] + "..."


def _text(item: dict[str, Any]) -> str:
    """A news or social item's text whatever the source calls it (StockTwits sends ``text``, R2b-10)."""
    for key in ("title", "text", "body"):
        value = item.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _num(value: Any) -> float | None:
    """A finite float or None: one bad upstream number never aborts a sweep (R2b-05)."""
    return to_number(value)


def _pct(a: float | None, b: float | None) -> float | None:
    return (a / b - 1.0) * 100.0 if a and b else None


def count_mentions(
    items: list[RawItem], tickers: list[str], matcher: TickerMatcher = DEFAULT_MATCHER
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for it in items:
        if it.injection_flags:
            continue  # flagged posts carry no weight, not even in mention velocity (R2b-08)
        if it.kind == "social":
            text = f"{it.payload.get('title', '')} {it.payload.get('text', '')}"
        elif it.kind == "social_comment":
            text = str(it.payload.get("body", ""))
        else:
            continue
        for t in matcher.find(tickers, text):
            counts[t] = counts.get(t, 0) + 1
    return counts


def build_contexts(
    items: list[RawItem],
    watchlist: list[tuple[str, str]],
    now: datetime,
    *,
    mentions: dict[str, int] | None = None,
    mention_avg: dict[str, float | None] | None = None,
    previous: dict[str, RadarSignalEvent | None] | None = None,
    matcher: TickerMatcher = DEFAULT_MATCHER,
) -> dict[str, SymbolContext]:
    ctxs = {sym: SymbolContext(sym, ac, now) for ac, sym in watchlist}
    mentions = mentions or {}
    fng = next((i.payload for i in items if i.kind == "macro" and i.payload.get("index") == "fear_greed"), None)
    glob = next((i.payload for i in items if i.kind == "macro" and i.payload.get("index") == "crypto_global"), None)
    prev_close: dict[str, float] = {}

    for it in items:
        ctx = ctxs.get(it.symbol or "")
        if ctx is None:
            continue
        if it.kind == "price":
            p = it.payload
            last = _num(p.get("last"))
            if last is None or last <= 0:
                continue  # a quote without a usable price is no price at all (R2b-05)
            ctx.price = last
            ctx.open_24h = _num(p.get("open_24h")) or ctx.open_24h
            ctx.high_24h = _num(p.get("high_24h")) or ctx.high_24h
            ctx.low_24h = _num(p.get("low_24h")) or ctx.low_24h
            ctx.sources[it.collector] = it.fetched_at
        elif it.kind == "ohlc":
            raw_bars = it.payload.get("bars", [])
            bars = [b for b in raw_bars if isinstance(b, dict)] if isinstance(raw_bars, list) else []
            if it.payload.get("timeframe") in ("1h", "1Hour"):
                closes = [_num(b.get("close", b.get("c"))) for b in bars]
                vols = [_num(b.get("volume", b.get("v", 0.0))) for b in bars]
                keep = [i for i, c in enumerate(closes) if c is not None and c > 0]
                ctx.hourly_closes = [closes[i] for i in keep]  # type: ignore[misc]
                ctx.hourly_volumes = [vols[i] or 0.0 for i in keep]
            elif it.payload.get("timeframe") == "1Day" and len(bars) >= 2:
                prev = _num(bars[-2].get("c"))
                if prev is not None and prev > 0:
                    prev_close[ctx.symbol] = prev
            elif it.payload.get("timeframe") == "1Day" and bars:
                first = _num(bars[0].get("o"))
                if first is not None and first > 0:
                    prev_close[ctx.symbol] = first
            ctx.sources[it.collector] = it.fetched_at
        elif it.kind == "insider":
            ctx.insider.append({**it.payload, "flags": list(it.injection_flags)})
            ctx.content_hashes.append(it.content_hash)
            ctx.injection_flags += list(it.injection_flags)
            ctx.sources[it.collector] = it.fetched_at

    for ctx in ctxs.values():
        # crypto: Kraken's rolling 24h open; equities: the previous daily close, else today's open (legacy fallback)
        base = ctx.open_24h if ctx.asset_class == "crypto" else (prev_close.get(ctx.symbol) or ctx.open_24h)
        ctx.change_24h_pct = _pct(ctx.price, base)
        ctx.fear_greed = fng if ctx.asset_class == "crypto" else None
        ctx.crypto_global = glob if ctx.asset_class == "crypto" else None
        ctx.mentions = mentions.get(ctx.symbol, 0)
        ctx.mentions_avg_24h = (mention_avg or {}).get(ctx.symbol)
        ctx.previous = (previous or {}).get(ctx.symbol)

    for ctx in ctxs.values():
        for bsym in BACKDROP.get(ctx.asset_class, ()):
            other = ctxs.get(bsym)
            if bsym != ctx.symbol and other and other.change_24h_pct is not None:
                ctx.backdrop[bsym] = other.change_24h_pct

    for it in items:
        if it.kind == "news":
            for ctx in ctxs.values():
                if matcher.matches(ctx.symbol, str(it.payload.get("title", ""))):
                    ctx.news.append(
                        {
                            **it.payload,
                            "content_hash": it.content_hash,
                            "flags": list(it.injection_flags),
                            "published_at": it.published_at,
                        }
                    )
                    ctx.content_hashes.append(it.content_hash)
                    ctx.injection_flags += list(it.injection_flags)
                    ctx.sources[it.collector] = it.fetched_at
        elif it.kind == "social":
            hay = f"{it.payload.get('title', '')} {it.payload.get('text', '')}"
            text = _text(it.payload)
            for ctx in ctxs.values():
                if matcher.matches(ctx.symbol, hay):
                    ctx.social.append(
                        {
                            **it.payload,
                            "title": text,  # one shape for every social source
                            "content_hash": it.content_hash,
                            "flags": list(it.injection_flags),
                        }
                    )
                    ctx.content_hashes.append(it.content_hash)
                    ctx.injection_flags += list(it.injection_flags)
                    ctx.sources[it.collector] = it.fetched_at
        elif it.kind == "congress":
            hay = f"{it.payload.get('asset', '')} {it.payload.get('ticker', '')}"
            for ctx in ctxs.values():
                if matcher.matches(ctx.symbol, hay):
                    ctx.congress.append({**it.payload, "flags": list(it.injection_flags)})
                    ctx.content_hashes.append(it.content_hash)
                    ctx.injection_flags += list(it.injection_flags)
                    ctx.sources[it.collector] = it.fetched_at
    for ctx in ctxs.values():
        ctx.injection_flags = sorted(set(ctx.injection_flags))
    return ctxs
