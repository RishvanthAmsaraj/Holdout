"""The trial registry (P3-10, P3-13): everything ever tried for a strategy family.

The Deflated Sharpe Ratio needs the number of trials behind a selected strategy, and the overfitting tests need
their returns; under-counting them is the classic way a backtest overfits quietly. So the runner and the engine
record every evaluation here, and certification reads the search from here instead of trusting the caller.

**What a trial is.** A parameter set (validated, defaults included: ``canonical_params``) run by one version of the
code. The same trial on new data is not a new one. Editing the code is a search like turning a parameter (R3r7-06),
so each version of the code is a trial of its own, unless it did the same: an evaluation that made the same fills as
an earlier one of the same parameters on the same data (``outcome``) is that trial again, whatever was edited (a
comment, a refactoring, an upgraded library). Code that cannot be verified has a new version at every run, so only
its outcomes tell its trials apart. An evaluation that raised gave nothing to choose from: it never adds a version.

**What is kept.** For every evaluation: the data's fingerprint, and one of the bars alone (``bars_hash``: a radar
overlay's base is searched on the bars, the overlay on the bars and a radar history, and certification must see
both on the same bars, R3r4-01); the terms (costs and engine settings) and the net returns, so PBO and the
selection cover every run on those bars, also those of code that no longer exists (``search_on``); and where it came
from: ``search`` (the runner), ``engine`` (a direct ``BacktestEngine.run``, so a notebook search is counted where it
happens, R3r3-01), ``certify`` (a certification's own candidates, which never count as the search that chose them)
or ``raw`` (raw target weights, ``run_targets``: no strategy stands behind them, so they are filed under
``RAW_FAMILY`` with each symbol's first and last bar, and certification warns on bars that overlap those: R3r5-06,
R3r6-04). Selecting the best of one parameter set across many datasets is a search the DSR does not deflate, so
certification reports how many datasets the families behind a strategy have seen and warns past one. The same symbols
some time later are not another dataset (``course``): a certificate is made again as time passes, and that is no
choice among datasets. Nor is the beginning of the bars that are certified, with the rest of them kept back (R5f-03).

**Composites.** A radar overlay or an ensemble is a family of its own whose members are families too: the trials
behind it are its own and, recursively, its members' (``families_of``). Every evaluation of a composite also has a
row for each member configuration under the member's family (``member_of`` names the family it sits in directly,
N3; ``evaluation`` the composite's own row, R3r5-01): tuning a base through an overlay is a search of that base.
When the composite (or one around it) is certified, those rows are already counted as its own trials and are not
counted twice (``count_all``).

Rows from before a column existed are completed once, when a registry is first opened by this version. One SQLite
file (WAL) in the data directory (``TrialRegistry.default()``), shared by every research process.
"""

from __future__ import annotations

import json
import math
import sqlite3
import zlib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np

from quantradar.core.storage.sqlite import Migration, connect, migrate, rollback_quietly, session
from quantradar.quant.audit.fingerprints import (
    bars_extent,
    begins,
    canonical_params,
    continues,
    course,
    data_fingerprint,
    overlaps,
    params_hash,
    terms_hash,
)

__all__ = [
    "RAW_FAMILY",
    "Member",
    "Search",
    "Trial",
    "TrialKey",
    "TrialRegistry",
    "bars_extent",
    "canonical_params",
    "course",
    "data_fingerprint",
    "families_of",
    "member_rows",
    "members_of",
    "overlaps",
    "params_hash",
    "terms_hash",
]

NAMESPACE = "trials"
DEFAULT_FILE = Path("research") / "trials.db"  # under the configured data directory
MIGRATIONS = [
    Migration(
        1,
        "trial registry",
        """
CREATE TABLE trials (
    id INTEGER PRIMARY KEY,
    family TEXT NOT NULL,
    params_hash TEXT NOT NULL,
    params_json TEXT NOT NULL,
    dataset TEXT NOT NULL,
    seed INTEGER,
    n_bars INTEGER,
    sharpe REAL,
    created_at TEXT NOT NULL
);
CREATE INDEX trials_family ON trials(family, params_hash);
""",
    ),
    Migration(
        2,
        "dataset fingerprints",
        """
ALTER TABLE trials ADD COLUMN data_hash TEXT;
CREATE INDEX trials_family_data ON trials(family, data_hash);
""",
    ),
    Migration(
        3,
        "where each evaluation came from",
        """
ALTER TABLE trials ADD COLUMN source TEXT NOT NULL DEFAULT 'search';
""",
    ),
    Migration(
        4,
        "bar fingerprints (the data without its radar history)",
        """
ALTER TABLE trials ADD COLUMN bars_hash TEXT;
CREATE INDEX trials_family_bars ON trials(family, bars_hash);
""",
    ),
    Migration(
        5,
        "member configurations of composite evaluations",
        """
ALTER TABLE trials ADD COLUMN member_of TEXT;
""",
    ),
    Migration(
        6,
        "one-time data fixes",
        """
CREATE TABLE trials_backfill (name TEXT PRIMARY KEY, done_at TEXT NOT NULL);
""",
    ),
    Migration(
        7,
        "the code that ran, what it did, and what it returned",
        """
ALTER TABLE trials ADD COLUMN evaluation INTEGER;
ALTER TABLE trials ADD COLUMN version TEXT NOT NULL DEFAULT '';
ALTER TABLE trials ADD COLUMN code TEXT NOT NULL DEFAULT '';
ALTER TABLE trials ADD COLUMN outcome TEXT;
ALTER TABLE trials ADD COLUMN terms TEXT;
ALTER TABLE trials ADD COLUMN returns BLOB;
CREATE INDEX trials_evaluation ON trials(evaluation);
""",
    ),
    Migration(
        8,
        "which symbols, and how they moved when",
        """
ALTER TABLE trials ADD COLUMN course TEXT;
""",
    ),
]
SOURCES = ("search", "engine", "certify", "raw")
RAW_FAMILY = "(raw targets)"  # not a strategy id: raw-weight backtests no strategy stands behind (R3r5-06)
_Used = tuple[str, dict[str, Any], float]  # a dataset: its fingerprint, its ``course``, and when it was first used
_BARS = "COALESCE(bars_hash, data_hash)"  # an evaluation from before bar fingerprints counts by its data's
_COMPLETED: set[Path] = set()  # registries whose older rows this process knows to be complete


class Member(NamedTuple):
    """One member configuration of a composite: its family, parameters, the family it sits in, and its version."""

    family: str
    params: dict[str, Any]
    parent: str
    version: str = ""


class TrialKey(NamedTuple):
    """What identifies a trial: the parameters, and the code they ran on (``TrialRegistry.record``)."""

    family: str
    params_hash: str
    code: str


def families_of(strategy: Any) -> list[tuple[str, dict[str, Any]]]:
    """``(family, validated parameters)`` of every member of a composite strategy at any depth (a radar
    overlay's base, an ensemble's members), outermost first, not the strategy itself: each is a family whose
    search can sit behind the composite's parameters (R3r4-01)."""
    return [(m.family, m.params) for m in member_rows(strategy)]


def member_rows(strategy: Any) -> list[Member]:
    """Every member of a composite at any depth, with the family each sits in directly (N3: an overlay's base
    inside an ensemble sits in the overlay)."""
    from quantradar.quant.strategies.base import params_of

    out: list[Member] = []
    for member in getattr(strategy, "components", lambda: ())():
        version = str(getattr(member, "version", ""))
        out.append(Member(str(member.id), params_of(member), str(strategy.id), version))
        out.extend(member_rows(member))
    return out


def members_of(strategy_id: str, params: Mapping[str, Any]) -> list[Member]:
    """The member configurations behind an evaluation of ``strategy_id`` with ``params`` (``member_rows`` of the
    strategy they build; none for a plain strategy, or when the parameters do not build one)."""
    from quantradar.quant.strategies import build_strategy

    try:
        return member_rows(build_strategy(strategy_id, **dict(params)))
    except (KeyError, ValueError, TypeError):
        return []


@dataclass(frozen=True)
class Trial:
    family: str
    params: dict[str, Any]
    dataset: str
    seed: int | None
    n_bars: int | None
    sharpe: float | None
    data_hash: str | None = None
    member_of: str | None = None  # the family this configuration sat in directly when evaluated (R3r5-01, N3)
    code: str = ""


@dataclass
class Search:
    """What was tried on one set of bars: the net returns of every distinct outcome, and per family the trials
    whose returns are not on record under the same terms (so nothing can compare them)."""

    returns: dict[str, np.ndarray] = field(default_factory=dict)  # by outcome
    unseen: dict[str, int] = field(default_factory=dict)  # by family


def _pack(returns: np.ndarray | None) -> bytes | None:
    return None if returns is None else zlib.compress(np.asarray(returns, dtype="<f4").tobytes(), 6)


def _unpack(blob: bytes) -> np.ndarray:
    return np.frombuffer(zlib.decompress(blob), dtype="<f4").astype(float)


def _old_outcome(sharpe: float | None) -> str | None:
    """What stands in for the outcome of an evaluation from before outcomes were kept: its Sharpe ratio."""
    return None if sharpe is None else f"sharpe:{sharpe:.9g}"


class TrialRegistry:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        migrate(self.path, MIGRATIONS, namespace=NAMESPACE)
        if self.path not in _COMPLETED:
            self._complete("members", _add_member_rows)
            self._complete("trials", _tell_old_trials_apart)
            _COMPLETED.add(self.path)

    @contextmanager
    def _writing(self) -> Iterator[sqlite3.Connection]:
        """A write transaction taken up front, so what it reads cannot change before it writes."""
        conn = connect(self.path)
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            rollback_quietly(conn)
            raise
        finally:
            conn.close()

    def _complete(self, name: str, fill_in: Any) -> None:
        """Complete older rows, once per registry, whichever process opens it first."""
        done = "SELECT 1 FROM trials_backfill WHERE name = ?"
        with session(self.path) as conn:
            if conn.execute(done, (name,)).fetchone():
                return
        with self._writing() as conn:
            if not conn.execute(done, (name,)).fetchone():
                fill_in(conn)
                conn.execute("INSERT INTO trials_backfill VALUES (?, ?)", (name, datetime.now(UTC).isoformat()))

    @classmethod
    def default(cls) -> TrialRegistry:
        """The registry in the configured data directory (``QR_DATA_DIR``): the one every research run and
        every certification uses unless told otherwise. The path is made absolute here (a relative data
        directory is taken from the current directory), and reports record that absolute path; set
        ``QR_DATA_DIR`` to an absolute path so research and certification find the same registry from anywhere."""
        return cls(cls.default_path())

    @staticmethod
    def default_path() -> Path:
        """Where ``default()`` puts the registry (absolute), without creating it."""
        from quantradar.core.config import load_settings

        return Path(load_settings().data_dir).expanduser().resolve() / DEFAULT_FILE

    @staticmethod
    def default_depends_on_cwd() -> bool:
        """Whether ``default()`` would find a different registry from another working directory (a relative
        ``QR_DATA_DIR``): certification warns, because research run elsewhere would not be counted."""
        from quantradar.core.config import load_settings

        return not Path(load_settings().data_dir).expanduser().is_absolute()

    # ------------------------------------------------------------------ writing
    def record(
        self,
        family: str,
        params: Mapping[str, Any],
        *,
        dataset: str = "",
        seed: int | None = None,
        n_bars: int | None = None,
        sharpe: float | None = None,
        data_hash: str | None = None,
        source: str = "search",
        bars_hash: str | None = None,
        members: Sequence[Member] = (),
        version: str = "",
        outcome: str | None = None,
        terms: str | None = None,
        returns: np.ndarray | None = None,
        course: Mapping[str, Any] | None = None,
    ) -> list[TrialKey]:
        """Log one evaluation of ``family`` with ``params`` (canonical) by the code ``version``, and say which
        trials it was: its own and, for a composite, each member configuration's (``members``, from ``member_rows``).

        ``outcome`` identifies what the run did (``BacktestResult.outcome``); without one the evaluation gave no
        result. ``returns`` are its net returns under ``terms`` (``terms_hash``). ``course``: that of its bars."""
        if source not in SOURCES:
            raise ValueError(f"source must be one of {SOURCES}, not {source!r}")
        clean = None if sharpe is None or not math.isfinite(sharpe) else float(sharpe)
        told = None if course is None else json.dumps(course, sort_keys=True)
        shared = (dataset, seed, n_bars, datetime.now(UTC).isoformat(), data_hash, source, bars_hash, told)
        insert = """INSERT INTO trials (family, params_hash, params_json, version, code, member_of, evaluation, sharpe,
                    outcome, terms, returns, dataset, seed, n_bars, created_at, data_hash, source, bars_hash, course)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""
        key = params_hash(params)
        with self._writing() as conn:
            twin = _twin(conn, family, key, data_hash, outcome, clean)
            code = str(twin["code"]) if twin else _code(conn, family, key, version, data_hash, outcome)
            kept = conn.execute(
                """SELECT 1 FROM trials WHERE family = ? AND params_hash = ? AND data_hash IS ? AND outcome IS ?
                   AND terms IS ? AND returns IS NOT NULL LIMIT 1""",
                (family, key, data_hash, outcome, terms),
            ).fetchone()
            blob = None if kept else _pack(returns)
            text = json.dumps(params, sort_keys=True, default=str)
            main = (family, key, text, version, code, None, None, clean, outcome, terms, blob, *shared)
            evaluation = conn.execute(insert, main).lastrowid
            conn.execute("UPDATE trials SET evaluation = id WHERE id = ?", (evaluation,))
            keys = [TrialKey(family, key, code)]
            for m in members:
                member = params_hash(m.params)
                code = _member_code(conn, m, member, twin)
                text = json.dumps(m.params, sort_keys=True, default=str)
                row = (m.family, member, text, m.version, code, m.parent, evaluation, None, None, None, None, *shared)
                conn.execute(insert, row)
                keys.append(TrialKey(m.family, member, code))
        return keys

    # ------------------------------------------------------------------ counting
    def count(self, family: str, *, not_member_of: Sequence[str] = ()) -> int:
        """Distinct trials of ``family`` (at least 1 once anything was evaluated), directly or as a member of a
        composite; rows recorded as members of the composites ``not_member_of`` left out."""
        return len(self.trials_on(family, not_member_of=not_member_of))

    def count_all(self, families: Sequence[str]) -> int:
        """Trials behind a composite: those of each distinct family, summed. A member configuration recorded as
        part of one of these composites' evaluations is that evaluation, already counted under the composite, so
        it is not counted again under the member's family (R3r5-01)."""
        distinct = list(dict.fromkeys(families))
        return sum(self.count(f, not_member_of=distinct) for f in distinct)

    def versions(self, families: Sequence[str]) -> int:
        """How many versions of the code of ``families`` decided something of their own; the family with the most."""
        return max((len({code for _, code in self.trials_on(f)}) for f in families), default=0)

    def datasets(self, family: str, *, of: str | None = None) -> int:
        """Distinct datasets (by fingerprint) the family has been evaluated on as itself (a member row carries
        its composite's data, radar history included, which says nothing about the member's own). Those that are the
        beginning of the one with the fingerprint ``of`` do not count."""
        return len(_kinds(self._used("data_hash", family, "AND member_of IS NULL"), of))

    def bar_sets(self, family: str, *, of: str | None = None) -> int:
        """Distinct sets of bars (radar histories aside) the family has been evaluated on; ``of`` as in ``datasets``."""
        return len(_kinds(self._used(_BARS, family), of))

    def _used(self, fingerprint: str, family: str | None = None, only: str = "") -> list[_Used]:
        """The data behind the family's trials (None: every family's): each one's fingerprint, ``course`` and first use,
        oldest first."""
        with session(self.path) as conn:
            rows = conn.execute(
                f"""SELECT {fingerprint}, MAX(course), MIN(created_at) FROM trials
                    WHERE family = COALESCE(?, family) AND {fingerprint} IS NOT NULL {only}
                    GROUP BY {fingerprint} ORDER BY MIN(created_at), MIN(id)""",  # noqa: S608
                (family,),
            ).fetchall()
        out = []
        for name, told, used in rows:
            own = json.loads(told or "{}")
            if own and fingerprint == _BARS:  # what the radar said is no part of the bars
                own["radar"] = {}
            out.append((str(name), own, datetime.fromisoformat(str(used)).timestamp()))
        return out

    def tried_before(self, family: str, bars_hash: str, *, not_member_of: Sequence[str] = ()) -> list[dict[str, Any]]:
        """Parameter sets of ``family`` that gave a result on the bars ``bars_hash`` as they were earlier (``course``),
        or on a beginning of them, and were not tried on them as they are now. Oldest first. ``not_member_of``: tried
        as a member of these composites says nothing, on either."""
        used = self._used(_BARS, family)
        if all(name != bars_hash for name, _, _ in used):  # it was not run on them yet, but others were
            used += [row for row in self._used(_BARS) if row[0] == bars_hash]
        earlier = {h for kind in _kinds(used) if bars_hash in kind for h in kind} | _beginnings(used, bars_hash)
        earlier.discard(bars_hash)
        with session(self.path) as conn:
            gave_a_result = conn.execute(
                """SELECT t.params_hash, COALESCE(t.bars_hash, t.data_hash), t.params_json, t.member_of FROM trials t
                   JOIN trials e ON e.id = t.evaluation
                   WHERE t.family = ? AND (e.outcome IS NOT NULL OR e.sharpe IS NOT NULL) ORDER BY t.id""",
                (family,),
            ).fetchall()
        now = {p for p, _ in self.trials_on(family, bars_hash=bars_hash, not_member_of=not_member_of)}
        before = {
            str(p): str(params)
            for p, h, params, composite in gave_a_result
            if h in earlier and p not in now and composite not in not_member_of
        }
        return [json.loads(params) for params in before.values()]

    def composites_of(self, families: Sequence[str]) -> list[str]:
        """The composites that were evaluated with one of ``families`` in them, at any depth."""
        found, ask = list(dict.fromkeys(families)), list(families)
        with session(self.path) as conn:
            while ask:
                rows = conn.execute(
                    f"""SELECT DISTINCT member_of FROM trials WHERE member_of IS NOT NULL
                        AND family IN ({",".join("?" * len(ask))}) ORDER BY 1""",  # noqa: S608
                    ask,
                ).fetchall()
                ask = [str(r[0]) for r in rows if str(r[0]) not in found]
                found += ask
        return found[len(dict.fromkeys(families)) :]

    def saw(self, symbols: Sequence[str], since: datetime) -> int:
        """How many variants, of any family, were run on bars of one of ``symbols`` that go on to ``since`` or later,
        whatever else the data held and wherever it began (R5f-04)."""
        with session(self.path) as conn:
            row = conn.execute(
                f"""SELECT COUNT(*) FROM (SELECT DISTINCT family, params_hash FROM trials
                    WHERE member_of IS NULL AND data_hash IN (
                        SELECT data_hash FROM
                            (SELECT data_hash, MAX(course) AS told FROM trials WHERE course IS NOT NULL GROUP BY 1)
                        WHERE json_extract(told, '$.to') >= ? AND EXISTS (
                            SELECT 1 FROM json_each(told, '$.symbols')
                            WHERE value IN ({",".join("?" * len(symbols))}))))""",  # noqa: S608
                (int(since.timestamp()), *symbols),
            ).fetchone()
        return int(row[0])

    def trials_on(
        self,
        family: str,
        *,
        bars_hash: str | None = None,
        exclude_source: str | None = None,
        not_member_of: Sequence[str] = (),
    ) -> set[tuple[str, str]]:
        """The trials of ``family``, as (parameter hash, code), evaluated on the bars ``bars_hash`` (None: on any),
        with or without a radar history, directly or as a composite's member; ``exclude_source`` and rows recorded
        as members of the composites ``not_member_of`` left out."""
        where, args = _where(family, None, bars_hash, exclude_source, not_member_of)
        with session(self.path) as conn:
            rows = conn.execute(f"SELECT DISTINCT params_hash, code FROM trials {where}", args)  # noqa: S608
            return {(str(p), str(c)) for p, c in rows}

    def evaluations(
        self,
        family: str,
        *,
        data_hash: str | None = None,
        bars_hash: str | None = None,
        exclude_source: str | None = None,
        not_member_of: Sequence[str] = (),
    ) -> int:
        """Evaluations of ``family`` (on the data ``data_hash`` or the bars ``bars_hash`` when given;
        ``exclude_source`` and rows recorded as members of the composites ``not_member_of`` left out)."""
        where, args = _where(family, data_hash, bars_hash, exclude_source, not_member_of)
        return self._number(f"SELECT COUNT(*) FROM trials {where}", args)  # noqa: S608

    def _number(self, sql: str, args: Sequence[Any]) -> int:
        with session(self.path) as conn:
            return int(conn.execute(sql, args).fetchone()[0])

    # ------------------------------------------------------------------ what the trials did
    def search_on(self, families: Sequence[str], bars_hash: str, terms: str) -> Search:
        """Everything tried on the bars ``bars_hash`` with one of ``families`` in it, itself or inside a composite,
        by any version of the code: the returns under ``terms`` (float32), one per distinct outcome. A trial whose
        returns under those terms are not on record is ``unseen``; one that never gave a result is neither."""
        distinct = list(dict.fromkeys(families))
        holders = ",".join("?" * len(distinct))
        with session(self.path) as conn:
            rows = conn.execute(
                f"""SELECT t.family, t.params_hash, t.code, e.id, e.outcome, e.sharpe,
                           e.returns IS NOT NULL AND e.terms IS ? AS seen
                    FROM trials t JOIN trials e ON e.id = t.evaluation
                    WHERE t.family IN ({holders}) AND COALESCE(t.bars_hash, t.data_hash) = ?""",  # noqa: S608
                [terms, *distinct, bars_hash],
            ).fetchall()
            first = {str(r["outcome"]): int(r["id"]) for r in reversed(rows) if r["seen"]}
            blobs = {
                outcome: conn.execute("SELECT returns FROM trials WHERE id = ?", (at,)).fetchone()[0]
                for outcome, at in sorted(first.items(), key=lambda item: item[1])
            }
        seen = {(r["family"], r["params_hash"], r["code"]) for r in rows if r["seen"]}
        unseen: dict[str, set[Any]] = {}
        for r in rows:
            key = (r["family"], r["params_hash"], r["code"])
            if key not in seen and (r["outcome"] is not None or r["sharpe"] is not None):
                unseen.setdefault(str(r["family"]), set()).add(key)
        return Search({k: _unpack(b) for k, b in blobs.items()}, {f: len(keys) for f, keys in unseen.items()})

    def tried(self, families: Sequence[str], data_hash: str) -> list[tuple[Trial, np.ndarray]]:
        """What was tried on the bars of ``data_hash`` with ``families``, one trial per distinct outcome with its net
        returns, in the order they were first tried. To look at: nothing is certified from this."""
        marks = ",".join("?" * len(families))
        with session(self.path) as conn:
            rows = conn.execute(
                f"""SELECT * FROM trials WHERE id IN (
                      SELECT MIN(id) FROM trials WHERE returns IS NOT NULL AND family IN ({marks})
                        AND bars_hash IN (SELECT bars_hash FROM trials WHERE data_hash = ?) GROUP BY outcome)
                    ORDER BY id""",  # noqa: S608
                [*families, data_hash],
            ).fetchall()
        return [
            (
                Trial(r["family"], json.loads(r["params_json"]), r["dataset"], r["seed"], r["n_bars"], r["sharpe"]),
                _unpack(r["returns"]),
            )
            for r in rows
        ]

    def sharpes(self, family: str) -> list[float]:
        """The latest recorded Sharpe of each trial of ``family`` itself (for cross-sectional deflation; a member
        row carries no Sharpe of its own)."""
        with session(self.path) as conn:
            rows = conn.execute(
                """SELECT t.sharpe FROM trials t JOIN (
                       SELECT MAX(id) AS id FROM trials
                       WHERE family = ? AND member_of IS NULL GROUP BY params_hash, code
                   ) last ON t.id = last.id WHERE t.sharpe IS NOT NULL""",
                (family,),
            ).fetchall()
        return [float(r[0]) for r in rows]

    def trials(self, family: str) -> list[Trial]:
        """Every evaluation of ``family``, oldest first."""
        with session(self.path) as conn:
            rows = conn.execute(
                """SELECT params_json, dataset, seed, n_bars, sharpe, data_hash, member_of, code FROM trials
                   WHERE family = ? ORDER BY id""",
                (family,),
            ).fetchall()
        return [Trial(family, json.loads(r[0]), *tuple(r)[1:]) for r in rows]


def _beginnings(used: Sequence[_Used], of: str | None) -> set[str]:
    """The fingerprints of those that are the beginning of the data ``of``."""
    whole = next(((told, at) for name, told, at in used if name == of), None)
    return set() if whole is None else {name for name, told, at in used if begins(told, at, *whole)}


def _kinds(used: Sequence[_Used], of: str | None = None) -> list[list[str]]:
    """The datasets, oldest first: those that are the first of their kind some time later stand with it, every other one
    stands alone. Those that are the beginning of ``of`` are left out."""
    firsts: list[tuple[dict[str, Any], float]] = []
    out: list[list[str]] = []
    begun = _beginnings(used, of)
    for name, own, at in used:
        if name in begun:
            continue
        kind = next((k for k, (first, then) in enumerate(firsts) if continues(own, at, first, then)), None)
        if kind is None:
            firsts.append((own, at))
            out.append([name])
        else:
            out[kind].append(name)
    return out


def _where(
    family: str,
    data_hash: str | None,
    bars_hash: str | None,
    exclude_source: str | None,
    not_member_of: Sequence[str],
) -> tuple[str, list[Any]]:
    sql, args = "WHERE family = ?", [family]
    for clause, value in (("data_hash = ?", data_hash), (f"{_BARS} = ?", bars_hash), ("source != ?", exclude_source)):
        if value is not None:
            sql += f" AND {clause}"
            args.append(value)
    if not_member_of:
        sql += f" AND (member_of IS NULL OR member_of NOT IN ({','.join('?' * len(not_member_of))}))"
        args += list(not_member_of)
    return sql, args


# ---------------------------------------------------------------------- which trial an evaluation is
def _twin(
    conn: sqlite3.Connection, family: str, key: str, data_hash: str | None, outcome: str | None, sharpe: float | None
) -> sqlite3.Row | None:
    """The first evaluation of the same parameters on the same data that did the same, if any."""
    if outcome is None:
        return None
    row: sqlite3.Row | None = conn.execute(
        """SELECT code, evaluation FROM trials WHERE family = ? AND params_hash = ? AND data_hash IS ?
           AND member_of IS NULL AND outcome IN (?, ?) ORDER BY id LIMIT 1""",
        (family, key, data_hash, outcome, _old_outcome(sharpe)),
    ).fetchone()
    return row


def _code(
    conn: sqlite3.Connection, family: str, key: str, version: str, data_hash: str | None, outcome: str | None
) -> str:
    """The code to file an evaluation under when none before it did the same: ``version``, or what this version's
    trials of these parameters are filed under already. The same version doing something else on the same data (an
    unseeded random number, a class attribute set between two runs) is told apart by its outcome."""
    if outcome is None:  # it raised: no version of its own
        last = conn.execute(
            "SELECT code FROM trials WHERE family = ? AND params_hash = ? ORDER BY id DESC LIMIT 1", (family, key)
        ).fetchone()
        return str(last["code"]) if last else version
    code = _filed_under(conn, family, key, version)
    other = conn.execute(
        """SELECT 1 FROM trials WHERE family = ? AND params_hash = ? AND data_hash IS ? AND member_of IS NULL
           AND code = ? AND outcome IS NOT NULL LIMIT 1""",
        (family, key, data_hash, code),
    ).fetchone()
    return f"{version}#{outcome[:12]}" if other else code


def _filed_under(conn: sqlite3.Connection, family: str, key: str, version: str) -> str:
    row = conn.execute(
        "SELECT code FROM trials WHERE family = ? AND params_hash = ? AND version = ? ORDER BY id DESC LIMIT 1",
        (family, key, version),
    ).fetchone()
    return str(row["code"]) if row else version


def _member_code(conn: sqlite3.Connection, member: Member, key: str, twin: sqlite3.Row | None) -> str:
    """A member's own outcome is not known. If the composite did what an earlier evaluation did, its members are
    that evaluation's trials; else each is filed under its version."""
    if twin is not None:
        row = conn.execute(
            """SELECT code FROM trials WHERE evaluation = ? AND family = ? AND params_hash = ? AND member_of = ?
               LIMIT 1""",
            (twin["evaluation"], member.family, key, member.parent),
        ).fetchone()
        if row:
            return str(row["code"])
    return _filed_under(conn, member.family, key, member.version)


# ---------------------------------------------------------------------- rows from older registries, completed once
def _add_member_rows(conn: sqlite3.Connection) -> None:
    """Give every composite evaluation recorded without member rows (before migration 5) the ones ``record``
    writes now, so certifying a base counts the search made through the composite, as for new rows (R3r6-05)."""
    rows = conn.execute(
        """SELECT family, params_json, dataset, seed, n_bars, created_at, data_hash, source, bars_hash
           FROM trials t WHERE member_of IS NULL AND family != ? AND NOT EXISTS (
               SELECT 1 FROM trials m WHERE m.member_of = t.family AND m.created_at = t.created_at
               AND m.data_hash IS t.data_hash)""",
        (RAW_FAMILY,),
    ).fetchall()
    composite: dict[str, bool] = {}
    built: dict[tuple[str, str], list[Member]] = {}
    for family, params_json, *evaluation in rows:
        if family not in composite:
            composite[family] = bool(members_of(family, {}))
        if not composite[family]:
            continue
        if (family, params_json) not in built:
            built[family, params_json] = members_of(family, json.loads(params_json))
        conn.executemany(
            """INSERT INTO trials (family, params_hash, params_json, member_of, dataset, seed, n_bars, created_at,
               data_hash, source, bars_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (
                    m.family,
                    params_hash(m.params),
                    json.dumps(m.params, sort_keys=True, default=str),
                    m.parent,
                    *evaluation,
                )
                for m in built[family, params_json]
            ],
        )


def _tell_old_trials_apart(conn: sqlite3.Connection) -> None:
    """Evaluations from before migration 7 name no code and no outcome. The same parameters with another Sharpe
    ratio on the same data were run by other code (or under other terms, which errs on the side of counting), so
    the second such result is filed under ``#2``, the third under ``#3``. A member's row goes with its composite's."""
    seen: dict[tuple[Any, ...], list[str]] = {}  # (family, parameters, data) -> its results, oldest first
    evaluation: dict[tuple[Any, ...], tuple[int, str]] = {}  # (when, data) -> the main row and its code
    rows = conn.execute(
        """SELECT id, family, params_hash, data_hash, sharpe, created_at, evaluation, code FROM trials
           WHERE member_of IS NULL ORDER BY id"""
    ).fetchall()
    for at, family, key, data, sharpe, when, complete, known in rows:
        if complete is not None:
            evaluation[when, data] = (at, known)
            continue
        outcome, code = _old_outcome(sharpe), ""
        if outcome is not None and family != RAW_FAMILY:
            results = seen.setdefault((family, key, data), [])
            if outcome not in results:
                results.append(outcome)
            nth = results.index(outcome) + 1
            code = f"#{nth}" if nth > 1 else ""
        evaluation[when, data] = (at, code)
        conn.execute("UPDATE trials SET evaluation = id, code = ?, outcome = ? WHERE id = ?", (code, outcome, at))
    rows = conn.execute(
        "SELECT id, data_hash, created_at FROM trials WHERE member_of IS NOT NULL AND evaluation IS NULL"
    ).fetchall()
    for at, data, when in rows:
        main, code = evaluation.get((when, data), (at, ""))
        conn.execute("UPDATE trials SET evaluation = ?, code = ? WHERE id = ?", (main, code, at))
