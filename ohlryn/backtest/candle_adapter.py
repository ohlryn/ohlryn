"""Calendar-aware filtering for tabular candle intervals."""

from __future__ import annotations

from datetime import timedelta

import pandas as pd

from ohlryn.calendar import CalendarId, TradingCalendar, _minutes_to_next_open


def filter_calendar_overlaps(
    frame: pd.DataFrame,
    calendar: TradingCalendar,
    timeframe: timedelta,
    *,
    open_time_column: str = "open_time",
) -> pd.DataFrame:
    """Keep bars whose half-open interval overlaps an open calendar instant."""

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
    local = open_times.dt.tz_convert(calendar.timezone)
    minute_of_week = (
        local.dt.weekday.to_numpy() * 24 * 60
        + local.dt.hour.to_numpy() * 60
        + local.dt.minute.to_numpy()
    )
    gap_minutes = _minutes_to_next_open(calendar.id)[minute_of_week]
    mask = gap_minutes == 0
    closed = ~mask
    if closed.any():
        local_minute = (
            local.iloc[closed]
            .dt.tz_localize(None)
            .dt.floor("min")
            .add(pd.to_timedelta(gap_minutes[closed], unit="m"))
        )
        next_open = (
            local_minute.dt.tz_localize(calendar.timezone)
            .dt.tz_convert("UTC")
            .reset_index(drop=True)
        )
        open_utc = open_times.iloc[closed].dt.tz_convert("UTC").reset_index(drop=True)
        mask[closed] = ((next_open - open_utc) < timeframe).to_numpy()
    result: pd.DataFrame = frame.loc[mask].reset_index(drop=True)
    return result


__all__ = ["filter_calendar_overlaps"]
