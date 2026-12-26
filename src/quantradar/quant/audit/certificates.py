"""What a certification says and where it is kept (P3-11): the policy its thresholds come from, the report, and the
store the execution plane reads before real money."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import pandas as pd
import yaml
from pydantic import BaseModel, ConfigDict, Field

from quantradar.core.storage.sqlite import Migration, migrate, session
from quantradar.core.types import AssetClass
from quantradar.quant.audit.fingerprints import canonical_params, params_hash
from quantradar.quant.audit.tearsheet import render_html
from quantradar.quant.strategies.base import Strategy

Verdict = Literal["PASS", "WARN", "FAIL"]
# What a verdict means: the engine, the look-ahead audit and the statistics behind it. Raise it whenever one of them
# starts to refuse something it let pass: older verdicts are then no longer what LIVE asks for.
RULES = 5
DEFAULT_POLICY_PATH = Path("config") / "certification.yaml"  # documents the defaults; read only when named


class CertificationPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    dsr_fail_below: float = Field(0.90, ge=0.0, le=1.0)
    dsr_pass_at: float = Field(0.95, ge=0.0, le=1.0)
    pbo_fail_above: float = Field(0.30, ge=0.0, le=1.0)
    pbo_pass_at: float = Field(0.20, ge=0.0, le=1.0)
    regime_sharpe_warn_below: float = -0.5
    regime_min_bars: int = Field(126, ge=10)
    min_trades_warn: int = Field(30, ge=0)
    mintrl_confidence: float = Field(0.95, gt=0.5, lt=1.0)
    cpcv_groups: int = Field(6, ge=3)
    cpcv_test_groups: int = Field(2, ge=1)
    embargo_pct: float = Field(0.01, ge=0.0, le=0.2)
    pbo_partitions: int = Field(16, ge=2)
    lookahead_cuts: int = Field(2, ge=0)
    # share of bars the radar must change, on every symbol (R3r3-02, R3r4-03)
    radar_min_influence: float = Field(0.01, ge=0.0, le=1.0)
    # symbols the look-ahead audit also perturbs one at a time (every symbol is perturbed together in every case)
    audit_max_symbols: int = Field(4, ge=1)
    # decision bars whose features are recomputed from the bars up to them (0: every one, R3r7-01)
    audit_bars: int = Field(0, ge=0)

    @classmethod
    def load(cls, path: Path | str | None = None) -> CertificationPolicy:
        """The policy in ``path``, else the built-in defaults. A file is never picked up from the working
        directory: a laxer ``config/certification.yaml`` elsewhere must not certify (R3r3-05). The defaults are
        the ones ``config/certification.yaml`` documents."""
        if path is None:
            return cls()
        return cls.model_validate(yaml.safe_load(Path(path).read_text()) or {})

    @property
    def policy_hash(self) -> str:
        """Identifies the thresholds and the rules (``RULES``) a verdict was made under: the store honours only the
        default policy's verdicts unless the reader names another."""
        made_under = {"rules": RULES, **self.model_dump()}
        return hashlib.sha256(json.dumps(made_under, sort_keys=True).encode()).hexdigest()[:16]


@dataclass
class CertificationReport:
    strategy_id: str
    strategy_version: str
    params: dict[str, Any]
    verdict: Verdict
    reasons: list[str]
    n_trials: int
    n_versions: int  # versions of the code among them (of the family with the most)
    n_evaluations: int
    n_compared: int  # distinct results PBO and the selection compared
    n_datasets: int
    trial_registry: str  # absolute path of the registry the trial count was read from
    asset_class: str
    costs: dict[str, Any]
    capital: float  # what the costs were worked out for: market impact grows with the square root of an order
    data_hash: str  # what was certified: the data's fingerprint, its label, symbols and span
    dataset: str
    symbols: list[str]
    start: str
    end: str
    radar_signals: dict[str, int]  # per symbol, radar signals delivered by the last decision bar (radar readers)
    radar_influence: float | None  # the lowest per-symbol share of bars the radar changed (radar readers only)
    radar_influence_by_symbol: dict[str, float]  # per symbol, the share of bars the radar changed the target
    perpetual: bool  # certified with perpetual-futures carry
    families: list[str]  # the strategy family and its member families: the trials behind the DSR (R3r4-01)
    parity: Literal["passed", "failed", "no vectorised path"]  # event vs vectorised path on the universe
    policy_hash: str
    n_bars: int
    n_trades: int
    psr: float | None
    dsr: float | None
    pbo: float | None
    median_oos_sharpe: float | None
    min_track_record: float | None
    lookahead: Literal["passed", "failed", "not run"]
    columns: list[dict[str, str]]  # the extra columns the strategy reads, and what each rests on (audit.columns)
    orders: list[str]  # the kinds of orders it decided: market, limit, stop, stop-loss, take-profit
    data_flags: list[str]
    regimes: list[dict[str, Any]]
    metrics: dict[str, Any]
    policy: dict[str, Any]
    equity: list[float] = field(default_factory=list)
    drawdown: list[float] = field(default_factory=list)
    adjusted: bool = True  # the prices have later splits and dividends in them; False: whoever certified says not
    held_back: dict[str, Any] | None = None  # the bars kept back from the choice, how many variants had been run on
    # them by then, and what this one did on them (``app.lab``). It changes no verdict
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    @property
    def params_hash(self) -> str:
        return params_hash(self.params)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    def to_html(self) -> str:
        return render_html(self.to_json())

    def write(self, directory: Path | str) -> tuple[Path, Path]:
        d = Path(directory)
        d.mkdir(parents=True, exist_ok=True)
        stem = f"{self.strategy_id}-{self.params_hash[:10]}"
        j, h = d / f"{stem}.json", d / f"{stem}.html"
        j.write_text(json.dumps(self.to_json(), indent=2, default=str, sort_keys=True))
        h.write_text(self.to_html())
        return j, h


# ------------------------------------------------------------------ stored certifications (read by LIVE)
_MIGRATIONS = [
    Migration(
        1,
        "certifications",
        """
CREATE TABLE certifications (
    id INTEGER PRIMARY KEY,
    strategy_id TEXT NOT NULL,
    strategy_version TEXT NOT NULL,
    params_hash TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ('PASS', 'WARN', 'FAIL')),
    created_at TEXT NOT NULL,
    report_json TEXT NOT NULL
);
CREATE INDEX certifications_key ON certifications(strategy_id, strategy_version, params_hash, id);
""",
    ),
    Migration(
        2,
        "what was certified",
        """
ALTER TABLE certifications ADD COLUMN asset_class TEXT;
ALTER TABLE certifications ADD COLUMN data_hash TEXT;
""",
    ),
    Migration(
        3,
        "the policy a verdict was made under",
        """
ALTER TABLE certifications ADD COLUMN policy_hash TEXT;
""",
    ),
]
DEFAULT_POLICY_HASH = CertificationPolicy().policy_hash


def _utc(stamp: str | None) -> datetime | None:
    """A stored bar time; bars without a zone are UTC."""
    if not stamp:
        return None
    ts = pd.Timestamp(stamp)
    return (ts.tz_localize("UTC") if ts.tz is None else ts.tz_convert("UTC")).to_pydatetime()


@dataclass(frozen=True)
class Certified:
    """A stored verdict and what it was given for: what the execution plane asks before real money (N-f). A fact
    the stored report lacks (a row from before it was recorded) is empty or None, never a guess."""

    verdict: Verdict
    asset_class: str
    symbols: tuple[str, ...]
    dataset: str  # the data's label; "" when nobody said what the data was
    last_bar: datetime | None
    trial_registry: str  # the registry its trial count came from
    created_at: str
    orders: tuple[str, ...] = ()  # the kinds of orders it was made with

    @property
    def synthetic(self) -> bool:
        return "synthetic" in self.dataset.lower()


class CertificationStore:
    """The latest certification per (strategy, version, parameters). The execution plane reads it: LIVE
    refuses a strategy whose exact version and parameters have no PASS unless an override is logged.

    Parameters are keyed by their validated form, so a lookup by partial or explicit parameters finds the
    same row, and a version is tied to the strategy's code (``BaseStrategy.version``)."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        migrate(self.path, _MIGRATIONS, namespace="certifications")

    def save(self, report: CertificationReport) -> None:
        with session(self.path) as conn:
            conn.execute(
                """INSERT INTO certifications (strategy_id, strategy_version, params_hash, verdict, created_at,
                   report_json, asset_class, data_hash, policy_hash) VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    report.strategy_id,
                    report.strategy_version,
                    report.params_hash,
                    report.verdict,
                    report.created_at,
                    json.dumps({k: v for k, v in report.to_json().items() if k not in ("equity", "drawdown")}),
                    report.asset_class,
                    report.data_hash,
                    report.policy_hash,
                ),
            )

    def latest(
        self,
        strategy_id: str,
        version: str,
        params: Mapping[str, Any],
        *,
        asset_class: str | None = None,
        policy_hash: str | None = DEFAULT_POLICY_HASH,
    ) -> Verdict | None:
        """The latest verdict for these parameters (see ``find``)."""
        found = self.find(strategy_id, version, params, asset_class=asset_class, policy_hash=policy_hash)
        return found.verdict if found else None

    def find(
        self,
        strategy_id: str,
        version: str,
        params: Mapping[str, Any],
        *,
        asset_class: str | None = None,
        policy_hash: str | None = DEFAULT_POLICY_HASH,
    ) -> Certified | None:
        """The latest certification for these parameters (completed with their defaults) at this exact version,
        made for ``asset_class`` when one is given (the execution plane passes the class it trades), under the
        default certification policy unless ``policy_hash`` names another (``None``: any policy). A verdict made
        under a laxer policy is never what LIVE reads (R3r3-05)."""
        digest = params_hash(canonical_params(strategy_id, params))
        return self.by_hash(strategy_id, version, digest, asset_class=asset_class, policy_hash=policy_hash)

    def by_hash(
        self,
        strategy_id: str,
        version: str,
        params_hash: str,
        *,
        asset_class: str | None = None,
        policy_hash: str | None = DEFAULT_POLICY_HASH,
    ) -> Certified | None:
        """``find``, for whoever has the parameters' hash only: an order says no more of them."""
        query = """SELECT verdict, asset_class, created_at, report_json FROM certifications
                   WHERE strategy_id = ? AND strategy_version = ? AND params_hash = ?"""
        args: list[Any] = [strategy_id, version, params_hash]
        if policy_hash is not None:
            query += " AND policy_hash = ?"
            args.append(policy_hash)
        if asset_class is not None:
            query += " AND asset_class = ?"
            args.append(str(AssetClass(asset_class)))
        with session(self.path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(query + " ORDER BY id DESC LIMIT 1", args).fetchone()
        if row is None:
            return None
        report = json.loads(row["report_json"])
        return Certified(
            verdict=row["verdict"],
            asset_class=row["asset_class"] or "",
            symbols=tuple(str(sym) for sym in report.get("symbols") or ()),
            dataset=str(report.get("dataset") or ""),
            last_bar=_utc(report.get("end")),
            trial_registry=str(report.get("trial_registry") or ""),
            created_at=row["created_at"],
            orders=tuple(str(kind) for kind in report.get("orders") or ()),
        )

    def latest_for(
        self, strategy: Strategy, *, asset_class: str | None = None, policy_hash: str | None = DEFAULT_POLICY_HASH
    ) -> Verdict | None:
        """The latest verdict for a built strategy: its id, current version and validated parameters."""
        return self.latest(
            strategy.id,
            strategy.version,
            strategy.params.model_dump(mode="json"),
            asset_class=asset_class,
            policy_hash=policy_hash,
        )
