"""Ticker matching with cashtags, punctuation-tolerant word boundaries, aliases and ambiguity rules.

Ambiguous tickers (``DOGE`` is also a US agency, ``RTX`` a GPU family, ``SOL`` Spanish for sun) only
match through a cashtag, an unambiguous alias, or a nearby market-context word.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

ALIASES: dict[str, tuple[str, ...]] = {
    "NVDA": ("nvidia",),
    "AVGO": ("broadcom",),
    "TSM": ("taiwan semiconductor", "tsmc"),
    "AMD": ("advanced micro devices",),
    "VRT": ("vertiv",),
    "SMCI": ("super micro computer", "super micro", "supermicro"),
    "PLTR": ("palantir",),
    "LMT": ("lockheed martin", "lockheed"),
    "RTX": ("raytheon", "rtx corp", "rtx corporation"),
    "SPY": ("s&p 500", "spdr s&p"),
    "QQQ": ("nasdaq 100", "nasdaq-100", "invesco qqq"),
    "BTC": ("bitcoin",),
    "ETH": ("ethereum", "ether"),
    "SOL": ("solana",),
    "XRP": ("ripple",),  # see AMBIGUOUS_ALIASES: "ripple effect" is not the company
    "DOGE": ("dogecoin",),
}

AMBIGUOUS: dict[str, tuple[str, ...]] = {
    # ticker -> context words; a bare-word hit counts only if one of these appears in the same text
    "DOGE": ("coin", "crypto", "token", "price", "rally", "pump", "memecoin", "binance", "coinbase", "musk coin"),
    "RTX": ("stock", "shares", "defense", "raytheon", "pentagon", "contract", "earnings", "nyse"),
    "SOL": ("crypto", "token", "coin", "solana", "price", "defi", "staking", "rally"),
    "ETH": ("crypto", "token", "coin", "price", "staking", "defi", "etf", "rally"),
    "SPY": ("etf", "index", "s&p", "options", "calls", "puts", "market", "stocks", "spx"),
}

# alias -> context words: such an alias counts only next to one of them
AMBIGUOUS_ALIASES: dict[str, tuple[str, ...]] = {
    "ripple": ("xrp", "crypto", "token", "coin", "labs", "sec", "stablecoin", "blockchain", "rlusd", "garlinghouse"),
    "ether": ("crypto", "token", "staking", "etf", "price", "defi", "blockchain", "ethereum", "eth"),
}

_WORD = r"(?<![A-Za-z0-9$])({tk})(?:'s|’s)?(?![A-Za-z0-9])"


def _has_word(lower: str, words: tuple[str, ...]) -> bool:
    return any(re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", lower) for w in words)


@dataclass(frozen=True)
class TickerMatcher:
    aliases: dict[str, tuple[str, ...]] = field(default_factory=lambda: dict(ALIASES))
    ambiguous: dict[str, tuple[str, ...]] = field(default_factory=lambda: dict(AMBIGUOUS))

    def matches(self, ticker: str, text: str | None) -> bool:
        if not text:
            return False
        tk = ticker.upper()
        lower = text.lower()
        if re.search(rf"\${re.escape(tk)}(?![A-Za-z0-9])", text, re.I) or f"({tk.lower()})" in lower:
            return True
        for alias in self.aliases.get(tk, ()):
            if re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", lower):
                context_words = AMBIGUOUS_ALIASES.get(alias)
                if context_words is None or _has_word(lower, context_words):
                    return True
        pattern = _WORD.format(tk=re.escape(tk))
        context = self.ambiguous.get(tk)
        if context is None:  # unambiguous: a bare word in any case is enough ("nvda's", "NVDA,")
            return re.search(pattern, text, re.I) is not None
        # ambiguous: must be written in capitals AND appear next to market context
        if re.search(pattern, text) is None:
            return False
        return _has_word(lower, context)

    def find(self, tickers: list[str], text: str | None) -> list[str]:
        return [t for t in tickers if self.matches(t, text)]


DEFAULT_MATCHER = TickerMatcher()


def ticker_in_text(ticker: str, text: str | None) -> bool:
    return DEFAULT_MATCHER.matches(ticker, text)
