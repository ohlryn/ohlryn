"""Portfolio freshness follows the same visible grid intervals as its data view."""

from datetime import UTC, datetime, timedelta

import pytest
from _live_driver_fixtures import CrossoverStrategy, ReplayVenue, candles
from test_live_portfolio import Run

from ohlryn.application.live.driver import LiveStrategyDriver
from ohlryn.application.live.shared_config import StrategyDataRequirements
from ohlryn.calendar import get_calendar


class CalendarPortfolio(CrossoverStrategy):
    portfolio_rebalance_enable = True


async def _tick_daily_portfolio(now: str, newest: str, caplog, *, calendar="nyse_rth"):
    latest = datetime.fromisoformat(newest).replace(tzinfo=UTC)
    frame = candles(
        [100.0] * 32,
        start=latest - timedelta(days=31),
        step=timedelta(days=1),
    )
    venue = ReplayVenue(frame, step=timedelta(days=1))
    run = Run(venue=venue)
    run.now = datetime.fromisoformat(now).replace(tzinfo=UTC)
    venue.now = run.now
    driver = LiveStrategyDriver(
        strategy_id="calendar-portfolio",
        strategy_type=CalendarPortfolio,
        params={},
        instrument_ids=("BIL",),
        capital_weight=1,
        requirements=StrategyDataRequirements(primary_timeframe="1d", required_history_bars=3),
        calendar=get_calendar(calendar),
    )
    await driver.start(run.context())
    # Exercise both the fresh analysis and the path reusing an analyzed frame.
    for _ in range(2):
        await driver.on_candle_close(run.context())
    return "portfolio universe has stale candles for BIL" in caplog.text


async def test_friday_daily_candle_is_current_on_sunday(caplog):
    assert not await _tick_daily_portfolio("2026-10-18T12:00:00", "2026-10-16", caplog)


@pytest.mark.parametrize(
    "now,newest,stale",
    [
        ("2026-10-18T12:00:00", "2026-10-15", True),
        ("2026-10-19T13:29:59", "2026-10-16", False),  # just before summer open
        ("2026-10-19T13:30:01", "2026-10-16", False),
        ("2026-10-19T20:00:01", "2026-10-16", False),  # daily visibility stays UTC
        ("2026-10-20T00:00:00", "2026-10-16", True),
        ("2026-10-20T00:00:00", "2026-10-19", False),
        ("2026-07-03T20:00:00", "2026-07-02", False),  # NYSE holiday
        ("2026-07-06T13:30:01", "2026-07-02", False),
        ("2026-07-06T13:30:01", "2026-07-01", True),
        ("2026-11-02T14:29:59", "2026-10-30", False),  # DST ended
        ("2026-11-02T14:30:01", "2026-10-30", False),
        ("2026-11-02T21:00:01", "2026-10-30", False),
        ("2026-11-03T00:00:00", "2026-10-30", True),
        ("2026-11-27T17:59:59", "2026-11-25", False),  # Thanksgiving + early close
        ("2026-11-27T18:00:01", "2026-11-25", False),
        ("2026-11-28T00:00:00", "2026-11-25", True),
        ("2026-11-28T00:00:00", "2026-11-27", False),
    ],
)
async def test_daily_visibility_and_missing_sessions(now, newest, stale, caplog):
    assert await _tick_daily_portfolio(now, newest, caplog) is stale


async def test_always_open_daily_feed_still_requires_the_weekends_candles(caplog):
    assert await _tick_daily_portfolio(
        "2026-10-18T12:00:00",
        "2026-10-16",
        caplog,
        calendar="always_open",
    )
