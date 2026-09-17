"""Which sessions of a run are rebalancing sessions.

The frequency a portfolio declares is a statement about periods -- weeks,
fortnights, months -- and a run only has sessions. This module is the one place
that turns the first into the second, so that a monthly portfolio rebalances on
the month's last session on the exchange's calendar rather than on the last row
that happened to be in the data.
"""

from __future__ import annotations

# `monthrange` is the standard library's; `ohlryn.calendar` is the exchange one,
# and both are needed here to tell a calendar month from a trading month.
from calendar import monthrange
from collections.abc import Hashable, Iterable, Sequence
from datetime import date as Date
from datetime import datetime

import pandas as pd

from ohlryn.backtest.allocation.models import RebalanceFrequency
from ohlryn.calendar import TradingCalendar, session_bounds


def scheduled_sessions(
    sessions: Sequence[pd.Timestamp],
    *,
    frequency: RebalanceFrequency | str,
    calendar: TradingCalendar,
) -> set[pd.Timestamp]:
    """Return the sessions a frequency rebalances on, including the first one.

    The first session is always a rebalance: a run has to put its initial capital
    to work before any period has completed.

    A month is only a rebalance if its last observed session is also the last
    session the calendar has for that month. An incomplete month at the end of
    the data, or one whose tail rows are missing, produces no decision instead of
    a decision made on partial information. Weeks and fortnights are grouped by
    ISO week within the calendar year, so the turn of a year always starts a new
    group.

    The frequency is normalized here as well as by the loop, because a frequency
    this function does not recognise has to be refused rather than fall through
    to whichever grouping is written last.
    """
    period = RebalanceFrequency(frequency)
    if not sessions:
        return set()
    if period is RebalanceFrequency.DAILY:
        return set(sessions)

    index = pd.DatetimeIndex(sessions)
    iso_week = index.isocalendar().week.to_numpy()
    year = index.year.to_numpy()
    month = index.month.to_numpy()
    groups: Iterable[Hashable]
    if period is RebalanceFrequency.WEEKLY:
        groups = zip(iso_week, year, strict=True)
    elif period is RebalanceFrequency.BIWEEKLY:
        groups = zip(iso_week // 2, year, strict=True)
    elif period is RebalanceFrequency.MONTHLY:
        groups = year * 100 + month
    else:  # pragma: no cover - unreachable until a frequency is added above
        raise ValueError(f"no grouping is defined for rebalance frequency {period.value!r}")

    rebalance = set(_last_session_per_group(sessions, groups))
    if period is RebalanceFrequency.MONTHLY:
        rebalance = {session for session in rebalance if is_completed_month_end(session, calendar)}
    rebalance.add(sessions[0])
    return rebalance


def snap_to_sessions(
    requested: Iterable[datetime],
    sessions: Sequence[pd.Timestamp],
) -> set[pd.Timestamp]:
    """Map explicitly requested rebalancing dates onto real sessions.

    A date that is not a session snaps forward to the next one, not back: a
    portfolio that asks to rebalance on the first of the month means the start of
    that month, and snapping backwards would place the decision in the month
    before. Only a date past the end of the data falls back to the last session.
    """
    available = set(sessions)
    resolved: set[pd.Timestamp] = set()
    for requested_at in requested:
        moment = pd.Timestamp(requested_at)
        if moment in available:
            resolved.add(moment)
            continue
        later = [session for session in sessions if session >= moment]
        if later:
            resolved.add(later[0])
            continue
        earlier = [session for session in sessions if session <= moment]
        if earlier:
            resolved.add(earlier[-1])
    return resolved


def is_completed_month_end(observation: datetime, calendar: TradingCalendar) -> bool:
    """Return whether an observation is its month's last session on a calendar."""
    moment = pd.Timestamp(observation)
    for day in range(monthrange(moment.year, moment.month)[1], 0, -1):
        candidate = Date(moment.year, moment.month, day)
        if session_bounds(calendar, candidate) is not None:
            return bool(moment.date() == candidate)
    return False


def _last_session_per_group(
    sessions: Sequence[pd.Timestamp],
    groups: Iterable[Hashable],
) -> list[pd.Timestamp]:
    latest: dict[Hashable, pd.Timestamp] = {}
    for session, group in zip(sessions, groups, strict=True):
        current = latest.get(group)
        if current is None or session > current:
            latest[group] = session
    return list(latest.values())
