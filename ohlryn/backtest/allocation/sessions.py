"""Session instants for a portfolio decision and its fill.

An allocation decision is dated by a session rather than by a candle, so the two
instants a rebalance carries -- when the information was complete and when the
order could have been filled -- are calendar facts. Deriving them in one place is
what keeps a signal cutoff from meaning one thing in the loop and another in the
adapter that prepares a strategy's data.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

import pandas as pd

from ohlryn.calendar import TradingCalendar, session_bounds


class SessionPoint(StrEnum):
    """The two instants of a session an allocation decision can be dated by."""

    OPEN = "open"
    CLOSE = "close"


def session_instant(
    calendar: TradingCalendar,
    observation: datetime,
    point: SessionPoint,
) -> pd.Timestamp:
    """Return the canonical open or close instant of the session an observation falls in.

    An observation that is not a session on this calendar is returned unchanged.
    Research price data is allowed to carry synthetic date seams -- a generated
    series, a reconstruction, a fixture -- and those are facts about the data
    rather than about the exchange. Refusing them here would make the loop
    unable to walk a series that is otherwise self-consistent, so the raw
    observation stands in for an instant the calendar does not have.
    """
    bounds = session_bounds(calendar, pd.Timestamp(observation).date())
    if bounds is None:
        return pd.Timestamp(observation)
    instant = bounds.opens_at if point is SessionPoint.OPEN else bounds.closes_at
    return pd.Timestamp(instant).tz_convert("UTC")
