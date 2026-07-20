"""Engine-owned services injected into strategies."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol

from .types import Trade


class TradeExecutor(Protocol):
    """Capital and position operations visible to a strategy."""

    current_capital: float

    def get_capital(self, strategy_id: str | None = None) -> float: ...

    def has_position(self, pair: str) -> bool: ...


class DataProvider(Protocol):
    """Point-in-time market data visible to a strategy."""

    start_date: datetime
    end_date: datetime
    dataframes: dict[tuple[str, str], Any]

    def load_ohlcv_data(self, pair: str, timeframe: str) -> Any: ...

    def load_oi_data(self, pair: str, timeframe: str) -> Any: ...

    def load_taker_volume_data(self, pair: str, timeframe: str) -> Any: ...

    def get_analyzed_dataframe(
        self,
        pair: str,
        timeframe: str,
        current_time: datetime | None = None,
    ) -> Any: ...

    def get_latest_bar(self, pair: str, timeframe: str, current_time: datetime) -> Any: ...


class Repository(Protocol):
    """Strategy state and trade history persistence boundary."""

    async def get_kv(self, key: str) -> Any | None: ...

    async def set_kv(self, key: str, value: Any) -> None: ...

    async def delete_kv(self, key: str) -> None: ...

    async def save_trade(self, trade: Trade) -> None: ...

    async def get_trades(
        self,
        pair: str | None = None,
        is_open: bool | None = None,
        strategy_id: str | None = None,
    ) -> list[Trade]: ...


class RiskManager(Protocol):
    """Optional generic risk-state service injected by an engine."""

    def is_defensive(self, strategy_id: str | None, current_time: datetime) -> bool: ...
