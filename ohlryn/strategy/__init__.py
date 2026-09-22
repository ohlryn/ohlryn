"""Canonical public strategy contract."""

from .base import IStrategy, ParameterContract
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
from .services import (
    DataProvider,
    FundingRateProvider,
    OpenInterestProvider,
    Repository,
    RiskManager,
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
    "IntervalSchedule",
    "DataProvider",
    "DiagnosticStatus",
    "DuplicateStrategyNameError",
    "FundingRateProvider",
    "IStrategy",
    "InvalidStrategyError",
    "OpenInterestProvider",
    "ParameterContract",
    "PortfolioRequest",
    "PortfolioTarget",
    "PortfolioTargetError",
    "PortfolioWeight",
    "Repository",
    "RiskManager",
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
    "timeframe_to_minutes",
    "wants_signal_exit",
]

from .target import (
    DateSchedule,
    IntervalSchedule,
    MonthEndSchedule,
    PortfolioContext,
    PortfolioData,
    PortfolioStrategy,
    TargetDecision,
)
