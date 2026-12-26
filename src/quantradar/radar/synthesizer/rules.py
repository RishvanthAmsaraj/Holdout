"""Deterministic, explainable signal synthesis with no LLM.

Features (each clipped to [-1, 1], then weighted):

* ``momentum_z``: the 24h return as a z-score against the volatility of recent hourly returns (a fixed 5%
  daily scale when there are too few closes), ``trend_hourly`` over the recent hourly closes, and
  ``volume_z``, a volume spike that amplifies the direction of the move;
* ``news_sentiment`` / ``social_sentiment``: VADER plus an in-repo finance lexicon; ``mention_velocity``;
* ``insider_net`` (Form 4 purchases minus sales), ``congress_net`` and a contrarian Fear & Greed read.

The score's sign is the direction and its magnitude the conviction. A directional call needs the score
past a threshold AND support from at least two independent source types (the legacy prompt's rule, now
enforced in code); a neutral signal carries conviction 0 and says which test failed. Items flagged by the
sanitiser carry no weight. Identical input gives byte-identical output.
"""

from __future__ import annotations

import hashlib
import itertools
import math
from dataclasses import dataclass
from typing import ClassVar

from quantradar.core.events import Levels, Provenance, RadarSignalEvent
from quantradar.core.ids import ulid_for
from quantradar.core.types import AssetClass, Direction
from quantradar.radar.context import SymbolContext
from quantradar.radar.sanitize import to_number
from quantradar.radar.synthesizer.lexicon import Lexicon, default_lexicon


@dataclass(frozen=True)
class RuleWeights:
    momentum: float = 0.35
    trend: float = 0.20
    volume: float = 0.10
    news: float = 0.30
    social: float = 0.20
    mentions: float = 0.10
    insider: float = 0.25
    congress: float = 0.15
    fear_greed: float = 0.10
    threshold: float = 0.25
    min_source_types: int = 2


def _clip(x: float) -> float:
    return max(-1.0, min(1.0, x))


def _avg_sentiment(entries: list[dict[str, object]], field: str, lexicon: Lexicon) -> tuple[float, int]:
    scores = [lexicon.score(str(e.get(field, ""))) for e in entries if not e.get("flags")]
    return (sum(scores) / len(scores), len(scores)) if scores else (0.0, 0)


class RuleSynthesizer:
    name = "rules"

    def __init__(self, weights: RuleWeights | None = None, lexicon: Lexicon | None = None) -> None:
        self.w = weights or RuleWeights()
        self.lexicon = lexicon or default_lexicon()

    # Daily-volatility floors: a quiet tape must not turn an ordinary move into maximum conviction.
    VOL_FLOOR: ClassVar[dict[str, float]] = {"crypto": 0.025, "equity": 0.015}
    HOURS_PER_DAY: ClassVar[dict[str, float]] = {"crypto": 24.0, "equity": 7.0}  # ~7 hourly equity bars a day

    @classmethod
    def momentum_z(cls, ctx: SymbolContext) -> float | None:
        """24h return over the daily volatility implied by recent hourly returns (never below the floor)."""
        if ctx.change_24h_pct is None:
            return None
        ret = ctx.change_24h_pct / 100.0
        floor = cls.VOL_FLOOR.get(ctx.asset_class, 0.02)
        closes = [c for c in ctx.hourly_closes if c > 0]
        rets = [math.log(b / a) for a, b in itertools.pairwise(closes)]
        daily = 0.0
        if len(rets) >= 3:
            mean = sum(rets) / len(rets)
            sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1))
            daily = sd * math.sqrt(cls.HOURS_PER_DAY.get(ctx.asset_class, 24.0))
        return ret / max(daily, floor)

    @staticmethod
    def volume_z(ctx: SymbolContext) -> float | None:
        vols = ctx.hourly_volumes
        if len(vols) < 4:
            return None
        prev = vols[:-1]
        mean = sum(prev) / len(prev)
        sd = math.sqrt(sum((v - mean) ** 2 for v in prev) / (len(prev) - 1))
        return (vols[-1] - mean) / sd if sd > 0 else 0.0

    def features(self, ctx: SymbolContext) -> dict[str, tuple[float, str | None]]:
        """feature -> (value in [-1, 1], source type) for every feature with data."""
        f: dict[str, tuple[float, str | None]] = {}
        mz = self.momentum_z(ctx)
        if mz is not None:
            f["momentum_z"] = (_clip(mz / 2.0), "price")
        if len(ctx.hourly_closes) >= 3:
            first, last = ctx.hourly_closes[0], ctx.hourly_closes[-1]
            f["trend_hourly"] = (_clip((last / first - 1.0) * 100.0 / 2.0) if first else 0.0, "price")
        vz = self.volume_z(ctx)
        if vz is not None and mz:
            f["volume_z"] = (_clip(math.copysign(max(vz, 0.0), mz) / 3.0), "price")  # spikes confirm the move
        news, n_news = _avg_sentiment(ctx.news, "title", self.lexicon)
        if n_news:
            f["news_sentiment"] = (_clip(news * min(1.0, n_news / 3.0) * 1.5), "news")
        social, n_social = _avg_sentiment(ctx.social, "title", self.lexicon)
        if n_social:
            f["social_sentiment"] = (_clip(social * min(1.0, n_social / 3.0) * 1.5), "social")
        if ctx.mentions and ctx.mentions_avg_24h:
            velocity = math.log(ctx.mentions / max(ctx.mentions_avg_24h, 0.5))
            sign = 1.0 if social >= 0 else -1.0  # attention amplifies the prevailing social tone
            f["mention_velocity"] = (_clip(sign * velocity / 2.0), "social")
        insider = [i for i in ctx.insider if not i.get("flags")]  # flagged disclosures carry no weight
        congress = [c for c in ctx.congress if not c.get("flags")]
        buys = sum(1 for i in insider if str(i.get("code", "")).upper() == "P")
        sells = sum(1 for i in insider if str(i.get("code", "")).upper() == "S")
        if buys or sells:
            f["insider_net"] = (_clip((buys - sells) / 3.0), "insider")
        cb = sum(1 for c in congress if str(c.get("trade_type", "")).lower().startswith("buy"))
        cs = sum(1 for c in congress if str(c.get("trade_type", "")).lower().startswith("sell"))
        if cb or cs:
            f["congress_net"] = (_clip((cb - cs) / 3.0), "congress")
        value = to_number((ctx.fear_greed or {}).get("value"))
        if value is not None:
            f["fear_greed_contrarian"] = (_clip((50.0 - value) / 50.0), "macro")
        return f

    async def synthesize(self, ctx: SymbolContext) -> RadarSignalEvent:
        return self.synthesize_sync(ctx)

    def synthesize_sync(self, ctx: SymbolContext) -> RadarSignalEvent:
        weights = {
            "momentum_z": self.w.momentum,
            "trend_hourly": self.w.trend,
            "volume_z": self.w.volume,
            "news_sentiment": self.w.news,
            "social_sentiment": self.w.social,
            "mention_velocity": self.w.mentions,
            "insider_net": self.w.insider,
            "congress_net": self.w.congress,
            "fear_greed_contrarian": self.w.fear_greed,
        }
        feats = self.features(ctx)
        contrib = {k: round(weights[k] * v, 6) for k, (v, _) in sorted(feats.items())}
        score = sum(contrib.values())
        supporting = {src for k, (v, src) in feats.items() if src and v * score > 0 and abs(contrib[k]) > 0.02}
        strong = abs(score) >= self.w.threshold
        confirmed = len(supporting) >= self.w.min_source_types
        direction = (Direction.LONG if score > 0 else Direction.SHORT) if strong and confirmed else Direction.NEUTRAL
        conviction = round(min(1.0, abs(score)), 4) if direction is not Direction.NEUTRAL else 0.0
        key = hashlib.sha256(f"{self.name}|{ctx.symbol}|{ctx.as_of.isoformat()}|{ctx.to_prompt()}".encode()).hexdigest()
        return RadarSignalEvent(
            event_id=ulid_for(ctx.as_of, key),  # deterministic ids: identical input gives byte-identical output
            signal_id=ulid_for(ctx.as_of, key + ":signal"),
            ts_event=ctx.as_of,
            ts_ingest=ctx.as_of,
            source=f"radar.{self.name}",
            symbol=ctx.symbol,
            asset_class=AssetClass(ctx.asset_class),
            direction=direction,
            conviction=conviction,
            horizon="1-3 days" if direction is not Direction.NEUTRAL else "n/a",
            levels=self._levels(ctx, direction),
            thesis=self._thesis(ctx, direction, contrib, supporting, score, strong),
            attribution=contrib,
            provenance=Provenance(
                collectors=sorted(ctx.sources), content_hashes=sorted(ctx.content_hashes), synthesizer=self.name
            ),
            as_of=ctx.as_of,
            freshness_s=ctx.freshness(),
            injection_flags=ctx.injection_flags,
        )

    @staticmethod
    def _levels(ctx: SymbolContext, direction: Direction) -> Levels:
        if direction is Direction.NEUTRAL or not ctx.price:
            return Levels()
        rng = None
        if ctx.high_24h and ctx.low_24h and ctx.price:
            rng = (ctx.high_24h - ctx.low_24h) / ctx.price
        risk = max(0.01, min(0.08, (rng or 0.03) * 0.75))
        entry = round(ctx.price, 6)
        if direction is Direction.LONG:
            return Levels(entry=entry, stop=round(entry * (1 - risk), 6), target=round(entry * (1 + 2 * risk), 6))
        return Levels(entry=entry, stop=round(entry * (1 + risk), 6), target=round(entry * (1 - 2 * risk), 6))

    def _thesis(
        self,
        ctx: SymbolContext,
        direction: Direction,
        contrib: dict[str, float],
        supporting: set[str],
        score: float,
        strong: bool,
    ) -> str:
        top = sorted(contrib.items(), key=lambda kv: (-abs(kv[1]), kv[0]))[:3]
        drivers = ", ".join(f"{k.replace('_', ' ')} {v:+.2f}" for k, v in top) or "no features"
        if direction is Direction.NEUTRAL:
            why = (
                f"score {score:+.2f} is below the {self.w.threshold:.2f} threshold"
                if not strong
                else f"score {score:+.2f} rests on {len(supporting)} source type(s) ({', '.join(sorted(supporting))}); "
                f"{self.w.min_source_types} independent types are required"
            )
            return f"No directional call for {ctx.symbol}: {why} ({drivers})."
        return (
            f"{direction.value.capitalize()} {ctx.symbol}: driven by {drivers}; "
            f"supported by {', '.join(sorted(supporting))}."
        )
