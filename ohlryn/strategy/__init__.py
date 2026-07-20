"""Canonical public strategy contract."""

from .base import IStrategy, ParameterContract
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
from .services import DataProvider, Repository, RiskManager, TradeExecutor
from .types import (
    EntryCandidate,
    GridEntry,
    Order,
    OrderSpec,
    OrderType,
    PositionEffect,
    PositionSide,
    StopLossTakeProfitContext,
    TakeProfitRequest,
    Trade,
)

__all__ = [
    "DataProvider",
    "DiagnosticStatus",
    "DuplicateStrategyNameError",
    "EntryCandidate",
    "GridEntry",
    "IStrategy",
    "InvalidStrategyError",
    "Order",
    "OrderSpec",
    "OrderType",
    "ParameterContract",
    "PositionEffect",
    "PositionSide",
    "Repository",
    "RiskManager",
    "StopLossTakeProfitContext",
    "StrategyCatalog",
    "StrategyDiagnostic",
    "StrategyLoader",
    "StrategyNotFoundError",
    "StrategySource",
    "StrategySourceError",
    "TakeProfitRequest",
    "Trade",
    "TradeExecutor",
    "WorkspaceStrategySource",
]
