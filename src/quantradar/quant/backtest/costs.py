"""Transaction and carry costs (P3-05). One ``CostModel`` serves the backtester and, in Phase 4, the
``SimulatedPaperBroker``, so research and paper trading pay the same.

Per fill: commission (bps of notional plus per-share, with a per-order minimum), half the bid-ask spread,
slippage, and square-root market impact ``impact_coef * sigma * sqrt(qty / ADV)`` (sigma: daily return
volatility; ADV: average daily volume, both measured over the bars before the decision). Per day held:
short borrow on short notional and funding on any notional (perpetual futures).

Defaults are deliberately non-zero. A model with no per-fill friction (commission, spread, slippage and
impact all zero, whatever the carry) is refused unless ``research_override`` is set. Certification goes
further: it uses the asset class's default model and fails any model cheaper than that default on any
field, and the report records the model used.
"""

from __future__ import annotations

import math

from pydantic import BaseModel, ConfigDict, Field, model_validator

from quantradar.core.types import AssetClass

_FILL_FIELDS = (
    "commission_bps",
    "commission_per_share",
    "commission_min",
    "half_spread_bps",
    "slippage_bps",
    "impact_coef",
)
_COST_FIELDS = (
    "commission_bps",
    "commission_per_share",
    "commission_min",
    "half_spread_bps",
    "slippage_bps",
    "impact_coef",
    "borrow_bps_annual",
    "funding_bps_daily",
)
FALLBACK_SIGMA = 0.02  # daily volatility assumed before enough history exists (conservative)


class CostModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    commission_bps: float = Field(1.0, ge=0.0, le=1000.0)
    commission_per_share: float = Field(0.0, ge=0.0, le=10.0)
    commission_min: float = Field(0.0, ge=0.0, le=1000.0)
    half_spread_bps: float = Field(2.0, ge=0.0, le=1000.0)
    slippage_bps: float = Field(1.0, ge=0.0, le=1000.0)
    impact_coef: float = Field(0.1, ge=0.0, le=10.0)
    impact_window: int = Field(20, ge=2, le=500)
    borrow_bps_annual: float = Field(50.0, ge=0.0, le=100_000.0)
    funding_bps_daily: float = Field(0.0, ge=0.0, le=1000.0)
    research_override: bool = False

    @model_validator(mode="after")
    def _not_free(self) -> CostModel:
        if self.is_zero and not self.research_override:
            raise ValueError(
                "a cost model with no per-fill friction (commission, spread, slippage and impact all zero) is "
                "refused: trading is never free. Set research_override=True to run it anyway; certification "
                "will record the override and fail the run."
            )
        return self

    @property
    def is_zero(self) -> bool:
        """No per-fill friction: every fill would trade at the reference price for free (carry aside)."""
        return all(getattr(self, f) == 0.0 for f in _FILL_FIELDS)

    def cheaper_than(self, other: CostModel) -> list[str]:
        """The cost fields on which this model charges less than ``other``, and ``impact_window`` when it
        differs (its effect on impact has no direction to compare, so certification pins it)."""
        out = [f for f in _COST_FIELDS if getattr(self, f) < getattr(other, f)]
        return out + (["impact_window"] if self.impact_window != other.impact_window else [])

    @classmethod
    def for_asset_class(cls, asset_class: AssetClass | str, *, perpetual: bool = False) -> CostModel:
        """The default model for an asset class: what certification charges."""
        return cls.crypto(perpetual=perpetual) if AssetClass(asset_class) == AssetClass.CRYPTO else cls.equity()

    @classmethod
    def equity(cls) -> CostModel:
        """US equities through a retail/pro broker: tight spreads, modest borrow."""
        return cls()

    @classmethod
    def crypto(cls, *, perpetual: bool = False) -> CostModel:
        """Crypto spot taker fees; ``perpetual`` adds ~1 bp/day funding."""
        return cls(
            commission_bps=10.0,
            half_spread_bps=2.0,
            slippage_bps=2.0,
            borrow_bps_annual=0.0 if perpetual else 500.0,
            funding_bps_daily=1.0 if perpetual else 0.0,
        )

    @classmethod
    def zero(cls) -> CostModel:
        """Frictionless, for research comparisons only (certification fails it)."""
        return cls(**{f: 0.0 for f in _COST_FIELDS}, research_override=True)

    # ------------------------------------------------------------------ per fill
    def impact_fraction(self, qty: float, sigma: float, adv: float) -> float:
        if self.impact_coef == 0.0 or qty == 0.0:
            return 0.0
        vol = sigma if math.isfinite(sigma) and sigma > 0 else FALLBACK_SIGMA
        participation = abs(qty) / adv if math.isfinite(adv) and adv > 0 else 1.0
        return self.impact_coef * vol * math.sqrt(participation)

    def fill_price(
        self, side: int, ref_price: float, qty: float, sigma: float, adv: float
    ) -> tuple[float, float, float]:
        """(price paid, spread+slippage cost, impact cost) for ``qty`` shares at ``ref_price``; ``side`` is +1 to
        buy and -1 to sell. Costs are in currency and always positive."""
        spread = (self.half_spread_bps + self.slippage_bps) / 1e4
        impact = self.impact_fraction(qty, sigma, adv)
        price = ref_price * (1.0 + side * (spread + impact))
        q = abs(qty)
        return price, q * ref_price * spread, q * ref_price * impact

    def commission(self, qty: float, notional: float) -> float:
        if qty == 0.0:
            return 0.0
        variable = abs(notional) * self.commission_bps / 1e4 + abs(qty) * self.commission_per_share
        return max(variable, self.commission_min)

    # ------------------------------------------------------------------ per day held
    def carry(self, qty: float, price: float, days: float) -> tuple[float, float]:
        """(borrow, funding) paid for holding ``qty`` at ``price`` for ``days`` calendar days."""
        if qty == 0.0 or days <= 0.0:
            return 0.0, 0.0
        notional = abs(qty) * price
        borrow = notional * self.borrow_bps_annual / 1e4 * days / 365.0 if qty < 0 else 0.0
        funding = notional * self.funding_bps_daily / 1e4 * days
        return borrow, funding
