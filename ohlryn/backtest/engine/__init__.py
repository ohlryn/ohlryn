"""Event-driven backtest engine.

The loop walks a union timeline of candles and resolves, per candle and in a
fixed order, funding accrual, liquidation, stop losses, entries, position
adjustments, exits, grid levels and take profits. Fill and liquidation prices
come from the canonical resolvers in :mod:`ohlryn.backtest.execution`, capital
and position book-keeping from :class:`ohlryn.backtest.ledger.AccountLedger`;
this package owns the ordering and the account state those primitives act on.
"""

from ohlryn.backtest.engine.artifact import (
    EngineArtifactError,
    EngineRunPublication,
    publish_engine_run,
)
from ohlryn.backtest.engine.candle_cache import CandleCache, build_candle_cache
from ohlryn.backtest.engine.checkpoint import (
    ENGINE_COMPATIBILITY_VERSION,
    BacktestCheckpoint,
    CheckpointDataError,
    CheckpointError,
    CheckpointRunResult,
    ProcessedEventCursor,
)
from ohlryn.backtest.engine.data import (
    HistoricalDataSource,
    StrategyDataProvider,
    StrategyDataProxy,
    get_data_end_date,
    get_data_start_date,
)
from ohlryn.backtest.engine.loop import Backtester, StrategyRun
from ohlryn.backtest.engine.market import MarketType
from ohlryn.backtest.engine.numbers import exact_number
from ohlryn.backtest.engine.orders import EntryTarget
from ohlryn.backtest.engine.parameters import auto_convert_strategy_params
from ohlryn.backtest.engine.positions import EnsemblePositionManager, PositionManager
from ohlryn.backtest.engine.repository import InMemoryRepository
from ohlryn.backtest.engine.schedule_params import (
    ScheduleContractError,
    build_parameter_schedule,
)
from ohlryn.backtest.engine.sessions import normalize_session_name

__all__ = [
    "BacktestCheckpoint",
    "CheckpointDataError",
    "CheckpointError",
    "CheckpointRunResult",
    "ProcessedEventCursor",
    "ENGINE_COMPATIBILITY_VERSION",
    "Backtester",
    "CandleCache",
    "EngineArtifactError",
    "EngineRunPublication",
    "EnsemblePositionManager",
    "EntryTarget",
    "HistoricalDataSource",
    "InMemoryRepository",
    "MarketType",
    "PositionManager",
    "ScheduleContractError",
    "StrategyDataProvider",
    "StrategyDataProxy",
    "StrategyRun",
    "auto_convert_strategy_params",
    "build_candle_cache",
    "get_data_end_date",
    "get_data_start_date",
    "build_parameter_schedule",
    "exact_number",
    "normalize_session_name",
    "publish_engine_run",
]
