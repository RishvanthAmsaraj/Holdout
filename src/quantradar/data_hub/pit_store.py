"""Point-in-time bar store on the Parquet lake.

Rows carry ``bar_end`` (when the bar closed) and ``knowledge_ts`` (when we could first have known its
values). Revisions append; a query "as of T" returns, for each bar, the latest revision with
``knowledge_ts <= T`` (ties are impossible: ``write_bars`` rejects a second row with the same key,
knowledge time and revision but different values, and the window still breaks ties deterministically).

Vendor data enters through ``ingest_bars``/``ingest_actions``: forming candles (``bar_end`` after the
request was sent) are dropped, unchanged rows are skipped (within ``VENDOR_RTOL``: vendors re-round), first-seen
history is treated as known at its close, and a changed row becomes a new revision known only from the moment
its response arrived.

Corporate actions are keyed by ``(symbol, action, ex_date)``. A fetch that declares ``coverage`` is
authoritative for that ex-date range: a stored action it no longer lists gets a *tombstone* revision (split
ratio 1, dividend amount 0) known from the fetch, so a vendor's removal or ex-date correction can never leave
two actions applied. An action first seen inside a range an earlier fetch already covered is a correction or
a late addition, so it too is known only from the fetch, not from its ex-date.

Check-and-write runs under an inter-process lock on the lake, so two writers cannot both store conflicting
versions of one row.

Prices are stored raw; split/dividend adjustment is computed on read using only corporate actions known
by T, so an action announced after T can never change prices returned for T.
"""

from __future__ import annotations

import contextlib
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from quantradar.core.clock import Clock, SystemClock, ensure_utc
from quantradar.core.storage.lake import Lake
from quantradar.core.storage.locks import file_lock
from quantradar.data_hub.provider import (
    ACTION_COLUMNS,
    BAR_COLUMNS,
    Adjustment,
    PointInTimeError,
    Timeframe,
    assert_point_in_time,
    empty_bars,
)

BARS = "bars"
ACTIONS = "corporate_actions"
ACTION_COVERAGE = "corporate_action_coverage"
COVERAGE_COLUMNS = ["symbol", "action", "cover_from", "cover_to", "fetched_at", "source"]
ACTION_KEY = ["symbol", "action", "ex_date"]
_TS_COLS = ("bar_start", "bar_end", "knowledge_ts")
_ACTION_TS = ("ex_date", "announced_at", "knowledge_ts")
_PRICES = ("open", "high", "low", "close")
_VALUES = (*_PRICES, "volume")
BAR_KEY = ["symbol", "timeframe", "bar_end"]
# Clock skew tolerated for knowledge_ts; shorter than any bar, so a forming 1m candle can never pass as final.
MAX_FUTURE_SKEW = timedelta(seconds=2)
COVERAGE_COMPACT_AT = 8  # coverage part files per symbol before they are merged into one
# Vendors re-round (Yahoo serves float32 prices); differences below this are not a revision.
VENDOR_RTOL = 1e-6


def utc_column(series: pd.Series, name: str) -> pd.Series:
    """Timezone-aware timestamps as ``datetime64[us, UTC]``. Naive values are ambiguous and rejected, as is NaT."""
    if series.isna().any():
        raise ValueError(f"{name} contains missing timestamps")
    if isinstance(series.dtype, pd.DatetimeTZDtype):
        out = series.dt.tz_convert("UTC")
    elif pd.api.types.is_datetime64_dtype(series.dtype):
        raise ValueError(f"{name} is timezone-naive; pass UTC (or zone-aware) timestamps")
    else:
        stamps = [pd.Timestamp(v) for v in series]
        if any(ts.tzinfo is None for ts in stamps):
            raise ValueError(f"{name} contains timezone-naive values; pass UTC (or zone-aware) timestamps")
        out = pd.Series([ts.tz_convert("UTC") for ts in stamps], index=series.index)
    return out.astype("datetime64[us, UTC]")


def _same(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    return np.isclose(a, b, rtol=VENDOR_RTOL, atol=1e-12)


CORRECTION_WINDOW = pd.Timedelta(days=7)  # a moved ex-date lands within a few sessions of the old one


def _replaces_removed(frame: pd.DataFrame, latest: pd.DataFrame, tombs: pd.DataFrame) -> np.ndarray:
    """For each new action: does it replace one this fetch removed? Same symbol and type, and an ex-date within
    ``CORRECTION_WINDOW`` of the removed one or the same ratio and amount. An unrelated action that merely
    arrives in the same fetch as a removal keeps its own knowledge time (R4-09)."""
    out = np.zeros(len(frame), dtype=bool)
    if tombs.empty or latest.empty:
        return out
    removed = latest.merge(tombs[ACTION_KEY].drop_duplicates(), on=ACTION_KEY, how="inner")
    for i, row in enumerate(frame.itertuples(index=False)):
        cand = removed[(removed["symbol"] == row.symbol) & (removed["action"] == row.action)]
        if cand.empty:
            continue
        near = (cand["ex_date"] - row.ex_date).abs().to_numpy() <= CORRECTION_WINDOW.to_timedelta64()
        ratio = np.full(len(cand), float(row.ratio))
        amount = np.full(len(cand), float(row.amount))
        same = _same(cand["ratio"].to_numpy(float), ratio) & _same(cand["amount"].to_numpy(float), amount)
        out[i] = bool((near | same).any())
    return out


def is_tombstone(action: str, ratio: float, amount: float) -> bool:
    """A removed action: a split of ratio 1 or a dividend of 0 changes nothing."""
    return (action == "split" and ratio == 1.0) or (action == "dividend" and amount == 0.0)


class PITStore:
    id = "pit_store"

    def __init__(self, lake: Lake, *, clock: Clock | None = None) -> None:
        self.lake = lake
        self.clock: Clock = clock or SystemClock()

    def _lock(self) -> contextlib.AbstractContextManager[None]:
        return file_lock(self.lake.root / ".pit.lock")

    # ---------------------------------------------------------------- validation
    def validate_bars(self, df: pd.DataFrame) -> pd.DataFrame:
        """The checks ``ingest_bars`` applies, for a connector that must fail a symbol before storing anything
        else for it (normalised copy returned; raises ``ValueError``)."""
        return self._validate_bars(df)

    def _validate_bars(self, df: pd.DataFrame) -> pd.DataFrame:
        missing = set(BAR_COLUMNS) - set(df.columns) - {"revision"}
        if missing:
            raise ValueError(f"bars missing columns: {sorted(missing)}")
        out = df.reset_index(drop=True).copy()
        for col in _TS_COLS:
            out[col] = utc_column(out[col], col)
        if "revision" not in out.columns:
            out["revision"] = 0
        out["revision"] = out["revision"].astype("int64")
        for col in _VALUES:
            out[col] = out[col].astype("float64")
        out["symbol"] = out["symbol"].astype(str)
        out["timeframe"] = out["timeframe"].astype(str)
        out["source"] = out["source"].astype(str)
        values = out[list(_VALUES)].to_numpy()
        if not np.isfinite(values).all():
            raise ValueError("bars contain NaN or infinite prices/volume")
        if (out[list(_PRICES)] <= 0).to_numpy().any() or (out["volume"] < 0).any():
            raise ValueError("prices must be positive and volume non-negative")
        lo_ok = out["low"] <= out[["open", "close"]].min(axis=1) * (1 + 1e-12)
        hi_ok = out["high"] >= out[["open", "close"]].max(axis=1) * (1 - 1e-12)
        if not (lo_ok & hi_ok).all():
            raise ValueError("inconsistent OHLC: low must be <= open/close <= high")
        if (out["revision"] < 0).any():
            raise ValueError("revision must be >= 0")
        if (out["knowledge_ts"] < out["bar_end"]).any():
            raise PointInTimeError("knowledge_ts earlier than bar_end: a bar cannot be known before it closes")
        if (out["bar_end"] <= out["bar_start"]).any():
            raise ValueError("bar_end must be after bar_start")
        horizon = pd.Timestamp(self.clock.now() + MAX_FUTURE_SKEW)
        if (out["knowledge_ts"] > horizon).any():
            raise PointInTimeError("knowledge_ts is in the future: forming bars must not be stored as final")
        if out.duplicated([*BAR_KEY, "knowledge_ts", "revision"]).any():
            raise PointInTimeError("duplicate rows for the same bar, knowledge time and revision")
        return out

    def _stored_bars(self, frame: pd.DataFrame) -> pd.DataFrame:
        """Stored rows that could collide with ``frame`` (same symbols, timeframes and bar_end range)."""
        symbols, timeframes = sorted(frame["symbol"].unique()), sorted(frame["timeframe"].unique())
        if not self.lake.partition_dirs(BARS, {"symbol": symbols}):
            return pd.DataFrame(columns=[*BAR_COLUMNS, "filename"])
        sym = ",".join("?" for _ in symbols)
        tfs = ",".join("?" for _ in timeframes)
        sql = (
            f"SELECT {', '.join(BAR_COLUMNS)}, filename FROM {BARS} "
            f"WHERE symbol IN ({sym}) AND timeframe IN ({tfs}) AND bar_end >= ? AND bar_end <= ?"
        )
        params = [*symbols, *timeframes, frame["bar_end"].min(), frame["bar_end"].max()]
        df = self.lake.query(sql, params, datasets=[BARS], partitions={BARS: {"symbol": symbols}})
        for col in _TS_COLS:
            df[col] = pd.to_datetime(df[col], utc=True).astype("datetime64[us, UTC]")
        return df

    # ---------------------------------------------------------------- writes
    def write_bars(self, df: pd.DataFrame) -> int:
        """Append validated rows. Re-writing an identical row is a no-op; a conflicting one is an error."""
        out = self._validate_bars(df)
        if out.empty:
            return 0
        with self._lock():
            stored = self._stored_bars(out)
            if not stored.empty:
                key = [*BAR_KEY, "knowledge_ts", "revision"]
                merged = out.reset_index().merge(stored, on=key, how="inner", suffixes=("", "_old"))
                if not merged.empty:
                    same = np.ones(len(merged), dtype=bool)
                    for col in _VALUES:
                        same &= _same(merged[col].to_numpy(float), merged[f"{col}_old"].to_numpy(float))
                    if not same.all():
                        raise PointInTimeError(
                            "a stored row has the same bar, knowledge time and revision but other "
                            "values; write the change as a new revision"
                        )
                    out = out.drop(index=merged["index"].unique())
            if out.empty:
                return 0
            self.lake.write(BARS, out[BAR_COLUMNS], partition_cols=("symbol",))
        return len(out)

    def ingest_bars(self, df: pd.DataFrame, *, fetched_at: datetime, requested_at: datetime | None = None) -> int:
        """Store vendor bars; returns the number of new rows (first seen or revised).

        A bar is compared with the last one that the same vendor sent (R3r9-04): two vendors that agree on it have both
        sent it, or a series read by vendor would stop where they began to agree. The first thing a vendor says of a
        bar is no revision of what another one said: it counts as known when the bar ended, like any first one.
        ``requested_at`` (when the request was sent; defaults to ``fetched_at``) decides which candles had
        closed: anything ending later may still have been forming. ``fetched_at`` (when the response arrived)
        stamps revisions, so a changed row is never known before we could have seen it.
        """
        fetched = pd.Timestamp(ensure_utc(fetched_at))
        requested = pd.Timestamp(ensure_utc(requested_at)) if requested_at is not None else fetched
        if requested > fetched:
            raise ValueError("requested_at must not be after fetched_at")
        if df.empty:
            return 0
        frame = df.copy()
        for col in _TS_COLS:
            frame[col] = utc_column(frame[col], col)
        frame = frame[frame["bar_end"] <= requested]  # a candle that had not closed yet is not a bar
        if frame.empty:
            return 0
        frame = frame.drop_duplicates(BAR_KEY, keep="last")
        frame["source"] = frame["source"].astype(str)
        frame["knowledge_ts"] = frame["bar_end"]
        frame["revision"] = 0
        with self._lock():
            stored = self._stored_bars(frame)
            if not stored.empty:
                said = [*BAR_KEY, "source"]
                latest = stored.sort_values(["knowledge_ts", "revision", "filename"]).drop_duplicates(said, keep="last")
                highest = stored.groupby(BAR_KEY, as_index=False)["revision"].max()
                merged = frame.reset_index().merge(latest, on=said, how="left", suffixes=("", "_old"))
                merged = merged.merge(highest.rename(columns={"revision": "highest"}), on=BAR_KEY, how="left")
                sent, taken = (merged[c].notna().to_numpy() for c in ("revision_old", "highest"))
                same = sent.copy()
                for col in _VALUES:
                    same &= _same(merged[col].to_numpy(float), merged[f"{col}_old"].to_numpy(float))
                frame = frame.set_index(merged["index"].to_numpy())
                frame.loc[taken, "revision"] = merged.loc[taken, "highest"].astype("int64").to_numpy() + 1
                frame.loc[sent, "knowledge_ts"] = fetched  # a revision is known only from when we saw it
                frame = frame[~same]
            return self.write_bars(frame) if not frame.empty else 0

    def _validate_actions(self, df: pd.DataFrame) -> pd.DataFrame:
        missing = set(ACTION_COLUMNS) - set(df.columns) - {"revision"}
        if missing:
            raise ValueError(f"corporate actions missing columns: {sorted(missing)}")
        out = df.copy()
        for col in _ACTION_TS:
            out[col] = utc_column(out[col], col)
        if not out["action"].isin(["split", "dividend"]).all():
            raise ValueError("action must be 'split' or 'dividend'")
        if "revision" not in out.columns:
            out["revision"] = 0
        out["revision"] = out["revision"].astype("int64")
        out["ratio"] = out["ratio"].astype("float64")
        out["amount"] = out["amount"].astype("float64")
        out["symbol"] = out["symbol"].astype(str)
        out["source"] = out["source"].astype(str)
        if (
            not np.isfinite(out[["ratio", "amount"]].to_numpy()).all()
            or (out[["ratio", "amount"]] < 0).to_numpy().any()
        ):
            raise ValueError("ratio and amount must be finite and non-negative")
        if (out["knowledge_ts"] < out["announced_at"]).any():
            raise PointInTimeError("an action cannot be known before it is announced")
        if (out["knowledge_ts"] > pd.Timestamp(self.clock.now() + MAX_FUTURE_SKEW)).any():
            raise PointInTimeError("action knowledge_ts is in the future")
        return out

    def write_actions(self, df: pd.DataFrame) -> int:
        out = self._validate_actions(df)
        with self._lock():
            self.lake.write(ACTIONS, out[ACTION_COLUMNS], partition_cols=("symbol",))
        return len(out)

    def ingest_actions(
        self,
        df: pd.DataFrame,
        *,
        fetched_at: datetime,
        symbols: Sequence[str] | None = None,
        coverage: Mapping[str, tuple[datetime, datetime]] | None = None,
        source: str = "",
    ) -> int:
        """Idempotent vendor ingest keyed by (symbol, action, ex_date); returns the rows written.

        - An ex-date after ``fetched_at`` is not history yet and is dropped (vendors list upcoming events).
        - A changed action becomes a new revision known from ``fetched_at``.
        - ``coverage`` maps an action type to the ex-date range this fetch is authoritative for, for every
          symbol in ``symbols`` (and in ``df``). A stored action inside that range that the fetch no longer
          lists gets a tombstone revision; an action first seen inside a range an EARLIER fetch covered is
          known only from ``fetched_at``.
        """
        fetched = pd.Timestamp(ensure_utc(fetched_at))
        frame = df.copy()
        if not frame.empty:
            for col in _ACTION_TS:
                frame[col] = utc_column(frame[col], col)
            frame = frame[frame["ex_date"] <= fetched].reset_index(drop=True)
        names = sorted({*(symbols or ()), *(frame["symbol"].astype(str) if not frame.empty else ())})
        if not names:
            return 0
        cover = {
            action: (pd.Timestamp(ensure_utc(lo)), pd.Timestamp(ensure_utc(hi)))
            for action, (lo, hi) in (coverage or {}).items()
        }
        with self._lock():
            stored = self._stored_actions(names)
            latest = (
                stored.sort_values(["knowledge_ts", "revision", "filename"]).drop_duplicates(ACTION_KEY, keep="last")
                if not stored.empty
                else pd.DataFrame(columns=[*ACTION_COLUMNS, "filename"])
            )
            parts: list[pd.DataFrame] = []
            present: set[tuple[str, str, pd.Timestamp]] = set()
            if not frame.empty:
                frame = self._validate_actions(frame).drop_duplicates(ACTION_KEY, keep="last").reset_index(drop=True)
                present = set(zip(frame["symbol"], frame["action"], frame["ex_date"], strict=True))
            tombs = (
                self._tombstones(latest, names, cover, present, fetched)
                if cover and not latest.empty
                else pd.DataFrame(columns=ACTION_COLUMNS)
            )
            if not frame.empty:
                late = self._covered_before(frame, fetched)
                # R3-03: an action that disappears while a new one of the same symbol and type appears is one
                # correction (a moved ex-date): the new date is known from this fetch, like the tombstone.
                late |= _replaces_removed(frame, latest, tombs)
                merged = frame.merge(latest, on=ACTION_KEY, how="left", suffixes=("", "_old"))
                seen = merged["revision_old"].notna().to_numpy()
                same = (
                    seen
                    & _same(merged["ratio"].to_numpy(float), merged["ratio_old"].to_numpy(float))
                    & _same(merged["amount"].to_numpy(float), merged["amount_old"].to_numpy(float))
                )
                changed = seen & ~same
                merged.loc[changed, "revision"] = merged.loc[changed, "revision_old"].astype("int64") + 1
                merged.loc[changed | (~seen & late), "knowledge_ts"] = fetched
                parts.append(merged.loc[~same, ACTION_COLUMNS])
            parts.append(tombs)
            nonempty = [p for p in parts if not p.empty]
            out = pd.concat(nonempty, ignore_index=True) if nonempty else pd.DataFrame()
            written = self.write_actions(out) if not out.empty else 0
            if cover:
                self._record_coverage(names, cover, fetched, source)
        return written

    def _tombstones(
        self,
        latest: pd.DataFrame,
        names: Sequence[str],
        cover: Mapping[str, tuple[pd.Timestamp, pd.Timestamp]],
        present: set[tuple[str, str, pd.Timestamp]],
        fetched: pd.Timestamp,
    ) -> pd.DataFrame:
        rows = []
        for row in latest.itertuples(index=False):
            window = cover.get(str(row.action))
            if window is None or str(row.symbol) not in names or not (window[0] <= row.ex_date <= window[1]):
                continue
            if (row.symbol, row.action, row.ex_date) in present or row.knowledge_ts > fetched:
                continue
            if is_tombstone(str(row.action), float(row.ratio), float(row.amount)):
                continue
            rows.append(
                {
                    "symbol": row.symbol,
                    "action": row.action,
                    "ex_date": row.ex_date,
                    "ratio": 1.0 if row.action == "split" else float(row.ratio),
                    "amount": 0.0 if row.action == "dividend" else float(row.amount),
                    "announced_at": row.announced_at,
                    "knowledge_ts": fetched,
                    "source": row.source,
                    "revision": int(row.revision) + 1,
                }
            )
        return pd.DataFrame(rows, columns=ACTION_COLUMNS)

    def _covered_before(self, frame: pd.DataFrame, fetched: pd.Timestamp) -> np.ndarray:
        """For each action: does its ex-date lie in a range that an earlier fetch already covered?"""
        names = sorted(frame["symbol"].unique())
        if not self.lake.partition_dirs(ACTION_COVERAGE, {"symbol": names}):
            return np.zeros(len(frame), dtype=bool)
        placeholders = ",".join("?" for _ in names)
        sql = f"SELECT {', '.join(COVERAGE_COLUMNS)} FROM {ACTION_COVERAGE} WHERE symbol IN ({placeholders})"
        cov = self.lake.query(sql, names, datasets=[ACTION_COVERAGE], partitions={ACTION_COVERAGE: {"symbol": names}})
        for col in ("cover_from", "cover_to", "fetched_at"):
            cov[col] = pd.to_datetime(cov[col], utc=True)
        cov = cov[cov["fetched_at"] < fetched]
        out = np.zeros(len(frame), dtype=bool)
        for i, row in enumerate(frame.itertuples(index=False)):
            hits = cov[
                (cov["symbol"] == row.symbol)
                & (cov["action"] == row.action)
                & (cov["cover_from"] <= row.ex_date)
                & (cov["cover_to"] >= row.ex_date)
            ]
            out[i] = not hits.empty
        return out

    def _coverage(self, names: Sequence[str]) -> pd.DataFrame:
        if not names or not self.lake.partition_dirs(ACTION_COVERAGE, {"symbol": list(names)}):
            return pd.DataFrame(columns=COVERAGE_COLUMNS)
        placeholders = ",".join("?" for _ in names)
        sql = f"SELECT {', '.join(COVERAGE_COLUMNS)} FROM {ACTION_COVERAGE} WHERE symbol IN ({placeholders})"
        cov = self.lake.query(
            sql, list(names), datasets=[ACTION_COVERAGE], partitions={ACTION_COVERAGE: {"symbol": list(names)}}
        )
        for col in ("cover_from", "cover_to", "fetched_at"):
            cov[col] = pd.to_datetime(cov[col], utc=True)
        return cov

    def _record_coverage(
        self,
        names: Sequence[str],
        cover: Mapping[str, tuple[pd.Timestamp, pd.Timestamp]],
        fetched: pd.Timestamp,
        source: str,
    ) -> None:
        """Record what this fetch covered. Only the part no earlier fetch covered is written (R3-05: an
        identical refresh adds nothing), and a symbol's coverage is compacted into one file once it has
        ``COVERAGE_COMPACT_AT`` parts, keeping for every date the earliest fetch that covered it."""
        existing = self._coverage(names)
        rows = []
        for sym in names:
            for action, (lo, hi) in cover.items():
                prior = existing[
                    (existing["symbol"] == sym) & (existing["action"] == action) & (existing["fetched_at"] <= fetched)
                ]
                done = list(zip(prior["cover_from"], prior["cover_to"], strict=True))
                rows += [
                    {
                        "symbol": sym,
                        "action": action,
                        "cover_from": a,
                        "cover_to": b,
                        "fetched_at": fetched,
                        "source": source,
                    }
                    for a, b in _subtract((lo, hi), done)
                ]
        if rows:
            self.lake.write(ACTION_COVERAGE, _coverage_frame(rows), partition_cols=("symbol",))
        for part_dir in self.lake.partition_dirs(ACTION_COVERAGE, {"symbol": list(names)}):
            files = sorted(part_dir.glob("*.parquet"))
            if len(files) >= COVERAGE_COMPACT_AT:
                self._compact_coverage(files)

    def _compact_coverage(self, files: Sequence[Path]) -> None:
        """Rewrite one symbol's coverage as disjoint ranges, each with the earliest fetch that covered it. Runs
        under the store lock; the new file is complete before the old ones go (a reader of a half-done
        compaction sees duplicates, which change no answer)."""
        frame = pd.concat([pd.read_parquet(f) for f in files], ignore_index=True)
        for col in ("cover_from", "cover_to", "fetched_at"):
            frame[col] = pd.to_datetime(frame[col], utc=True)
        rows = []
        for (sym, action), grp in frame.groupby(["symbol", "action"], sort=True):
            done: list[tuple[pd.Timestamp, pd.Timestamp]] = []
            for r in grp.sort_values("fetched_at", kind="stable").itertuples(index=False):
                for a, b in _subtract((r.cover_from, r.cover_to), done):
                    rows.append(
                        {
                            "symbol": sym,
                            "action": action,
                            "cover_from": a,
                            "cover_to": b,
                            "fetched_at": r.fetched_at,
                            "source": r.source,
                        }
                    )
                    done.append((a, b))
        written = set(self.lake.write(ACTION_COVERAGE, _coverage_frame(rows), partition_cols=("symbol",)))
        for f in files:
            if f not in written:
                f.unlink()

    # ---------------------------------------------------------------- reads
    def get_bars(
        self,
        symbols: Sequence[str],
        start: datetime,
        end: datetime,
        timeframe: Timeframe | str,
        *,
        as_of_timestamp: datetime,
        adjustment: Adjustment | str = Adjustment.RAW,
        source: str | None = None,
    ) -> pd.DataFrame:
        """``source``: only what this vendor sent, corporate actions included (R3r8-03): two vendors do not make their
        prices alike, and one that adjusts them already must not be adjusted again by the other's splits. ``ValueError``
        without one where several sent some: their bars are never mixed."""
        adjustment = Adjustment(adjustment)
        as_of = ensure_utc(as_of_timestamp)
        start, end = ensure_utc(start), ensure_utc(end)
        symbols = list(dict.fromkeys(symbols))
        if not symbols or not self.lake.partition_dirs(BARS, {"symbol": symbols}):
            return empty_bars()
        if source is None:
            for name, vendors in self.sources(symbols, timeframe).items():
                if len(vendors) > 1:
                    raise ValueError(
                        f"{name} was fetched from {' and '.join(vendors)}: say whose bars to read (source=)"
                    )
        placeholders = ",".join("?" for _ in symbols)
        # Revision selection happens over ALL known rows first; the window's start is applied afterwards, so a
        # revision that moves a bar out of the window can never resurrect the superseded row. An adjusted read
        # also needs the bars after ``end`` (each dividend's previous close), so ``end`` is applied after
        # adjustment too.
        upper = pd.Timestamp(end) if adjustment == Adjustment.RAW else pd.Timestamp(as_of)
        sql = f"""
            SELECT {", ".join(BAR_COLUMNS)} FROM (
                SELECT *, row_number() OVER (
                    PARTITION BY symbol, timeframe, bar_end ORDER BY knowledge_ts DESC, revision DESC, filename DESC
                ) AS rn
                FROM {BARS}
                WHERE symbol IN ({placeholders}) AND timeframe = ? AND bar_end <= ? AND bar_end <= ?
                  AND knowledge_ts <= ? AND (? IS NULL OR source = ?)
            ) WHERE rn = 1 ORDER BY symbol, bar_end
        """
        params = [*symbols, str(timeframe), upper, as_of, as_of, source, source]
        df = self.lake.query(sql, params, datasets=[BARS], partitions={BARS: {"symbol": symbols}})
        for col in _TS_COLS:
            df[col] = pd.to_datetime(df[col], utc=True).astype("datetime64[us, UTC]")
        assert_point_in_time(df, as_of)
        if adjustment != Adjustment.RAW and not df.empty:
            df = self._adjust(df, as_of, adjustment, source)  # over the full known history (dividend prev-close)
        df = df[(df["bar_start"] >= pd.Timestamp(start)) & (df["bar_end"] <= pd.Timestamp(end))]
        return df.reset_index(drop=True)

    def sources(self, symbols: Sequence[str], timeframe: Timeframe | str = Timeframe.D1) -> dict[str, list[str]]:
        """Which vendors' bars are stored, by symbol."""
        names = list(dict.fromkeys(symbols))
        if not names or not self.lake.partition_dirs(BARS, {"symbol": names}):
            return {}
        sql = f"SELECT DISTINCT symbol, source FROM {BARS} WHERE timeframe = ? ORDER BY symbol, source"
        found = self.lake.query(sql, [str(timeframe)], datasets=[BARS], partitions={BARS: {"symbol": names}})
        out: dict[str, list[str]] = {}
        for symbol, source in zip(found["symbol"], found["source"], strict=True):
            out.setdefault(str(symbol), []).append(str(source))
        return out

    def _stored_actions(self, symbols: Sequence[str]) -> pd.DataFrame:
        if not self.lake.partition_dirs(ACTIONS, {"symbol": list(symbols)}):
            return pd.DataFrame(columns=[*ACTION_COLUMNS, "filename"])
        placeholders = ",".join("?" for _ in symbols)
        sql = f"SELECT {', '.join(ACTION_COLUMNS)}, filename FROM {ACTIONS} WHERE symbol IN ({placeholders})"
        df = self.lake.query(sql, list(symbols), datasets=[ACTIONS], partitions={ACTIONS: {"symbol": list(symbols)}})
        for col in _ACTION_TS:
            df[col] = pd.to_datetime(df[col], utc=True).astype("datetime64[us, UTC]")
        return df

    def get_actions(
        self, symbols: Sequence[str], *, as_of_timestamp: datetime, source: str | None = None
    ) -> pd.DataFrame:
        """The latest version of each action known by ``as_of`` whose ex-date session has begun by then. ``source``:
        only this vendor's."""
        as_of = pd.Timestamp(ensure_utc(as_of_timestamp))
        stored = self._stored_actions(list(dict.fromkeys(symbols))) if symbols else pd.DataFrame()
        if source is not None and not stored.empty:
            stored = stored[stored["source"] == source]
        if stored.empty:
            return pd.DataFrame(columns=ACTION_COLUMNS)
        known = stored[(stored["knowledge_ts"] <= as_of) & (stored["ex_date"] <= as_of)]
        latest = known.sort_values(["knowledge_ts", "revision", "filename"]).drop_duplicates(ACTION_KEY, keep="last")
        live = [
            not is_tombstone(str(a), float(r), float(m))
            for a, r, m in zip(latest["action"], latest["ratio"], latest["amount"], strict=True)
        ]
        latest = latest[np.asarray(live, dtype=bool)] if len(latest) else latest
        return latest.sort_values(["symbol", "ex_date"])[ACTION_COLUMNS].reset_index(drop=True)

    def _adjust(
        self, bars: pd.DataFrame, as_of: datetime, adjustment: Adjustment, source: str | None = None
    ) -> pd.DataFrame:
        actions = self.get_actions(sorted(bars["symbol"].unique()), as_of_timestamp=as_of, source=source)
        if actions.empty:
            return bars
        out = []
        for symbol, group in bars.groupby("symbol", sort=False):
            g = group.sort_values("bar_end").copy()
            factor = np.ones(len(g))
            vol_factor = np.ones(len(g))
            closes = g["close"].to_numpy(dtype=float)
            ends = g["bar_end"].dt.tz_convert("UTC").dt.tz_localize(None).to_numpy(dtype="datetime64[us]")
            for act in actions[actions["symbol"] == symbol].itertuples(index=False):
                ex = np.datetime64(pd.Timestamp(act.ex_date).tz_convert("UTC").tz_localize(None), "us")
                before = ends <= ex  # bars that ended before the ex-date session began
                if act.action == "split" and act.ratio > 0:
                    factor[before] /= act.ratio
                    vol_factor[before] *= act.ratio
                elif act.action == "dividend" and adjustment == Adjustment.TOTAL_RETURN and act.amount > 0:
                    idx = np.flatnonzero(before)
                    if idx.size and closes[idx[-1]] > 0:
                        factor[before] *= max(0.0, 1.0 - act.amount / closes[idx[-1]])
            for col in _PRICES:
                g[col] = g[col].to_numpy(dtype=float) * factor
            g["volume"] = g["volume"].to_numpy(dtype=float) * vol_factor
            out.append(g)
        return pd.concat(out, ignore_index=True)


_NS = pd.Timedelta(1, "ns")


def _coverage_frame(rows: list[dict[str, object]]) -> pd.DataFrame:
    frame = pd.DataFrame(rows, columns=COVERAGE_COLUMNS)
    for col in ("cover_from", "cover_to", "fetched_at"):
        frame[col] = utc_column(frame[col], col)
    return frame


def _subtract(
    interval: tuple[pd.Timestamp, pd.Timestamp], covered: Sequence[tuple[pd.Timestamp, pd.Timestamp]]
) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """The parts of the closed ``interval`` that lie in none of the closed ``covered`` ranges."""
    pieces = [interval]
    for c_lo, c_hi in covered:
        nxt = []
        for lo, hi in pieces:
            if c_hi < lo or c_lo > hi:
                nxt.append((lo, hi))
                continue
            if lo < c_lo:
                nxt.append((lo, c_lo - _NS))
            if c_hi < hi:
                nxt.append((c_hi + _NS, hi))
        pieces = nxt
    return pieces
