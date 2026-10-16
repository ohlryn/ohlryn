"""How a portfolio strategy's rebalance orders are sent: its ``execution`` declaration.

A rebalance is a set of difference orders toward one target, not an entry, a
resize or an exit of a signal, so it has a declaration of its own rather than
the candle strategy's order hooks. It sits beside ``data`` and ``schedule``
because it is read the same way: by the live run before it opens anything, by
the backtest, and into the target's identity.

``MarketOrders`` (the default) sends each order at market. ``LimitLadder``
sends each as a limit priced through the current price and widens it step by
step; see the portfolio rebalancing guide. A venue that takes no market order
(KIS) refuses a strategy that declares market orders, rather than turning them
into limits nobody chose.
"""

from __future__ import annotations

import copy
import itertools
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ohlryn.strategy.portfolio import PortfolioTargetError


@dataclass(frozen=True, slots=True)
class MarketOrders:
    """Every rebalance order at market."""


@dataclass(frozen=True, slots=True)
class LimitLadder:
    """Every rebalance order as a limit priced through the current price.

    Above it to buy, below it to sell, so it takes the book the way a market
    order would while never filling worse than its offset. The first quote of
    an instrument in a session is ``offset_steps_bps[0]`` through; one left
    unfilled is withdrawn after ``requote_seconds`` and quoted again from the
    price then, one step wider. The last step is the ceiling: a quote at it
    that does not fill ends the session's attempt, and the next session starts
    again from the first step, for as long as the strategy's start window
    lasts. A quote that would still be resting at the session's close is
    placed at the ceiling straight away, and withdrawn at the close. A
    calendar with no close (``always_open``) counts each UTC date as a session.
    """

    offset_steps_bps: tuple[float, ...] = (10.0, 30.0, 50.0)
    requote_seconds: int = 60

    def __post_init__(self) -> None:
        steps = self.offset_steps_bps
        # Widening, and under 100%: a sell priced at or below zero is not an order.
        if (
            not isinstance(steps, (tuple, list))
            or not steps
            or any(
                type(step) is bool
                or not isinstance(step, (int, float))
                or not math.isfinite(step)
                or not 0 < step < 10_000
                for step in steps
            )
            or any(later <= earlier for earlier, later in itertools.pairwise(steps))
        ):
            raise PortfolioTargetError(
                "LimitLadder offset_steps_bps must be a non-empty sequence of increasing numbers "
                "above 0 and below 10000"
            )
        if type(self.requote_seconds) is not int or self.requote_seconds < 1:
            raise PortfolioTargetError("LimitLadder requote_seconds must be a positive integer")
        object.__setattr__(self, "offset_steps_bps", tuple(float(step) for step in steps))

    @property
    def ceiling_bps(self) -> float:
        return self.offset_steps_bps[-1]


PortfolioExecution = MarketOrders | LimitLadder


def portfolio_execution(strategy: object) -> PortfolioExecution:
    """The strategy's declared ``execution``, market orders where it states none.

    Read from the instance, so a declaration on any portfolio strategy counts,
    not only on a ``PortfolioStrategy``. Anything else is refused rather than
    read as either: a misspelt ladder must not go out at market.
    """

    declared = getattr(strategy, "execution", None)
    if declared is None:
        return MarketOrders()
    if not isinstance(declared, (MarketOrders, LimitLadder)):
        raise PortfolioTargetError(
            f"portfolio strategy execution must be MarketOrders() or LimitLadder(...), "
            f"not {declared!r}"
        )
    return declared


def require_one_execution(strategy: object, windows: Iterable[Mapping[str, Any]]) -> None:
    """Refuse a parameter schedule that moves a portfolio strategy's ``execution``.

    An execution computed from parameters is chosen per bot document; one that
    a schedule window changes would be read once by the live run, which quotes
    every cycle on the ladder it started with, and per window by the backtest
    and the target's identity. The two would not be the same run, so one
    execution holds for the whole schedule.
    """

    if not getattr(strategy, "portfolio_rebalance_enable", False):
        return
    base = portfolio_execution(strategy)
    for index, parameters in enumerate(windows):
        probe = copy.copy(strategy)
        for key, value in parameters.items():
            setattr(probe, key, value)
        moved = portfolio_execution(probe)
        if moved != base:
            raise PortfolioTargetError(
                f"parameter schedule window {index} changes the portfolio execution from "
                f"{base!r} to {moved!r}; one execution holds for the whole schedule"
            )
