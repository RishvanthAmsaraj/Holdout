"""Deterministic offline HTTP for the radar: every collector endpoint answered from a bundled scenario.

``offline_transport()`` returns an ``httpx.MockTransport`` (usable by sync and async clients) that renders
each API's real wire format from ``fixtures/scenario.json`` with timestamps relative to ``now``. Unknown
URLs get a 404, so an offline run can never fall through to the network.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from importlib import resources
from typing import Any
from xml.sax.saxutils import escape

import httpx

from quantradar.core.clock import utcnow
from quantradar.radar.collectors.stooq import STOOQ_TZ

OFFLINE_CREDENTIALS = {
    "alpaca_api_key": "offline-fixture",
    "alpaca_secret_key": "offline-fixture",
    "sec_identity": "Holdout offline fixture offline@example.invalid",
}


def load_scenario() -> dict[str, Any]:
    text = resources.files("quantradar.radar").joinpath("fixtures/scenario.json").read_text(encoding="utf-8")
    data: dict[str, Any] = json.loads(text)
    return data


def _num(value: float) -> str:
    return f"{value:.8f}".rstrip("0").rstrip(".")


def _iso_z(ts: datetime) -> str:
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class OfflineHandler:
    """Renders the scenario as a market snapshot taken at the first request (the anchor): later requests see
    the same items with the same timestamps, the way a real feed repeats unchanged content."""

    def __init__(self, scenario: dict[str, Any] | None = None, now: Callable[[], datetime] = utcnow) -> None:
        self.s = scenario or load_scenario()
        self.clock = now
        self.anchor: datetime | None = None
        self.requests: list[str] = []
        self._pairs = {v["pair"]: k for k, v in self.s["crypto"].items()}

    def now(self) -> datetime:
        if self.anchor is None:
            self.anchor = self.clock()
        return self.anchor

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        url, host, path, q = request.url, request.url.host, request.url.path, request.url.params
        try:
            if host == "api.kraken.com":
                return self._kraken(path, q)
            if host == "data.alpaca.markets":
                return self._alpaca(request, path, q)
            if host == "api.alternative.me":
                return self._json(self._fng())
            if host == "api.coingecko.com" and path == "/api/v3/global":
                g = self.s["global"]
                return self._json(
                    {
                        "data": {
                            "total_market_cap": {"usd": g["mcap_usd"]},
                            "market_cap_percentage": {"btc": g["btc_dominance"]},
                            "market_cap_change_percentage_24h_usd": g["mcap_24h_pct"],
                            "updated_at": int(self.now().timestamp()),
                        }
                    }
                )
            if host == "gamma-api.polymarket.com" and path == "/events":
                return self._json(
                    [{"id": str(i), "slug": f"fixture-{i}", **e} for i, e in enumerate(self.s["polymarket"])]
                )
            if host == "news.google.com" and path == "/rss/search":
                return self._gnews(q.get("q", ""))
            if host == "arctic-shift.photon-reddit.com":
                return self._arctic(path, q.get("subreddit", ""))
            if host == "congressinfor-production.up.railway.app":
                return self._json(self._congress())
            if host == "stooq.com" and path == "/q/l/":
                return self._stooq(q.get("s", ""))
            if host == "www.sec.gov" and path == "/files/company_tickers.json":
                facts = self.s.get("sec_facts", {})
                return self._json(
                    {str(i): {"cik_str": v["cik"], "ticker": k, "title": k} for i, (k, v) in enumerate(facts.items())}
                )
            if host == "data.sec.gov" and path.startswith("/api/xbrl/companyfacts/CIK"):
                cik = int(path.rsplit("CIK", 1)[1].removesuffix(".json"))
                for sym, v in self.s.get("sec_facts", {}).items():
                    if v["cik"] == cik:
                        return self._json({"cik": cik, "entityName": sym, "facts": v["facts"]})
                return httpx.Response(404, text="offline: no company facts for that CIK")
            if str(url).split("?")[0] in self.s.get("rss", {}):
                return self._rss(str(url).split("?")[0])
        except KeyError as exc:
            return httpx.Response(404, text=f"offline fixture has no data for {exc}")
        return httpx.Response(404, text=f"offline: no fixture for {url}")

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _json(body: Any, status: int = 200) -> httpx.Response:
        return httpx.Response(status, json=body)

    def _ago(self, minutes: float) -> datetime:
        return self.now() - timedelta(minutes=minutes)

    def _quoted(self) -> datetime:
        """An equity quote's own time. The scenario's market is trading: its last trade was two minutes before
        the request (on the live clock), while the price stays the snapshot's. A quote stamped at the anchor
        would read as a stale close to the evaluator and the trigger watcher (R4-01)."""
        return self.clock() - timedelta(minutes=2)

    def _kraken(self, path: str, q: Any) -> httpx.Response:
        if path == "/0/public/AssetPairs":
            return self._json(
                {"error": [], "result": {p: {"altname": p, "base": s, "quote": "ZUSD"} for p, s in self._pairs.items()}}
            )
        pair = q.get("pair", "")
        sym = self._pairs.get(pair)
        if sym is None:
            return self._json({"error": [f"EQuery:Unknown asset pair {pair}"]})
        c = self.s["crypto"][sym]
        if path == "/0/public/Ticker":
            last = _num(c["last"])
            return self._json(
                {
                    "error": [],
                    "result": {
                        pair: {
                            "a": [_num(c["last"] * 1.0001), "1", "1.000"],
                            "b": [last, "1", "1.000"],
                            "c": [last, "0.01000000"],
                            "v": [_num(c["volume_24h"] / 2), _num(c["volume_24h"])],
                            "p": [last, last],
                            "t": [1000, 2000],
                            "l": [_num(c["low_24h"]), _num(c["low_24h"])],
                            "h": [_num(c["high_24h"]), _num(c["high_24h"])],
                            "o": _num(c["open_24h"]),
                        }
                    },
                }
            )
        if path == "/0/public/OHLC":
            closes: list[float] = c["hourly"]
            hour = self.now().replace(minute=0, second=0, microsecond=0)
            rows, prev = [], closes[0]
            for i, close in enumerate(closes):
                t = hour - timedelta(hours=len(closes) - 1 - i)
                hi, lo = max(prev, close) * 1.001, min(prev, close) * 0.999
                vol = c["volume_24h"] / 24 * (1 + 0.1 * i)
                rows.append(
                    [
                        int(t.timestamp()),
                        _num(prev),
                        _num(hi),
                        _num(lo),
                        _num(close),
                        _num((prev + close) / 2),
                        _num(vol),
                        100 + i,
                    ]
                )
                prev = close
            return self._json({"error": [], "result": {pair: rows, "last": rows[-1][0]}})
        return httpx.Response(404, text="offline: unknown kraken endpoint")

    def _alpaca(self, request: httpx.Request, path: str, q: Any) -> httpx.Response:
        if not request.headers.get("APCA-API-KEY-ID"):
            return self._json({"message": "unauthorized."}, 401)
        parts = path.strip("/").split("/")  # v2 stocks SYM bars|snapshot
        sym, endpoint = parts[2], parts[3]
        e = self.s["equities"][sym]
        if endpoint == "snapshot":
            t = _iso_z(self._quoted())
            return self._json(
                {
                    "symbol": sym,
                    "latestTrade": {"t": t, "x": "V", "p": e["last"], "s": 100, "i": 1},
                    "latestQuote": {"t": t, "bp": e["last"] - 0.01, "ap": e["last"] + 0.01},
                    "prevDailyBar": {"c": e["prev_close"]},
                }
            )
        if endpoint == "bars" and q.get("timeframe") == "1Day":
            today: datetime = self.now().replace(hour=5, minute=0, second=0, microsecond=0)
            bars = [
                {
                    "t": _iso_z(today - timedelta(days=1)),
                    "o": e["prev_close"] * 0.99,
                    "h": e["prev_close"] * 1.01,
                    "l": e["prev_close"] * 0.98,
                    "c": e["prev_close"],
                    "v": 1_000_000,
                    "n": 1000,
                    "vw": e["prev_close"],
                },
                {
                    "t": _iso_z(today),
                    "o": e["open"],
                    "h": max(e["open"], e["last"]) * 1.002,
                    "l": min(e["open"], e["last"]) * 0.998,
                    "c": e["last"],
                    "v": 800_000,
                    "n": 800,
                    "vw": e["last"],
                },
            ]
            return self._json({"bars": bars[-int(q.get("limit", 2)) :], "symbol": sym, "next_page_token": None})
        if endpoint == "bars":
            hour = self.now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
            closes: list[float] = e["hourly"]
            bars, prev = [], e["open"]
            for i, close in enumerate(closes):
                start = hour - timedelta(hours=len(closes) - 1 - i)  # Alpaca stamps bars with their start time
                bars.append(
                    {
                        "t": _iso_z(start),
                        "o": prev,
                        "h": max(prev, close) * 1.001,
                        "l": min(prev, close) * 0.999,
                        "c": close,
                        "v": 150_000 + 10_000 * i,
                        "n": 300,
                        "vw": (prev + close) / 2,
                    }
                )
                prev = close
            return self._json({"bars": bars[-int(q.get("limit", 5)) :], "symbol": sym, "next_page_token": None})
        return httpx.Response(404, text="offline: unknown alpaca endpoint")

    def _fng(self) -> dict[str, Any]:
        f = self.s["fear_greed"]
        ts = int(self.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        return {
            "name": "Fear and Greed Index",
            "metadata": {"error": None},
            "data": [
                {"value": str(f["value"]), "value_classification": f["classification"], "timestamp": str(ts)},
                {"value": str(f["prev_value"]), "value_classification": "Neutral", "timestamp": str(ts - 86400)},
            ],
        }

    def _gnews(self, keyword: str) -> httpx.Response:
        items = []
        for n in self.s["news"].get(keyword, []):
            guid = hashlib.sha256(n["title"].encode()).hexdigest()[:16]
            items.append(
                f"<item><title>{escape(n['title'])}</title><link>https://news.example.invalid/{guid}</link>"
                f'<guid isPermaLink="false">{guid}</guid>'
                f"<pubDate>{format_datetime(self._ago(n['minutes_ago']))}</pubDate>"
                f"<description>{escape(n['title'])}</description>"
                f'<source url="https://news.example.invalid">{escape(n["source"])}</source></item>'
            )
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
            f'<title>"{escape(keyword)}" - Google News</title>{"".join(items)}</channel></rss>'
        )
        return httpx.Response(200, content=xml.encode(), headers={"Content-Type": "application/rss+xml"})

    def _arctic(self, path: str, subreddit: str) -> httpx.Response:
        if path.endswith("/posts/search"):
            data = [
                {
                    "id": hashlib.sha256(p["title"].encode()).hexdigest()[:7],
                    "subreddit": subreddit,
                    "title": p["title"],
                    "selftext": p["selftext"],
                    "score": p["score"],
                    "num_comments": p["num_comments"],
                    "url": f"https://www.reddit.com/r/{subreddit}/fixture",
                    "created_utc": int(self._ago(p["minutes_ago"]).timestamp()),
                }
                for p in self.s["reddit_posts"].get(subreddit, [])
            ]
            data.append(
                {
                    "id": "old",
                    "subreddit": subreddit,
                    "title": "stale post outside the 24h window",
                    "selftext": "",
                    "score": 1,
                    "num_comments": 0,
                    "url": "",
                    "created_utc": int(self._ago(60 * 30).timestamp()),
                }
            )
            return self._json({"data": data})
        data = [
            {
                "id": f"c{i}",
                "body": c["body"],
                "score": c["score"],
                "created_utc": int(self._ago(c["minutes_ago"]).timestamp()),
            }
            for i, c in enumerate(self.s["reddit_comments"].get(subreddit, []))
        ]
        return self._json({"data": data})

    def _congress(self) -> dict[str, Any]:
        today = self.now().date()
        trades = [
            {
                "member": t["member"],
                "chamber": t["chamber"],
                "trade_type": t["trade_type"],
                "amount": t["amount"],
                "tx_date": (today - timedelta(days=t["tx_days_ago"])).isoformat(),
                "disclosed": (today - timedelta(days=t["disclosed_days_ago"])).isoformat(),
                "asset": t["asset"],
                "ticker": t["ticker"],
            }
            for t in self.s["congress"]
        ]
        return {"trades": trades, "count": len(trades)}

    def _stooq(self, symbol: str) -> httpx.Response:
        sym = symbol.split(".")[0].upper()
        e = self.s["equities"].get(sym)
        header = "Symbol,Date,Time,Open,High,Low,Close,Volume\n"
        if e is None:
            return httpx.Response(200, text=header + f"{symbol.upper()},N/D,N/D,N/D,N/D,N/D,N/D,N/D\n")
        local = self._quoted().astimezone(STOOQ_TZ)  # Stooq stamps quotes in Polish time
        row = (
            f"{symbol.upper()},{local.date().isoformat()},{local.strftime('%H:%M:%S')},{e['open']},"
            f"{max(e['open'], e['last'])},{min(e['open'], e['last'])},{e['last']},1000000\n"
        )
        return httpx.Response(200, text=header + row)

    def _rss(self, url: str) -> httpx.Response:
        feed = self.s["rss"][url]
        items = "".join(
            f"<item><title>{escape(i['title'])}</title><link>{url}#{n}</link>"
            f"<pubDate>{format_datetime(self._ago(i['minutes_ago']))}</pubDate>"
            f"<description>{escape(i['title'])}</description></item>"
            for n, i in enumerate(feed["items"])
        )
        head = f'<?xml version="1.0"?><rss version="2.0"><channel><title>{escape(feed["title"])}</title>'
        xml = f"{head}{items}</channel></rss>"
        return httpx.Response(200, content=xml.encode(), headers={"Content-Type": "application/rss+xml"})


def offline_transport(
    scenario: dict[str, Any] | None = None, now: Callable[[], datetime] = utcnow
) -> httpx.MockTransport:
    return httpx.MockTransport(OfflineHandler(scenario, now))


def offline_rss_feeds(scenario: dict[str, Any] | None = None) -> list[str]:
    return sorted((scenario or load_scenario()).get("rss", {}))
