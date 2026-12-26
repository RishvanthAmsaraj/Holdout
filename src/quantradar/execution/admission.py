"""Which strategies may trade real money (SPEC 4.4, layer 3): an admission covers what was certified, no more.

A LIVE order that a strategy decided needs an admission for its strategy id, its exact version, its exact
parameters and its asset class (N-f): a certified parameter set does not let another one trade, and an equity
certification does not let the strategy trade crypto. The admission rests on a certification that

- is the latest one for that key under the default policy, and a PASS;
- was made on data that says what it is and is not synthetic;
- was made on the symbol of the order;
- counted its trials in this data directory's registry (a PASS from an empty registry deflates nothing);
- ends within ``MAX_DATA_AGE`` of now, and not in the future;
- was made with the kinds of orders that this plane places: a backtest that leaves by a protective stop says nothing
  about trading without one (``StrategyIntentEvent`` carries no such levels).

Each is asked again for every order, so a later FAIL, or time passing, stops a running process too. An order that waited
for a person is admitted by whoever approves it, in their process, on the same conditions (``admit_as_ordered``;
R4r2-09): it says which strategy, version and parameters it is from, the last as their hash. Without all
of that, an operator may override with a reason, which is written to the audit vault. An override names the
version, the parameters and the asset class it covers, like a certification, and holds for the verdict it was given
for: a worse one that comes later stops the strategy (R4r1-28). No setting makes an admission unnecessary (R4r1-23).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

from quantradar.core.clock import Clock, SystemClock
from quantradar.core.types import AssetClass
from quantradar.execution.records import Records
from quantradar.execution.risk import ApprovedOrder
from quantradar.quant.audit.trials import DEFAULT_FILE, params_hash

MAX_DATA_AGE = timedelta(days=365)  # a certification on older bars says little about the market now
AHEAD = timedelta(days=1)  # a daily bar may carry the time at which its day ends
NOT_PLACED = ("stop-loss", "take-profit")  # ``CertificationReport.orders`` this plane does not place
_BADNESS = {"PASS": 0, "WARN": 1, "": 2, "FAIL": 3}  # "": no certification at all
Key = tuple[str, str, str, AssetClass]  # strategy id, version, parameter hash, asset class


class Certificate(Protocol):
    """What a stored certification says (``quant.audit.certify.Certified``)."""

    @property
    def verdict(self) -> str: ...
    @property
    def symbols(self) -> tuple[str, ...]: ...
    @property
    def dataset(self) -> str: ...
    @property
    def synthetic(self) -> bool: ...
    @property
    def last_bar(self) -> datetime | None: ...
    @property
    def trial_registry(self) -> str: ...
    @property
    def created_at(self) -> str: ...
    @property
    def orders(self) -> tuple[str, ...]: ...


class Certifications(Protocol):
    def by_hash(
        self, strategy_id: str, version: str, params_hash: str, *, asset_class: str | None = None
    ) -> Certificate | None: ...


class Ordered(Protocol):
    """What an intent says about the strategy behind it."""

    @property
    def strategy_id(self) -> str: ...
    @property
    def strategy_version(self) -> str: ...
    @property
    def strategy_params_hash(self) -> str: ...
    @property
    def asset_class(self) -> AssetClass: ...


class Admittable(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def version(self) -> str: ...
    @property
    def params(self) -> object: ...


@dataclass(frozen=True)
class CertificationOverride:
    """Trade one parameter set of a strategy version in LIVE without a PASS: an operator takes responsibility,
    with a reason."""

    strategy_id: str
    strategy_version: str
    strategy_params_hash: str
    operator: str
    reason: str


@dataclass(frozen=True)
class Admission:
    how: str  # "PASS" or "override:<operator>"
    verdict: str  # the latest one when it was admitted ("": none)


def plain_params(strategy: Admittable) -> dict[str, object]:
    """A strategy's parameters as JSON values: what its trials, certifications and orders are identified by."""
    dump = getattr(strategy.params, "model_dump", None)
    return dict(dump(mode="json")) if callable(dump) else {}


class Admissions:
    """The strategies admitted to LIVE in this process. ``data_dir`` holds the registry their trials are counted in."""

    def __init__(
        self,
        certifications: Certifications | None,
        data_dir: Path,
        *,
        records: Records | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.certifications, self.records = certifications, records
        self.registry = Path(data_dir).expanduser().resolve() / DEFAULT_FILE
        self._clock = clock or SystemClock()
        self._admitted: dict[Key, Admission] = {}

    def admit(
        self, strategy: Admittable, asset_class: AssetClass, *, override: CertificationOverride | None = None
    ) -> list[str]:
        """Admit ``strategy`` for ``asset_class``, or say what blocks it."""
        params = plain_params(strategy)
        return self._admit(
            (strategy.id, strategy.version, params_hash(params), asset_class), {"params": params}, override
        )

    def admit_as_ordered(self, order: Ordered, *, override: CertificationOverride | None = None) -> list[str]:
        """Admit the strategy that ``order`` is from, or say what blocks it."""
        key = (order.strategy_id, order.strategy_version, order.strategy_params_hash, order.asset_class)
        return self._admit(key, {}, override)

    def _admit(self, key: Key, about: Mapping[str, object], override: CertificationOverride | None) -> list[str]:
        found = self._find(key)
        verdict = found.verdict if found else ""
        unmet = self._unmet(found)
        details: dict[str, object] = {
            "strategy_id": key[0],
            "strategy_version": key[1],
            "strategy_params_hash": key[2],
            "asset_class": key[3].value,
            **about,
            "latest_verdict": verdict or None,
        }
        if not unmet:
            assert found is not None
            self._admitted[key] = Admission("PASS", verdict)
            self._record(
                "certification.admitted",
                {**details, "symbols": list(found.symbols), "dataset": found.dataset, "certified_at": found.created_at},
            )
            return []
        if override is None:
            return [f"{key[0]} {key[1]} is not certified for LIVE {key[3].value} trading: {u}" for u in unmet]
        if (override.strategy_id, override.strategy_version, override.strategy_params_hash) != key[:3]:
            return ["the certification override is for another strategy, version or parameter set"]
        if not override.operator.strip() or not override.reason.strip():
            return ["a certification override needs an operator and a reason"]
        self._admitted[key] = Admission(f"override:{override.operator.strip()}", verdict)
        self._record(
            "certification.override",
            {**details, "unmet": unmet, "operator": override.operator.strip(), "reason": override.reason.strip()},
        )
        return []

    def blockers(self, order: ApprovedOrder) -> list[str]:
        """Why ``order``, which a strategy decided, may not go to a live account. Asked for every order."""
        key: Key = (order.strategy_id, order.strategy_version, order.strategy_params_hash, order.asset_class)
        admission = self._admitted.get(key)
        who = f"{order.strategy_id} {order.strategy_version}"
        if admission is None:
            what = f"parameters {order.strategy_params_hash or '(not given)'}, {order.asset_class.value}"
            return [f"{who} was not admitted for LIVE with this version, parameters and asset class ({what})"]
        found = self._find(key)
        if admission.how != "PASS":
            now = found.verdict if found else ""
            if _BADNESS.get(now, 3) <= _BADNESS.get(admission.verdict, 3):
                return []
            given = admission.verdict or "no certification at all"
            return [f"{who}: the override was given for {given}, and its latest certification is {now} by now"]
        out = [f"{who} is no longer certified for LIVE: {u}" for u in self._unmet(found)]
        if found is not None and order.symbol not in found.symbols:
            out.append(f"{who} was not certified on {order.symbol} (certified on {', '.join(found.symbols) or 'none'})")
        return out

    def _find(self, key: Key) -> Certificate | None:
        if self.certifications is None:
            return None
        return self.certifications.by_hash(*key[:3], asset_class=key[3].value)

    def _unmet(self, found: Certificate | None) -> list[str]:
        if found is None:
            return ["no certification of this version and these parameters under the default policy"]
        out = []
        if found.verdict != "PASS":
            out.append(f"its latest certification is {found.verdict}, not PASS")
        if not found.dataset:
            out.append("it was certified on data without a label: certify it with dataset=, saying what the data is")
        elif found.synthetic:
            out.append(f"it was certified on synthetic data ({found.dataset})")
        if Path(found.trial_registry) != self.registry:
            named = found.trial_registry or "no registry it names"
            out.append(f"its trials were counted in {named}, not in this data directory's registry ({self.registry})")
        if found.last_bar is None:
            out.append("it does not say when its data ends")
        elif self._clock.now() - found.last_bar > MAX_DATA_AGE:
            out.append(f"its data ends on {found.last_bar:%Y-%m-%d}, more than {MAX_DATA_AGE.days} days ago")
        elif found.last_bar - self._clock.now() > AHEAD:
            out.append(f"its data ends on {found.last_bar:%Y-%m-%d}, which is still to come")
        if missing := [kind for kind in NOT_PLACED if kind in found.orders]:
            out.append(f"it was certified with {' and '.join(missing)} orders, which are not placed here")
        return out

    def _record(self, kind: str, payload: dict[str, object]) -> None:
        """Real money rests on it, so it is in the vault before anything is ordered."""
        if self.records is not None:
            self.records.put(kind, payload)
            self.records.flush()
