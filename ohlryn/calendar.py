"""Canonical trading-calendar identities and order-eligibility runtime."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from functools import cache
from typing import TYPE_CHECKING, Never, cast
from zoneinfo import ZoneInfo

from ohlryn.backtest.spec import CalendarKind, TradingCalendarSpec
from ohlryn.timeframes import parse_timeframe

if TYPE_CHECKING:
    import numpy as np
    import pandas as pd

_MINUTES_PER_DAY = 24 * 60
_MINUTES_PER_WEEK = 7 * _MINUTES_PER_DAY


class CalendarId(StrEnum):
    """Canonical identifiers for the first supported calendar profiles."""

    ALWAYS_OPEN = "always_open"
    US_RTH = "us_rth"
    NYSE_RTH = "nyse_rth"
    CME_GLOBEX = "cme_globex"
    OFF_US_RTH = "off_us_rth"


_PROFILE_METADATA = {
    CalendarId.ALWAYS_OPEN: ("always_open", "1", "UTC"),
    CalendarId.US_RTH: ("exchange", "1", "America/New_York"),
    CalendarId.NYSE_RTH: ("exchange", "1", "America/New_York"),
    CalendarId.CME_GLOBEX: ("exchange", "1", "America/New_York"),
    CalendarId.OFF_US_RTH: ("custom_weekly", "1", "America/New_York"),
}


@dataclass(frozen=True)
class TradingCalendar:
    """One immutable, versioned order-eligibility profile."""

    id: CalendarId
    kind: CalendarKind
    version: str
    timezone: ZoneInfo

    def __post_init__(self) -> None:
        if not isinstance(self.id, CalendarId):
            raise ValueError("trading calendar id must be a canonical CalendarId")
        expected = _PROFILE_METADATA[self.id]
        actual = (
            getattr(self.kind, "value", None),
            self.version,
            getattr(self.timezone, "key", None),
        )
        if actual != expected:
            raise ValueError(
                f"trading calendar {self.id.value!r} must use canonical profile metadata "
                f"kind={expected[0]!r}, version={expected[1]!r}, timezone={expected[2]!r}"
            )


@dataclass(frozen=True)
class SessionBounds:
    """One timezone-aware, half-open regular trading session."""

    opens_at: datetime
    closes_at: datetime

    def __post_init__(self) -> None:
        _require_aware(self.opens_at)
        _require_aware(self.closes_at)
        if self.opens_at >= self.closes_at:
            raise ValueError("session bounds must have an open before their close")


@cache
def _calendars() -> dict[CalendarId, TradingCalendar]:
    return {
        calendar_id: TradingCalendar(
            id=calendar_id,
            kind=CalendarKind(kind),
            version=version,
            timezone=ZoneInfo(timezone),
        )
        for calendar_id, (kind, version, timezone) in _PROFILE_METADATA.items()
    }


def get_calendar(
    calendar_id: TradingCalendarSpec | CalendarId | str,
) -> TradingCalendar:
    """Resolve one canonical calendar profile by identifier."""

    spec = calendar_id if isinstance(calendar_id, TradingCalendarSpec) else None
    requested_id = spec.id if spec is not None else calendar_id
    try:
        normalized = CalendarId(cast(str, requested_id))
        calendar = _calendars()[normalized]
    except (KeyError, ValueError) as exc:
        available = ", ".join(calendar.value for calendar in CalendarId)
        raise ValueError(
            f"unknown trading calendar {requested_id!r}; expected one of: {available}"
        ) from exc
    if spec is not None:
        mismatches = []
        if spec.kind is not calendar.kind:
            mismatches.append(f"kind must be {calendar.kind.value!r}")
        if spec.version != calendar.version:
            mismatches.append(f"version must be {calendar.version!r}")
        if spec.timezone != calendar.timezone.key:
            mismatches.append(f"timezone must be {calendar.timezone.key!r}")
        if mismatches:
            details = ", ".join(mismatches)
            raise ValueError(
                f"trading calendar spec {spec.id!r} does not match canonical "
                f"{calendar.id.value} calendar profile: {details}"
            )
    return calendar


@cache
def _nyse_schedule_year(year: int) -> dict[date, SessionBounds]:
    """Materialize one calendar year of NYSE session bounds in a single provider call.

    ``mcal`` recomputes the full holiday ruleset on every ``schedule()`` call
    regardless of the requested range, so fetching one day at a time (as a
    per-date cache key implies) pays that cost once per session date instead
    of once per year actually touched.

    The provider is imported here rather than with this module. Its import
    alone costs a noticeable share of a process that never asks for an
    exchange session, and every crypto run is such a process: ``always_open``
    answers without it.
    """
    import pandas as pd
    import pandas_market_calendars as mcal

    schedule = mcal.get_calendar("NYSE").schedule(
        start_date=date(year, 1, 1),
        end_date=date(year, 12, 31),
        tz="America/New_York",
    )
    return {
        cast(pd.Timestamp, timestamp).date(): SessionBounds(
            opens_at=row["market_open"].to_pydatetime(),
            closes_at=row["market_close"].to_pydatetime(),
        )
        for timestamp, row in schedule.iterrows()
    }


@cache
def _nyse_schedule_for(session_date: date) -> SessionBounds | None:
    return _nyse_schedule_year(session_date.year).get(session_date)


def session_bounds(
    calendar: TradingCalendar,
    session_date: date,
    *,
    closure_overrides: Collection[date] = (),
) -> SessionBounds | None:
    """Return a profile's scheduled bounds, or ``None`` for a closed NYSE date.

    Only the library-backed ``nyse_rth`` profile has date-level session bounds.
    Explicit closure overrides take precedence over the provider schedule.
    """

    if calendar.id is not CalendarId.NYSE_RTH:
        _raise_unsupported_session_bounds_profile(calendar.id)
    if not isinstance(session_date, date) or isinstance(session_date, datetime):
        raise ValueError("session date must be a date without a time")
    if session_date in closure_overrides:
        return None
    return _nyse_schedule_for(session_date)


def session_close(calendar: TradingCalendar, opened_at: datetime) -> datetime:
    """When the session that opens at ``opened_at`` closes, an early close included."""

    _require_aware(opened_at)
    local = opened_at.astimezone(calendar.timezone)
    bounds = session_bounds(calendar, local.date())
    if bounds is None or bounds.opens_at != local:
        raise ValueError(f"{opened_at.isoformat()} is not a {calendar.id.value} session open")
    return bounds.closes_at.astimezone(UTC)


def is_order_eligible(
    calendar: TradingCalendar,
    at: datetime,
    *,
    closure_overrides: Collection[date] = (),
) -> bool:
    """Return whether an aware instant is open for new orders."""

    _require_aware(at)
    local = at.astimezone(calendar.timezone)
    if calendar.id is CalendarId.NYSE_RTH:
        bounds = session_bounds(calendar, local.date(), closure_overrides=closure_overrides)
        return bounds is not None and bounds.opens_at <= local < bounds.closes_at
    minutes = local.hour * 60 + local.minute
    return _is_local_minute_eligible(calendar.id, local.weekday(), minutes)


def next_open(
    calendar: TradingCalendar,
    at: datetime,
    *,
    closure_overrides: Collection[date] = (),
) -> datetime:
    """Return the first order-eligible instant at or after an aware instant."""

    _require_aware(at)
    if is_order_eligible(calendar, at, closure_overrides=closure_overrides):
        return at
    local = at.astimezone(calendar.timezone)
    if calendar.id is CalendarId.NYSE_RTH:
        for offset in range(370):
            bounds = session_bounds(
                calendar,
                local.date() + timedelta(days=offset),
                closure_overrides=closure_overrides,
            )
            if bounds is not None and bounds.opens_at >= local:
                return bounds.opens_at.astimezone(at.tzinfo)
        raise RuntimeError(f"calendar {calendar.id.value} has no opening within one year")
    if calendar.id is CalendarId.OFF_US_RTH:
        candidate = datetime.combine(
            local.date(),
            time(16),
            tzinfo=calendar.timezone,
        )
        return candidate.astimezone(at.tzinfo)
    if calendar.id is CalendarId.US_RTH:
        open_time = time(9, 30)
        open_weekdays = frozenset(range(5))
    elif calendar.id is CalendarId.CME_GLOBEX:
        open_time = time(18)
        open_weekdays = frozenset({0, 1, 2, 3, 6})
    else:
        _raise_unsupported_profile(calendar.id)
    for offset in range(8):
        candidate = datetime.combine(
            local.date() + timedelta(days=offset),
            open_time,
            tzinfo=calendar.timezone,
        )
        if candidate.weekday() in open_weekdays and candidate >= local:
            return candidate.astimezone(at.tzinfo)
    raise RuntimeError(f"calendar {calendar.id.value} has no opening within one week")


@dataclass(frozen=True)
class OrderSession:
    """The stretch of order-eligible time one instant counts towards.

    ``key`` names it: the local date it opened on. ``closes_at`` is when it
    stops taking orders, where the profile has a close -- an exchange session
    does, ``always_open`` does not. A profile without one counts each local
    date as a session of its own, so ``next_opens_at`` is then the first
    eligible instant of the next local date.
    """

    key: str
    closes_at: datetime | None
    next_opens_at: datetime


def order_session(calendar: TradingCalendar, at: datetime) -> OrderSession:
    """The session an aware instant belongs to, or the next one if it is outside every session."""

    _require_aware(at)
    opens = next_open(calendar, at)
    local = opens.astimezone(calendar.timezone)
    closes_at: datetime | None
    if calendar.id is CalendarId.NYSE_RTH:
        bounds = session_bounds(calendar, local.date())
        assert bounds is not None  # an opening instant always has its session's bounds
        closes_at = bounds.closes_at.astimezone(at.tzinfo)
        following = next_open(calendar, closes_at)
    elif calendar.id is CalendarId.US_RTH:
        closes_at = datetime.combine(local.date(), time(16), tzinfo=calendar.timezone).astimezone(
            at.tzinfo
        )
        following = next_open(calendar, closes_at)
    else:
        closes_at = None
        midnight = datetime.combine(
            local.date() + timedelta(days=1), time(0), tzinfo=calendar.timezone
        )
        following = next_open(calendar, midnight.astimezone(at.tzinfo))
    return OrderSession(key=local.date().isoformat(), closes_at=closes_at, next_opens_at=following)


#: The year decision instants are probed over: every weekday on both sides of a
#: daylight-saving change, which is everything a weekly profile does to a grid.
#: Fixed, so a backtest and a live run reading one document get one answer.
_DECISION_PROBE_YEAR = 2025


def require_order_eligible_decisions(
    calendar: TradingCalendar, timeframe: str, *, stock: bool
) -> None:
    """Refuse a strategy whose decisions never fall where its calendar takes orders.

    A strategy decides at its candles' opens: a 24-hour market's candles open
    on the UTC grid of their timeframe, and a stock's daily candle at the NYSE
    session open it is moved to (``loop._runtime_candle_frame``). A calendar
    open at none of those instants leaves a strategy that is never asked
    anything -- a backtest that succeeds with no trades. Whether it is open at
    any of them is a property of the declaration, not of a run's window, so it
    is answered before any candle is read.
    """

    step = parse_timeframe(timeframe)
    year_start = datetime(_DECISION_PROBE_YEAR, 1, 1, tzinfo=UTC)
    days = [year_start.date() + timedelta(days=offset) for offset in range(365)]
    instants: Iterable[datetime]
    if stock and step == timedelta(days=1):
        nyse = get_calendar(CalendarId.NYSE_RTH)
        opens = (session_bounds(nyse, day) for day in days)
        instants = (bounds.opens_at for bounds in opens if bounds is not None)
        described = "the NYSE session open"
    elif step % timedelta(days=1) == timedelta(0):
        # Whichever day a multi-day grid is anchored to, it opens at midnight.
        instants = (datetime.combine(day, time(0), tzinfo=UTC) for day in days)
        described = "00:00 UTC"
    else:
        seconds = int(step.total_seconds())
        first = -(-int(year_start.timestamp()) // seconds) * seconds
        last = int(year_start.timestamp()) + 365 * 24 * 60 * 60
        instants = (
            datetime.fromtimestamp(moment, tz=UTC) for moment in range(first, last, seconds)
        )
        described = "its UTC grid"
    if any(is_order_eligible(calendar, instant) for instant in instants):
        return
    # What a session calendar on a 24-hour market is usually taken to mean.
    regrouped = (
        ""
        if stock
        else "a 24-hour market's daily candle is its UTC day, "
        f"not a {calendar.id.value} session candle -- "
        + (
            "declare session_bars_from to build session candles from finer ones, or "
            if calendar.id is CalendarId.NYSE_RTH and step == timedelta(days=1)
            else ""
        )
    )
    raise ValueError(
        f"its {timeframe} candles open at {described}, when {calendar.id.value} never takes "
        f"orders, so it would never decide; {regrouped}declare a timeframe whose candles open "
        "inside the session, or a calendar open when they do"
    )


def require_session_execution(
    calendar: TradingCalendar,
    timeframe: str,
    *,
    stock: bool,
    session_bars_from: str | None = None,
    after_close_fill: str = "next_session_open",
) -> None:
    """Refuse a strategy whose candles or fills its calendar cannot give it.

    Session candles are built from finer candles one per exchange session, so
    they need a 24-hour market, a daily timeframe, the one profile with session
    bounds, and finer candles that split every session's open and close --
    including an early close. A fill as soon as the venue takes the order needs
    a venue open after the session closes, which a stock's exchange is not.
    Whatever passes still has to decide somewhere its calendar takes orders
    (`require_order_eligible_decisions`); session candles, like a stock's daily
    ones, open at the NYSE session open.
    """

    if session_bars_from is not None:
        if stock:
            raise ValueError(
                "session_bars_from builds session candles for a 24-hour market; a stock's "
                "daily candles already are its exchange sessions"
            )
        if parse_timeframe(timeframe) != timedelta(days=1):
            raise ValueError(
                f"session_bars_from builds one candle per session, so the timeframe must be "
                f"1d, not {timeframe!r}"
            )
        if calendar.id is not CalendarId.NYSE_RTH:
            raise ValueError(
                "session_bars_from needs nyse_rth, the calendar that knows each session's "
                f"open and close, not {calendar.id.value}"
            )
        step = int(parse_timeframe(session_bars_from).total_seconds())
        year_start = datetime(_DECISION_PROBE_YEAR, 1, 1, tzinfo=UTC)
        for offset in range(365):
            bounds = session_bounds(calendar, year_start.date() + timedelta(days=offset))
            for edge in () if bounds is None else (bounds.opens_at, bounds.closes_at):
                if int(edge.timestamp()) % step:
                    raise ValueError(
                        f"session_bars_from {session_bars_from!r} does not split the NYSE "
                        f"session at {edge.strftime('%H:%M')} New York time; use candles that "
                        "split 09:30, 13:00 and 16:00, such as 30m"
                    )
    if after_close_fill == "immediate" and stock:
        raise ValueError(
            "after_close_fill 'immediate' fills when the venue takes the order; a stock's "
            "exchange takes none until its next session opens"
        )
    require_order_eligible_decisions(
        calendar, timeframe, stock=stock or session_bars_from is not None
    )
    if not stock:
        require_session_aligned_candles(calendar, timeframe)


#: Timeframes offered as the one to declare instead, coarsest first.
_ALIGNED_SUGGESTIONS = ("4h", "2h", "1h", "30m", "15m", "5m", "1m")


def require_session_aligned_candles(calendar: TradingCalendar, timeframe: str) -> None:
    """Refuse a 24-hour market's intraday candles that run across its calendar's edges.

    The strategy decides on the UTC grid candles overlapping its calendar. One
    a session opens or closes inside holds prices from outside the session, and
    which candle that is moves when the clocks change. So every open and close
    of the probe year must fall on a candle boundary. A daily or longer candle
    is not asked: a 24-hour market's is its UTC day by definition, and one that
    never decides is refused by `require_order_eligible_decisions`. Nor are the
    informative timeframes a strategy reads beside it, as context rather than
    as the candle it decides on.
    """

    step = int(parse_timeframe(timeframe).total_seconds())
    if step >= 24 * 60 * 60:
        return
    edges = _session_edges(calendar.id)
    split = next((edge for edge in edges if edge % step), None)
    if split is not None:
        local = datetime.fromtimestamp(split, tz=UTC).astimezone(calendar.timezone)
        instead = next(
            spelling
            for spelling in _ALIGNED_SUGGESTIONS
            if not any(edge % int(parse_timeframe(spelling).total_seconds()) for edge in edges)
        )
        raise ValueError(
            f"its {timeframe} candles run across the {calendar.id.value} session edge at "
            f"{local:%H:%M} {calendar.timezone} on {local:%Y-%m-%d}, so a candle it decides "
            "on mixes prices from outside the session and shifts when the clocks change; "
            f"declare a timeframe that splits every session, such as {instead}, or always_open "
            "to read the market around the clock"
        )


@cache
def _session_edges(calendar_id: CalendarId) -> tuple[int, ...]:
    """Every instant of the probe year the calendar opens or closes, in UTC seconds."""

    import numpy as np
    import pandas as pd

    minutes = pd.date_range(
        datetime(_DECISION_PROBE_YEAR, 1, 1, tzinfo=UTC), periods=366 * 24 * 60, freq="1min"
    )
    open_ = intervals_overlap_open(get_calendar(calendar_id), minutes, timedelta(minutes=1))
    changed = np.flatnonzero(open_[1:] != open_[:-1]) + 1
    return tuple(int(moment.timestamp()) for moment in minutes[changed])


def intervals_overlap_open(
    calendar: TradingCalendar,
    starts: pd.DatetimeIndex,
    duration: timedelta,
    *,
    closure_overrides: Collection[date] = (),
) -> np.ndarray:
    """Return a mask for intervals containing an order-eligible instant."""

    import numpy as np
    import pandas as pd

    if not isinstance(starts, pd.DatetimeIndex) or starts.tz is None:
        raise ValueError("calendar interval starts must be an aware DatetimeIndex")
    if starts.hasnans:
        raise ValueError("calendar interval starts must not contain missing values")
    if not isinstance(duration, timedelta) or duration <= timedelta(0):
        raise ValueError("calendar interval duration must be a positive timedelta")
    if starts.empty:
        return np.zeros(0, dtype=bool)
    if calendar.id is CalendarId.ALWAYS_OPEN:
        return np.ones(len(starts), dtype=bool)
    if calendar.id is CalendarId.NYSE_RTH:
        return _nyse_intervals_overlap_open(calendar, starts, duration, closure_overrides)

    local = starts.tz_convert(calendar.timezone)
    minute_of_week = (
        local.dayofweek.to_numpy() * _MINUTES_PER_DAY
        + local.hour.to_numpy() * 60
        + local.minute.to_numpy()
    )
    gap_minutes = _minutes_to_next_open(calendar.id)[minute_of_week]
    mask = gap_minutes == 0
    closed = ~mask
    if closed.any():
        local_minute = local[closed].tz_localize(None).floor("min") + pd.to_timedelta(
            gap_minutes[closed], unit="m"
        )
        following_open = local_minute.tz_localize(
            calendar.timezone,
        ).tz_convert("UTC")
        open_utc = starts[closed].tz_convert("UTC")
        mask[closed] = (following_open - open_utc) < duration
    return mask


def _nyse_intervals_overlap_open(
    calendar: TradingCalendar,
    starts: pd.DatetimeIndex,
    duration: timedelta,
    closure_overrides: Collection[date],
) -> np.ndarray:
    import numpy as np

    result = np.zeros(len(starts), dtype=bool)
    for index, start in enumerate(starts):
        start_at = start.to_pydatetime()
        end_at = start_at + duration
        local_start = start_at.astimezone(calendar.timezone)
        local_end = end_at.astimezone(calendar.timezone)
        for offset in range((local_end.date() - local_start.date()).days + 1):
            bounds = session_bounds(
                calendar,
                local_start.date() + timedelta(days=offset),
                closure_overrides=closure_overrides,
            )
            if bounds is not None and start_at < bounds.closes_at and end_at > bounds.opens_at:
                result[index] = True
                break
    return result


def _require_aware(at: datetime) -> None:
    if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("order-eligibility instant must be timezone-aware")


def _is_local_minute_eligible(
    calendar_id: CalendarId,
    weekday: int,
    minutes: int,
) -> bool:
    if calendar_id is CalendarId.ALWAYS_OPEN:
        return True
    in_us_rth = weekday < 5 and 9 * 60 + 30 <= minutes < 16 * 60
    if calendar_id is CalendarId.US_RTH:
        return in_us_rth
    if calendar_id is CalendarId.OFF_US_RTH:
        return not in_us_rth
    if calendar_id is not CalendarId.CME_GLOBEX:
        _raise_unsupported_profile(calendar_id)
    if weekday == 5:
        return False
    if weekday == 6:
        return minutes >= 18 * 60
    if weekday == 4:
        return minutes < 17 * 60
    return minutes < 17 * 60 or minutes >= 18 * 60


def _raise_unsupported_profile(calendar_id: object) -> Never:
    value = getattr(calendar_id, "value", calendar_id)
    raise ValueError(f"unsupported trading calendar profile: {value!r}")


def _raise_unsupported_session_bounds_profile(calendar_id: object) -> Never:
    value = getattr(calendar_id, "value", calendar_id)
    raise ValueError(f"trading calendar profile has no session-boundary API: {value!r}")


@cache
def _minutes_to_next_open(calendar_id: CalendarId) -> np.ndarray:
    import numpy as np

    open_mask = np.fromiter(
        (
            _is_local_minute_eligible(
                calendar_id,
                minute_of_week // _MINUTES_PER_DAY,
                minute_of_week % _MINUTES_PER_DAY,
            )
            for minute_of_week in range(_MINUTES_PER_WEEK)
        ),
        dtype=bool,
        count=_MINUTES_PER_WEEK,
    )
    if open_mask.all():
        result = np.zeros(_MINUTES_PER_WEEK, dtype=np.int64)
        result.flags.writeable = False
        return result
    doubled = np.concatenate((open_mask, open_mask))
    next_open = np.empty(doubled.size, dtype=np.int64)
    following = -1
    for index in range(doubled.size - 1, -1, -1):
        if doubled[index]:
            following = index
        next_open[index] = following
    result = next_open[:_MINUTES_PER_WEEK] - np.arange(_MINUTES_PER_WEEK)
    result.flags.writeable = False
    return result


__all__ = [
    "CalendarId",
    "OrderSession",
    "SessionBounds",
    "TradingCalendar",
    "get_calendar",
    "intervals_overlap_open",
    "is_order_eligible",
    "next_open",
    "order_session",
    "require_order_eligible_decisions",
    "require_session_execution",
    "session_bounds",
    "session_close",
]
