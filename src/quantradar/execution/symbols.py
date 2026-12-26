"""One spelling for every market, and for every number (R4r1-30).

The rules, the books and the brokers compare symbols, so ``BTC``, ``btc`` and ``BTC/USD`` must be one market with one
limit. A coin goes by its own name (``BTC``) and is traded against one currency (``execution.ccxt_quote``); a share
by its ticker, a class after a dot (``BRK.B``).
"""

from __future__ import annotations

from decimal import Decimal

from quantradar.core.types import AssetClass

_ALIASES = {"XBT": "BTC", "XDG": "DOGE"}  # Kraken's names


def canonical(symbol: str, asset_class: AssetClass, quote: str = "USD") -> str:
    """The one name of a market. ``ValueError`` for a pair against another currency than ``quote``: its price is not
    in the money the limits count in."""
    name = symbol.strip().upper()
    if not name:
        raise ValueError("a symbol is needed")
    if asset_class is not AssetClass.CRYPTO:
        return name.replace("/", ".").replace("-", ".")
    coin, _, against = name.replace("-", "/").partition("/")
    if against and against != quote.upper():
        raise ValueError(f"{symbol} is traded against {against}; only pairs against {quote} are (execution.ccxt_quote)")
    return _ALIASES.get(coin, coin)


def known_as(symbol: str, asset_class: AssetClass, quote: str = "USD") -> str:
    """``canonical``, for a name that is on record already: one that has no canonical form is left as it is."""
    try:
        return canonical(symbol, asset_class, quote)
    except ValueError:
        return symbol


def plain(x: Decimal) -> Decimal:
    """The same number without trailing zeros or an exponent: 10, 10.0 and 1E+1 are one quantity."""
    if not x.is_finite():
        return x
    short = x.normalize()
    exponent = short.as_tuple().exponent
    return short.quantize(Decimal(1)) if isinstance(exponent, int) and exponent > 0 else short
