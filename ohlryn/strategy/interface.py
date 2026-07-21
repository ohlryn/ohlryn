"""Compatibility imports for the canonical strategy contract.

New code should import from :mod:`ohlryn.strategy`. This module exists only so
an import-only source rewrite can preserve historical ``...interface`` paths.
"""

from . import (
    DataProvider,
    IStrategy,
    ParameterContract,
    Repository,
    RiskManager,
    TradeExecutor,
)

__all__ = [
    "DataProvider",
    "IStrategy",
    "ParameterContract",
    "Repository",
    "RiskManager",
    "TradeExecutor",
]
