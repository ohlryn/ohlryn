"""Base class implemented by Ohlryn strategies."""

from __future__ import annotations

import copy
from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, ClassVar, Literal, TypedDict

import pandas as pd

from ohlryn.models.trade import (
    EntryCandidate,
    EntryTargetContext,
    GridEntry,
    OrderSpec,
    OrderType,
    PositionSide,
    StopLossTakeProfitContext,
    TakeProfitRequest,
    Trade,
)

from .portfolio import PortfolioRequest, PortfolioTarget, PortfolioWeight
from .services import DataProvider, Repository, RiskManager, TradeExecutor


class ParameterContract(TypedDict):
    """Strategy-owned scheduling contract for one declared parameter."""

    kind: Literal["number", "boolean"]
    schedulable: bool
    effect: Literal["runtime-only", "recompute-indicators"]


class ScheduleEffect(StrEnum):
    """Whether changing a scheduled parameter rebuilds analyzed signals."""

    RUNTIME_ONLY = "runtime-only"
    RECOMPUTE_INDICATORS = "recompute-indicators"


class IStrategy(ABC):
    """Canonical base class for an externally supplied strategy."""

    custom_leverage = 1
    can_short = True
    position_adjustment_enable: bool = False
    max_position_adjustments: int | None = None
    exit_profit_only: bool = False
    max_open_trades: int | None = None
    # Opt in only when analysis is deterministic and side-effect free and these
    # hooks cover all mutable strategy state required after a process restart.
    checkpoint_state_version: int | None = None
    param_schedule: list[dict[str, Any]] = []
    parameter_contracts: ClassVar[Mapping[str, ParameterContract]] = MappingProxyType({})
    indicator_param_keys: list[str] = []
    charts: dict[str, dict[str, Any]] = {}
    required_capabilities: frozenset[str] = frozenset()
    portfolio_rebalance_enable: bool = False
    portfolio_snapshot: PortfolioTarget | None = None

    def portfolio_request(
        self, current_time: datetime, instrument_ids: tuple[str, ...]
    ) -> PortfolioRequest | None:
        """Identify a closed signal cycle after the full universe is analyzed."""
        return None

    def portfolio_rebalance_due(self, current_time: datetime) -> bool:
        """Whether a new portfolio transaction may start; existing ones can resume."""
        return True

    async def portfolio_weights(
        self, request: PortfolioRequest, instrument_ids: tuple[str, ...]
    ) -> tuple[PortfolioWeight, ...]:
        """Rank once for a new request; every execution phase uses this target."""
        raise NotImplementedError("portfolio strategy must supply weights")

    def __init__(
        self,
        timeframe: str,
        trade_executor: TradeExecutor,
        data_provider: DataProvider,
        repository: Repository,
        filters: list[tuple[str, str]] | None = None,
    ) -> None:
        self.param_schedule = copy.deepcopy(type(self).param_schedule)
        self.indicator_param_keys = list(type(self).indicator_param_keys)
        self.charts = copy.deepcopy(type(self).charts)
        self.timeframe = timeframe
        self.executor = trade_executor
        self.dp = data_provider
        self.filters = filters
        self.repository = repository
        self.risk_manager: RiskManager | None = None
        self.strategy_id: str | None = None
        self._grid_cache_entries: dict[str, list[GridEntry]] = {}

    def get_capital(self, *, include_unrealized: bool = False) -> float:
        """This strategy's weighted share of the account, the figure to size against.

        Realized capital by default: the account's cash or wallet balance
        times this strategy's ``capital_weight``, the same in a backtest and
        live. ``include_unrealized=True`` adds the unrealized profit on this
        strategy's own open positions -- for a decision that should see what
        is at stake now rather than what has been banked.

        Ask this rather than reading ``executor.current_capital``, which is
        the whole account before any weight.
        """
        if include_unrealized:
            return self.executor.get_equity(self.strategy_id)
        return self.executor.get_capital(self.strategy_id)

    def export_backtest_state(self) -> Any:
        """Export declared durable state as finite JSON values; no live checkpoints."""
        raise NotImplementedError("strategy has not declared backtest continuation state")

    def restore_backtest_state(self, state: Any) -> None:
        """Restore after indicator preparation, without re-running bot_start()."""
        raise NotImplementedError("strategy has not declared backtest continuation state")

    async def bot_start(self) -> None:
        return None

    async def bot_end(self) -> None:
        return None

    @abstractmethod
    async def calculate_indicators(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        """Return ``dataframe`` with every indicator required by later callbacks."""

    @abstractmethod
    async def calculate_entry_trend(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        """Return ``dataframe`` with entry signal columns."""

    @abstractmethod
    async def calculate_exit_trend(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        """Return ``dataframe`` with exit signal columns."""

    async def confirm_trade_entry(
        self,
        current_time: datetime,
        pair: str,
        side: PositionSide,
    ) -> bool:
        return True

    async def get_entry_order(
        self,
        current_time: datetime,
        pair: str,
        price: float,
        side: PositionSide,
        retry_count: int,
        tag: str | None,
    ) -> OrderSpec:
        return OrderSpec(order_type=OrderType.MARKET, price=price)

    async def get_exit_order(
        self,
        current_time: datetime,
        trade: Trade,
        price: float,
        side: PositionSide,
        retry_count: int,
        tag: str | None,
    ) -> OrderSpec:
        return OrderSpec(order_type=OrderType.MARKET, price=price)

    async def get_adjust_order(
        self,
        current_time: datetime,
        trade: Trade,
        price: float,
        side: PositionSide,
        retry_count: int,
        tag: str | None,
    ) -> OrderSpec:
        return OrderSpec(order_type=OrderType.MARKET, price=price)

    async def after_close_position(
        self,
        current_time: datetime,
        pair: str,
        trade: Trade,
    ) -> None:
        return None

    async def custom_exit(
        self,
        current_time: datetime,
        pair: str,
        trade: Trade,
        current_rate: float,
    ) -> bool | tuple[bool, str | None]:
        return False

    async def custom_stake_amount(
        self,
        current_time: datetime,
        pair: str,
        current_rate: float,
        side: PositionSide,
    ) -> float:
        return self.get_capital()

    async def long_entry_target(
        self,
        context: EntryTargetContext,
        tag: str | None,
    ) -> float | tuple[float, str | None] | EntryCandidate | None:
        """Return the long high-breakout trigger price, or ``None`` to decline."""
        return context.market_price

    async def short_entry_target(
        self,
        context: EntryTargetContext,
        tag: str | None,
    ) -> float | tuple[float, str | None] | EntryCandidate | None:
        """Return the short low-breakout trigger price, or ``None`` to decline."""
        return context.market_price

    async def custom_stop_loss(
        self,
        current_time: datetime,
        trade: Trade,
        current_rate: float,
        side: PositionSide,
        context: StopLossTakeProfitContext,
    ) -> float | None:
        return None

    async def custom_take_profit(
        self,
        current_time: datetime,
        trade: Trade,
        current_rate: float,
        side: PositionSide,
        context: StopLossTakeProfitContext,
    ) -> float | TakeProfitRequest | None:
        return None

    async def adjust_trade_position(
        self,
        current_time: datetime,
        trade: Trade,
        current_rate: float,
        current_profit: float,
        min_stake: float | None = None,
        max_stake: float | None = None,
        **kwargs: Any,
    ) -> float | None | tuple[float | None, str | None]:
        return None

    async def grid_entries(self, current_time: datetime, pair: str) -> list[GridEntry]:
        return []

    async def rank_candidates(
        self,
        current_time: datetime,
        candidates: list[EntryCandidate],
    ) -> list[EntryCandidate]:
        return candidates

    async def get_grid_entries_cache(
        self,
        current_time: datetime,
        pair: str,
        has_position: bool,
    ) -> list[GridEntry]:
        if not has_position:
            self._grid_cache_entries.pop(pair, None)
        entries = self._grid_cache_entries.get(pair)
        if entries is None:
            entries = await self.grid_entries(current_time, pair)
            self._grid_cache_entries[pair] = entries
        return entries
