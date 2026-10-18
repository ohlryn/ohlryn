"""Candles one per exchange session, built from the finer candles a live run reads.

A strategy declaring ``session_bars_from`` reads one candle per session of its
calendar. The venue publishes no such candle, so the run reads the finer series
and builds them with ``session_candles`` -- the function a backtest builds them
with -- rather than with code of its own.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import date, datetime, timedelta

import numpy as np

from ohlryn.application.live.candle_cache import StrategyCandles
from ohlryn.application.live.notify import REPEAT_KEY
from ohlryn.calendar import TradingCalendar, session_close
from ohlryn.data import CandleFrame, session_candles
from ohlryn.data.frames import to_strategy_frame
from ohlryn.live import IExchange

logger = logging.getLogger("ohlryn.live")


class SessionCandles:
    """One strategy's candle reads, its primary timeframe built per session.

    Every other read goes to the run's shared candles unchanged. A read of the
    primary timeframe reads the source series instead and holds the sessions
    closed by ``as_of``. A session the source left incomplete has no candle, as
    in a backtest, and is reported once, as an error an operator is told of.
    """

    def __init__(
        self,
        candles: StrategyCandles,
        *,
        primary: timedelta,
        source: timedelta,
        calendar: TradingCalendar,
        strategy_id: str,
    ) -> None:
        self._candles = candles
        self._primary = primary
        self._source = source
        self._calendar = calendar
        self._strategy_id = strategy_id
        self._reported: set[tuple[str, date]] = set()

    def hold(self, instrument_ids: Iterable[str]) -> None:
        self._candles.hold(instrument_ids)

    def release(self, instrument_id: str) -> None:
        self._candles.release(instrument_id)

    def bind(self, venue: IExchange) -> None:
        self._candles.bind(venue)

    def pin(self, instrument_id: str) -> None:
        self._candles.pin(instrument_id)

    async def refresh(
        self, instrument_id: str, timeframe: timedelta, *, now: datetime
    ) -> CandleFrame | None:
        return await self._candles.refresh(instrument_id, self._series(timeframe), now=now)

    def refreshed_at(self, instrument_id: str, timeframe: timedelta) -> datetime | None:
        return self._candles.refreshed_at(instrument_id, self._series(timeframe))

    def held(self, instrument_id: str, timeframe: timedelta) -> CandleFrame | None:
        held = self._candles.held(instrument_id, self._series(timeframe))
        if timeframe != self._primary:
            return held
        return self._sessions(instrument_id, held, as_of=None, limit=None)

    def latest(
        self, instrument_id: str, timeframe: timedelta, *, as_of: datetime
    ) -> CandleFrame | None:
        latest = self._candles.latest(instrument_id, self._series(timeframe), as_of=as_of)
        if timeframe != self._primary:
            return latest
        return self._sessions(instrument_id, latest, as_of=as_of, limit=None)

    def read_candles(
        self,
        instrument_id: str,
        timeframe: timedelta,
        *,
        as_of: datetime,
        limit: int | None = None,
    ) -> CandleFrame | None:
        if timeframe != self._primary:
            return self._candles.read_candles(instrument_id, timeframe, as_of=as_of, limit=limit)
        source = self._candles.read_candles(instrument_id, self._source, as_of=as_of)
        return self._sessions(instrument_id, source, as_of=as_of, limit=limit)

    def _series(self, timeframe: timedelta) -> timedelta:
        """The series the venue is asked for: the source in place of the sessions."""

        return self._source if timeframe == self._primary else timeframe

    def _sessions(
        self,
        instrument_id: str,
        source: CandleFrame | None,
        *,
        as_of: datetime | None,
        limit: int | None,
    ) -> CandleFrame | None:
        if source is None or not len(source):
            return None
        built, missing = session_candles(to_strategy_frame(source), self._source, self._calendar)
        for day in missing:
            if (instrument_id, day) in self._reported:
                continue
            self._reported.add((instrument_id, day))
            logger.error(
                "strategy %s: %s has no %s session candle: its %s candles are incomplete, "
                "so that session signals nothing",
                self._strategy_id,
                instrument_id,
                day.isoformat(),
                _spelled(self._source),
                extra={REPEAT_KEY: ("session-candle-missing", self._strategy_id, instrument_id)},
            )
        if as_of is not None:
            closed = [
                session_close(self._calendar, opened.to_pydatetime()) <= as_of
                for opened in built["date"]
            ]
            built = built[closed]
        if limit is not None:
            built = built.iloc[-limit:]
        if built.empty:
            return None
        return CandleFrame.from_columns(
            instrument_id,
            self._primary,
            built["date"].dt.tz_convert(None).to_numpy(dtype="datetime64[us]"),
            {name: built[name].to_numpy(dtype=np.float64) for name in _PRICES},
        )


_PRICES = ("open", "high", "low", "close", "volume")


def _spelled(step: timedelta) -> str:
    minutes = int(step.total_seconds() // 60)
    return f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m"


__all__ = ["SessionCandles"]
