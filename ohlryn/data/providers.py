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


#: How many candles one series keeps: a number for every series, a number per
#: timeframe, or the answer for one series at the moment it is merged.
CandleRetention = int | Mapping[timedelta, int] | Callable[[str, timedelta], int]


class LiveCandleProvider:
    """Incremental live snapshots with per-key single-flight refresh.

    One provider can serve several readers -- a live run's strategies share
    one -- so what it holds is keyed by series alone and a refresh another
    reader already started is joined rather than repeated. ``admission`` bounds
    how many reads reach the source at once across all of them; a reader
    joining a read in flight does not take a place.
    """

    def __init__(
        self,
        source: AsyncCandleSource,
        *,
        max_candles: CandleRetention | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        admission: asyncio.Semaphore | None = None,
        adjust: Callable[[CandleFrame], CandleFrame] | None = None,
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
        elif (
            max_candles is not None
            and not callable(max_candles)
            and (type(max_candles) is not int or max_candles <= 0)
        ):
            raise ValueError(
                "live candle retention must be a positive integer, timeframe map or callable"
            )
        self._source = source
        self._max_candles = max_candles
        self._clock = clock
        self._admission = admission
        self._frames: dict[tuple[str, timedelta], CandleFrame] = {}
        # With ``adjust``, the bars as the source returned them, which is what
        # a refresh merges onto. ``_frames`` is then what readers read: these,
        # adjusted afresh on every refresh, so a factor that moved while the
        # run was up moves every held bar and not only the newest.
        self._adjust = adjust
        self._raw: dict[tuple[str, timedelta], CandleFrame] = {}
        # The read in flight per series, with the generation it started in.
        self._inflight: dict[
            tuple[str, timedelta],
            tuple[asyncio.Task[CandleFrame | None], int],
        ] = {}
        # When each series was last read through, by the clock at the moment
        # the read was started. A read joined later is the same read, so it is
        # dated once, by whoever started it.
        self._refreshed_at: dict[tuple[str, timedelta], datetime] = {}
        # Raised by every `forget` and `reread`. A read that started in an
        # earlier generation learned about a series that has since been reset,
        # so nothing it learned is kept: not its date, not the source's cursor,
        # and -- for a forgotten series -- not its frame.
        self._generations: dict[tuple[str, timedelta], int] = {}

    async def refresh(
        self,
        instrument_id: str,
        timeframe: timedelta,
    ) -> CandleFrame | None:
        key = (instrument_id, timeframe)
        while True:
            inflight = self._inflight.get(key)
            if inflight is None:
                generation = self._generations.get(key, 0)
                task = asyncio.create_task(
                    self._refresh_once(instrument_id, timeframe, self._clock(), generation)
                )
                self._inflight[key] = (task, generation)

                def finish(completed: asyncio.Task[CandleFrame | None]) -> None:
                    self._finish_refresh(key, completed)

                task.add_done_callback(finish)
                inflight = (task, generation)
            task, started_in = inflight
            # A read from before a reset answers the old question, whoever
            # started it. Let it land -- two reads of one series at once would
            # race to merge -- and then ask the new one.
            try:
                result = await asyncio.shield(task)
            except Exception:
                if self._generations.get(key, 0) == started_in:
                    raise
                continue
            if self._generations.get(key, 0) == started_in:
                return result

    def refreshed_at(self, instrument_id: str, timeframe: timedelta) -> datetime | None:
        """When the last read of this series that succeeded was started.

        A read that failed is not an answer and leaves this where it was, so a
        reader asking whether the series is fresh asks the venue again rather
        than settling for an error someone else was handed.
        """

        return self._refreshed_at.get((instrument_id, timeframe))

    def held(self, instrument_id: str, timeframe: timedelta) -> CandleFrame | None:
        """Everything held for this series, the candle still forming included."""

        return self._frames.get((instrument_id, timeframe))

    def _finish_refresh(
        self,
        key: tuple[str, timedelta],
        task: asyncio.Task[CandleFrame | None],
    ) -> None:
        if not task.cancelled():
            task.exception()
        inflight = self._inflight.get(key)
        if inflight is not None and inflight[0] is task:
            self._inflight.pop(key, None)

    async def _refresh_once(
        self,
        instrument_id: str,
        timeframe: timedelta,
        started: datetime,
        generation: int,
    ) -> CandleFrame | None:
        if self._admission is None:
            incoming = await self._source.fetch_candles(instrument_id, timeframe)
        else:
            async with self._admission:
                incoming = await self._source.fetch_candles(instrument_id, timeframe)
        key = (instrument_id, timeframe)
        if self._generations.get(key, 0) != generation:
            # The source moved its cursor as this read ended; the reset said
            # it must not have one.
            self._rewind_source(instrument_id, timeframe)
            return self._frames.get(key)
        held = self._raw if self._adjust is not None else self._frames
        if incoming is None:
            raw = held.get(key)
        else:
            if incoming.instrument_id != instrument_id or incoming.timeframe != timeframe:
                raise ValueError("live candle source returned a different key")
            current = held.get(key)
            raw = _merge_newest(
                (incoming,) if current is None else (current, incoming),
                self._retention_for(instrument_id, timeframe),
            )
            held[key] = raw
        if raw is not None and self._adjust is not None:
            self._frames[key] = self._adjust(raw)
        self._refreshed_at[key] = started
        return self._frames.get(key)

    def forget(self, instrument_id: str, timeframe: timedelta | None = None) -> None:
        """Drop cached frames and the source's cursor for a retired series.

        A universe rotation stops refreshing an instrument but was never told
        to drop it, so its frame and the source's ``_loaded_through`` cursor
        would sit here for the run's life. If the instrument returns, the
        source would merge a fresh incremental read onto that stale frame by
        open_time and leave the span between them a permanent hole. Dropping
        both here lets a returning instrument start cold instead.

        Without ``timeframe`` every series of the instrument goes; with one,
        only that series does, which is what a provider several readers share
        needs when only one of them stops reading it.
        """
        keys = {
            key
            for key in self._frames.keys()
            | self._raw.keys()
            | self._refreshed_at.keys()
            | self._inflight.keys()
            if key[0] == instrument_id and timeframe in (None, key[1])
        }
        if timeframe is not None:
            keys.add((instrument_id, timeframe))
        for key in keys:
            self._frames.pop(key, None)
            self._raw.pop(key, None)
            self._refreshed_at.pop(key, None)
            self._generations[key] = self._generations.get(key, 0) + 1
        self._forget_source(instrument_id, timeframe)

    def reread(self, instrument_id: str, timeframe: timedelta) -> None:
        """Make the next refresh of this series read its whole window again.

        What is held stays, and the window is merged onto it as any refresh
        is. For a reader that now wants more history than the series was first
        read with: a refresh measured from the source's cursor would never
        reach back for it.
        """

        key = (instrument_id, timeframe)
        self._refreshed_at.pop(key, None)
        self._generations[key] = self._generations.get(key, 0) + 1
        self._rewind_source(instrument_id, timeframe)

    def _rewind_source(self, instrument_id: str, timeframe: timedelta) -> None:
        """Drop the source's cursor for a series whose held bars stay.

        A source that reads a series on a basis of its own -- traded or
        adjusted -- keeps it through a rewind, since the bars already held were
        read on it. One without ``rewind`` is told to forget the series.
        """

        rewind = getattr(self._source, "rewind", None)
        if rewind is None:
            self._forget_source(instrument_id, timeframe)
        else:
            rewind(instrument_id, timeframe)

    def _forget_source(self, instrument_id: str, timeframe: timedelta | None) -> None:
        forget_source = getattr(self._source, "forget", None)
        if forget_source is None:
            return
        if timeframe is None:
            forget_source(instrument_id)
        else:
            forget_source(instrument_id, timeframe)

    def _retention_for(self, instrument_id: str, timeframe: timedelta) -> int | None:
        if isinstance(self._max_candles, Mapping):
            try:
                return self._max_candles[timeframe]
            except KeyError as exc:
                raise ValueError(f"live candle retention has no budget for {timeframe}") from exc
        if callable(self._max_candles):
            return self._max_candles(instrument_id, timeframe)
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


class LiveCandleSnapshot:
    """One reader's fixed view of a live provider other readers share.

    What a reader reads stays what it held when it last called `pin`, however
    the provider changes underneath it: another reader's refresh replaces the
    provider's frame for a series rather than editing it, so holding the frame
    that was current is holding a snapshot. A decision that reads one
    timeframe, waits, and reads another therefore reads both as they were when
    it finished receiving, never one of them as another reader left it since.

    It also reads only as far back as this reader would have on its own. The
    provider holds the longest history any of its readers asked for; this
    reader sees the newest ``history`` candles of the first frame it pinned
    and everything that arrived after them, up to its own ``retention`` -- the
    window a provider of its own would have held. One exception: a first read
    seeded from a candle store hands over the stored history plus every bar
    since, and a provider of its own would have kept those later bars on top of
    its declared history. Here the declared history is what it keeps.
    """

    def __init__(
        self,
        provider: LiveCandleProvider,
        *,
        history: Mapping[timedelta, int],
        retention: Mapping[timedelta, int],
    ) -> None:
        self._provider = provider
        self._history = dict(history)
        self._retention = dict(retention)
        self._pinned: dict[tuple[str, timedelta], tuple[CandleFrame, CandleFrame]] = {}
        # The oldest candle this reader holds per series, fixed by its first pin.
        self._floors: dict[tuple[str, timedelta], np.datetime64] = {}

    def pin(self, instrument_id: str) -> None:
        """Take what the provider holds now for every timeframe this reader reads.

        All of them in one step, with nothing awaited in between, so they are
        one instant of the provider rather than several.
        """

        for timeframe in self._history:
            key = (instrument_id, timeframe)
            frame = self._provider.held(instrument_id, timeframe)
            if frame is None:
                self._pinned.pop(key, None)
                continue
            pinned = self._pinned.get(key)
            if pinned is not None and pinned[0] is frame:
                continue
            floor = self._floors.get(key)
            if floor is None:
                floor = frame.open_time[max(0, len(frame) - self._history[timeframe])]
                # Fixed only from a frame read since the series was last reset.
                # One a reread has not answered yet was read for shorter
                # readers, and its oldest candle is not where this one starts.
                if self._provider.refreshed_at(instrument_id, timeframe) is not None:
                    self._floors[key] = floor
            start = max(
                int(np.searchsorted(frame.open_time, floor, side="left")),
                len(frame) - self._retention[timeframe],
            )
            self._pinned[key] = (frame, frame if start <= 0 else frame._slice(start, len(frame)))

    def forget(self, instrument_id: str) -> None:
        for key in [
            key for key in self._pinned.keys() | self._floors.keys() if key[0] == instrument_id
        ]:
            self._pinned.pop(key, None)
            self._floors.pop(key, None)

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
        pinned = self._pinned.get((instrument_id, timeframe))
        if pinned is None:
            return None
        return InMemoryCandleReader([pinned[1]]).read_candles(
            instrument_id,
            timeframe,
            as_of=cutoff,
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
    "LiveCandleSnapshot",
    "RefreshableCandleProvider",
]
