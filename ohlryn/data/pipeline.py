"""Source-neutral candle normalization and transformation."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

import numpy as np
import numpy.typing as npt
import pandas as pd

from ohlryn._validation import SpecValidationError
from ohlryn.data.candles import CandleFrame

if TYPE_CHECKING:
    from ohlryn.calendar import TradingCalendar

_PRICES = ("open", "high", "low", "close", "volume")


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
    open_micros = frame.open_time.view(np.int64)
    # Floor division, so a window before the epoch starts at or before its candles.
    bucket_starts = (open_micros // target_us) * target_us
    _, first_rows, counts = np.unique(bucket_starts, return_index=True, return_counts=True)
    # Open times ascend without overlap, so a window holding as many candles as
    # it has slots is complete exactly when each sits on its own slot.
    full = first_rows[counts == expected_count]
    rows = full[:, np.newaxis] + np.arange(expected_count)
    on_slot = open_micros[rows] - bucket_starts[rows] == np.arange(expected_count) * source_us
    rows = rows[on_slot.all(axis=1)]
    if not len(rows):
        return None
    return CandleFrame.from_columns(
        frame.instrument_id,
        target_timeframe,
        bucket_starts[rows[:, 0]].view("datetime64[us]"),
        {
            "open": frame.open[rows[:, 0]],
            "high": frame.high[rows].max(axis=1),
            "low": frame.low[rows].min(axis=1),
            "close": frame.close[rows[:, -1]],
            "volume": _compensated_sum(frame.volume[rows]),
        },
    )


def _compensated_sum(values: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]:
    """Each row's sum as Python's ``sum`` gives it for floats, one row per window.

    That is Neumaier's compensated sum, started from integer zero: the running
    total and the error it dropped are carried candle by candle, in order, and
    the error is added back at the end when it is finite and non-zero. Done a
    slot at a time across every window at once, it is the same arithmetic in
    the same order, so a window's volume does not depend on how it was summed.
    """

    total = 0 + values[:, 0]
    error = np.zeros_like(total)
    for slot in range(1, values.shape[1]):
        value = values[:, slot]
        running = total + value
        error += np.where(
            np.abs(total) >= np.abs(value),
            (total - running) + value,
            (value - running) + total,
        )
        total = running
    return np.where((error != 0) & np.isfinite(error), total + error, total)


def filter_candles_by_calendar(
    frame: CandleFrame,
    calendar: TradingCalendar,
) -> CandleFrame | None:
    """Filter a CandleFrame without changing its canonical identity."""

    table = pd.DataFrame(
        {"open_time": pd.to_datetime(frame.open_time, utc=True), "row": np.arange(len(frame))}
    )
    visible = filter_calendar_overlaps(table, calendar, frame.timeframe)
    if visible.empty:
        return None
    rows = visible["row"].to_numpy()
    return CandleFrame.from_columns(
        frame.instrument_id,
        frame.timeframe,
        frame.open_time[rows],
        {name: getattr(frame, name)[rows] for name in _PRICES},
    )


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
