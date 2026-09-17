"""What a driven strategy is handed in place of an engine's own services.

``IStrategy`` is service-injected by construction: it is given a data provider,
a trade executor and a repository, and asks them rather than reaching for
anything itself. That is the whole seam between research and live -- the
strategy does not change, these do.

Each one here answers the same protocol a backtest's does, over live sources,
and each says plainly where it is narrower.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd

from ohlryn.application.live.errors import LiveConfigError
from ohlryn.backtest.candle_adapter import filter_calendar_overlaps
from ohlryn.calendar import CalendarId, TradingCalendar, intervals_overlap_open
from ohlryn.data import CandleFrame
from ohlryn.live import IExchange
from ohlryn.models.trade import Trade

_OHLCV_PAGE_SIZE = 1000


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
        limits: Mapping[timedelta, int],
        labels: Mapping[timedelta, str],
        calendar: TradingCalendar,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._venue = venue
        self._limits = limits
        self._labels = labels
        self._calendar = calendar
        self._clock = clock
        self._loaded_through: dict[tuple[str, timedelta], datetime] = {}

    async def fetch_candles(
        self,
        instrument_id: str,
        timeframe: timedelta,
    ) -> CandleFrame | None:
        label = self._labels.get(timeframe)
        if label is None:  # pragma: no cover - only declared timeframes are asked for
            raise LiveConfigError(f"no declared timeframe spells {timeframe}")
        limit = self._limits.get(timeframe)
        if limit is None:  # pragma: no cover - assembled from the same declared map
            raise LiveConfigError(f"no history budget was declared for {label}")
        key = (instrument_id, timeframe)
        current_open = _interval_start(self._clock(), timeframe)
        loaded_through = self._loaded_through.get(key)
        incremental = loaded_through is not None and (
            current_open - loaded_through <= timeframe * _OHLCV_PAGE_SIZE
        )
        request_limit = (
            min(limit, _OHLCV_PAGE_SIZE)
            if incremental
            else _source_history_budget(current_open, timeframe, limit, self._calendar)
        )
        frame = await self._fetch_window(instrument_id, label, timeframe, request_limit)
        if frame is None or frame.empty:
            return None
        frame = frame.drop_duplicates(subset=["date"], keep="last").sort_values("date")
        newest = _as_utc(frame["date"].max())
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
        if incremental or len(frame) >= limit:
            self._loaded_through[key] = newest
        _assert_contiguous_history(
            frame,
            instrument_id=instrument_id,
            label=label,
            timeframe=timeframe,
            calendar=self._calendar,
        )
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

    async def _fetch_window(
        self,
        instrument_id: str,
        label: str,
        timeframe: timedelta,
        limit: int,
    ) -> pd.DataFrame:
        """Assemble one recent window without exceeding a venue-safe page."""

        if limit <= _OHLCV_PAGE_SIZE:
            return await self._venue.fetch_ohlcv(instrument_id, label, limit=limit)

        current_open = _interval_start(self._clock(), timeframe)
        cursor = current_open - timeframe * (limit - 1)
        frames: list[pd.DataFrame] = []
        seen: set[datetime] = set()
        while len(seen) < limit and cursor <= current_open:
            page_limit = min(_OHLCV_PAGE_SIZE, limit - len(seen))
            page = await self._venue.fetch_ohlcv(
                instrument_id,
                label,
                limit=page_limit,
                since=cursor,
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
        chunk_size = min(remaining, _OHLCV_PAGE_SIZE)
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

    def __init__(self, capital: float) -> None:
        self.current_capital = capital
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

    def get_capital(self, strategy_id: str | None = None) -> float:
        return self.current_capital

    def mark(self, prices: Mapping[str, float]) -> None:
        """Record this tick's prices for `get_equity` to read.

        Merged rather than replaced: a pair whose read failed this tick keeps
        its last known price instead of dropping out of equity as if it had
        no unrealized profit or loss.
        """
        self._current_prices.update(prices)

    def get_equity(self, strategy_id: str | None = None) -> float:
        """Realized capital plus unrealized profit on positions held here.

        Marked at the last prices this tick read: a position on an instrument
        this walk has not reached yet is marked at its previous tick's price,
        which a backtest never has to do because every pair's candle is
        already known at once. See the strategy contract for that difference.
        """
        unrealized_pnl = 0.0
        for pair, trade in self._positions.items():
            price = self._current_prices.get(pair)
            if price is None:
                continue
            unrealized_pnl += trade.calculate_unrealized_pnl(price)
        return self.current_capital + unrealized_pnl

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
