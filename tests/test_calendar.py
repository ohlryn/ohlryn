"""Public trading-calendar identity and runtime behavior."""

import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from typing import get_type_hints
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from ohlryn.backtest.spec import CalendarKind, TradingCalendarSpec
from ohlryn.calendar import (
    CalendarId,
    SessionBounds,
    TradingCalendar,
    get_calendar,
    intervals_overlap_open,
    is_order_eligible,
    next_open,
    session_bounds,
)


def test_calendar_is_importable_as_the_first_ohlryn_submodule() -> None:
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from ohlryn.calendar import CalendarId, get_calendar; "
                "assert get_calendar(CalendarId.ALWAYS_OPEN).id is CalendarId.ALWAYS_OPEN"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert probe.returncode == 0, probe.stderr


def test_the_exchange_calendar_provider_loads_only_when_an_exchange_session_is_asked() -> None:
    # A crypto run never asks for an exchange session, and importing the
    # provider costs such a process a noticeable share of its startup. The
    # engine's assembly path must not pull it in on its own behalf.
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys\n"
                "from datetime import UTC, datetime\n"
                "import ohlryn.backtest.engine.assembly\n"
                "import ohlryn.backtest.report_definitions\n"
                "from ohlryn.calendar import CalendarId, get_calendar, is_order_eligible\n"
                "always = get_calendar(CalendarId.ALWAYS_OPEN)\n"
                "assert is_order_eligible(always, datetime(2024, 7, 3, 15, tzinfo=UTC))\n"
                "assert 'pandas_market_calendars' not in sys.modules\n"
                "from datetime import date\n"
                "from ohlryn.calendar import session_bounds\n"
                "session_bounds(get_calendar(CalendarId.NYSE_RTH), date(2024, 7, 3))\n"
                "assert 'pandas_market_calendars' in sys.modules\n"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert probe.returncode == 0, probe.stderr


def test_calendar_public_type_hints_are_runtime_resolvable() -> None:
    assert get_type_hints(TradingCalendar)["kind"] is CalendarKind
    assert get_type_hints(get_calendar)["return"] is TradingCalendar


def test_always_open_profile_has_canonical_public_identity() -> None:
    calendar = get_calendar(CalendarId.ALWAYS_OPEN)

    assert calendar.id is CalendarId.ALWAYS_OPEN
    assert calendar.kind is CalendarKind.ALWAYS_OPEN
    assert calendar.version == "1"
    assert calendar.timezone.key == "UTC"


def test_nyse_rth_exposes_normalized_regular_session_boundaries() -> None:
    bounds = session_bounds(get_calendar(CalendarId.NYSE_RTH), date(2026, 7, 2))

    assert bounds is not None
    assert bounds.opens_at == datetime(2026, 7, 2, 9, 30, tzinfo=ZoneInfo("America/New_York"))
    assert bounds.closes_at == datetime(2026, 7, 2, 16, 0, tzinfo=ZoneInfo("America/New_York"))


def test_nyse_rth_session_bounds_report_holidays_and_early_closes() -> None:
    calendar = get_calendar(CalendarId.NYSE_RTH)

    assert session_bounds(calendar, date(2026, 7, 3)) is None
    early_close = session_bounds(calendar, date(2026, 11, 27))
    assert early_close is not None
    assert early_close.opens_at == datetime(
        2026, 11, 27, 9, 30, tzinfo=ZoneInfo("America/New_York")
    )
    assert early_close.closes_at == datetime(
        2026, 11, 27, 13, 0, tzinfo=ZoneInfo("America/New_York")
    )


def test_nyse_rth_session_bounds_are_correct_across_multiple_calendar_years() -> None:
    calendar = get_calendar(CalendarId.NYSE_RTH)
    eastern = ZoneInfo("America/New_York")

    assert session_bounds(calendar, date(2019, 1, 1)) is None
    assert session_bounds(calendar, date(2019, 1, 2)) == SessionBounds(
        opens_at=datetime(2019, 1, 2, 9, 30, tzinfo=eastern),
        closes_at=datetime(2019, 1, 2, 16, 0, tzinfo=eastern),
    )
    assert session_bounds(calendar, date(2019, 11, 29)) == SessionBounds(
        opens_at=datetime(2019, 11, 29, 9, 30, tzinfo=eastern),
        closes_at=datetime(2019, 11, 29, 13, 0, tzinfo=eastern),
    )
    assert session_bounds(calendar, date(2020, 1, 2)) == SessionBounds(
        opens_at=datetime(2020, 1, 2, 9, 30, tzinfo=eastern),
        closes_at=datetime(2020, 1, 2, 16, 0, tzinfo=eastern),
    )


def test_nyse_rth_schedule_lookup_hits_the_provider_at_most_once_per_calendar_year(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression guard for the per-date provider fetch that made caching a no-op.

    ``_nyse_schedule_for`` used to memoize by exact date, so a multi-year
    backtest never repeated a key and paid a full provider recomputation on
    every session date. This pins the fetch to one provider call per calendar
    year actually touched, regardless of how many distinct dates in that year
    are queried.
    """
    from ohlryn import calendar as calendar_module

    calendar_module._nyse_schedule_for.cache_clear()
    calendar_module._nyse_schedule_year.cache_clear()

    import pandas_market_calendars as mcal

    calls: list[str] = []
    real_get_calendar = mcal.get_calendar

    def counting_get_calendar(name: str):
        calls.append(name)
        return real_get_calendar(name)

    monkeypatch.setattr(mcal, "get_calendar", counting_get_calendar)

    calendar = get_calendar(CalendarId.NYSE_RTH)
    for month in range(1, 13):
        session_bounds(calendar, date(2019, month, 15))
    session_bounds(calendar, date(2019, 6, 3))  # repeat a distinct date already fetched
    session_bounds(calendar, date(2020, 1, 15))  # crosses into a new calendar year

    assert calls == ["NYSE", "NYSE"]


def test_session_bounds_fail_closed_for_weekly_only_profiles() -> None:
    with pytest.raises(ValueError, match="no session-boundary API"):
        session_bounds(get_calendar(CalendarId.US_RTH), date(2026, 7, 2))


def test_nyse_rth_closure_override_takes_precedence_over_provider_schedule() -> None:
    calendar = get_calendar(CalendarId.NYSE_RTH)
    closure = date(2026, 7, 2)

    assert session_bounds(calendar, closure, closure_overrides={closure}) is None
    assert not is_order_eligible(
        calendar,
        datetime(2026, 7, 2, 14, 0, tzinfo=UTC),
        closure_overrides={closure},
    )
    assert next_open(
        calendar,
        datetime(2026, 7, 2, 14, 0, tzinfo=UTC),
        closure_overrides={closure},
    ) == datetime(2026, 7, 6, 13, 30, tzinfo=UTC)


def test_nyse_rth_uses_early_close_boundaries_without_changing_us_rth() -> None:
    nyse = get_calendar(CalendarId.NYSE_RTH)
    us_rth = get_calendar(CalendarId.US_RTH)
    last_open_quarter_hour = datetime(2026, 11, 27, 17, 45, tzinfo=UTC)
    closing_instant = datetime(2026, 11, 27, 18, 0, tzinfo=UTC)
    independence_day_holiday = datetime(2026, 7, 3, 14, 0, tzinfo=UTC)

    assert is_order_eligible(nyse, last_open_quarter_hour)
    assert not is_order_eligible(nyse, closing_instant)
    assert not is_order_eligible(nyse, independence_day_holiday)
    assert is_order_eligible(us_rth, independence_day_holiday)

    starts = pd.DatetimeIndex([last_open_quarter_hour, closing_instant])
    assert intervals_overlap_open(nyse, starts, timedelta(minutes=15)).tolist() == [True, False]


@pytest.mark.parametrize(
    ("at", "eligible"),
    [
        (datetime(2026, 3, 6, 14, 29, tzinfo=UTC), False),
        (datetime(2026, 3, 6, 14, 30, tzinfo=UTC), True),
        (datetime(2026, 3, 9, 13, 29, tzinfo=UTC), False),
        (datetime(2026, 3, 9, 13, 30, tzinfo=UTC), True),
    ],
)
def test_nyse_rth_eligibility_tracks_open_across_dst(at: datetime, eligible: bool) -> None:
    assert is_order_eligible(get_calendar(CalendarId.NYSE_RTH), at) is eligible


@pytest.mark.parametrize(
    ("calendar_id", "kind", "timezone"),
    [
        (CalendarId.ALWAYS_OPEN, CalendarKind.ALWAYS_OPEN, "UTC"),
        (CalendarId.US_RTH, CalendarKind.EXCHANGE, "America/New_York"),
        (CalendarId.NYSE_RTH, CalendarKind.EXCHANGE, "America/New_York"),
        (CalendarId.CME_GLOBEX, CalendarKind.EXCHANGE, "America/New_York"),
        (CalendarId.OFF_US_RTH, CalendarKind.CUSTOM_WEEKLY, "America/New_York"),
    ],
)
def test_first_calendar_profiles_have_canonical_metadata(
    calendar_id: CalendarId,
    kind: CalendarKind,
    timezone: str,
) -> None:
    calendar = get_calendar(calendar_id.value)

    assert calendar.id is calendar_id
    assert calendar.kind is kind
    assert calendar.version == "1"
    assert calendar.timezone.key == timezone


def test_unknown_calendar_id_fails_with_available_profiles() -> None:
    with pytest.raises(ValueError, match="always_open.*us_rth.*cme_globex.*off_us_rth"):
        get_calendar("none")


def test_declarative_spec_resolves_only_when_canonical_metadata_matches() -> None:
    spec = TradingCalendarSpec(
        id="us_rth",
        kind=CalendarKind.EXCHANGE,
        version="1",
        timezone="America/New_York",
    )

    assert get_calendar(spec) is get_calendar(CalendarId.US_RTH)


@pytest.mark.parametrize(
    "spec",
    [
        TradingCalendarSpec(
            id="us_rth",
            kind=CalendarKind.CUSTOM_WEEKLY,
            version="1",
            timezone="America/New_York",
        ),
        TradingCalendarSpec(
            id="us_rth",
            kind=CalendarKind.EXCHANGE,
            version="2",
            timezone="America/New_York",
        ),
        TradingCalendarSpec(
            id="us_rth",
            kind=CalendarKind.EXCHANGE,
            version="1",
            timezone="US/Eastern",
        ),
    ],
)
def test_declarative_spec_rejects_noncanonical_profile_metadata(
    spec: TradingCalendarSpec,
) -> None:
    with pytest.raises(ValueError, match="does not match canonical .* profile"):
        get_calendar(spec)


def test_runtime_calendar_rejects_noncanonical_profile_metadata() -> None:
    with pytest.raises(ValueError, match="canonical profile metadata"):
        TradingCalendar(
            id=CalendarId.US_RTH,
            kind=CalendarKind.EXCHANGE,
            version="1",
            timezone=ZoneInfo("UTC"),
        )


def test_runtime_functions_fail_closed_for_an_unhandled_profile() -> None:
    calendar = object.__new__(TradingCalendar)
    object.__setattr__(calendar, "id", "future_profile")
    object.__setattr__(calendar, "kind", CalendarKind.EXCHANGE)
    object.__setattr__(calendar, "version", "1")
    object.__setattr__(calendar, "timezone", ZoneInfo("America/New_York"))
    at = datetime(2026, 3, 7, 15, 0, tzinfo=UTC)

    for operation in (is_order_eligible, next_open):
        with pytest.raises(ValueError, match="unsupported trading calendar profile"):
            operation(calendar, at)


@pytest.mark.parametrize(
    ("at", "eligible"),
    [
        (datetime(2026, 3, 6, 14, 29, tzinfo=UTC), False),
        (datetime(2026, 3, 6, 14, 30, tzinfo=UTC), True),
        (datetime(2026, 3, 6, 20, 59, 59, tzinfo=UTC), True),
        (datetime(2026, 3, 6, 21, 0, tzinfo=UTC), False),
        (datetime(2026, 3, 9, 13, 29, tzinfo=UTC), False),
        (datetime(2026, 3, 9, 13, 30, tzinfo=UTC), True),
    ],
)
def test_us_rth_eligibility_tracks_half_open_wall_clock_across_dst(
    at: datetime,
    eligible: bool,
) -> None:
    assert is_order_eligible(get_calendar(CalendarId.US_RTH), at) is eligible


@pytest.mark.parametrize(
    ("calendar_id", "at", "eligible"),
    [
        (CalendarId.ALWAYS_OPEN, datetime(2026, 3, 7, 3, tzinfo=UTC), True),
        (CalendarId.CME_GLOBEX, datetime(2026, 3, 7, 17, tzinfo=UTC), False),
        (CalendarId.CME_GLOBEX, datetime(2026, 3, 8, 21, 59, tzinfo=UTC), False),
        (CalendarId.CME_GLOBEX, datetime(2026, 3, 8, 22, 0, tzinfo=UTC), True),
        (CalendarId.CME_GLOBEX, datetime(2026, 3, 13, 20, 59, tzinfo=UTC), True),
        (CalendarId.CME_GLOBEX, datetime(2026, 3, 13, 21, 0, tzinfo=UTC), False),
        (CalendarId.CME_GLOBEX, datetime(2026, 3, 3, 22, 30, tzinfo=UTC), False),
        (CalendarId.CME_GLOBEX, datetime(2026, 3, 3, 23, 0, tzinfo=UTC), True),
        (CalendarId.OFF_US_RTH, datetime(2026, 3, 2, 14, 29, tzinfo=UTC), True),
        (CalendarId.OFF_US_RTH, datetime(2026, 3, 2, 14, 30, tzinfo=UTC), False),
        (CalendarId.OFF_US_RTH, datetime(2026, 3, 7, 15, tzinfo=UTC), True),
    ],
)
def test_profile_eligibility_matches_the_approved_weekly_boundaries(
    calendar_id: CalendarId,
    at: datetime,
    eligible: bool,
) -> None:
    assert is_order_eligible(get_calendar(calendar_id), at) is eligible


def test_order_eligibility_rejects_naive_datetimes() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        is_order_eligible(get_calendar(CalendarId.ALWAYS_OPEN), datetime(2026, 3, 2))


def test_next_open_returns_the_same_instant_when_already_eligible() -> None:
    at = datetime(2026, 3, 2, 15, 0, 17, tzinfo=UTC)

    assert next_open(get_calendar(CalendarId.US_RTH), at) is at


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        (
            datetime(2026, 3, 7, 17, 0, tzinfo=UTC),
            datetime(2026, 3, 9, 13, 30, tzinfo=UTC),
        ),
        (
            datetime(2026, 10, 31, 16, 0, tzinfo=UTC),
            datetime(2026, 11, 2, 14, 30, tzinfo=UTC),
        ),
    ],
)
def test_us_rth_next_open_is_exact_across_dst_weekends(
    at: datetime,
    expected: datetime,
) -> None:
    assert next_open(get_calendar(CalendarId.US_RTH), at) == expected


@pytest.mark.parametrize(
    ("calendar_id", "at", "expected"),
    [
        (
            CalendarId.CME_GLOBEX,
            datetime(2026, 3, 3, 22, 30, tzinfo=UTC),
            datetime(2026, 3, 3, 23, 0, tzinfo=UTC),
        ),
        (
            CalendarId.OFF_US_RTH,
            datetime(2026, 3, 2, 15, 0, tzinfo=UTC),
            datetime(2026, 3, 2, 21, 0, tzinfo=UTC),
        ),
        (
            CalendarId.ALWAYS_OPEN,
            datetime(2026, 3, 7, 17, 0, tzinfo=UTC),
            datetime(2026, 3, 7, 17, 0, tzinfo=UTC),
        ),
    ],
)
def test_next_open_obeys_each_profile_boundary(
    calendar_id: CalendarId,
    at: datetime,
    expected: datetime,
) -> None:
    assert next_open(get_calendar(calendar_id), at) == expected


def test_bulk_interval_overlap_uses_half_open_boundary() -> None:
    calendar = get_calendar(CalendarId.US_RTH)
    starts = pd.DatetimeIndex(
        [
            datetime(2026, 3, 2, 14, 15, tzinfo=UTC),
            datetime(2026, 3, 2, 14, 30, tzinfo=UTC),
        ]
    )

    assert intervals_overlap_open(
        calendar,
        starts,
        timedelta(minutes=15),
    ).tolist() == [False, True]


def test_bulk_interval_overlap_rejects_missing_starts() -> None:
    starts = pd.DatetimeIndex([pd.NaT], tz="UTC")

    with pytest.raises(ValueError, match="missing"):
        intervals_overlap_open(
            get_calendar(CalendarId.ALWAYS_OPEN),
            starts,
            timedelta(minutes=1),
        )


def test_calendar_runtime_and_candle_adapter_are_direct_module_imports_only() -> None:
    import ohlryn
    import ohlryn.backtest as backtest
    import ohlryn.config as config
    from ohlryn import calendar
    from ohlryn.backtest import candle_adapter

    assert calendar.CalendarId.__module__ == "ohlryn.calendar"
    assert calendar.TradingCalendar.__module__ == "ohlryn.calendar"
    assert calendar.get_calendar.__module__ == "ohlryn.calendar"
    assert calendar.intervals_overlap_open.__module__ == "ohlryn.calendar"
    assert calendar.is_order_eligible.__module__ == "ohlryn.calendar"
    assert calendar.next_open.__module__ == "ohlryn.calendar"
    assert candle_adapter.filter_calendar_overlaps.__module__ == "ohlryn.data.pipeline"
    for module in (ohlryn, config, backtest):
        for name in (
            "CalendarId",
            "TradingCalendar",
            "get_calendar",
            "intervals_overlap_open",
            "is_order_eligible",
            "next_open",
            "filter_calendar_overlaps",
        ):
            assert not hasattr(module, name)


@pytest.mark.parametrize(
    ("at", "key", "closes_at", "next_opens_at"),
    [
        # Inside a session: that session, its close, the next weekday's open.
        ("2026-10-15T14:00", "2026-10-15", "2026-10-15T20:00", "2026-10-16T13:30"),
        # After a Friday close: Monday's session.
        ("2026-10-16T21:30", "2026-10-19", "2026-10-19T20:00", "2026-10-20T13:30"),
        # Thanksgiving is shut; the Friday after it closes early.
        ("2026-11-26T15:00", "2026-11-27", "2026-11-27T18:00", "2026-11-30T14:30"),
    ],
)
def test_an_instant_belongs_to_the_session_it_is_in_or_the_next(at, key, closes_at, next_opens_at):
    from ohlryn.calendar import order_session

    def utc(text):
        return datetime.fromisoformat(text).replace(tzinfo=UTC)

    session = order_session(get_calendar("nyse_rth"), utc(at))

    assert session.key == key
    assert session.closes_at == utc(closes_at)
    assert session.next_opens_at == utc(next_opens_at)


def test_a_profile_without_a_close_counts_each_local_date_as_a_session():
    from ohlryn.calendar import order_session

    session = order_session(get_calendar("always_open"), datetime(2026, 10, 15, 23, 59, tzinfo=UTC))

    assert session.key == "2026-10-15"
    assert session.closes_at is None
    assert session.next_opens_at == datetime(2026, 10, 16, tzinfo=UTC)


@pytest.mark.parametrize(
    ("calendar_id", "timeframe", "stock"),
    [
        # A 24-hour market's daily candle opens at 00:00 UTC: 19:00 or 20:00 in
        # New York, outside regular hours every day of the year.
        ("nyse_rth", "1d", False),
        ("us_rth", "1d", False),
        # Any whole-day timeframe opens at midnight, whatever day it starts on.
        ("nyse_rth", "7d", False),
        # 00:00 and 12:00 UTC: 07:00 or 08:00 in New York at the latest.
        ("nyse_rth", "12h", False),
        # A stock's daily candle is moved to the 09:30 open, which this profile
        # is the complement of.
        ("off_us_rth", "1d", True),
    ],
)
def test_a_calendar_closed_at_every_decision_is_refused(calendar_id, timeframe, stock) -> None:
    from ohlryn.calendar import require_order_eligible_decisions

    with pytest.raises(ValueError, match=f"{calendar_id} never takes orders") as refused:
        require_order_eligible_decisions(get_calendar(calendar_id), timeframe, stock=stock)

    # A 24-hour market is told why declaring the session made no session candles.
    assert ("daily candle is its UTC day" in str(refused.value)) is not stock


@pytest.mark.parametrize(
    ("calendar_id", "timeframe", "stock"),
    [
        # Stock IBS (us_rth) and LT (nyse_rth): decided at the session open.
        ("us_rth", "1d", True),
        ("nyse_rth", "1d", True),
        # PAXG on CME hours.
        ("cme_globex", "15m", False),
        # 00:00 UTC is a Sunday-to-Thursday evening CME session.
        ("cme_globex", "1d", False),
        ("always_open", "1d", False),
        # Some hourly opens fall inside regular hours, in winter and in summer.
        ("nyse_rth", "1h", False),
        ("us_rth", "4h", False),
        ("nyse_rth", "1m", False),
        # A grid that does not divide the day still reaches the session.
        ("nyse_rth", "5h", False),
    ],
)
def test_a_calendar_open_at_some_decision_is_accepted(calendar_id, timeframe, stock) -> None:
    from ohlryn.calendar import require_order_eligible_decisions

    require_order_eligible_decisions(get_calendar(calendar_id), timeframe, stock=stock)


@pytest.mark.parametrize(
    ("calendar_id", "timeframe", "stock", "source", "fill", "message"),
    [
        ("nyse_rth", "1d", True, "30m", "next_session_open", "already are its exchange sessions"),
        ("nyse_rth", "4h", False, "30m", "next_session_open", "timeframe must be 1d"),
        ("us_rth", "1d", False, "30m", "next_session_open", "needs nyse_rth"),
        ("nyse_rth", "1d", False, "1h", "next_session_open", "split the NYSE session at 09:30"),
        # 13:00, an early close, is the only edge a 2h grid misses.
        ("nyse_rth", "1d", False, "4h", "next_session_open", "split the NYSE session at"),
        ("nyse_rth", "1d", True, None, "immediate", "until its next session opens"),
        ("nyse_rth", "1d", False, None, "next_session_open", "declare session_bars_from"),
    ],
)
def test_session_execution_the_calendar_cannot_give_is_refused(
    calendar_id, timeframe, stock, source, fill, message
) -> None:
    from ohlryn.calendar import require_session_execution

    with pytest.raises(ValueError, match=message):
        require_session_execution(
            get_calendar(calendar_id),
            timeframe,
            stock=stock,
            session_bars_from=source,
            after_close_fill=fill,
        )


@pytest.mark.parametrize(
    ("calendar_id", "timeframe", "stock", "source", "fill"),
    [
        ("nyse_rth", "1d", False, "30m", "immediate"),
        ("nyse_rth", "1d", False, "5m", "next_session_open"),
        ("cme_globex", "15m", False, None, "immediate"),
        ("nyse_rth", "1d", True, None, "next_session_open"),
    ],
)
def test_session_execution_the_calendar_can_give_is_accepted(
    calendar_id, timeframe, stock, source, fill
) -> None:
    from ohlryn.calendar import require_session_execution

    require_session_execution(
        get_calendar(calendar_id),
        timeframe,
        stock=stock,
        session_bars_from=source,
        after_close_fill=fill,
    )


@pytest.mark.parametrize(
    ("calendar_id", "timeframe", "edge", "instead"),
    [
        # The 14:30 UTC (13:30 in summer) open falls inside an hourly candle.
        ("nyse_rth", "1h", "09:30", "30m"),
        ("nyse_rth", "4h", "09:30", "30m"),
        ("nyse_rth", "5h", "09:30", "30m"),
        ("us_rth", "1h", "09:30", "30m"),
        ("off_us_rth", "2h", "09:30", "30m"),
        # The 17:00 close and 18:00 reopen fall on the hour, but in winter the
        # reopen, 23:00 UTC, is off a two-hour grid.
        ("cme_globex", "2h", "18:00", "1h"),
        ("cme_globex", "4h", "17:00", "1h"),
        ("cme_globex", "12h", "17:00", "1h"),
    ],
)
def test_a_24_hour_markets_candles_across_a_session_edge_are_refused(
    calendar_id, timeframe, edge, instead
) -> None:
    from ohlryn.calendar import require_session_execution

    with pytest.raises(ValueError, match=f"session edge at {edge} America/New_York") as refused:
        require_session_execution(get_calendar(calendar_id), timeframe, stock=False)

    assert f"such as {instead}, or always_open" in str(refused.value)


@pytest.mark.parametrize(
    ("calendar_id", "timeframe", "stock"),
    [
        ("nyse_rth", "30m", False),
        ("nyse_rth", "5m", False),
        ("us_rth", "15m", False),
        ("off_us_rth", "30m", False),
        ("cme_globex", "1h", False),
        ("cme_globex", "15m", False),
        # A 24-hour market's daily candle is its UTC day: not a session candle,
        # and not asked to be one.
        ("cme_globex", "1d", False),
        ("off_us_rth", "1d", False),
        ("always_open", "4h", False),
        # A stock trades only inside its session, so no candle runs across it.
        ("nyse_rth", "1h", True),
    ],
)
def test_candles_that_split_every_session_edge_are_accepted(calendar_id, timeframe, stock) -> None:
    from ohlryn.calendar import require_session_execution

    require_session_execution(get_calendar(calendar_id), timeframe, stock=stock)
