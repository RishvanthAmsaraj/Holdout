"""P2-07: the SignalSynthesizer protocol and the deterministic RuleSynthesizer."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from quantradar.core.config import RadarSettings
from quantradar.core.events import RadarSignalEvent
from quantradar.core.types import Direction
from quantradar.radar.context import SymbolContext
from quantradar.radar.synthesizer.base import SignalSynthesizer
from quantradar.radar.synthesizer.lexicon import Lexicon, read_user_lexicon, score_text
from quantradar.radar.synthesizer.rules import RuleSynthesizer

NOW = datetime(2026, 3, 2, 15, 30, tzinfo=UTC)


def ctx(**kw: object) -> SymbolContext:
    base: dict[str, object] = {
        "symbol": "NVDA",
        "asset_class": "equity",
        "as_of": NOW,
        "price": 188.4,
        "high_24h": 190.0,
        "low_24h": 181.0,
        "change_24h_pct": 4.1,
        "hourly_closes": [183.0, 184.6, 186.2, 187.5, 188.4],
        "hourly_volumes": [150e3, 160e3, 170e3, 180e3, 260e3],
        "news": [{"title": "Nvidia beats estimates and raises guidance", "flags": []}],
        "sources": {"alpaca_snapshot": NOW - timedelta(minutes=2), "gnews": NOW},
    }
    base.update(kw)
    return SymbolContext(**base)  # type: ignore[arg-type]


def test_protocol_and_validated_output() -> None:
    synth: SignalSynthesizer = RuleSynthesizer()
    sig = RuleSynthesizer().synthesize_sync(ctx())
    assert isinstance(synth, RuleSynthesizer) and synth.name == "rules"
    assert RadarSignalEvent.model_validate_json(sig.model_dump_json()) == sig
    assert sig.direction is Direction.LONG and 0 < sig.conviction <= 1
    assert sig.levels.stop is not None and sig.levels.stop < sig.levels.entry < sig.levels.target  # type: ignore[operator]
    assert sig.provenance.synthesizer == "rules" and sig.freshness_s["alpaca_snapshot"] == 120.0


def test_byte_identical_output_for_identical_input() -> None:
    a = RuleSynthesizer().synthesize_sync(ctx())
    b = RuleSynthesizer().synthesize_sync(ctx())
    assert a.model_dump_json() == b.model_dump_json()
    c = RuleSynthesizer().synthesize_sync(ctx(as_of=NOW + timedelta(minutes=15)))
    assert c.signal_id != a.signal_id  # a later sweep is a new signal


def test_attribution_explains_the_score() -> None:
    sig = RuleSynthesizer().synthesize_sync(ctx())
    assert {"momentum_z", "trend_hourly", "news_sentiment", "volume_z"} <= set(sig.attribution)
    assert sum(sig.attribution.values()) == pytest.approx(sig.conviction, abs=1e-4)  # conviction is rounded
    assert "momentum z" in sig.thesis


def test_one_source_type_is_not_enough() -> None:
    sig = RuleSynthesizer().synthesize_sync(ctx(news=[], sources={"alpaca_snapshot": NOW}))
    assert sig.direction is Direction.NEUTRAL and sig.conviction == 0.0
    assert "independent types are required" in sig.thesis and sig.levels.entry is None


def test_weak_evidence_is_neutral() -> None:
    sig = RuleSynthesizer().synthesize_sync(
        ctx(
            change_24h_pct=0.2,
            hourly_closes=[188.0, 188.1, 188.0, 188.2],
            news=[{"title": "Nvidia to present at a conference", "flags": []}],
        )
    )
    assert sig.direction is Direction.NEUTRAL and "below the" in sig.thesis


def test_flagged_items_carry_no_weight() -> None:
    clean = RuleSynthesizer().features(ctx())
    flagged = RuleSynthesizer().features(
        ctx(news=[{"title": "Nvidia beats estimates and raises guidance", "flags": ["title:ignore_instructions"]}])
    )
    assert "news_sentiment" in clean and "news_sentiment" not in flagged


def test_insider_congress_and_social_features() -> None:
    feats = RuleSynthesizer().features(
        ctx(
            insider=[{"code": "P"}, {"code": "P"}, {"code": "S"}],
            congress=[{"trade_type": "buy"}],
            social=[{"title": "NVDA bullish breakout", "flags": []}],
            mentions=12,
            mentions_avg_24h=3.0,
            fear_greed={"value": 80},
        )
    )
    assert feats["insider_net"][0] == pytest.approx(1 / 3) and feats["congress_net"][0] > 0
    assert feats["mention_velocity"][0] > 0 and feats["fear_greed_contrarian"][0] < 0


def test_short_levels_are_direction_consistent() -> None:
    sig = RuleSynthesizer().synthesize_sync(
        ctx(
            change_24h_pct=-9.0,
            hourly_closes=[33.1, 32.6, 32.0, 31.7, 31.4],
            price=31.4,
            news=[{"title": "Shares plunge as probe widens", "flags": []}],
        )
    )
    assert sig.direction is Direction.SHORT
    assert sig.levels.stop > sig.levels.entry > sig.levels.target  # type: ignore[operator]


def test_works_with_zero_llm_configuration() -> None:
    assert RadarSettings().synthesizer == "rules"


def test_finance_lexicon_and_optional_user_dictionary(tmp_path: Path) -> None:
    assert score_text("Nvidia beats estimates and raises guidance") > 0.3
    assert score_text("Lockheed downgraded; shares plunge") < -0.3
    assert score_text("") == 0.0
    before = score_text("the quarter was zorbulous")
    lexicon = tmp_path / "lm.csv"  # e.g. a licensed Loughran-McDonald export, supplied by the user
    lexicon.write_text("zorbulous,-3.0\nnot-a-number,abc\nsharp decline,-2.0\n")
    assert read_user_lexicon(lexicon) == {"zorbulous": -3.0, "sharp decline": -2.0}
    user = Lexicon.from_csv(lexicon)
    assert user.score("the quarter was zorbulous") < before
    assert user.score("a sharp decline") < score_text("a sharp decline")
    assert score_text("the quarter was zorbulous") == before  # R2-25: the shared default is never mutated


def test_lexicon_path_setting_reaches_the_synthesizer(tmp_path: Path) -> None:
    import httpx

    from quantradar.core.config import Settings
    from quantradar.radar.runtime import build_synthesizer

    path = tmp_path / "lm.csv"
    path.write_text("zorbulous,-3.0\n")
    settings = Settings(radar={"lexicon_path": str(path)})
    synth = build_synthesizer(settings, httpx.AsyncClient(), offline=True, audit=None)
    assert synth.lexicon.score("zorbulous") < 0  # type: ignore[attr-defined]
    assert build_synthesizer(Settings(), httpx.AsyncClient(), offline=True, audit=None).lexicon.user_terms == 0  # type: ignore[attr-defined]
