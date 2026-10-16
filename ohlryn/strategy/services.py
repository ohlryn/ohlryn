"""Engine-owned services injected into strategies."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Protocol

import pandas as pd

from ohlryn.models.trade import Trade


class TradeExecutor(Protocol):
    """Capital and position operations visible to a strategy.

    A strategy asks through `IStrategy.get_capital`, which picks between the
    two capital questions below; the attribute is the engine's own.
    """

    #: The whole account's realized capital, before any strategy's weight:
    #: ledger cash in a backtest, the wallet balance live.
    current_capital: float

    def get_capital(
        self, strategy_id: str | None = None, *, include_unrealized: bool = False
    ) -> float:
        """Weighted wallet, or weighted whole-account equity when requested."""
        ...

    def get_equity(self, strategy_id: str | None = None) -> float:
        """That share plus unrealized profit on the strategy's own positions."""
        ...

    def has_position(self, pair: str) -> bool: ...


class DataProvider(Protocol):
    """Point-in-time market data visible to a strategy."""

    def load_ohlcv_data(self, pair: str, timeframe: str) -> pd.DataFrame: ...

    def get_analyzed_dataframe(
        self,
        pair: str,
        timeframe: str,
        current_time: datetime | None = None,
    ) -> pd.DataFrame: ...

    def get_latest_bar(
        self, pair: str, timeframe: str, current_time: datetime
    ) -> Mapping[str, Any] | None: ...


class OpenInterestProvider(Protocol):
    """Optional point-in-time open-interest capability."""

    def load_oi_data(self, pair: str, timeframe: str) -> pd.DataFrame: ...


class TakerVolumeProvider(Protocol):
    """Optional point-in-time taker-volume capability."""

    def load_taker_volume_data(self, pair: str, timeframe: str) -> pd.DataFrame: ...


class FundingRateProvider(Protocol):
    """Optional point-in-time funding-rate capability."""

    def load_funding_rate_data(self, pair: str, timeframe: str) -> pd.DataFrame: ...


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
