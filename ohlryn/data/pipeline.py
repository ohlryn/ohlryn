"""Source-neutral candle normalization and transformation."""

from __future__ import annotations

from datetime import date, timedelta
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


def session_candles(
    frame: pd.DataFrame,
    source: timedelta,
    calendar: TradingCalendar,
    *,
    open_time_column: str = "date",
) -> tuple[pd.DataFrame, list[date]]:
    """One candle per exchange session of ``calendar``, built from finer candles.

    A session's candle opens at the session open: the first source candle's
    open, the extremes of their highs and lows, the last one's close and the
    sum of their volumes. It needs every source candle of the session --
    `require_session_execution` refuses a source that does not split the
    session's open and close. A session missing any of them has no candle,
    because a range read from part of a session is not the session's range;
    its date is returned with the candles. A session the frame does not wholly
    span is neither built nor counted missing.
    """

    from ohlryn.calendar import session_bounds

    columns = [open_time_column, *_PRICES]
    if frame.empty:
        return frame.loc[:, columns].iloc[0:0].copy(), []
    opens = pd.DatetimeIndex(pd.to_datetime(frame[open_time_column], utc=True))
    stamps = opens.as_unit("us").asi8
    step = _positive_timedelta_microseconds(source)
    first, last = stamps[0], stamps[-1] + step
    local = opens.tz_convert(calendar.timezone)
    rows: list[tuple[int, int, int]] = []
    missing: list[date] = []
    day = local[0].date()
    while day <= local[-1].date():
        bounds = session_bounds(calendar, day)
        day += timedelta(days=1)
        if bounds is None:
            continue
        start = int(bounds.opens_at.timestamp() * 1_000_000)
        end = int(bounds.closes_at.timestamp() * 1_000_000)
        if start < first or end > last:
            continue
        lo, hi = np.searchsorted(stamps, [start, end])
        expected = (end - start) // step
        if hi - lo == expected and stamps[hi - 1] == start + (expected - 1) * step:
            rows.append((start, lo, hi))
        else:
            missing.append(bounds.opens_at.date())
    prices = {name: frame[name].to_numpy(dtype=np.float64) for name in _PRICES}
    built = pd.DataFrame(
        {
            open_time_column: pd.to_datetime([start for start, _, _ in rows], unit="us", utc=True),
            "open": [prices["open"][lo] for _, lo, _ in rows],
            "high": [prices["high"][lo:hi].max() for _, lo, hi in rows],
            "low": [prices["low"][lo:hi].min() for _, lo, hi in rows],
            "close": [prices["close"][hi - 1] for _, _, hi in rows],
            # Python's float sum, as `reaggregate_candles` adds a window's volume.
            "volume": [sum(prices["volume"][lo:hi].tolist()) for _, lo, hi in rows],
        }
    )
    return built, missing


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
    "session_candles",
]
