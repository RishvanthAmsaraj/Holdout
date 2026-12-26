import io
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pandas as pd
import pytest
import respx

from quantradar.core.storage import Lake
from quantradar.data_hub.connectors.base import IngestError, RateLimiter
from quantradar.data_hub.connectors.ccxt_public import CCXTPublicConnector
from quantradar.data_hub.connectors.edgar import EdgarConnector
from quantradar.data_hub.connectors.french import FF3_DAILY_URL, FrenchFactorsConnector
from quantradar.data_hub.connectors.rss import RSSConnector
from quantradar.data_hub.connectors.stooq import STOOQ_URL, StooqConnector
from quantradar.data_hub.connectors.yahoo import YahooConnector
from quantradar.data_hub.pit_store import PITStore
from quantradar.data_hub.provider import Adjustment

START, END = datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 2, 1, tzinfo=UTC)
FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"


def fast_limiter() -> RateLimiter:
    return RateLimiter(1000, per=1.0, burst=1000)


@pytest.fixture
def store(tmp_path: Path) -> PITStore:
    return PITStore(Lake(tmp_path / "lake"))


def test_rate_limiter_enforces_rate() -> None:
    now = [0.0]
    slept: list[float] = []

    def sleep(s: float) -> None:
        slept.append(s)
        now[0] += s

    rl = RateLimiter(2, per=1.0, burst=2, clock=lambda: now[0], sleep=sleep)
    for _ in range(6):
        rl.acquire()
    assert sum(slept) == pytest.approx(2.0)  # 2 free tokens, then 4 more at 2/s


def yahoo_frame(
    closes: list[float],
    opens: list[float],
    splits: list[float],
    tz: str = "America/New_York",
    start: str = "2024-01-02",
) -> pd.DataFrame:
    idx = pd.date_range(start, periods=len(closes), freq="B", tz=tz)
    return pd.DataFrame(
        {
            "Open": opens,
            "High": [max(o, c) * 1.02 for o, c in zip(opens, closes, strict=True)],
            "Low": [min(o, c) * 0.98 for o, c in zip(opens, closes, strict=True)],
            "Close": closes,
            "Volume": [200.0] * len(closes),
            "Dividends": [0.0] * len(closes),
            "Stock Splits": splits,
        },
        index=idx,
    )


def fake_ticker(hist: pd.DataFrame, later_splits: pd.Series | None = None, fail: Exception | None = None) -> Any:
    """yfinance's Ticker as the connector uses it: ONE full-history request with errors surfaced."""
    full = hist
    if later_splits is not None:
        idx = pd.DatetimeIndex(later_splits.index).tz_convert(str(hist.index.tz))
        extra = pd.DataFrame(
            {
                "Open": 3.0,
                "High": 3.1,
                "Low": 2.9,
                "Close": 3.0,
                "Volume": 100.0,
                "Dividends": 0.0,
                "Stock Splits": later_splits.to_numpy(dtype=float),
            },
            index=idx,
        )
        full = pd.concat([hist, extra]).sort_index()

    def history(**kw: Any) -> pd.DataFrame:
        assert kw.get("period") == "max" and kw.get("raise_errors") is True, kw
        if fail is not None:
            raise fail
        return full

    return SimpleNamespace(history=history)


def test_yahoo_unadjusts_vendor_split_adjusted_prices(store: PITStore, monkeypatch: pytest.MonkeyPatch) -> None:
    # Yahoo's auto_adjust=False prices are already split-adjusted: pre-split closes are halved for a 2:1 split.
    hist = yahoo_frame([5.25, 5.75, 6.25, 6.8, 7.5], [5.0, 5.5, 6.0, 6.5, 7.0], [0, 0, 0, 2.0, 0])
    conn = YahooConnector(store, rate_limiter=fast_limiter())
    monkeypatch.setattr(conn, "_ticker", lambda s: fake_ticker(hist))
    assert conn.ingest(["AAPL"], START, END, "1d") == 5
    raw = conn.get_bars(["AAPL"], START, END, "1d", as_of_timestamp=END)
    assert raw["close"].tolist() == pytest.approx([10.5, 11.5, 12.5, 6.8, 7.5])  # truly raw again
    assert raw["volume"].tolist() == pytest.approx([100, 100, 100, 200, 200])
    adj = conn.get_bars(["AAPL"], START, END, "1d", as_of_timestamp=END, adjustment=Adjustment.SPLITS)
    assert adj["close"].tolist() == pytest.approx([5.25, 5.75, 6.25, 6.8, 7.5])
    as_str = conn.get_bars(["AAPL"], START, END, "1d", as_of_timestamp=END, adjustment="raw")
    assert as_str["close"].tolist() == pytest.approx(
        raw["close"].tolist()
    )  # strings are parsed, not compared by identity
    assert "personal" in conn.terms_note


def test_yahoo_refresh_is_idempotent(store: PITStore, monkeypatch: pytest.MonkeyPatch) -> None:
    hist = yahoo_frame([5.25, 5.75, 6.25, 6.8, 7.5], [5.0, 5.5, 6.0, 6.5, 7.0], [0, 0, 0, 2.0, 0])
    conn = YahooConnector(store, rate_limiter=fast_limiter())
    monkeypatch.setattr(conn, "_ticker", lambda s: fake_ticker(hist))
    for _ in range(3):
        adj = conn.get_bars(["AAPL"], START, END, "1d", as_of_timestamp=END, adjustment=Adjustment.SPLITS, refresh=True)
        assert adj["close"].iloc[0] == pytest.approx(5.25)  # the split never compounds
    assert len(store.get_actions(["AAPL"], as_of_timestamp=END)) == 1


def test_yahoo_later_split_outside_the_window_is_not_leaked(store: PITStore, monkeypatch: pytest.MonkeyPatch) -> None:
    # A 4:1 split long after the window: Yahoo shows the window's prices divided by 4 today.
    hist = yahoo_frame([2.5, 2.6, 2.7], [2.5, 2.5, 2.6], [0, 0, 0])
    later = pd.Series([4.0], index=[pd.Timestamp("2025-06-02", tz="America/New_York")])
    conn = YahooConnector(store, rate_limiter=fast_limiter())
    monkeypatch.setattr(conn, "_ticker", lambda s: fake_ticker(hist, later))
    conn.ingest(["AAPL"], START, END, "1d")
    raw = conn.get_bars(["AAPL"], START, END, "1d", as_of_timestamp=END)
    assert raw["close"].tolist() == pytest.approx([10.0, 10.4, 10.8])  # what traded in January 2024


def test_daily_bars_use_the_local_calendar_day(store: PITStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """R1-01: a Tokyo bar for 2024-01-02 must not be known before Tokyo's 2024-01-02 is over."""
    hist = yahoo_frame([100.0], [99.0], [0], tz="Asia/Tokyo")
    conn = YahooConnector(store, rate_limiter=fast_limiter())
    monkeypatch.setattr(conn, "_ticker", lambda s: fake_ticker(hist))
    conn.ingest(["7203.T"], START, END, "1d")
    bar = conn.get_bars(["7203.T"], START, END, "1d", as_of_timestamp=END).iloc[0]
    assert bar["bar_start"] == pd.Timestamp("2024-01-01 15:00", tz="UTC")  # 00:00 JST on 2024-01-02
    assert bar["bar_end"] == pd.Timestamp("2024-01-02 15:00", tz="UTC")  # 00:00 JST on 2024-01-03
    early = conn.get_bars(["7203.T"], START, END, "1d", as_of_timestamp=datetime(2024, 1, 2, 3, tzinfo=UTC))
    assert early.empty  # mid-session in Tokyo: the day's bar is not known yet
    for tz, end_utc in (
        ("Europe/Berlin", "2024-01-02 23:00"),
        ("UTC", "2024-01-03 00:00"),
        ("America/New_York", "2024-01-03 05:00"),
    ):
        h = yahoo_frame([100.0], [99.0], [0], tz=tz)
        monkeypatch.setattr(conn, "_ticker", lambda s, h=h: fake_ticker(h))
        sym = f"X{tz.replace('/', '')}"
        conn.ingest([sym], START, END, "1d")
        assert conn.get_bars([sym], START, END, "1d", as_of_timestamp=END)["bar_end"].iloc[0] == pd.Timestamp(
            end_utc, tz="UTC"
        )


@respx.mock
def test_stooq_csv(store: PITStore) -> None:
    csv = "Date,Open,High,Low,Close,Volume\n2024-01-02,1,2,0.5,1.5,10\n2024-01-03,1.5,2.5,1,2,11\n"
    respx.get(STOOQ_URL).mock(return_value=httpx.Response(200, text=csv))
    conn = StooqConnector(store, client=httpx.Client(), rate_limiter=fast_limiter())
    assert conn.ingest(["spy.us"], START, END, "1d") == 2
    out = conn.get_bars(["SPY.US"], START, END, "1d", as_of_timestamp=END)
    assert out["close"].tolist() == [1.5, 2.0]
    respx.get(STOOQ_URL).mock(return_value=httpx.Response(200, text="No data"))
    assert conn.fetch_bars("zzz", START, END, "1d").empty


class FakeExchange:
    def __init__(self) -> None:
        self.calls = 0

    def fetch_ohlcv(self, symbol: str, timeframe: str, since: int, limit: int) -> list[list[float]]:
        self.calls += 1
        step = 3_600_000
        rows = [[since + i * step, 100 + i, 101 + i, 99 + i, 100.5 + i, 5.0] for i in range(3)]
        return rows if self.calls < 3 else []

    def fetch_funding_rate_history(self, symbol: str, since: int, limit: int) -> list[dict[str, Any]]:
        return [{"timestamp": since, "fundingRate": 0.0001}, {"timestamp": since + 28_800_000, "fundingRate": -0.0002}]


def test_ccxt_public_ohlcv_and_funding(store: PITStore) -> None:
    conn = CCXTPublicConnector(store, exchange=FakeExchange(), rate_limiter=fast_limiter())
    df = conn.fetch_bars("BTC/USD", START, START.replace(day=2), "1h")
    assert len(df) == 6 and (df["knowledge_ts"] == df["bar_end"]).all()
    assert ((df["bar_end"] - df["bar_start"]) == pd.Timedelta(hours=1)).all()
    fr = conn.funding_rates("BTC/USD:USD", START)
    assert fr["funding_rate"].tolist() == [0.0001, -0.0002]


class FakeFiling:
    def __init__(self, date: str, frame: pd.DataFrame, accepted: str | None = None) -> None:
        self.filing_date, self.accession_no, self._frame = date, f"acc-{date}", frame
        if accepted:
            self.accepted_at = accepted

    def obj(self) -> Any:
        return SimpleNamespace(
            to_dataframe=lambda: self._frame,
            insider_name="Jane Insider",
            infotable=self._frame,
            report_period="2025-12-31",
        )


class FakeEdgar:
    def __init__(self, frame: pd.DataFrame, accepted: str | None = None) -> None:
        self.frame, self.accepted = frame, accepted

    def Company(self, ticker: str) -> Any:
        filings = [FakeFiling("2026-01-10", self.frame, self.accepted)]
        return SimpleNamespace(get_filings=lambda form: SimpleNamespace(head=lambda n: filings))


def test_edgar_requires_identity() -> None:
    with pytest.raises(ValueError):
        EdgarConnector("no-email")


def test_edgar_insider_rows_are_known_at_filing_date() -> None:
    frame = pd.DataFrame(
        {"Date": ["2026-01-02"], "Code": ["P"], "Shares": [1000], "Price": [12.5], "AcquiredDisposed": ["A"]}
    )
    conn = EdgarConnector("Jane Doe jane@example.com", client=FakeEdgar(frame), rate_limiter=fast_limiter())
    df = conn.insider_transactions("NVDA")
    row = df.iloc[0]
    assert row["code"] == "P" and row["shares"] == 1000 and row["insider"] == "Jane Insider"
    # not the trade date, and not midnight of the filing date either: the end of the ET filing day
    assert row["knowledge_ts"] == pd.Timestamp("2026-01-11 05:00", tz="UTC")
    assert row["filing_date"] == pd.Timestamp("2026-01-10", tz="UTC")
    accepted = EdgarConnector(
        "Jane Doe jane@example.com", client=FakeEdgar(frame, "2026-01-10 21:45:00"), rate_limiter=fast_limiter()
    ).insider_transactions("NVDA")
    assert accepted.iloc[0]["knowledge_ts"] == pd.Timestamp("2026-01-11 02:45", tz="UTC")  # 21:45 ET acceptance
    holdings = EdgarConnector(
        "J D j@x.io",
        client=FakeEdgar(pd.DataFrame({"Issuer": ["NVIDIA"], "Cusip": ["67066G104"], "Value": [10], "Shares": [5]})),
        rate_limiter=fast_limiter(),
    ).holdings_13f("0001067983")
    assert holdings.iloc[0]["cusip"] == "67066G104"


@respx.mock
def test_french_factors_zip() -> None:
    csv = (
        "This file was created by CMPT_ME_BEME_RETS using the 202601 CRSP database.\n\n"
        ",Mkt-RF,SMB,HML,RF\n20260102,   0.50,  -0.10,   0.20,   0.02\n20260105,  -1.00,   0.30,  -0.40,   0.02\n\n"
        " Annual Factors: January-December\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("F-F_Research_Data_Factors_daily.CSV", csv)
    respx.get(FF3_DAILY_URL).mock(return_value=httpx.Response(200, content=buf.getvalue()))
    df = FrenchFactorsConnector(client=httpx.Client(), rate_limiter=fast_limiter()).daily_factors()
    assert list(df.columns[:4]) == ["Mkt-RF", "SMB", "HML", "RF"]
    assert df["Mkt-RF"].tolist() == pytest.approx([0.005, -0.01])


@respx.mock
def test_rss_feed() -> None:
    url = "https://feeds.example.test/macro.xml"
    respx.get(url).mock(return_value=httpx.Response(200, content=(FIXTURES / "rss" / "macro.xml").read_bytes()))
    items = RSSConnector(client=httpx.Client(), rate_limiter=fast_limiter()).fetch(url)
    assert [i["title"] for i in items] == ["Fed holds rates steady", "Payrolls beat estimates", "No date item"]
    assert items[0]["published_at"] == datetime(2026, 1, 5, 14, tzinfo=UTC)
    assert items[0]["knowledge_ts"] == items[0]["published_at"] and items[2]["published_at"] is None
    assert items[0]["source"] == "Macro Wire"


def test_rss_updated_entry_is_known_from_its_update() -> None:
    """R1-20: an entry updated at 15:00 was fetched in its updated form, so it is not known at 09:00."""
    from quantradar.data_hub.connectors.rss import parse_feed

    atom = b"""<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom"><title>T</title>
    <entry><title>Revised story</title><id>1</id><published>2026-01-05T09:00:00Z</published>
    <updated>2026-01-05T15:00:00Z</updated></entry></feed>"""
    item = parse_feed(atom, feed_url="u", fetched_at=datetime(2026, 1, 6, tzinfo=UTC))[0]
    assert item["knowledge_ts"] == datetime(2026, 1, 5, 15, tzinfo=UTC)
    early = parse_feed(atom, feed_url="u", fetched_at=datetime(2026, 1, 5, 12, tzinfo=UTC))[0]
    assert early["knowledge_ts"] == datetime(2026, 1, 5, 12, tzinfo=UTC)  # never later than the fetch


def test_edgar_accepted_at_must_be_the_header_time_not_the_reported_field() -> None:
    """R1-21: ``acceptance_datetime`` (served hours off) is ignored; ``accepted_at`` is used when present."""
    from quantradar.data_hub.connectors.edgar import filing_knowledge_ts

    reported = SimpleNamespace(filing_date="2026-01-10", acceptance_datetime="2026-01-10 09:00:00")
    assert filing_knowledge_ts(reported) == pd.Timestamp("2026-01-11 05:00", tz="UTC")  # conservative fallback
    aware = SimpleNamespace(
        filing_date="2026-01-10", accepted_at=pd.Timestamp("2026-01-10 18:05", tz="America/New_York").to_pydatetime()
    )
    assert filing_knowledge_ts(aware) == pd.Timestamp("2026-01-10 23:05", tz="UTC")


def test_ccxt_forming_candle_is_dropped_on_ingest(store: PITStore) -> None:
    """R1-07: the exchange's still-open candle must not be stored as a final bar."""
    now = datetime(2024, 1, 1, 2, 42, tzinfo=UTC)

    class LiveExchange:
        def fetch_ohlcv(self, symbol: str, timeframe: str, since: int, limit: int) -> list[list[float]]:
            start = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000)
            return [[start + i * 3_600_000, 100.0, 101.0, 99.0, 100.5, 5.0] for i in range(3)] if since <= start else []

    conn = CCXTPublicConnector(store, exchange=LiveExchange(), rate_limiter=fast_limiter(), clock=lambda: now)
    assert conn.ingest(["BTC/USD"], datetime(2024, 1, 1, tzinfo=UTC), now, "1h") == 2  # 00-01 and 01-02 only
    out = store.get_bars(["kraken:BTC/USD"], START, END, "1h", as_of_timestamp=END)
    assert len(out) == 2 and set(out["symbol"]) == {"kraken:BTC/USD"}  # venue-qualified; the slash survives
    via_conn = conn.get_bars(["BTC/USD"], START, END, "1h", as_of_timestamp=END)
    assert set(via_conn["symbol"]) == {"BTC/USD"}


def test_two_venues_of_one_unified_symbol_never_mix(store: PITStore) -> None:
    """Phase 1 review round 2, R2-07: kraken and binance BTC/USDT are different markets."""
    now = datetime(2024, 1, 2, tzinfo=UTC)

    class Venue:
        def __init__(self, price: float) -> None:
            self.price = price

        def fetch_ohlcv(self, symbol: str, timeframe: str, since: int, limit: int) -> list[list[float]]:
            start = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000)
            p = self.price
            return [[start + i * 3_600_000, p, p + 1, p - 1, p, 5.0] for i in range(3)] if since <= start else []

    for venue, price in (("kraken", 100.0), ("binance", 200.0), ("kraken", 100.0), ("binance", 200.0)):
        conn = CCXTPublicConnector(store, venue, exchange=Venue(price), rate_limiter=fast_limiter(), clock=lambda: now)
        conn.ingest(["BTC/USDT"], datetime(2024, 1, 1, tzinfo=UTC), now, "1h")
    for venue, price in (("kraken", 100.0), ("binance", 200.0)):
        out = store.get_bars([f"{venue}:BTC/USDT"], START, END, "1h", as_of_timestamp=END)
        assert out["close"].tolist() == [price] * 3 and (out["revision"] == 0).all()


def test_rate_limiter_rejects_impossible_requests() -> None:
    with pytest.raises(ValueError):
        RateLimiter(2, per=1.0, burst=2).acquire(3)


# ---------------------------------------------------------------- Phase 1 review, round 2 (Yahoo)
def test_yahoo_failed_history_fails_the_symbol_and_stores_nothing(
    store: PITStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-01: a failed full-history request must never fall back to window-only splits."""
    from quantradar.data_hub.connectors.base import IngestError

    hist = yahoo_frame([2.5, 2.6, 2.7], [2.5, 2.5, 2.6], [0, 0, 0])
    conn = YahooConnector(store, rate_limiter=fast_limiter())
    monkeypatch.setattr(conn, "_ticker", lambda s: fake_ticker(hist, fail=RuntimeError("Too Many Requests")))
    with pytest.raises(IngestError, match="Too Many Requests") as info:
        conn.ingest(["AAPL"], START, END, "1d")
    assert info.value.rows == 0 and set(info.value.failed) == {"AAPL"}
    assert store.get_bars(["AAPL"], START, END, "1d", as_of_timestamp=END).empty
    monkeypatch.setattr(conn, "_ticker", lambda s: fake_ticker(hist.iloc[:0]))
    with pytest.raises(IngestError, match="no history"):
        conn.ingest(["AAPL"], START, END, "1d")


def test_yahoo_one_bad_symbol_does_not_block_the_others(store: PITStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """R2-09: failures are isolated per symbol and reported after the rest were stored."""
    from quantradar.data_hub.connectors.base import IngestError

    good = yahoo_frame([10.0, 10.5], [10.0, 10.2], [0, 0])
    conn = YahooConnector(store, rate_limiter=fast_limiter())
    tickers = {"BAD": fake_ticker(good, fail=RuntimeError("boom")), "GOOD": fake_ticker(good)}
    monkeypatch.setattr(conn, "_ticker", lambda s: tickers[s])
    with pytest.raises(IngestError) as info:
        conn.ingest(["BAD", "GOOD"], START, END, "1d")
    assert info.value.rows == 2 and set(info.value.failed) == {"BAD"}
    assert len(store.get_bars(["GOOD"], START, END, "1d", as_of_timestamp=END)) == 2


def test_yahoo_upcoming_dividend_rows_and_nan_volume_are_harmless(
    store: PITStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-09: yfinance appends upcoming events as NaN-price rows; a NaN volume is stored as 0."""
    hist = yahoo_frame([10.0, 10.5, 11.0], [10.0, 10.2, 10.6], [0, 0, 0])
    hist.loc[hist.index[1], "Volume"] = float("nan")
    future = pd.DataFrame(
        {
            "Open": float("nan"),
            "High": float("nan"),
            "Low": float("nan"),
            "Close": float("nan"),
            "Volume": float("nan"),
            "Dividends": 0.5,
            "Stock Splits": 0.0,
        },
        index=[pd.Timestamp("2099-01-05", tz="America/New_York")],
    )
    conn = YahooConnector(store, rate_limiter=fast_limiter())
    monkeypatch.setattr(conn, "_ticker", lambda s: fake_ticker(pd.concat([hist, future])))
    assert conn.ingest(["AAPL"], START, END, "1d") == 3
    out = conn.get_bars(["AAPL"], START, END, "1d", as_of_timestamp=END)
    assert out["volume"].tolist() == [200.0, 0.0, 200.0]
    assert store.get_actions(["AAPL"], as_of_timestamp=datetime(2100, 1, 1, tzinfo=UTC)).empty


def test_yahoo_stores_splits_outside_the_window(store: PITStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """R2-08: a split after the window un-adjusts it AND is stored, so split-adjusted reads see it."""
    hist = yahoo_frame([2.5, 2.6, 2.7], [2.5, 2.5, 2.6], [0, 0, 0])
    later = pd.Series([4.0], index=[pd.Timestamp("2025-06-02", tz="America/New_York")])
    conn = YahooConnector(store, rate_limiter=fast_limiter())
    monkeypatch.setattr(conn, "_ticker", lambda s: fake_ticker(hist, later))
    conn.ingest(["AAPL"], START, END, "1d")
    far = datetime(2026, 1, 1, tzinfo=UTC)
    assert store.get_actions(["AAPL"], as_of_timestamp=far)["ratio"].tolist() == [4.0]
    adj = conn.get_bars(["AAPL"], START, END, "1d", as_of_timestamp=far, adjustment=Adjustment.SPLITS)
    assert adj["close"].tolist() == pytest.approx([2.5, 2.6, 2.7])
    raw_then = conn.get_bars(["AAPL"], START, END, "1d", as_of_timestamp=END)
    assert raw_then["close"].tolist() == pytest.approx([10.0, 10.4, 10.8])


def test_yahoo_float32_rerounding_is_not_a_revision(store: PITStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """R2-10: Yahoo serves float32-rounded prices; un-adjusting them after a 3:1 split must not churn revisions."""
    closes = [189.97999572753906, 190.5, 191.25]
    hist = yahoo_frame(closes, closes, [0, 0, 3.0])
    conn = YahooConnector(store, rate_limiter=fast_limiter())
    monkeypatch.setattr(conn, "_ticker", lambda s: fake_ticker(hist))
    assert conn.ingest(["AAPL"], START, END, "1d") == 3
    rerounded = hist.copy()
    for col in ("Open", "High", "Low", "Close"):
        rerounded[col] = rerounded[col].astype("float32").astype(float)
    monkeypatch.setattr(conn, "_ticker", lambda s: fake_ticker(rerounded))
    assert conn.ingest(["AAPL"], START, END, "1d") == 0


# ---------------------------------------------------------------- Phase 1 review, round 3 (Yahoo)
def test_completed_bars_east_of_utc_are_ingested_at_once(store: PITStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """R3-04: a Berlin bar ending 01-31 23:00Z is stored by a refresh at 23:30Z the same UTC day."""
    hist = yahoo_frame([100.0, 101.0, 102.0], [99.0, 100.0, 101.0], [0, 0, 0], tz="Europe/Berlin", start="2024-01-29")
    conn = YahooConnector(store, rate_limiter=fast_limiter())
    monkeypatch.setattr(conn, "_ticker", lambda s: fake_ticker(hist))
    end = datetime(2024, 1, 31, 23, 30, tzinfo=UTC)
    got = conn.get_bars(["SAP.DE"], datetime(2024, 1, 1, tzinfo=UTC), end, "1d", as_of_timestamp=end, refresh=True)
    assert got["bar_end"].max() == pd.Timestamp("2024-01-31 23:00", tz="UTC") and len(got) == 3
    early = datetime(2024, 1, 31, 22, 30, tzinfo=UTC)  # the 01-31 bar is still open: never stored early
    conn2 = YahooConnector(PITStore(Lake(store.lake.root.parent / "lake_b")), rate_limiter=fast_limiter())
    monkeypatch.setattr(conn2, "_ticker", lambda s: fake_ticker(hist))
    got2 = conn2.get_bars(
        ["SAP.DE"], datetime(2024, 1, 1, tzinfo=UTC), early, "1d", as_of_timestamp=early, refresh=True
    )
    assert got2["bar_end"].max() == pd.Timestamp("2024-01-30 23:00", tz="UTC")


def test_a_bad_vendor_row_stores_nothing_for_the_symbol(store: PITStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """R3-11: actions and coverage are not stored when the symbol's bars fail validation."""
    hist = yahoo_frame([100.0, 50.0], [99.0, 100.0], [0, 2.0])
    hist.iloc[0, hist.columns.get_loc("Low")] = 150.0  # low above the close: inconsistent
    conn = YahooConnector(store, rate_limiter=fast_limiter())
    monkeypatch.setattr(conn, "_ticker", lambda s: fake_ticker(hist))
    with pytest.raises(IngestError):
        conn.ingest(["BAD"], START, END, "1d")
    assert store.get_actions(["BAD"], as_of_timestamp=END).empty
    assert not list((store.lake.root / "corporate_action_coverage").rglob("*.parquet"))


def test_a_forming_candle_or_a_duplicated_day_never_fails_the_symbol(
    store: PITStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4-03: during market hours the current day's candle is still forming (and may look inconsistent); it is
    dropped before validation, like a vendor's duplicated day, instead of failing the whole symbol."""
    hist = yahoo_frame([100.0, 101.0, 102.0], [99.0, 100.0, 101.0], [0, 0, 0], start="2024-01-29")
    hist.iloc[2, hist.columns.get_loc("Low")] = 150.0  # the forming candle: low above close so far
    dup = pd.concat([hist.iloc[:2], hist.iloc[[1]]])  # day 2 twice
    for frame in (hist, dup):
        conn = YahooConnector(
            PITStore(Lake(store.lake.root.parent / f"lake-{len(frame)}")),
            rate_limiter=fast_limiter(),
            clock=lambda: datetime(2024, 1, 31, 18, tzinfo=UTC),
        )
        monkeypatch.setattr(conn, "_ticker", lambda s, f=frame: fake_ticker(f))
        now = datetime(2024, 1, 31, 18, tzinfo=UTC)  # 13:00 New York: 01-31 is still trading
        got = conn.get_bars(
            ["X"],
            datetime(2024, 1, 1, tzinfo=UTC),
            datetime(2024, 2, 2, tzinfo=UTC),
            "1d",
            as_of_timestamp=now,
            refresh=True,
        )
        assert len(got) == 2 and got["bar_end"].max() <= pd.Timestamp(now)
