"""Calendar profile validation for the pairs in a run.

Which profile a pair trades on is stated by the caller; the engine only checks
that the named calendar exists.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta

import pandas as pd

from ohlryn.backtest.candle_adapter import filter_calendar_overlaps
from ohlryn.calendar import get_calendar, is_order_eligible
from ohlryn.data import parse_timeframe


def normalize_session_name(name: str) -> str:
    """Validate a calendar id, accepting ``none`` as a spelling of always-open."""
    normalized = "always_open" if name == "none" else name
    return get_calendar(normalized).id.value


__all__ = ["instant_runs", "normalize_session_name", "order_windows", "strategy_history_start"]


def order_windows(
    calendar_ids: Iterable[str], instants_ms: Iterable[int]
) -> dict[str, list[list[int]]]:
    """When each calendar takes orders, at every instant a native run reaches.

    The Rust loop has no calendar of its own and looks each answer up here, so
    holidays, early closes and daylight saving are decided in one place. A
    window is ``[first, last]``: consecutive ``instants_ms`` the calendar takes
    orders at. ``always_open`` needs none.
    """

    moments = sorted(set(instants_ms))
    windows: dict[str, list[list[int]]] = {}
    for calendar_id in sorted(set(calendar_ids) - {"always_open"}):
        calendar = get_calendar(calendar_id)
        windows[calendar_id] = instant_runs(
            moments,
            (
                is_order_eligible(
                    calendar,
                    datetime.fromtimestamp(moment // 1000, tz=UTC)
                    + timedelta(milliseconds=moment % 1000),
                )
                for moment in moments
            ),
        )
    return windows


def instant_runs(instants: Sequence[int], keep: Iterable[bool]) -> list[list[int]]:
    """``[first, last]`` runs of the sorted ``instants`` that ``keep`` marks."""

    runs: list[list[int]] = []
    previous = False
    for instant, kept in zip(instants, keep, strict=True):
        if kept and previous:
            runs[-1][1] = instant
        elif kept:
            runs.append([instant, instant])
        previous = kept
    return runs


def strategy_history_start(
    start: datetime,
    timeframe: str,
    informative_timeframes: Iterable[str],
    required_history_bars: Mapping[str, int] | int,
    calendars: Iterable[str],
) -> datetime:
    """The earliest candle a run starting at ``start`` loads for one strategy.

    Each timeframe's ``required_history_bars`` counted back in that
    timeframe's trading bars of each calendar the strategy trades; the deepest
    decides. Every question about where a run's history begins -- the
    backtest loop, the native provider, report prices and walk-forward
    planning -- is answered here, so none of them counts it differently.
    """

    from ohlryn.warmup import resolve_warmup_budget

    budget = resolve_warmup_budget(timeframe, tuple(informative_timeframes), required_history_bars)
    return min(
        warmup_start(start, spelling, bars, calendar)
        for spelling, bars in budget.items()
        for calendar in set(calendars)
    )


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
