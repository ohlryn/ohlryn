"""What a strategy decrease may leave behind, and whether the venue will take it.

Two rules, both about the venue's minimums rather than about the strategy.

**A decrease never leaves dust.** If what would remain of the strategy's
position after the order is below the venue's minimum quantity, or worth less
than its minimum order value (with headroom for the price to move), the order
takes all of it instead. A remainder like that cannot be closed later on its
own: a live account's last 0.001 BTC sat unprotected for days that way. A ratio is not
used -- 0.1% of a large holding is a real position, and 50% of a lot is not.

**A decrease the venue would refuse is not sent.** Below the minimum quantity
nothing can be done. Below the minimum order value only, a reduce-only order
still goes through -- Binance's MIN_NOTIONAL reads "unless reduce only", and
Bybit's futures trading rules exempt closing orders from the minimum notional
value -- so the caller may send it reduce-only when the account can absorb it.

Every minimum a venue does not declare, or a connector cannot answer, is
``None`` here, and ``None`` never rules a quantity out.
"""

from __future__ import annotations

import math
from enum import StrEnum
from typing import Any

from ohlryn.live._quantity import quantity_difference

#: How far above the venue's minimum order value a remainder has to be worth to
#: be left in place. The remainder is valued at today's price; a stop or take
#: profit closes it at another one, and below the minimum it cannot be closed.
NOTIONAL_HEADROOM = 1.1


class Shortfall(StrEnum):
    """Which venue minimum an order misses."""

    QUANTITY = "quantity"
    NOTIONAL = "notional"


def _minimum(market: Any, name: str, symbol: str) -> float | None:
    try:
        value = getattr(market, name)(symbol)
    except Exception:
        return None
    if value is None or not math.isfinite(float(value)) or float(value) <= 0:
        return None
    return float(value)


def tradable_amount(market: Any, symbol: str, amount: float) -> float:
    """The quantity the venue would accept for ``amount``, as submission rounds it."""

    try:
        return float(market.round_amount(symbol, amount))
    except Exception:
        return amount


def shortfall(market: Any, symbol: str, amount: float, price: float | None) -> Shortfall | None:
    """The minimum ``amount`` misses at ``price``, or ``None`` if the venue takes it."""

    tradable = tradable_amount(market, symbol, amount)
    if tradable <= 0:
        return Shortfall.QUANTITY
    minimum = _minimum(market, "get_min_order_quantity", symbol)
    if minimum is not None and tradable < minimum:
        return Shortfall.QUANTITY
    min_notional = _minimum(market, "get_min_notional_value", symbol)
    if min_notional is not None and price is not None and price > 0:
        if tradable * price < min_notional:
            return Shortfall.NOTIONAL
    return None


def leaves_dust(market: Any, symbol: str, remaining: float, price: float | None) -> bool:
    """Whether ``remaining`` is too small to be closed later on its own."""

    if remaining <= 0:
        return False
    tradable = tradable_amount(market, symbol, remaining)
    if tradable <= 0:
        return True
    minimum = _minimum(market, "get_min_order_quantity", symbol)
    if minimum is not None and tradable < minimum:
        return True
    min_notional = _minimum(market, "get_min_notional_value", symbol)
    return (
        min_notional is not None
        and price is not None
        and price > 0
        and tradable * price < min_notional * NOTIONAL_HEADROOM
    )


def swept_amount(
    market: Any, symbol: str, *, held: float, amount: float, price: float | None
) -> float:
    """``amount``, or all of ``held`` when the decrease would leave dust behind."""

    if amount >= held:
        return amount
    remaining = quantity_difference(held, amount)
    return held if leaves_dust(market, symbol, remaining, price) else amount


def needs_notional_price(market: Any, symbol: str) -> bool:
    """Whether a price is worth fetching: only a declared minimum order value needs one."""

    return _minimum(market, "get_min_notional_value", symbol) is not None
