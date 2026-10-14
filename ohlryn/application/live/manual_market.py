"""What the operator screen asks the running bot about any instrument, while it is open.

A strategy's instruments stream prices for as long as the run lives. An
instrument the operator only looks at does not: its price and candles are asked
of the venue when the screen asks, and nothing is subscribed for it, so a
watchlist never grows the run's standing market traffic. Mark and funding come
from the price stream when the instrument is on it, and are unknown otherwise.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class ManualMarket:
    #: Instruments the venue trades matching a query, with what fixes them.
    search: Callable[[str, int], Awaitable[list[dict[str, Any]]]]
    #: Price, mark, funding, venue minimums and the leverage binding of one.
    quote: Callable[[str], Awaitable[dict[str, Any]]]
    #: Recent candles of one instrument: instrument, timeframe, how many.
    candles: Callable[[str, str, int], Awaitable[list[dict[str, Any]]]]


__all__ = ["ManualMarket"]
