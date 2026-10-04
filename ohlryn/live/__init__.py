"""Live exchange access: accounts, orders, fills and streams.

This is the venue-facing half of the framework. It reads and writes a real
account, so unlike the rest of the package it opens sockets, and its transport
dependencies are an optional extra:

    pip install 'ohlryn[live]'

Credentials are passed to a connector as values. Nothing here reads an
environment variable, resolves an account profile, or knows where a deployment
keeps its secrets — ``LiveAccountProfile`` names the environment variables and
whoever resolves them injects the results, which is what lets one connector
serve more than one deployment.
"""

from __future__ import annotations

from ohlryn.live._order_identity import is_compact_grid_order_id
from ohlryn.live.catalog import InstrumentCatalogEntry, InstrumentCatalogSnapshot
from ohlryn.live.credentials import Secret
from ohlryn.live.errors import (
    AmbiguousOrderSubmission,
    BinanceAPIError,
    BinanceRateLimited,
    BybitAPIError,
    BybitRateLimited,
    DefinitiveOrderRejection,
    ExchangeAPIError,
    ExchangeRateLimited,
    InvalidClientOrderIdentity,
    KisAPIError,
    KisAuthError,
    KisHistoryUnavailable,
    KisRateLimited,
    KisUnanswered,
    LiveDependencyError,
    LiveError,
    OrderNotSent,
    OrderSubmissionError,
)
from ohlryn.live.exchange.base import IExchange, UnsupportedOperation
from ohlryn.live.exchange.binance import BinanceFuturesClient, BinanceStreamManager
from ohlryn.live.exchange.bybit import BybitFuturesClient, BybitStreamManager
from ohlryn.live.exchange.kis import (
    KisEnvironment,
    KisInstrument,
    KisMasterUnavailable,
    KisStreamManager,
    KisSubscriptionLimitReached,
    KisUsStockClient,
)
from ohlryn.live.exchange.rate_limit import AsyncRateLimiter
from ohlryn.live.exchange.stream import (
    BaseStreamManager,
    ConnectionManager,
    MarketStreamBinding,
    OrderStreamBinding,
    SubscriptionManager,
)
from ohlryn.live.execution import (
    CONDITIONAL_ORDER_TYPES,
    BufferedExchangeUpdate,
    Clock,
    DuplicateOrderError,
    EventSink,
    ExecutionCheckpoint,
    ExecutionEvent,
    ExecutionEventKind,
    ExecutionEventSeverity,
    ExecutionOrderRole,
    ExecutionOrderSnapshot,
    ExecutionPolicy,
    ExecutionRepository,
    ExecutionStatus,
    LiveExecutionCoordinator,
    LiveExecutionError,
    OrderIntent,
    PositionExpectation,
    PositionReconciliation,
    PositionReconciliationKind,
    ShortSellingUnsupported,
    StrategyRisk,
    SystemClock,
    UnknownOrderError,
)
from ohlryn.live.instruments import InstrumentSymbols
from ohlryn.live.models import (
    AccountBalance,
    AccountCashFlow,
    AccountCashFlowKind,
    ConnectionState,
    ExchangeExecution,
    ExchangeOrder,
    ExchangePosition,
    ExchangePositionDirection,
    ExchangePositionSide,
    MarginMode,
    MarkPrice,
    ObservedCostEvent,
    OrderFill,
    OrderSide,
    OrderStatus,
    StreamData,
    StreamType,
    SubscriptionRequest,
    TimeInForce,
)

__all__ = [
    "AmbiguousOrderSubmission",
    "CONDITIONAL_ORDER_TYPES",
    "AccountBalance",
    "AccountCashFlow",
    "AccountCashFlowKind",
    "AsyncRateLimiter",
    "BaseStreamManager",
    "MarketStreamBinding",
    "OrderStreamBinding",
    "BinanceAPIError",
    "BinanceRateLimited",
    "BinanceFuturesClient",
    "BinanceStreamManager",
    "BybitAPIError",
    "BybitRateLimited",
    "BybitFuturesClient",
    "BybitStreamManager",
    "DefinitiveOrderRejection",
    "BufferedExchangeUpdate",
    "ConnectionManager",
    "ConnectionState",
    "Clock",
    "DuplicateOrderError",
    "ShortSellingUnsupported",
    "ExchangeAPIError",
    "ExchangeRateLimited",
    "ExchangeExecution",
    "ExchangeOrder",
    "ExchangePosition",
    "ExchangePositionDirection",
    "ExchangePositionSide",
    "EventSink",
    "ExecutionCheckpoint",
    "ExecutionEvent",
    "ExecutionEventKind",
    "ExecutionEventSeverity",
    "ExecutionOrderSnapshot",
    "ExecutionOrderRole",
    "ExecutionPolicy",
    "ExecutionRepository",
    "ExecutionStatus",
    "IExchange",
    "is_compact_grid_order_id",
    "InvalidClientOrderIdentity",
    "InstrumentSymbols",
    "InstrumentCatalogEntry",
    "InstrumentCatalogSnapshot",
    "KisAPIError",
    "KisAuthError",
    "KisEnvironment",
    "KisHistoryUnavailable",
    "KisInstrument",
    "KisMasterUnavailable",
    "KisUsStockClient",
    "KisRateLimited",
    "KisUnanswered",
    "KisStreamManager",
    "KisSubscriptionLimitReached",
    "LiveDependencyError",
    "LiveError",
    "OrderNotSent",
    "OrderSubmissionError",
    "LiveExecutionCoordinator",
    "LiveExecutionError",
    "MarginMode",
    "MarkPrice",
    "ObservedCostEvent",
    "OrderFill",
    "OrderIntent",
    "OrderSide",
    "OrderStatus",
    "PositionExpectation",
    "PositionReconciliation",
    "PositionReconciliationKind",
    "Secret",
    "StreamData",
    "StreamType",
    "SubscriptionManager",
    "SubscriptionRequest",
    "StrategyRisk",
    "SystemClock",
    "TimeInForce",
    "UnsupportedOperation",
    "UnknownOrderError",
]
