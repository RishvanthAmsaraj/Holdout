"""Fill rules for one bar with gap handling (P3-04). Prices returned here are reference prices; the
``CostModel`` then moves them against the trader.

Entries (decided at the previous close, valid for this bar only):
- market: the open.
- limit buy at L: the open if it is already at or below L (a gap in your favour), else L if the low reaches it.
- stop buy at S: the open if it gapped at or through S (a gap against you), else S if the high reaches it.
  Sells mirror these.

Protective exits of a held position:
- At the open: a stop-loss or take-profit gapped through fills at the open.
- Intrabar: a level the bar's range reaches fills at the level, or at the open if the open was already
  through it; never at a price the bar did not trade. If both the stop and the target are inside the range,
  the stop is assumed to come first (bars do not tell the order; assume the worst).
- At entry: a level already through at the entry price (a long's stop at or above it, say) is an immediate
  exit at that price, which is what a bracket order sent with the entry does (``gap_exit`` at the fill).

A limit or stop order that fills inside the bar, at x, splits it (R3r7-04): what the bar traded before x says
nothing about the position x leaves. A bar tells the order of two of its prices only when both lie on the same
side of its open: the nearer came first. The rule is to book the worst result the bar allows:
- against the position held at the open (``exit_before``), a known order is booked as it was; otherwise what is
  worse for that position comes first. A protective exit cancels the order.
- a position that x opened, turned or resized (``exit_after``) leaves at one of its levels in the same bar only
  if the bar can only have traded it after x, or if assuming so is the worse case.
The one exception is the stop-loss of a position that a stop order opened, which counts from the next bar.
An order that fills at the open (a market order, or one the open gapped through) has the whole bar after it.
"""

from __future__ import annotations

Levels = tuple[float | None, float | None]  # a position's stop-loss and take-profit


def entry_reference(
    order_type: str, side: int, o: float, h: float, low: float, limit: float | None, stop: float | None
) -> float | None:
    if order_type == "market":
        return o
    if order_type == "limit" and limit is not None:
        if side > 0:
            return o if o <= limit else limit if low <= limit else None
        return o if o >= limit else limit if h >= limit else None
    if order_type == "stop" and stop is not None:
        if side > 0:
            return o if o >= stop else stop if h >= stop else None
        return o if o <= stop else stop if low <= stop else None
    raise ValueError(f"unsupported order {order_type!r}")


def gap_exit(qty: float, o: float, stop_loss: float | None, take_profit: float | None) -> tuple[float, str] | None:
    """A protective level the open gapped through."""
    if qty > 0:
        if stop_loss is not None and o <= stop_loss:
            return o, "stop_loss"
        if take_profit is not None and o >= take_profit:
            return o, "take_profit"
    elif qty < 0:
        if stop_loss is not None and o >= stop_loss:
            return o, "stop_loss"
        if take_profit is not None and o <= take_profit:
            return o, "take_profit"
    return None


def intrabar_exit(
    qty: float, o: float, h: float, low: float, stop_loss: float | None, take_profit: float | None
) -> tuple[float, str] | None:
    """A protective level the bar traded through: at the level, or at the open when the open was already
    through it, so the price is always inside [low, high]. The stop first when both are hit."""
    if qty > 0:
        if stop_loss is not None and low <= stop_loss:
            return min(stop_loss, o), "stop_loss"
        if take_profit is not None and h >= take_profit:
            return max(take_profit, o), "take_profit"
    elif qty < 0:
        if stop_loss is not None and h >= stop_loss:
            return max(stop_loss, o), "stop_loss"
        if take_profit is not None and low <= take_profit:
            return min(take_profit, o), "take_profit"
    return None


def _traded(level: float | None, h: float, low: float) -> bool:
    return level is not None and low <= level <= h


def exit_before(
    qty: float, adds: bool, x: float, o: float, h: float, low: float, stop_loss: float | None, take_profit: float | None
) -> tuple[float, str] | None:
    """The protective exit of the position held at the open, when it comes before a resting order that this bar
    fills at ``x``, away from the open; None when the order comes first. ``adds``: the order would enlarge the
    position (else it reduces, closes or turns it).

    Same side of the open: the nearer first. Opposite sides, so unknown, and then the worse:
    - a stop-loss before an order that takes the profit;
    - an order that cuts the loss before a take-profit;
    - a take-profit before an order that adds on a dip (nothing was added), unless the bar also reaches the stop;
    - an order that adds on the way up before a stop-loss (which then takes all of it)."""
    side = 1.0 if qty > 0 else -1.0
    order = side * (x - o)  # distances from the open, positive where the position gains
    stop = side * (stop_loss - o) if stop_loss is not None and _traded(stop_loss, h, low) else None
    target = side * (take_profit - o) if take_profit is not None and _traded(take_profit, h, low) else None
    if order > 0:
        target_first = target is not None and target <= order
        if stop is not None and (target_first or not adds):
            return stop_loss, "stop_loss"  # type: ignore[return-value]
        return (take_profit, "take_profit") if target_first else None  # type: ignore[return-value]
    if stop is not None:
        return (stop_loss, "stop_loss") if stop >= order else None  # type: ignore[return-value]
    return (take_profit, "take_profit") if target is not None and adds else None  # type: ignore[return-value]


def exit_after(
    qty: float,
    held: Levels | None,
    x: float,
    o: float,
    h: float,
    low: float,
    close: float,
    stop_loss: float | None,
    take_profit: float | None,
) -> tuple[float, str] | None:
    """The protective exit, in the same bar, of the position that an order filled at ``x``, away from the open, left
    behind. ``held``: the levels it had before, or None when the order opened or turned it. Always at the level: the
    open is a price from before.

    The price came to x from the open, so on the far side of x everything the bar traded came after it, and on the near
    side only what lies between x and the close must have.
    - x reached against the position (a limit order): the stop-loss lies beyond x, so it counts when the bar reaches
      it. The take-profit counts only when the close is at or past it.
    - x reached with it (a stop order): the take-profit lies beyond x. The stop-loss may have traded only before x. For
      a position held into the bar, assume it came after. For one that x opened, it counts from the next bar: whipsaws
      that a bar does not show go unpaid, and those it does show (a close past the stop) leave at a worse price than
      the stop's, which about evens out. (Taking only the visible ones, at the stop, would flatter every breakout.)
    - A take-profit the position had all along, and that the bar reached, was not reached before x: it would have
      closed the position there."""
    side = 1.0 if qty > 0 else -1.0
    with_it = side * (x - o) > 0
    if stop_loss is not None and _traded(stop_loss, h, low) and (held is not None or not with_it):
        return stop_loss, "stop_loss"
    if take_profit is not None and _traded(take_profit, h, low):
        since_the_open = held is not None and held[1] == take_profit
        if with_it or since_the_open or side * (close - take_profit) >= 0:
            return take_profit, "take_profit"
    return None
