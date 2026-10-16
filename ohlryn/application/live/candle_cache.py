"""One copy of every live candle series a run reads, shared by its strategies.

Each driven strategy used to build its own provider and source, so two
strategies trading the same coin at the same timeframe asked the venue for the
same bars, held them twice and judged twice whether they were fresh. A run
builds one of these instead and every strategy subscribes to it.

What is shared is the raw series and the facts about reading it: the bars, the
source's refresh cursor, a read in flight, and when the series was last read.
What is not shared is anything a strategy derives -- its analysed frames, the
moment its reads are bounded by, and the frame it is handed, which is a copy.
Each strategy reads through a snapshot of its own, fixed when its reads for the
decision end, so another strategy's fetch never lands in the middle of one.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from ohlryn.application.live.driven_services import VenueCandleSource
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.stored_candles import LocalCandleStore
from ohlryn.calendar import TradingCalendar
from ohlryn.data import CandleFrame
from ohlryn.data.providers import LiveCandleProvider, LiveCandleSnapshot
from ohlryn.live import IExchange

#: Candle reads the whole run keeps on the wire at once. Enough that a
#: lead-window decision over a handful of instruments reads them in a round trip or
#: two rather than one after another; few enough that the venue's weight count
#: comes back before many more go out, which is what the connector paces candle
#: reads by. One bound for the run rather than one per strategy, which would
#: let three strategies put three times as many reads in flight.
READ_CONCURRENCY = 8

_CHART_HISTORY_BARS = 5_000
_RETENTION_HEADROOM_BARS = 500


def retained_history(fetch_budget: int) -> int:
    """Keep more candles than the strategy analyses, so an operator can chart back.

    How many candles a strategy needs to decide and how many an operator wants
    to look at are two different questions, and they had one answer here: the
    declared budget went to both the venue source and the provider's retention,
    so the provider dropped a candle for every one it took. A separately
    accumulating history store hid that -- charts read it, not the provider --
    and it stops hiding it the moment that store goes away.

    The numbers are the ones Vector's live provider has always used:
    ``max(5000, declared + 500)``, where 5000 is also the candle endpoint's
    maximum page.
    """

    return max(_CHART_HISTORY_BARS, fetch_budget + _RETENTION_HEADROOM_BARS)


class LiveCandleCache:
    """The run's candle series, read once and held once for every strategy."""

    def __init__(self, *, read_concurrency: int = READ_CONCURRENCY) -> None:
        self._read_concurrency = read_concurrency
        self._admission: asyncio.Semaphore | None = None
        self._venue: IExchange | None = None
        self._now = datetime.now(UTC)
        self._lanes: list[_Lane] = []

    def subscribe(
        self,
        *,
        calendar: TradingCalendar,
        labels: Mapping[timedelta, str],
        history: Mapping[timedelta, int],
        store: LocalCandleStore | None = None,
    ) -> StrategyCandles:
        """A strategy's handle on the series it declares.

        Series are shared between strategies that would read them the same
        way: the same calendar, the same store, and the same spelling for each
        timeframe on the wire. A strategy that differs in any of these reads
        its own copy rather than one filtered or requested for someone else.
        """

        lane = next(
            (lane for lane in self._lanes if lane.accepts(calendar, labels, store)),
            None,
        )
        if lane is None:
            lane = _Lane(self, calendar, store)
            self._lanes.append(lane)
        lane.labels.update(labels)
        return StrategyCandles(lane, history)

    def _bind(self, venue: IExchange) -> None:
        if self._venue is None:
            self._venue = venue
        elif self._venue is not venue:
            raise LiveConfigError("strategies sharing live candles must read one venue")

    def _read_admission(self) -> asyncio.Semaphore:
        # Made on first use, inside the running loop the run reads from.
        if self._admission is None:
            self._admission = asyncio.Semaphore(self._read_concurrency)
        return self._admission


@dataclass(eq=False)
class _Lane:
    """The series strategies read in one compatible way, and who reads each."""

    cache: LiveCandleCache
    calendar: TradingCalendar
    store: LocalCandleStore | None
    labels: dict[timedelta, str] = field(default_factory=dict)
    #: Every subscriber still reading a series, with the history it declared.
    readers: dict[tuple[str, timedelta], dict[StrategyCandles, int]] = field(default_factory=dict)
    provider: LiveCandleProvider | None = None

    def accepts(
        self,
        calendar: TradingCalendar,
        labels: Mapping[timedelta, str],
        store: LocalCandleStore | None,
    ) -> bool:
        return (
            self.calendar == calendar
            and self.store is store
            and all(
                self.labels.get(timeframe, label) == label for timeframe, label in labels.items()
            )
        )

    def bound(self) -> LiveCandleProvider:
        provider = self.provider
        if provider is None:
            venue = self.cache._venue
            if venue is None:  # pragma: no cover - a subscriber binds before it reads
                raise LiveConfigError("live candles were read before the run's venue was bound")
            source = VenueCandleSource(
                venue,
                limits=self.history,
                labels=self.labels,
                calendar=self.calendar,
                clock=lambda: self.cache._now,
                store=self.store,
            )
            store = self.store
            provider = LiveCandleProvider(
                source,
                max_candles=lambda instrument_id, timeframe: retained_history(
                    self.history(instrument_id, timeframe) or 1
                ),
                clock=lambda: self.cache._now,
                admission=self.cache._read_admission(),
                # The store's bars are seeded as traded and a strategy reads
                # them as its backtest did: adjusted, by the store's factors. A
                # series read as the venue adjusts it is left as it came.
                adjust=(
                    None
                    if store is None or not store.adjusts
                    else lambda frame: (
                        store.adjust(frame)
                        if source.reads_traded(frame.instrument_id, frame.timeframe)
                        else frame
                    )
                ),
            )
            self.provider = provider
        return provider

    def history(self, instrument_id: str, timeframe: timedelta) -> int | None:
        """The longest history any reader of this series declared."""

        readers = self.readers.get((instrument_id, timeframe))
        return max(readers.values()) if readers else None


class StrategyCandles:
    """One strategy's subscription: what it reads, and the snapshot it reads it through.

    Answers the candle read contract from its snapshot, so it is what the
    strategy's data view reads. Freshness -- whether asking the venue again
    would say anything new -- is answered from the shared series, because a
    read any strategy made counts for all of them.
    """

    def __init__(self, lane: _Lane, history: Mapping[timedelta, int]) -> None:
        self._lane = lane
        self._history = dict(history)
        self._held: set[str] = set()
        self._snapshot: LiveCandleSnapshot | None = None

    def hold(self, instrument_ids: Iterable[str]) -> None:
        """Start reading these instruments at every declared timeframe.

        A reader declaring more history than a series was read with makes its
        next refresh read the whole window again; refreshing from the cursor
        would never reach back for what this reader wants.
        """

        lane = self._lane
        for instrument_id in instrument_ids:
            if instrument_id in self._held:
                continue
            self._held.add(instrument_id)
            for timeframe, history in self._history.items():
                key = (instrument_id, timeframe)
                before = lane.history(instrument_id, timeframe)
                lane.readers.setdefault(key, {})[self] = history
                # Also when nothing is held yet: a first read in flight was
                # asked for the shorter history.
                if before is not None and history > before and lane.provider is not None:
                    lane.provider.reread(instrument_id, timeframe)

    def release(self, instrument_id: str) -> None:
        """Stop reading an instrument; its series go once nobody reads them.

        Another strategy still reading a series keeps it whole -- its bars and
        the cursor that makes its next read a refresh rather than the window.
        """

        if instrument_id not in self._held:
            return
        self._held.discard(instrument_id)
        lane = self._lane
        for timeframe in self._history:
            key = (instrument_id, timeframe)
            readers = lane.readers.get(key, {})
            readers.pop(self, None)
            if not readers:
                lane.readers.pop(key, None)
                if lane.provider is not None:
                    lane.provider.forget(instrument_id, timeframe)
        if self._snapshot is not None:
            self._snapshot.forget(instrument_id)

    def bind(self, venue: IExchange) -> None:
        """Attach to the venue the run opened; every subscriber names the same one."""

        self._lane.cache._bind(venue)
        if self._snapshot is None:
            self._snapshot = LiveCandleSnapshot(
                self._lane.bound(),
                history=self._history,
                retention={
                    timeframe: retained_history(history)
                    for timeframe, history in self._history.items()
                },
            )

    async def refresh(
        self,
        instrument_id: str,
        timeframe: timedelta,
        *,
        now: datetime,
    ) -> CandleFrame | None:
        """Read one series from the venue, or join the read already in flight."""

        self.hold((instrument_id,))
        self._lane.cache._now = now
        return await self._lane.bound().refresh(instrument_id, timeframe)

    def refreshed_at(self, instrument_id: str, timeframe: timedelta) -> datetime | None:
        """When the last read of this series that succeeded -- anyone's -- was started."""

        return self._lane.bound().refreshed_at(instrument_id, timeframe)

    def held(self, instrument_id: str, timeframe: timedelta) -> CandleFrame | None:
        """Everything the shared series holds, the candle still forming included."""

        return self._lane.bound().held(instrument_id, timeframe)

    def latest(
        self,
        instrument_id: str,
        timeframe: timedelta,
        *,
        as_of: datetime,
    ) -> CandleFrame | None:
        """The shared series' closed candles at ``as_of``, not this reader's snapshot."""

        return self._lane.bound().read_candles(instrument_id, timeframe, as_of=as_of)

    def pin(self, instrument_id: str) -> None:
        """End this strategy's receive step for an instrument: fix what it reads."""

        self._bound_snapshot().pin(instrument_id)

    def read_candles(
        self,
        instrument_id: str,
        timeframe: timedelta,
        *,
        as_of: datetime,
        limit: int | None = None,
    ) -> CandleFrame | None:
        if self._snapshot is None:
            return None
        return self._snapshot.read_candles(instrument_id, timeframe, as_of=as_of, limit=limit)

    def _bound_snapshot(self) -> LiveCandleSnapshot:
        if self._snapshot is None:  # pragma: no cover - a subscriber binds before it reads
            raise LiveConfigError("live candles were read before the run's venue was bound")
        return self._snapshot


__all__ = ["READ_CONCURRENCY", "LiveCandleCache", "StrategyCandles", "retained_history"]
