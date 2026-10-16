"""What a driven strategy is handed in place of an engine's own services.

``IStrategy`` is service-injected by construction: it is given a data provider,
a trade executor and a repository, and asks them rather than reaching for
anything itself. That is the whole seam between research and live -- the
strategy does not change, these do.

Each one here answers the same protocol a backtest's does, over live sources,
and each says plainly where it is narrower.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.stored_candles import LocalCandleStore
from ohlryn.backtest.candle_adapter import filter_calendar_overlaps
from ohlryn.calendar import CalendarId, TradingCalendar, intervals_overlap_open
from ohlryn.data import CandleFrame
from ohlryn.live import IExchange
from ohlryn.models.trade import Trade

_OHLCV_PAGE_SIZE = 1000

#: Intervals a refresh re-reads behind the oldest bar it is missing. The newest
#: bar the previous read returned may have been the one still forming, and a
#: venue may restate a bar shortly after it closes, so a refresh reaches back
#: past what the arithmetic alone would ask for. Two is the least that covers
#: both -- the first unit re-reads the bar the cursor sits on, the second
#: reaches one behind it -- and it still leaves a steady-state refresh at the
#: venue's cheapest page. It also bounds which restatements are caught at all:
#: only the ones landing within about two intervals of close. A venue that
#: revises a bar long after it closed wants a periodic re-read of the declared
#: window, or the venue's own revision signal, and not a larger constant here.
_INCREMENTAL_OVERLAP = 2


class VenueCandleSource:
    """Reads one instrument's candles off the venue this run already opened.

    The candle read contract is keyed by duration and a venue's endpoint is
    keyed by a spelling, so this holds the spellings the strategy config
    declared rather than deriving one back from the duration. Deriving would
    turn a declared ``60m`` into ``1h`` on the wire, which is the same duration
    and not necessarily the same request.

    ``limits`` is the declared history budget per timeframe, or -- for a source
    several strategies share -- the budget of one series, asked when it is read.
    """

    def __init__(
        self,
        venue: IExchange,
        *,
        limits: Mapping[timedelta, int] | Callable[[str, timedelta], int | None],
        labels: Mapping[timedelta, str],
        calendar: TradingCalendar,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        store: LocalCandleStore | None = None,
    ) -> None:
        self._venue = venue
        self._limit_for: Callable[[str, timedelta], int | None] = (
            (lambda _instrument_id, timeframe: limits.get(timeframe))
            if isinstance(limits, Mapping)
            else limits
        )
        self._labels = labels
        self._calendar = calendar
        self._clock = clock
        self._store = store
        # Per series: whether the store adjusts it. Such a series is read from
        # the venue as traded, since a bar the venue had already adjusted would
        # be adjusted again by the store's factors. A series the store holds no
        # factors for is read as the venue adjusts it and left at that. Decided
        # on the series' first read and kept until the run stops following it
        # (`forget`); a re-read of the window (`rewind`) keeps it, since the
        # bars already held stay, so one series is never part one basis and
        # part the other.
        self._traded: dict[tuple[str, timedelta], bool] = {}
        self._loaded_through: dict[tuple[str, timedelta], datetime] = {}

    async def fetch_candles(
        self,
        instrument_id: str,
        timeframe: timedelta,
    ) -> CandleFrame | None:
        label = self._labels.get(timeframe)
        if label is None:  # pragma: no cover - only declared timeframes are asked for
            raise LiveConfigError(f"no declared timeframe spells {timeframe}")
        limit = self._limit_for(instrument_id, timeframe)
        if limit is None:  # pragma: no cover - assembled from the same declared map
            raise LiveConfigError(f"no history budget was declared for {label}")
        key = (instrument_id, timeframe)
        current_open = _interval_start(self._clock(), timeframe)
        loaded_through = self._loaded_through.get(key)
        if key not in self._traded:
            store = self._store
            self._traded[key] = (
                store is not None and store.adjusts and store.has_factors(instrument_id)
            )
        # A store answers the first read the way a previous read would have:
        # with history, and with the cursor that makes the next request a
        # refresh rather than the whole window. Everything after this point
        # cannot tell the two apart, which is the point -- the gap check, the
        # contiguity check and the cursor all apply to the seeded history
        # exactly as they apply to history this run fetched itself.
        seeded: pd.DataFrame | None = None
        if loaded_through is None and self._store is not None:
            seeded = self._seed(instrument_id, label, timeframe, limit)
            if seeded is not None:
                loaded_through = _as_utc(seeded["date"].max())
        seed_is_current = (
            seeded is not None
            and loaded_through is not None
            and _reached_the_present(loaded_through, current_open, timeframe, self._calendar)
        )
        if seed_is_current:
            incremental = True
            frame = seeded
        else:
            refresh_limit = (
                None
                if loaded_through is None
                else _incremental_window(current_open, loaded_through, timeframe)
            )
            # A refresh that no longer fits one venue page is not a refresh, so the
            # declared window is read again instead. Be clear about what that does
            # not do: the window it returns does not reach back to whatever stale
            # bars a holder is still retaining behind it, and a holder that merges
            # by open time keeps both with the intervals between them missing.
            # Saying "this frame replaces what you hold" would need a contract this
            # function does not have, so a gap this wide leaves stale history for
            # its owner to drop.
            if refresh_limit is not None and refresh_limit <= _OHLCV_PAGE_SIZE:
                incremental = True
                request_limit = refresh_limit
            else:
                incremental = False
                request_limit = _source_history_budget(
                    current_open, timeframe, limit, self._calendar
                )
            frame = await self._fetch_window(instrument_id, label, timeframe, request_limit)
            if seeded is not None and incremental:
                # The seed is history this read is handing over, so it goes in
                # front of what the venue returned rather than beside it. A full
                # window supersedes the seed outright and is left alone.
                frame = seeded if frame is None or frame.empty else pd.concat([seeded, frame])
        if frame is None or frame.empty:
            return None
        frame = frame.drop_duplicates(subset=["date"], keep="last").sort_values("date")
        newest = _as_utc(frame["date"].max())
        if loaded_through is not None and incremental:
            oldest = _as_utc(frame["date"].min())
            if _gap_overlaps_open(loaded_through, oldest, timeframe, self._calendar):
                # A refresh that does not reach back to what this run holds is
                # not a refresh of it. Handing it over would put the intervals
                # between the two into the holder's frame as a hole, and a hole
                # left by a merge is the one thing nothing downstream looks
                # for: the contiguity check below reads only the frame that
                # came back. The cursor goes with the error rather than
                # surviving it, so the next read starts from the declared
                # window instead of trying the same short reach again.
                self._loaded_through.pop(key, None)
                raise LiveConfigError(
                    f"{instrument_id} {label} refresh does not reach the history this run "
                    f"holds: it starts at {oldest.isoformat()}, after {loaded_through.isoformat()}"
                )
        # The same filter the backtest applies at load, through the same
        # function: a bar is kept when its interval overlaps an open instant at
        # all. Doing it here rather than at the decision means retention and the
        # closed-candle cutoff both see the timeline the backtest walked, rather
        # than one with rows the research run never had. ``always_open`` returns
        # the frame untouched, so a perpetual pays nothing for this.
        frame = filter_calendar_overlaps(frame, self._calendar, timeframe, open_time_column="date")
        if frame.empty:
            return None
        if not incremental:
            frame = frame.iloc[-limit:].reset_index(drop=True)
        _assert_contiguous_history(
            frame,
            instrument_id=instrument_id,
            label=label,
            timeframe=timeframe,
            calendar=self._calendar,
        )
        # Reaching the venue's present is what lets the next read be a refresh,
        # not counting to the declared budget. A venue that has published fewer
        # bars than the strategy declared has still told this run everything it
        # has, and reading that as an unfinished read re-requests the whole
        # window on every refresh for the life of the run -- which is exactly
        # the case a young instrument is in. A read cut short before the
        # present is a different fact, and still does not count; neither does
        # one this run just rejected as full of holes.
        if _reached_the_present(newest, current_open, timeframe, self._calendar):
            self._loaded_through[key] = newest
        return CandleFrame.from_columns(
            instrument_id,
            timeframe,
            _utc_open_times(frame["date"]),
            {name: frame[name].to_numpy(dtype=np.float64) for name in _CANDLE_COLUMNS[1:]},
        )

    def forget(self, instrument_id: str, timeframe: timedelta | None = None) -> None:
        """Drop the refresh cursor for an instrument this run no longer follows.

        Left in place, ``_loaded_through`` would outlive the rotation that
        dropped this instrument. Its return would then be read as a small
        incremental window measured against a stale cursor instead of the
        seeded or whole window a cold instrument gets, and any gap between
        the two is exactly the span a caller merging by open_time never
        revisits. With ``timeframe``, only that series' cursor goes.
        """
        for key in [
            key
            for key in self._loaded_through
            if key[0] == instrument_id and timeframe in (None, key[1])
        ]:
            del self._loaded_through[key]
        for key in [
            key for key in self._traded if key[0] == instrument_id and timeframe in (None, key[1])
        ]:
            del self._traded[key]

    def rewind(self, instrument_id: str, timeframe: timedelta) -> None:
        """Make the next read of this series its whole window, keeping how it is read."""

        self._loaded_through.pop((instrument_id, timeframe), None)

    def reads_traded(self, instrument_id: str, timeframe: timedelta) -> bool:
        """Whether this series is read as traded, for its store to adjust."""

        return self._traded.get((instrument_id, timeframe), False)

    def _seed(
        self,
        instrument_id: str,
        label: str,
        timeframe: timedelta,
        limit: int,
    ) -> pd.DataFrame | None:
        """This instrument's stored history, in the shape a venue read returns.

        Trimmed to the declared budget for the same reason a full venue read
        is: a store that holds more than the strategy asked for would otherwise
        hand a live run a longer history than its research ran on. The store
        filters by the calendar first and trims after, so the budget counts
        the bars the backtest would have loaded -- not closed intervals a file
        written around the clock also holds. It trims before it builds
        candles, so only the window is held to the candle contract here; rows
        before it are left to whoever reads them.
        """

        assert self._store is not None  # noqa: S101 - narrowed by the caller
        stored = self._store.read(
            instrument_id, label, timeframe, last=limit, calendar=self._calendar
        )
        if stored is None:
            return None
        # The store has already filtered by the calendar and cut the frame to
        # its newest ``limit`` candles.
        return pd.DataFrame(
            {
                "date": pd.to_datetime(stored.open_time, utc=True),
                **{name: getattr(stored, name).copy() for name in _CANDLE_COLUMNS[1:]},
            }
        )

    async def _venue_read(
        self,
        instrument_id: str,
        label: str,
        timeframe: timedelta,
        *,
        limit: int,
        since: datetime | None = None,
    ) -> pd.DataFrame:
        if self.reads_traded(instrument_id, timeframe):
            return await self._venue.fetch_ohlcv(
                instrument_id, label, limit=limit, since=since, adjusted=False
            )
        return await self._venue.fetch_ohlcv(instrument_id, label, limit=limit, since=since)

    async def _fetch_window(
        self,
        instrument_id: str,
        label: str,
        timeframe: timedelta,
        limit: int,
    ) -> pd.DataFrame:
        """Assemble one recent window without exceeding a venue-safe page."""

        if limit <= _OHLCV_PAGE_SIZE:
            return await self._venue_read(instrument_id, label, timeframe, limit=limit)

        current_open = _interval_start(self._clock(), timeframe)
        cursor = current_open - timeframe * (limit - 1)
        frames: list[pd.DataFrame] = []
        seen: set[datetime] = set()
        while len(seen) < limit and cursor <= current_open:
            page_limit = min(_OHLCV_PAGE_SIZE, limit - len(seen))
            page = await self._venue_read(
                instrument_id, label, timeframe, limit=page_limit, since=cursor
            )
            if page is None or page.empty:
                cursor += timeframe * page_limit
                continue
            frames.append(page)
            seen.update(_as_utc(value) for value in page["date"])
            next_cursor = _as_utc(page["date"].max()) + timeframe
            if next_cursor <= cursor:
                break
            cursor = next_cursor

        if not frames:
            return pd.DataFrame()
        combined = pd.concat(frames, ignore_index=True)
        combined = combined.drop_duplicates(subset=["date"], keep="last").sort_values("date")
        return combined.iloc[-limit:].reset_index(drop=True)


#: The fields a venue read returns, in the spelling a stored frame uses.
_CANDLE_COLUMNS = ("open_time", "open", "high", "low", "close", "volume")


def _utc_open_times(dates: pd.Series) -> np.ndarray:
    """A venue's open times as UTC microseconds, a naive time read as UTC."""

    index = pd.DatetimeIndex(dates)
    index = index.tz_localize(UTC) if index.tz is None else index.tz_convert(UTC)
    return index.tz_localize(None).to_numpy().astype("datetime64[us]")


def _incremental_window(
    current_open: datetime,
    loaded_through: datetime,
    timeframe: timedelta,
) -> int:
    """How many bars a refresh needs when the last read's bars are still held.

    A closed bar never changes, so a run that already holds history through
    ``loaded_through`` needs the bars that have closed since -- not the whole
    declared window again. Asking for the window every time is what makes a
    steady-state refresh cost the venue's most expensive page rather than its
    cheapest, and the cost is paid per instrument, per timeframe, for as long
    as the run lives.

    The count is not clipped to the declared budget. The caller merges what
    comes back into a history it retains well past that budget, so answering a
    long gap with the budget would close the near end of it and leave the rest
    as a hole. What the strategy reads is bounded where it always was -- by
    retention -- not by how few bars a refresh could get away with asking for.
    """

    # A cursor ahead of this run's present is not a negative gap. A venue
    # clock that runs ahead of the tick clock puts it there, and a refresh that
    # subtracted its way down to nothing would ask the venue for no bars at all.
    elapsed = max(0, (current_open - loaded_through) // timeframe)
    return elapsed + _INCREMENTAL_OVERLAP


def _reached_the_present(
    newest: datetime,
    current_open: datetime,
    timeframe: timedelta,
    calendar: TradingCalendar,
) -> bool:
    """Whether a read came back holding every bar the venue could have closed.

    Asked of the newest bar the venue returned, against the intervals that have
    closed since. ``always_open`` makes this the plain question of whether the
    read reached the last closed interval; a calendar with sessions makes it
    the narrower one, so an instrument whose venue is silent through a weekend
    is not mistaken for a read that stopped early.

    The interval now forming is not asked about. It is the one bar a venue is
    allowed not to have published yet, and a read that stops just short of it
    has missed nothing.
    """

    missing = int((current_open - timeframe - newest) // timeframe)
    if missing <= 0:
        # Nothing could have closed since. The calendar would answer the same,
        # and this is the steady-state answer -- every refresh of every
        # instrument at every timeframe, for the life of the run -- so it is
        # answered without building an index to ask about.
        return True
    closed = pd.date_range(end=current_open - timeframe, periods=missing, freq=timeframe)
    return not bool(intervals_overlap_open(calendar, closed, timeframe).any())


def _source_history_budget(
    current_open: datetime,
    timeframe: timedelta,
    visible_limit: int,
    calendar: TradingCalendar,
) -> int:
    """Count source intervals needed for ``visible_limit`` calendar-filtered bars."""

    if calendar.id is CalendarId.ALWAYS_OPEN:
        return visible_limit
    periods = visible_limit
    while True:
        starts = pd.date_range(
            end=current_open,
            periods=periods,
            freq=pd.Timedelta(timeframe),
        )
        visible = intervals_overlap_open(calendar, starts, timeframe)
        positions = visible.nonzero()[0]
        if len(positions) >= visible_limit:
            return periods - int(positions[-visible_limit])
        periods *= 2


def _assert_contiguous_history(
    frame: pd.DataFrame,
    *,
    instrument_id: str,
    label: str,
    timeframe: timedelta,
    calendar: TradingCalendar,
) -> None:
    """Reject missing candle intervals that overlap the declared calendar."""

    opened = tuple(_as_utc(value) for value in frame["date"])
    for previous, current in zip(opened, opened[1:], strict=False):
        if current - previous == timeframe:
            continue
        if (
            current <= previous
            or calendar.id is CalendarId.ALWAYS_OPEN
            or _gap_overlaps_open(
                previous,
                current,
                timeframe,
                calendar,
            )
        ):
            raise LiveConfigError(
                f"{instrument_id} {label} history is not contiguous at its declared timeframe"
            )


def _gap_overlaps_open(
    previous: datetime,
    current: datetime,
    timeframe: timedelta,
    calendar: TradingCalendar,
) -> bool:
    cursor = previous + timeframe
    while cursor < current:
        remaining = (current - cursor) // timeframe
        # At least one interval per pass. Both ends are bar opens a venue
        # stamped, and two of them less than a timeframe apart -- one bar off
        # the grid is enough -- floor `remaining` to zero. A chunk of zero
        # examines nothing and advances nothing, and this runs inside a live
        # tick, so what that costs is not a wrong answer but a process that
        # stops responding with no exception to say why.
        chunk_size = max(1, min(remaining, _OHLCV_PAGE_SIZE))
        starts = pd.date_range(start=cursor, periods=chunk_size, freq=timeframe)
        if intervals_overlap_open(calendar, starts, timeframe).any():
            return True
        cursor += timeframe * chunk_size
    return False


class DriverTradeExecutor:
    """The capital and position questions a strategy is allowed to ask.

    Position answers come from the venue snapshot the tick already read, not
    from a second read: two reads inside one decision could disagree, and a
    strategy asking twice would then be told two different things about the
    same instant.
    """

    def __init__(self, capital: float, weight: float = 1.0) -> None:
        #: The account's realized capital -- its wallet balance -- before any
        #: weight, as the backtest's `current_capital` is its ledger cash. A
        #: strategy asks `get_capital` for its own share rather than reading
        #: this.
        self.current_capital = capital
        #: The account's unrealized profit at the same reading, or ``None``
        #: before the run has read one. Used only when sizing opts into account equity.
        self.account_unrealized_pnl: float | None = None
        self._weight = weight
        self._positions: dict[str, Trade] = {}
        # Refreshed once a tick, by `mark`, before any instrument is decided --
        # so a strategy's equity reads one tick's prices rather than whatever
        # the walk across instruments has fetched so far.
        self._current_prices: dict[str, float] = {}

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

    def get_capital(
        self, strategy_id: str | None = None, *, include_unrealized: bool = False
    ) -> float:
        """Weighted wallet, or whole-account equity from one account reading.

        Own marked positions are not added again: the account PnL includes
        every strategy and manual holding. Unobserved equity fails explicitly.
        """
        capital = self.current_capital
        if include_unrealized:
            pnl = self.account_unrealized_pnl
            if pnl is None or not all(math.isfinite(v) for v in (capital, pnl)):
                raise ValueError(
                    "account equity requires a finite wallet and account PnL observation"
                )
            capital += pnl
        return capital * self._weight

    def mark(self, prices: Mapping[str, float]) -> None:
        """Record this tick's prices for `get_equity` to read.

        Merged rather than replaced: a pair whose read failed this tick keeps
        its last known price instead of dropping out of equity as if it had
        no unrealized profit or loss.
        """
        self._current_prices.update(prices)

    def get_equity(self, strategy_id: str | None = None) -> float:
        """This strategy's capital plus unrealized profit on its own positions.

        The profit is not weighted: it sits in this strategy's positions, not
        in a pool every strategy draws on -- the backtest's rule as well.

        Marked at the prices this tick read for every held pair before any
        instrument was decided; a pair whose read failed keeps its previous
        tick's price, which a backtest never has to do because every pair's
        candle is already known at once. See the strategy contract.
        """
        unrealized_pnl = 0.0
        for pair, trade in self._positions.items():
            price = self._current_prices.get(pair)
            if price is None:
                continue
            unrealized_pnl += trade.calculate_unrealized_pnl(price)
        return self.get_capital() + unrealized_pnl

    def has_position(self, pair: str) -> bool:
        return pair in self._positions

    def get_position(self, pair: str) -> Trade | None:
        return self._positions.get(pair)

    def get_used_margin(self) -> float:
        """Stake committed across this run's own open positions.

        Not part of the public strategy contract -- it is the same margin
        check the backtest engine already makes on its own executor before
        letting an increase through, not a number a strategy asks for.
        """
        return sum(trade.current_stake_amount for trade in self._positions.values())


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


def _interval_start(value: Any, timeframe: timedelta) -> datetime:
    now = _as_utc(value)
    step_seconds = int(timeframe.total_seconds())
    return datetime.fromtimestamp(
        int(now.timestamp()) // step_seconds * step_seconds,
        tz=UTC,
    )


__all__ = [
    "UnboundDataProvider",
    "DriverRepository",
    "DriverTradeExecutor",
    "VenueCandleSource",
]
