"""What one allocation backtest is configured by and what it produces."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

import pandas as pd

from ohlryn.allocation import ForcedDefense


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
    forced_defense: ForcedDefense | None = None


@dataclass(frozen=True)
class AllocationRun:
    """The per-session equity of one run, every rebalance it made, and where it ended."""

    equity_curve: pd.DataFrame
    rebalances: tuple[RebalanceRecord, ...] = ()
    final_weights: Mapping[str, float] = field(default_factory=dict)
