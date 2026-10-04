"""Source-specific provider lifecycles over the common read contract."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Protocol

import numpy as np

from ohlryn._validation import require_utc_datetime
from ohlryn.data.candles import CandleFrame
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
        max_candles: int | Mapping[timedelta, int] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if isinstance(max_candles, Mapping):
            if any(
                not isinstance(timeframe, timedelta) or type(limit) is not int or limit <= 0
                for timeframe, limit in max_candles.items()
            ):
                raise ValueError(
                    "live candle retention map must have timeframe keys and positive integer values"
                )
            max_candles = dict(max_candles)
        elif max_candles is not None and (type(max_candles) is not int or max_candles <= 0):
            raise ValueError("live candle retention must be a positive integer or timeframe map")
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
        if incoming.instrument_id != instrument_id or incoming.timeframe != timeframe:
            raise ValueError("live candle source returned a different key")
        key = (instrument_id, timeframe)
        current = self._frames.get(key)
        result = _merge_newest(
            (incoming,) if current is None else (current, incoming),
            self._retention_for(timeframe),
        )
        self._frames[key] = result
        return result

    def forget(self, instrument_id: str) -> None:
        """Drop cached frames and the source's cursor for a retired instrument.

        A universe rotation stops refreshing an instrument but was never told
        to drop it, so its frame and the source's ``_loaded_through`` cursor
        would sit here for the run's life. If the instrument returns, the
        source would merge a fresh incremental read onto that stale frame by
        open_time and leave the span between them a permanent hole. Dropping
        both here lets a returning instrument start cold instead.
        """
        for key in [key for key in self._frames if key[0] == instrument_id]:
            del self._frames[key]
        forget_source = getattr(self._source, "forget", None)
        if forget_source is not None:
            forget_source(instrument_id)

    def _retention_for(self, timeframe: timedelta) -> int | None:
        if isinstance(self._max_candles, Mapping):
            try:
                return self._max_candles[timeframe]
            except KeyError as exc:
                raise ValueError(f"live candle retention has no budget for {timeframe}") from exc
        return self._max_candles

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


def _merge_newest(frames: tuple[CandleFrame, ...], retention: int | None) -> CandleFrame:
    """One frame of every open time `frames` hold, the later frame's candle winning.

    Ordered by open time and cut to the newest `retention` candles; held to the
    frame contract again, since two valid frames need not interleave into one.
    """

    open_times = np.concatenate([frame.open_time for frame in frames])
    # ``unique`` keeps each value's first occurrence, so reading back to front
    # keeps the last -- the newest frame's -- and returns them in time order.
    _, from_back = np.unique(open_times[::-1], return_index=True)
    keep = open_times.size - 1 - from_back
    if retention is not None:
        keep = keep[-retention:]
    return CandleFrame.from_columns(
        frames[0].instrument_id,
        frames[0].timeframe,
        open_times[keep],
        {
            name: np.concatenate([getattr(frame, name) for frame in frames])[keep]
            for name in ("open", "high", "low", "close", "volume")
        },
    )


__all__ = [
    "AsyncCandleSource",
    "HistoricalCandleProvider",
    "LiveCandleProvider",
    "RefreshableCandleProvider",
]
