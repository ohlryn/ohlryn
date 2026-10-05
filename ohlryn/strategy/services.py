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

    def get_capital(self, strategy_id: str | None = None) -> float:
        """The strategy's weighted share of realized capital."""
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


class RiskManager(Protocol):
    """Optional generic risk-state service injected by an engine.

    Who asks which callback differs:

    - ``should_close_positions`` and ``get_entry_scale`` are asked by the engine
      driving the run, which stops on the candle that first needs one the
      service does not answer.
    - ``is_defensive`` is asked by strategy source, which receives the service
      the engine was given. An engine does not consult it, so a service that
      leaves it out fails only where the strategy asks.

    The thresholds behind every answer belong to whoever supplies the service;
    this contract fixes only the questions.
    """

    def is_defensive(self, strategy_id: str | None, current_time: datetime) -> bool: ...

    def should_close_positions(self, strategy_id: str, current_time: datetime) -> bool:
        """Whether every position of this strategy must be flattened now."""
        ...

    def get_entry_scale(self, strategy_id: str, current_time: datetime) -> float:
        """Multiplier applied to the stake of a signalled or ranked entry.

        Asked when such an entry is being considered, not once per candle, and
        zero refuses it. Exposure taken any other way is unscaled: a grid level
        filling against a resting ladder, and an addition to a position already
        open. A service cannot hold either back this way.
        """
        ...
