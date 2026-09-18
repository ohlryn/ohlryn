"""What one allocation backtest is configured by and what it produces."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Literal

import pandas as pd


class RebalanceFrequency(StrEnum):
    """How often the loop asks the strategy for a target."""

    DAILY = "daily"
    WEEKLY = "weekly"
    BIWEEKLY = "biweekly"
    MONTHLY = "monthly"


class ExecutionMode(StrEnum):
    """Where a decided target is filled.

    ``CLOSE`` fills at the close of the session that produced the signal, which
    assumes the decision is made near the bell. ``NEXT_OPEN`` decides on that
    close and fills at the next session's open, so the overnight gap is paid for
    rather than assumed away.
    """

    CLOSE = "close"
    NEXT_OPEN = "next_open"


class AllocationPriceError(ValueError):
    """Raised when a session lacks a valid price the run needs to mark or fill."""


@dataclass(frozen=True, slots=True)
class RebalanceFill:
    """One symbol's side of one rebalance, at the price it actually filled at.

    The engine already computes these -- a rebalance prices every symbol it
    moves, on whichever side it moves it, with slippage applied in the direction
    that costs. Recording them is what lets a run report what it *traded* rather
    than only what it weighed.
    """

    symbol: str
    side: Literal["BUY", "SELL"]
    """Which way this symbol moved. A rebalance sells before it buys, because
    what the sells free is what the buys spend, and a symbol that did not move
    produces no fill at all."""
    quantity: float
    price: float
    """The fill price, already moved by slippage in the costly direction."""
    notional: float
    commission: float


@dataclass(frozen=True)
class RebalanceRecord:
    """One decided target and the fill it produced."""

    signal_date: datetime
    signal_as_of: datetime
    execution_date: datetime
    execution_at: datetime
    target_weights: Mapping[str, float]
    portfolio_value: float
    commission: float
    fills: tuple[RebalanceFill, ...] = ()
    """Every symbol this rebalance sold or bought, in that order.

    A run produced by the engine always has these; the default is empty only so
    that a record built by hand is not forced to supply them.
    """


@dataclass(frozen=True)
class AllocationRun:
    """The per-session equity of one run, every rebalance it made, and where it ended."""

    equity_curve: pd.DataFrame
    rebalances: tuple[RebalanceRecord, ...] = ()
    final_weights: Mapping[str, float] = field(default_factory=dict)
