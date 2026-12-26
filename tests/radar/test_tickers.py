"""P2-06: ticker matching (cashtags, boundaries, aliases, ambiguity) and a labelled corpus."""

import json
from pathlib import Path

import pytest

from quantradar.core.config import RadarSettings
from quantradar.radar.tickers import DEFAULT_MATCHER, ticker_in_text

CORPUS = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "radar" / "ticker_corpus.json").read_text())
WATCHLIST = [*RadarSettings().crypto, *RadarSettings().equities]


@pytest.mark.parametrize(
    ("ticker", "text", "expected"),
    [
        ("DOGE", "DOGE cuts 10,000 federal jobs", False),
        ("RTX", "RTX 5090 review: Nvidia's fastest GPU", False),
        ("SOL", "El sol sale a las 7", False),
        ("NVDA", "NVDA's earnings beat estimates", True),
        ("AMD", "AMD, Intel rally", True),
    ],
)
def test_the_five_rp3_cases(ticker: str, text: str, expected: bool) -> None:
    assert ticker_in_text(ticker, text) is expected


@pytest.mark.parametrize(
    ("ticker", "text"),
    [
        ("BTC", "$btc to the moon"),
        ("ETH", "(ETH) staking"),
        ("NVDA", "nvda, amd and avgo"),
        ("SMCI", "Supermicro!"),
        ("XRP", "Ripple's XRP token"),
        ("SPY", "SPY puts are loaded"),
        ("LMT", "Lockheed’s jets"),
    ],
)
def test_positive_forms(ticker: str, text: str) -> None:
    assert ticker_in_text(ticker, text)


def test_no_text_no_match() -> None:
    assert not ticker_in_text("BTC", None) and not ticker_in_text("BTC", "")


def test_labelled_corpus_precision_and_recall() -> None:
    assert len(CORPUS["items"]) >= 50
    tp = fp = fn = 0
    misses = []
    for item in CORPUS["items"]:
        found = set(DEFAULT_MATCHER.find(WATCHLIST, item["text"]))
        truth = set(item["tickers"])
        tp += len(found & truth)
        fp += len(found - truth)
        fn += len(truth - found)
        if found != truth:
            misses.append((item["text"], sorted(found), sorted(truth)))
    precision, recall = tp / (tp + fp), tp / (tp + fn)
    assert precision >= 0.95 and recall >= 0.95, misses
