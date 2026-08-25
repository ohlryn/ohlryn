"""What a driven strategy is handed in place of an engine's own services.

``IStrategy`` is service-injected by construction: it is given a data provider,
a trade executor and a repository, and asks them rather than reaching for
anything itself. That is the whole seam between research and live -- the
strategy does not change, these do.

Each one here answers the same protocol a backtest's does, over live sources,
and each says plainly where it is narrower.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd

from ohlryn.application.live.errors import LiveConfigError
from ohlryn.backtest.candle_adapter import filter_calendar_overlaps
from ohlryn.calendar import TradingCalendar
from ohlryn.data import CandleFrame
from ohlryn.live import IExchange
from ohlryn.models.trade import Trade


class VenueCandleSource:
    """Reads one instrument's candles off the venue this run already opened.

    The candle read contract is keyed by duration and a venue's endpoint is
    keyed by a spelling, so this holds the spellings the strategy config
    declared rather than deriving one back from the duration. Deriving would
    turn a declared ``60m`` into ``1h`` on the wire, which is the same duration
    and not necessarily the same request.
    """

    def __init__(
        self,
        venue: IExchange,
        *,
        limit: int,
        labels: Mapping[timedelta, str],
        calendar: TradingCalendar,
    ) -> None:
        self._venue = venue
        self._limit = limit
        self._labels = labels
        self._calendar = calendar

    async def fetch_candles(
        self,
        instrument_id: str,
        timeframe: timedelta,
    ) -> CandleFrame | None:
        label = self._labels.get(timeframe)
        if label is None:  # pragma: no cover - only declared timeframes are asked for
            raise LiveConfigError(f"no declared timeframe spells {timeframe}")
        frame = await self._venue.fetch_ohlcv(
            instrument_id,
            label,
            limit=self._limit,
        )
        if frame is None or frame.empty:
            return None
        # The same filter the backtest applies at load, through the same
        # function: a bar is kept when its interval overlaps an open instant at
        # all. Doing it here rather than at the decision means retention and the
        # closed-candle cutoff both see the timeline the backtest walked, rather
        # than one with rows the research run never had. ``always_open`` returns
        # the frame untouched, so a perpetual pays nothing for this.
        frame = filter_calendar_overlaps(frame, self._calendar, timeframe, open_time_column="date")
        if frame.empty:
            return None
        return CandleFrame(
            instrument_id,
            timeframe,
            tuple(
                {
                    "open_time": _as_utc(row.date),
                    "open": float(row.open),
                    "high": float(row.high),
                    "low": float(row.low),
                    "close": float(row.close),
                    "volume": float(row.volume),
                }
                for row in frame.itertuples()
            ),
        )


class DriverTradeExecutor:
    """The capital and position questions a strategy is allowed to ask.

    Position answers come from the venue snapshot the tick already read, not
    from a second read: two reads inside one decision could disagree, and a
    strategy asking twice would then be told two different things about the
    same instant.
    """

    def __init__(self, capital: float) -> None:
        self.current_capital = capital
        self._positions: dict[str, Trade] = {}

    def observe(self, pair: str, position: Trade | None) -> None:
        """Record what one instrument holds, without forgetting the others.

        Replacing the whole map per instrument would make ``has_position`` for
        every instrument but the one being decided answer ``False``, which a
        strategy sizing one leg against another would read as flat.
        """

        if position is None:
            self._positions.pop(pair, None)
        else:
            self._positions[pair] = position

    def get_capital(self, strategy_id: str | None = None) -> float:
        return self.current_capital

    def has_position(self, pair: str) -> bool:
        return pair in self._positions

    def get_position(self, pair: str) -> Trade | None:
        return self._positions.get(pair)


class UnboundDataProvider:
    """What a strategy holds between being built and the run being started.

    A strategy is built while the run is still being assembled -- that is what
    lets ``live doctor`` refuse a bad one without opening a socket -- and the
    venue its candles come from does not exist yet. Handing over ``None`` would
    make a constructor that reads its data provider fail with an AttributeError
    about NoneType; this says what actually happened.
    """

    def _unbound(self, *_arguments: Any, **_keywords: Any) -> Any:
        raise LiveConfigError(
            "a driven strategy reads market data from the run's venue, which is bound "
            "when the run starts; a strategy cannot read candles in its constructor"
        )

    load_ohlcv_data = _unbound
    load_oi_data = _unbound
    load_taker_volume_data = _unbound
    get_analyzed_dataframe = _unbound
    get_latest_bar = _unbound


class DriverRepository:
    """Strategy-owned key/value state and trade history, for the life of the run.

    Not durable, and that is stated rather than implied: a strategy keeping
    state here finds it empty after a restart. A deployment that needs it kept
    keeps it brings its own ``ExecutionRepository`` through the live config's
    ``plugins.repository``, which is durable because it is the caller's.
    """

    def __init__(self) -> None:
        self._values: dict[str, Any] = {}
        self._trades: list[Trade] = []

    async def get_kv(self, key: str) -> Any | None:
        return self._values.get(key)

    async def set_kv(self, key: str, value: Any) -> None:
        self._values[key] = value

    async def delete_kv(self, key: str) -> None:
        self._values.pop(key, None)

    async def save_trade(self, trade: Trade) -> None:
        self._trades.append(trade)

    async def get_trades(
        self,
        pair: str | None = None,
        is_open: bool | None = None,
        strategy_id: str | None = None,
    ) -> list[Trade]:
        return [
            trade
            for trade in self._trades
            if (pair is None or trade.pair == pair)
            and (is_open is None or trade.is_open is is_open)
            and (strategy_id is None or trade.strategy_id == strategy_id)
        ]


def _as_utc(value: Any) -> datetime:
    stamp = pd.Timestamp(value)
    stamp = stamp.tz_localize(UTC) if stamp.tz is None else stamp.tz_convert(UTC)
    return stamp.to_pydatetime()


__all__ = [
    "UnboundDataProvider",
    "DriverRepository",
    "DriverTradeExecutor",
    "VenueCandleSource",
]
