"""Canonical public strategy contract."""

from .base import IStrategy, ParameterContract, ScheduleEffect
from .data import StrategyDataView
from .frame import merge_informative_pair, timeframe_to_minutes
from .loader import (
    DiagnosticStatus,
    DuplicateStrategyNameError,
    InvalidStrategyError,
    StrategyCatalog,
    StrategyDiagnostic,
    StrategyLoader,
    StrategyNotFoundError,
    StrategySource,
    StrategySourceError,
    WorkspaceStrategySource,
)
from .portfolio import (
    PortfolioRequest,
    PortfolioTarget,
    PortfolioTargetError,
    PortfolioWeight,
    candle_portfolio_request,
)
from .quantity import PortfolioQuantityRule
from .schedule_metadata import ScheduleMetadataError, resolve_parameter_contracts
from .services import (
    DataProvider,
    FundingRateProvider,
    OpenInterestProvider,
    Repository,
    TakerVolumeProvider,
    TradeExecutor,
)
from .signals import SIGNAL_COLUMNS, analyze_signals, entry_signals, wants_signal_exit

__all__ = [
    "PortfolioQuantityRule",
    "DateSchedule",
    "MonthEndSchedule",
    "PortfolioStrategy",
    "TargetDecision",
    "PortfolioData",
    "PortfolioContext",
    "MarketOrders",
    "LimitLadder",
    "IntervalSchedule",
    "DataProvider",
    "DiagnosticStatus",
    "DuplicateStrategyNameError",
    "FundingRateProvider",
    "IStrategy",
    "InvalidStrategyError",
    "OpenInterestProvider",
    "ParameterContract",
    "ScheduleEffect",
    "ScheduleMetadataError",
    "PortfolioRequest",
    "PortfolioTarget",
    "PortfolioTargetError",
    "PortfolioWeight",
    "Repository",
    "SIGNAL_COLUMNS",
    "StrategyCatalog",
    "StrategyDiagnostic",
    "StrategyDataView",
    "StrategyLoader",
    "StrategyNotFoundError",
    "StrategySource",
    "StrategySourceError",
    "TakerVolumeProvider",
    "TradeExecutor",
    "WorkspaceStrategySource",
    "analyze_signals",
    "candle_portfolio_request",
    "entry_signals",
    "merge_informative_pair",
    "resolve_parameter_contracts",
    "timeframe_to_minutes",
    "wants_signal_exit",
]

from .portfolio_execution import LimitLadder, MarketOrders
from .target import (
    DateSchedule,
    IntervalSchedule,
    MonthEndSchedule,
    PortfolioContext,
    PortfolioData,
    PortfolioStrategy,
    TargetDecision,
)
