"""Compatibility imports for the canonical strategy contract.

New code should import from :mod:`ohlryn.strategy`. This module exists only so
an import-only source rewrite can preserve historical ``...interface`` paths.
"""

from . import (
    DataProvider,
    EntryCandidate,
    GridEntry,
    IStrategy,
    Order,
    OrderSpec,
    OrderType,
    ParameterContract,
    PositionEffect,
    PositionSide,
    Repository,
    RiskManager,
    StopLossTakeProfitContext,
    TakeProfitRequest,
    Trade,
    TradeExecutor,
)

__all__ = [
    "DataProvider",
    "EntryCandidate",
    "GridEntry",
    "IStrategy",
    "Order",
    "OrderSpec",
    "OrderType",
    "ParameterContract",
    "PositionEffect",
    "PositionSide",
    "Repository",
    "RiskManager",
    "StopLossTakeProfitContext",
    "TakeProfitRequest",
    "Trade",
    "TradeExecutor",
]
