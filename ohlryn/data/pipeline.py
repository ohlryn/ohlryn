"""Source-neutral candle normalization and transformation."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

import pandas as pd

from ohlryn._validation import SpecValidationError
from ohlryn.data.candles import Candle, CandleFrame

if TYPE_CHECKING:
    from ohlryn.calendar import TradingCalendar

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def reaggregate_candles(
    frame: CandleFrame,
    target_timeframe: timedelta,
) -> CandleFrame | None:
    """Aggregate complete epoch-aligned windows without filling source gaps."""

    source_us = _positive_timedelta_microseconds(frame.timeframe)
    target_us = _positive_timedelta_microseconds(target_timeframe)
    if target_us < source_us or target_us % source_us:
        raise SpecValidationError(
            "target timeframe must be an integer multiple of the source timeframe"
        )
    if target_us == source_us:
        return frame

    expected_count = target_us // source_us
    buckets: dict[datetime, list[Candle]] = defaultdict(list)
    source_candles = cast(tuple[Candle, ...], frame.candles)
    for candle in source_candles:
        elapsed = candle.open_time - _EPOCH
        elapsed_us = _timedelta_microseconds(elapsed)
        bucket_start = _EPOCH + timedelta(
            microseconds=(elapsed_us // target_us) * target_us
        )
        buckets[bucket_start].append(candle)

    aggregated: list[Candle] = []
    for bucket_start, candles in sorted(buckets.items()):
        expected_opens = tuple(
            bucket_start + index * frame.timeframe
            for index in range(expected_count)
        )
        if tuple(candle.open_time for candle in candles) != expected_opens:
            continue
        aggregated.append(
            Candle(
                open_time=bucket_start,
                open=candles[0].open,
                high=max(candle.high for candle in candles),
                low=min(candle.low for candle in candles),
                close=candles[-1].close,
                volume=sum(candle.volume for candle in candles),
            )
        )
    if not aggregated:
        return None
    return CandleFrame(frame.instrument_id, target_timeframe, tuple(aggregated))


def filter_candles_by_calendar(
    frame: CandleFrame,
    calendar: TradingCalendar,
) -> CandleFrame | None:
    """Filter a CandleFrame without changing its canonical identity."""

    candles = cast(tuple[Candle, ...], frame.candles)
    table = pd.DataFrame({"open_time": [candle.open_time for candle in candles]})
    visible = filter_calendar_overlaps(table, calendar, frame.timeframe)
    if visible.empty:
        return None
    visible_times = set(visible["open_time"])
    candles = tuple(
        candle for candle in candles if candle.open_time in visible_times
    )
    return CandleFrame(frame.instrument_id, frame.timeframe, candles)


def filter_calendar_overlaps(
    frame: pd.DataFrame,
    calendar: TradingCalendar,
    timeframe: timedelta,
    *,
    open_time_column: str = "open_time",
) -> pd.DataFrame:
    """Keep bars whose half-open interval overlaps an open calendar instant."""

    from ohlryn.calendar import CalendarId, intervals_overlap_open

    if not isinstance(timeframe, timedelta) or timeframe <= timedelta(0):
        raise ValueError("candle timeframe must be a positive timedelta")
    if frame.empty or calendar.id is CalendarId.ALWAYS_OPEN:
        return frame
    values = frame[open_time_column]
    if values.isna().any():
        raise ValueError("candle open times must not contain missing values")
    try:
        open_times = pd.to_datetime(values)
    except (TypeError, ValueError):
        for value in values:
            timestamp = pd.Timestamp(value)
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                raise ValueError("candle open times must be timezone-aware") from None
        open_times = pd.to_datetime(values, utc=True)
    if open_times.dt.tz is None:
        raise ValueError("candle open times must be timezone-aware")
    mask = intervals_overlap_open(
        calendar,
        pd.DatetimeIndex(open_times),
        timeframe,
    )
    result: pd.DataFrame = frame.loc[mask].reset_index(drop=True)
    return result


def _positive_timedelta_microseconds(value: timedelta) -> int:
    if not isinstance(value, timedelta) or value <= timedelta(0):
        raise SpecValidationError("candle timeframe must be a positive timedelta")
    return _timedelta_microseconds(value)


def _timedelta_microseconds(value: timedelta) -> int:
    return value.days * 86_400_000_000 + value.seconds * 1_000_000 + value.microseconds


__all__ = [
    "filter_calendar_overlaps",
    "filter_candles_by_calendar",
    "reaggregate_candles",
]
