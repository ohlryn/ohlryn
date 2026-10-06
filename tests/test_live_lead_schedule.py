"""When a run starts the tick that decides a candle early.

A five-second lead on a five-second period got one tick inside the window at
whatever offset the period happened to have against the candle: on 2026-10-06
that tick started about 0.7s before a 15m close and its order reached the venue
1.07s after it. These walk the runner's own wait rule against the driver's own
lead rule, across period phases, for normal and overrunning ticks.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from _live_driver_fixtures import PAIR, CrossoverStrategy, FixedClock
from test_live_runner import _enabled_config

from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements
from ohlryn.application.live.composition import compose_live_run
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.runner import LiveApplication

CANDLE = timedelta(minutes=15)
LEAD = timedelta(seconds=5)
OPEN = datetime(2026, 10, 6, 11, 30, tzinfo=UTC)
CANDLES = 3
#: The deployed period, which is also the lead: one periodic tick always lands
#: somewhere inside the window, and nothing said where.
PERIOD = 5.0
EARLY = timedelta(seconds=0.1)


def _driver(lead: timedelta) -> LiveStrategyDriver:
    return LiveStrategyDriver(
        strategy_id="leading",
        strategy_type=CrossoverStrategy,
        params={},
        instrument_ids=(PAIR,),
        requirements=StrategyDataRequirements(primary_timeframe="15m", required_history_bars=10),
        capital_weight=1.0,
        entry_lead_seconds=lead.total_seconds(),
    )


def _tick_starts(
    tmp_path, lead: timedelta, *, phase: float, tick_seconds: float, early: float = 0.0
):
    """Every moment the drive loop would start a tick, walked on a fake clock."""

    driver = _driver(lead)
    clock = FixedClock(OPEN)
    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path)))
    config = composition.config
    composition = replace(
        composition,
        strategies=(driver,),
        config=replace(config, runtime=replace(config.runtime, tick_interval_seconds=PERIOD)),
    )
    app = LiveApplication(composition, clock=clock)
    now = OPEN + timedelta(seconds=phase)
    starts = []
    while now < OPEN + CANDLE * CANDLES:
        starts.append(now)
        # What the drive loop records as it starts a tick.
        app._tick_started_at = now
        now += timedelta(seconds=tick_seconds)
        clock.set(now)
        # ``early``: a timer that fires a little before the moment it was set for.
        now += timedelta(seconds=max(app._next_wait(tick_seconds) - early, 0.0))
    return starts


@pytest.mark.parametrize("tick_seconds", [0.2, 7.0], ids=["normal", "overrunning"])
@pytest.mark.parametrize("phase", [0.0, 0.3, 1.0, 2.5, 4.0, 4.97])
def test_every_close_has_a_tick_that_began_as_its_lead_window_opened(
    tmp_path, demo_credentials, phase, tick_seconds
):
    starts = _tick_starts(tmp_path, LEAD, phase=phase, tick_seconds=tick_seconds)

    for index in range(1, CANDLES + 1):
        opens_at = OPEN + CANDLE * index - LEAD
        # Inside the window is not enough: the 2026-10-06 tick was inside it,
        # 0.7s before the close. The whole lead is what the decision is owed.
        assert any(opens_at <= start <= opens_at + EARLY for start in starts), opens_at


@pytest.mark.parametrize("tick_seconds", [0.2, 7.0], ids=["normal", "overrunning"])
@pytest.mark.parametrize("phase", [0.0, 2.5, 4.97])
def test_the_lead_adds_at_most_one_tick_a_candle(tmp_path, demo_credentials, phase, tick_seconds):
    """The period rule -- never a poll loop, even when ticks overrun -- still holds."""

    with_lead = _tick_starts(tmp_path, LEAD, phase=phase, tick_seconds=tick_seconds)
    without = _tick_starts(tmp_path, timedelta(0), phase=phase, tick_seconds=tick_seconds)

    assert len(with_lead) <= len(without) + CANDLES
    gaps = [later - earlier for earlier, later in zip(with_lead, with_lead[1:], strict=False)]
    assert min(gaps) >= timedelta(seconds=tick_seconds)


@pytest.mark.parametrize("phase", [0.0, 2.5, 4.97])
def test_a_timer_firing_early_still_starts_the_tick_inside_the_window(
    tmp_path, demo_credentials, phase
):
    starts = _tick_starts(tmp_path, LEAD, phase=phase, tick_seconds=0.2, early=0.01)

    for index in range(1, CANDLES + 1):
        opens_at = OPEN + CANDLE * index - LEAD
        assert any(opens_at <= start <= opens_at + EARLY for start in starts), opens_at


def test_a_tick_that_asked_no_strategy_still_had_the_windows_turn(tmp_path, demo_credentials):
    """A paused run starts ticks that return before any strategy is asked.

    Judged by the strategy's own ticks, the window it never saw stayed owed,
    and every wait inside it came out as zero -- the drive loop spun for the
    whole lead window of every candle while paused.
    """

    driver = _driver(LEAD)
    clock = FixedClock(OPEN)
    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path)))
    config = composition.config
    app = LiveApplication(
        replace(
            composition,
            strategies=(driver,),
            config=replace(config, runtime=replace(config.runtime, tick_interval_seconds=PERIOD)),
        ),
        clock=clock,
    )
    started = OPEN + CANDLE - LEAD + timedelta(seconds=0.05)
    app._tick_started_at = started
    clock.set(started + timedelta(seconds=0.2))

    assert app._next_wait(0.2) > 1.0


async def test_the_drive_loop_counts_a_tick_that_asked_no_strategy(
    tmp_path, demo_credentials, monkeypatch
):
    """The loop itself records each tick's start, before anything can return early.

    Every other check here states that record; this one lets `_drive` make it,
    with ticks that -- like a paused run's -- reach no strategy at all.
    """

    driver = _driver(LEAD)
    opened = OPEN + CANDLE - LEAD + timedelta(seconds=0.05)
    clock = FixedClock(opened)
    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path)))
    config = composition.config
    app = LiveApplication(
        replace(
            composition,
            strategies=(driver,),
            config=replace(config, runtime=replace(config.runtime, tick_interval_seconds=PERIOD)),
        ),
        clock=clock,
    )
    for name in (
        "_refresh_dynamic_universes",
        "_sync_held_prices",
        "_tick",
        "_resume_portfolios",
        "_follow_account",
        "_record_capital",
    ):
        monkeypatch.setattr(app, name, AsyncMock())
    waits: list[float] = []

    async def wait(coordinator, safety, context, delay):
        waits.append(delay)
        clock.set(clock.now() + timedelta(seconds=delay))

    monkeypatch.setattr(app, "_wait_for_fills", wait)
    monitor = MagicMock(capture=AsyncMock())

    await app._drive(
        MagicMock(),
        MagicMock(),
        MagicMock(),
        AsyncMock(),
        monitor,
        venue=MagicMock(),
        costs=MagicMock(),
        max_ticks=4,
    )

    assert len(waits) == 3
    assert min(waits) > 1.0
