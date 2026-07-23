"""Calendar-aware candle interval filtering behavior."""

from datetime import timedelta

import pandas as pd
import pytest

from ohlryn.backtest.candle_adapter import filter_calendar_overlaps
from ohlryn.calendar import CalendarId, get_calendar


def test_filter_uses_half_open_bar_and_calendar_intervals() -> None:
    frame = pd.DataFrame(
        {
            "open_time": pd.to_datetime(
                [
                    "2026-03-02 14:15:00+00:00",
                    "2026-03-02 14:30:00+00:00",
                ],
                utc=True,
            ),
            "close": [100.0, 101.0],
        }
    )

    result = filter_calendar_overlaps(
        frame,
        get_calendar(CalendarId.US_RTH),
        timedelta(minutes=15),
    )

    assert result["open_time"].tolist() == [pd.Timestamp("2026-03-02 14:30:00+00:00")]
    assert result.index.tolist() == [0]


@pytest.mark.parametrize(
    ("calendar_id", "open_time", "timeframe", "kept"),
    [
        (CalendarId.US_RTH, "2026-03-02 11:00:00+00:00", timedelta(hours=4), True),
        (CalendarId.US_RTH, "2026-03-02 23:00:00+00:00", timedelta(hours=4), False),
        (CalendarId.US_RTH, "2026-03-07 00:00:00+00:00", timedelta(days=1), False),
        (CalendarId.US_RTH, "2026-03-09 00:00:00+00:00", timedelta(days=1), True),
        (CalendarId.CME_GLOBEX, "2026-03-03 21:00:00+00:00", timedelta(hours=4), True),
        (CalendarId.CME_GLOBEX, "2026-03-07 00:00:00+00:00", timedelta(days=1), False),
        (CalendarId.CME_GLOBEX, "2026-03-08 00:00:00+00:00", timedelta(days=1), True),
        (CalendarId.OFF_US_RTH, "2026-03-02 14:30:00+00:00", timedelta(hours=1), False),
        (CalendarId.OFF_US_RTH, "2026-03-02 20:30:00+00:00", timedelta(hours=1), True),
    ],
)
def test_filter_matches_approved_profile_and_timeframe_overlap_cases(
    calendar_id: CalendarId,
    open_time: str,
    timeframe: timedelta,
    kept: bool,
) -> None:
    frame = pd.DataFrame({"open_time": pd.to_datetime([open_time], utc=True)})

    result = filter_calendar_overlaps(frame, get_calendar(calendar_id), timeframe)

    assert (not result.empty) is kept


@pytest.mark.parametrize(
    ("timeframe", "kept"),
    [
        (timedelta(hours=44, minutes=30), False),
        (timedelta(hours=44, minutes=30, microseconds=1), True),
    ],
)
def test_filter_uses_exact_dst_aware_next_open_for_half_open_overlap(
    timeframe: timedelta,
    kept: bool,
) -> None:
    frame = pd.DataFrame({"open_time": pd.to_datetime(["2026-03-07 17:00:00+00:00"], utc=True)})

    result = filter_calendar_overlaps(
        frame,
        get_calendar(CalendarId.US_RTH),
        timeframe,
    )

    assert (not result.empty) is kept


def test_filter_accepts_an_explicit_legacy_open_time_column() -> None:
    frame = pd.DataFrame({"date": pd.to_datetime(["2026-03-02 14:30:00+00:00"], utc=True)})

    result = filter_calendar_overlaps(
        frame,
        get_calendar(CalendarId.US_RTH),
        timedelta(minutes=15),
        open_time_column="date",
    )

    assert result.equals(frame)


def test_filter_normalizes_aware_values_with_mixed_dst_offsets() -> None:
    frame = pd.DataFrame(
        {
            "open_time": [
                "2026-03-06T09:30:00-05:00",
                "2026-03-09T09:30:00-04:00",
            ]
        }
    )

    result = filter_calendar_overlaps(
        frame,
        get_calendar(CalendarId.US_RTH),
        timedelta(minutes=15),
    )

    assert result.equals(frame)


def test_always_open_and_empty_frames_are_preserved_without_copying() -> None:
    always_open = pd.DataFrame(
        {"open_time": pd.to_datetime(["2026-03-07 17:00:00+00:00"], utc=True)}
    )
    empty = pd.DataFrame()

    assert (
        filter_calendar_overlaps(
            always_open,
            get_calendar(CalendarId.ALWAYS_OPEN),
            timedelta(minutes=15),
        )
        is always_open
    )
    assert (
        filter_calendar_overlaps(
            empty,
            get_calendar(CalendarId.US_RTH),
            timedelta(minutes=15),
        )
        is empty
    )


def test_filter_rejects_naive_open_times_and_nonpositive_timeframes() -> None:
    naive = pd.DataFrame({"open_time": pd.to_datetime(["2026-03-02 14:30:00"])})
    aware = pd.DataFrame({"open_time": pd.to_datetime(["2026-03-02 14:30:00+00:00"], utc=True)})

    with pytest.raises(ValueError, match="timezone-aware"):
        filter_calendar_overlaps(
            naive,
            get_calendar(CalendarId.US_RTH),
            timedelta(minutes=15),
        )
    with pytest.raises(ValueError, match="positive timedelta"):
        filter_calendar_overlaps(
            aware,
            get_calendar(CalendarId.US_RTH),
            timedelta(0),
        )


def test_filter_rejects_missing_open_times_explicitly() -> None:
    frame = pd.DataFrame(
        {
            "open_time": pd.to_datetime(
                ["2026-03-02T14:30:00Z", None],
                utc=True,
            )
        }
    )

    with pytest.raises(ValueError, match="must not contain missing values"):
        filter_calendar_overlaps(
            frame,
            get_calendar(CalendarId.US_RTH),
            timedelta(minutes=15),
        )


def test_filter_uses_positions_when_the_input_index_is_sparse() -> None:
    frame = pd.DataFrame(
        {
            "open_time": pd.to_datetime(
                [
                    "2026-03-02 14:15:00+00:00",
                    "2026-03-02 14:30:00+00:00",
                    "2026-03-02 21:00:00+00:00",
                ],
                utc=True,
            )
        },
        index=[10, 20, 30],
    )

    result = filter_calendar_overlaps(
        frame,
        get_calendar(CalendarId.US_RTH),
        timedelta(minutes=15),
    )

    assert result["open_time"].tolist() == [pd.Timestamp("2026-03-02 14:30:00+00:00")]
