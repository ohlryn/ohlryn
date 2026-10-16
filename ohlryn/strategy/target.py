"""Target-oriented strategies: declarations and one investment decision.

The candle and live engines retain transport, persistence and recovery ownership.
AllocationContext's point-in-time vocabulary is shared; its existing long-only
compute_weights protocol remains compatible.
"""

from __future__ import annotations

import copy
from abc import abstractmethod
from calendar import monthrange
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, Protocol
from zoneinfo import ZoneInfo

import pandas as pd

from ohlryn.allocation.context import AllocationContext
from ohlryn.strategy.base import IStrategy
from ohlryn.strategy.frame import timeframe_to_minutes
from ohlryn.strategy.portfolio import (
    PortfolioTargetError,
    PortfolioWeight,
    analyzed_rows,
    candle_portfolio_request,
    strategy_signal_data,
)
from ohlryn.strategy.portfolio_execution import MarketOrders, PortfolioExecution

if TYPE_CHECKING:
    from ohlryn.data.signal_inputs import SignalData


class RebalanceSchedule(Protocol):
    def window(self, now: datetime) -> tuple[datetime, datetime]: ...


@dataclass(frozen=True)
class DateSchedule:
    dates: tuple[datetime, ...]

    def __post_init__(self):
        if (
            not self.dates
            or any(d.utcoffset() is None for d in self.dates)
            or any(a >= b for a, b in zip(self.dates, self.dates[1:], strict=False))
        ):
            raise PortfolioTargetError("schedule dates must be aware, unique and increasing")

    def window(self, now):
        past = [d for d in self.dates if d <= now]
        if not past:
            raise PortfolioTargetError("no completed schedule boundary")
        start = past[-1]
        return start, next(
            (d for d in self.dates if d > now), datetime.max.replace(tzinfo=start.tzinfo)
        )


@dataclass(frozen=True)
class MonthEndSchedule:
    timezone: str = "UTC"

    def window(self, now):
        local = now.astimezone(ZoneInfo(self.timezone))
        end = local.replace(
            day=monthrange(local.year, local.month)[1], hour=0, minute=0, second=0, microsecond=0
        )
        if local < end:
            previous = end.replace(day=1) - timedelta(days=1)
            return previous, end
        following = (end + timedelta(days=1)).replace(day=1)
        following = following.replace(day=monthrange(following.year, following.month)[1])
        return end, following


@dataclass(frozen=True)
class IntervalSchedule:
    anchor: datetime
    interval: timedelta

    def __post_init__(self):
        if self.anchor.utcoffset() is None or self.interval <= timedelta(0):
            raise PortfolioTargetError("schedule needs an aware anchor and positive interval")

    def window(self, now: datetime) -> tuple[datetime, datetime]:
        start = self.anchor + ((now - self.anchor) // self.interval) * self.interval
        return start, start + self.interval


@dataclass(frozen=True)
class PortfolioData:
    history_bars: int
    min_history_bars: int = 1
    long_count: int | None = None
    short_count: int | None = None
    include_holdings: bool = False
    additional_data: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class PortfolioContext(AllocationContext):
    data_through: datetime
    additional_data: Mapping[tuple[str, str], pd.DataFrame] = field(default_factory=dict)
    holdings: Mapping[str, Any] = field(default_factory=dict)
    state: Mapping[str, Any] = field(default_factory=dict)
    #: The declared signal inputs, read as of ``data_through``: the closed
    #: sessions the decision may see, already checked to be current.
    signal_data: SignalData | None = None


@dataclass(frozen=True)
class TargetDecision:
    action: Literal["allocate", "keep", "unavailable"]
    weights: tuple[PortfolioWeight, ...] = ()
    cash_weight: float = 0.0
    diagnostics: Mapping[str, Any] = field(default_factory=dict)
    state: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def allocate(cls, weights, *, cash_weight=0.0, diagnostics=None, state=None):
        return cls("allocate", tuple(weights), cash_weight, diagnostics or {}, state or {})

    @classmethod
    def cash(cls):
        return cls.allocate((), cash_weight=1.0)

    @classmethod
    def keep(cls):
        return cls("keep")

    @classmethod
    def unavailable(cls, reason: str):
        return cls("unavailable", diagnostics={"reason": reason})


class PortfolioStrategy(IStrategy):
    """Declare data/schedule/execution and implement compute_target; risk hooks are optional.

    Input frames are detached, point-in-time copies. Mutating them cannot alter
    the provider. Params, holdings and durable business state are read-only views.
    """

    portfolio_rebalance_enable = True
    #: The existing get_capital bool option; a subclass may keep a realized default.
    capital_basis: str = "account_equity"
    data: PortfolioData
    schedule: RebalanceSchedule
    #: How the rebalance orders are sent: at market, or ``LimitLadder(...)``.
    execution: PortfolioExecution = MarketOrders()

    @abstractmethod
    async def compute_target(self, context: PortfolioContext) -> TargetDecision:
        """Choose directions, individual weights and cash within allocated capital."""

    async def calculate_indicators(self, pair, dataframe):
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        return dataframe

    def portfolio_rebalance_due(self, current_time):
        start, _ = self.schedule.window(current_time)
        return (
            start <= current_time < start + timedelta(minutes=timeframe_to_minutes(self.timeframe))
        )

    def portfolio_request(self, current_time, instrument_ids):
        if not self.portfolio_rebalance_enable:
            return None
        start, end = self.schedule.window(current_time)
        duration = timedelta(minutes=timeframe_to_minutes(self.timeframe))
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        through = epoch + ((start - epoch) // duration) * duration
        declaration = asdict(self.data)
        declaration.pop("include_holdings")
        return candle_portfolio_request(
            self,
            current_time,
            instrument_ids,
            signal_at=through - duration,
            data_through=through,
            next_rebalance_at=end,
            **declaration,
            deadband=0,
            parameters={
                **effective_parameters(self),
                "schedule": repr(self.schedule),
                "include_holdings": self.data.include_holdings,
            },
        )


def effective_parameters(strategy: IStrategy) -> dict[str, Any]:
    # Include engine-resolved instance-only config as well as declared defaults.
    values = {
        key: getattr(strategy, key)
        for cls in reversed(type(strategy).__mro__)
        for key, default in vars(cls).items()
        if not key.startswith("_") and isinstance(default, (str, bool, int, float, list, dict))
    }
    for key in getattr(strategy, "_configured_parameter_keys", ()):
        values[key] = getattr(strategy, key)
    return copy.deepcopy(values)


def _window(strategy, pair, timeframe, data_through, opened_by):
    frame, stop = analyzed_rows(strategy, pair, timeframe, data_through, opened_by)
    # Not copied: under pandas copy-on-write a strategy writing to its window
    # copies it then, and the published frame never changes. Copying up front
    # cost a copy per instrument per cycle for a protection already there.
    return frame.iloc[max(stop - strategy.data.history_bars, 0) : stop]


def decision_context(strategy, request, instrument_ids, *, holdings=None, state=None):
    frames = {
        pair: _window(strategy, pair, strategy.timeframe, request.data_through, request.signal_at)
        for pair in instrument_ids
    }
    return PortfolioContext(
        as_of=request.signal_at,
        data_through=request.data_through,
        price_data=MappingProxyType(frames),
        params=frozen_input(effective_parameters(strategy)),
        holdings=frozen_input(holdings or {}),
        state=frozen_input(state or {}),
        signal_data=strategy_signal_data(strategy).at(request.data_through),
        additional_data=MappingProxyType(
            {
                (pair, timeframe): _window(
                    strategy,
                    pair,
                    timeframe,
                    request.data_through,
                    request.data_through - timedelta(minutes=timeframe_to_minutes(timeframe)),
                )
                for pair, timeframe in strategy.data.additional_data
            }
        ),
    )


def frozen_input(value):
    if isinstance(value, Mapping):
        return MappingProxyType({key: frozen_input(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(frozen_input(item) for item in value)
    return copy.deepcopy(value)


def holding_inputs(positions):
    return {
        p.pair: {
            "side": p.side.value,
            "amount": p.current_amount,
            "entry_price": p.entry_price,
            "stake": p.current_stake_amount,
        }
        for p in positions
    }
