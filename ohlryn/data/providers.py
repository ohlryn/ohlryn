"""Source-specific provider lifecycles over the common read contract."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Protocol, cast

from ohlryn._validation import require_utc_datetime
from ohlryn.data.candles import Candle, CandleFrame
from ohlryn.data.readers import CandleReader, InMemoryCandleReader


class AsyncCandleSource(Protocol):
    """Fetch one validated candle snapshot for a source key."""

    async def fetch_candles(
        self,
        instrument_id: str,
        timeframe: timedelta,
    ) -> CandleFrame | None: ...


class RefreshableCandleProvider(CandleReader, Protocol):
    """Live-only refresh capability layered over common candle reads."""

    async def refresh(
        self,
        instrument_id: str,
        timeframe: timedelta,
    ) -> CandleFrame | None: ...


class HistoricalCandleProvider:
    """Immutable run-bounded candle snapshots."""

    def __init__(self, frames: Iterable[CandleFrame] = ()) -> None:
        self._reader = InMemoryCandleReader(frames)

    def read_candles(
        self,
        instrument_id: str,
        timeframe: timedelta,
        *,
        as_of: datetime,
        limit: int | None = None,
    ) -> CandleFrame | None:
        return self._reader.read_candles(
            instrument_id,
            timeframe,
            as_of=as_of,
            limit=limit,
        )


class LiveCandleProvider:
    """Incremental live snapshots with per-key single-flight refresh."""

    def __init__(
        self,
        source: AsyncCandleSource,
        *,
        max_candles: int | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if max_candles is not None and (
            type(max_candles) is not int or max_candles <= 0
        ):
            raise ValueError("live candle retention must be a positive integer")
        self._source = source
        self._max_candles = max_candles
        self._clock = clock
        self._frames: dict[tuple[str, timedelta], CandleFrame] = {}
        self._inflight: dict[
            tuple[str, timedelta],
            asyncio.Task[CandleFrame | None],
        ] = {}

    async def refresh(
        self,
        instrument_id: str,
        timeframe: timedelta,
    ) -> CandleFrame | None:
        key = (instrument_id, timeframe)
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._refresh_once(instrument_id, timeframe))
            self._inflight[key] = task
            def finish(completed: asyncio.Task[CandleFrame | None]) -> None:
                self._finish_refresh(key, completed)

            task.add_done_callback(finish)
        return await asyncio.shield(task)

    def _finish_refresh(
        self,
        key: tuple[str, timedelta],
        task: asyncio.Task[CandleFrame | None],
    ) -> None:
        if not task.cancelled():
            task.exception()
        if self._inflight.get(key) is task:
            self._inflight.pop(key, None)

    async def _refresh_once(
        self,
        instrument_id: str,
        timeframe: timedelta,
    ) -> CandleFrame | None:
        incoming = await self._source.fetch_candles(instrument_id, timeframe)
        if incoming is None:
            return self._frames.get((instrument_id, timeframe))
        if (
            incoming.instrument_id != instrument_id
            or incoming.timeframe != timeframe
        ):
            raise ValueError("live candle source returned a different key")
        key = (instrument_id, timeframe)
        current = self._frames.get(key)
        merged = {
            candle.open_time: candle
            for candle in (() if current is None else cast(tuple[Candle, ...], current.candles))
        }
        merged.update(
            {
                candle.open_time: candle
                for candle in cast(tuple[Candle, ...], incoming.candles)
            }
        )
        candles = tuple(merged[open_time] for open_time in sorted(merged))
        if self._max_candles is not None:
            candles = candles[-self._max_candles :]
        result = CandleFrame(instrument_id, timeframe, candles)
        self._frames[key] = result
        return result

    def read_candles(
        self,
        instrument_id: str,
        timeframe: timedelta,
        *,
        as_of: datetime,
        limit: int | None = None,
    ) -> CandleFrame | None:
        cutoff = require_utc_datetime(as_of, "candle read as_of")
        if limit is not None and (type(limit) is not int or limit <= 0):
            raise ValueError("candle read limit must be a positive integer")
        frame = self._frames.get((instrument_id, timeframe))
        if frame is None:
            return None
        return InMemoryCandleReader([frame]).read_candles(
            instrument_id,
            timeframe,
            as_of=cutoff,
            limit=limit,
        )

    def read_current_candles(
        self,
        instrument_id: str,
        timeframe: timedelta,
        *,
        limit: int | None = None,
    ) -> CandleFrame | None:
        """Read interval-complete candles at the provider's injected clock."""

        return self.read_candles(
            instrument_id,
            timeframe,
            as_of=self._clock(),
            limit=limit,
        )


__all__ = [
    "AsyncCandleSource",
    "HistoricalCandleProvider",
    "LiveCandleProvider",
    "RefreshableCandleProvider",
]
