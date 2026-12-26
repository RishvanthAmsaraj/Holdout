"""Text sentiment with zero LLM dependency: VADER (MIT) plus a small in-repo finance lexicon (MIT).

The Loughran-McDonald dictionary is free only for academic use, so it is not bundled; pass its path to
``load_user_lexicon`` if you hold a licence. Scores are in [-1, 1].
"""

from __future__ import annotations

import csv
import re
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path

from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer

# Domain terms VADER misreads or ignores. Weights are added to VADER's lexicon (scale about -4..+4).
FINANCE_TERMS: dict[str, float] = {
    "beat": 1.5,
    "beats": 1.5,
    "upgrade": 2.0,
    "upgraded": 2.0,
    "outperform": 1.8,
    "record high": 2.0,
    "raises guidance": 2.2,
    "buyback": 1.2,
    "approval": 1.5,
    "approved": 1.5,
    "inflows": 1.3,
    "rally": 1.5,
    "surge": 1.8,
    "surges": 1.8,
    "soars": 2.0,
    "breakout": 1.2,
    "partnership": 1.0,
    "contract win": 1.6,
    "miss": -1.5,
    "misses": -1.5,
    "downgrade": -2.0,
    "downgraded": -2.0,
    "underperform": -1.8,
    "cuts guidance": -2.2,
    "guidance cut": -2.2,
    "lawsuit": -1.6,
    "probe": -1.5,
    "investigation": -1.5,
    "recall": -1.5,
    "bankruptcy": -3.0,
    "default": -2.0,
    "delisted": -2.5,
    "hack": -2.2,
    "exploit": -2.2,
    "outflows": -1.3,
    "plunge": -2.2,
    "plunges": -2.2,
    "selloff": -1.8,
    "sell-off": -1.8,
    "slump": -1.6,
    "layoffs": -1.2,
    "fraud": -3.0,
    "liquidation": -1.8,
    "sec charges": -2.5,
    "short seller": -1.5,
    "bullish": 1.8,
    "bearish": -1.8,
    "moon": 1.0,
    "rug pull": -3.0,
    "dump": -1.5,
    "pump": 0.5,
}


class Lexicon:
    """VADER plus the finance terms, plus optional user terms (e.g. a licensed Loughran-McDonald list).

    Each instance owns its analyzer: loading a user lexicon never changes another synthesizer's scores (the
    old module-global analyzer made results depend on call order)."""

    def __init__(self, extra: Mapping[str, float] | None = None) -> None:
        terms = {**FINANCE_TERMS, **{k.strip().lower(): float(v) for k, v in (extra or {}).items()}}
        self.analyzer = SentimentIntensityAnalyzer()
        self.analyzer.lexicon.update({k: v for k, v in terms.items() if " " not in k})
        self.phrases = {k: v for k, v in terms.items() if " " in k}
        self.user_terms = len(extra or {})

    @classmethod
    def from_csv(cls, path: Path | str) -> Lexicon:
        return cls(read_user_lexicon(path))

    def score(self, text: str) -> float:
        if not text:
            return 0.0
        base = self.analyzer.polarity_scores(text)["compound"]
        lower = text.lower()
        phrase = sum(v for k, v in self.phrases.items() if re.search(rf"(?<![a-z]){re.escape(k)}(?![a-z])", lower))
        return max(-1.0, min(1.0, base + 0.15 * phrase))


@lru_cache(maxsize=1)
def default_lexicon() -> Lexicon:
    return Lexicon()


def score_text(text: str, lexicon: Lexicon | None = None) -> float:
    return (lexicon or default_lexicon()).score(text)


def read_user_lexicon(path: Path | str) -> dict[str, float]:
    """A user-supplied ``word,weight`` CSV (rows that do not parse are skipped). Configure it with
    ``radar.lexicon_path`` (``QR_RADAR__LEXICON_PATH``)."""
    out: dict[str, float] = {}
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.reader(fh):
            if len(row) >= 2 and row[0].strip():
                try:
                    out[row[0].strip().lower()] = float(row[1])
                except ValueError:
                    continue
    return out
