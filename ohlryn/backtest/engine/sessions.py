"""Calendar profile validation for the pairs in a run.

Which profile a pair trades on is stated by the caller; the engine only checks
that the named calendar exists.
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd

from ohlryn.backtest.candle_adapter import filter_calendar_overlaps
from ohlryn.calendar import get_calendar
from ohlryn.data import parse_timeframe


def normalize_session_name(name: str) -> str:
    """Validate a calendar id, accepting ``none`` as a spelling of always-open."""
    normalized = "always_open" if name == "none" else name
    return get_calendar(normalized).id.value


__all__ = ["normalize_session_name"]


def warmup_start(start: datetime, timeframe: str, bars: int, calendar_id: str) -> datetime:
    """Request trading bars, allowing weekends/closed sessions in the span."""
    step = parse_timeframe(timeframe)
    end = pd.Timestamp(start)
    if end.tzinfo is None:
        end = end.tz_localize("UTC")
    if calendar_id == "always_open" or bars == 0:
        return (end - bars * step).to_pydatetime()
    calendar = get_calendar(calendar_id)
    span = bars
    while True:
        frame = pd.DataFrame({"date": pd.date_range(end=end, periods=span + 1, freq=step)[:-1]})
        eligible = filter_calendar_overlaps(frame, calendar, step, open_time_column="date")
        if len(eligible) >= bars:
            return eligible["date"].iloc[-bars].to_pydatetime()
        span *= 2
