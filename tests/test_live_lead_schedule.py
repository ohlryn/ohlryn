"""When a run asks a strategy to decide a candle early, and when it asks it at the close.

A five-second lead on a five-second period used to get one tick inside the
window at whatever offset the period happened to have against the candle: on
2026-10-06 that tick started about 0.7s before a 15m close and its order
reached the venue 1.07s after it. There is no period any more. The lead is a
timer of its own, set for exactly the window's opening, and the close is
another, set a moment after the boundary. These walk both on a fake clock.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from _live_driver_fixtures import PAIR, CrossoverStrategy, FixedClock
from test_live_runner import _enabled_config

from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements
from ohlryn.application.live.composition import compose_live_run
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.driver import CANDLE_CLOSE_GRACE
from ohlryn.application.live.runner import LiveApplication
from ohlryn.application.live.schedule import Priority

CANDLE = timedelta(minutes=15)
LEAD = timedelta(seconds=5)
OPEN = datetime(2026, 10, 6, 11, 30, tzinfo=UTC)
CANDLES = 3


def _driver(lead: timedelta, strategy_id: str = "leading") -> LiveStrategyDriver:
    return LiveStrategyDriver(
        strategy_id=strategy_id,
        strategy_type=CrossoverStrategy,
        params={},
        instrument_ids=(PAIR,),
        requirements=StrategyDataRequirements(primary_timeframe="15m", required_history_bars=10),
        capital_weight=1.0,
        entry_lead_seconds=lead.total_seconds(),
    )


def _app(tmp_path, clock: FixedClock, *drivers: LiveStrategyDriver) -> LiveApplication:
    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path)))
    return LiveApplication(replace(composition, strategies=drivers), clock=clock)


@pytest.mark.parametrize("phase", [0.0, 0.3, 1.0, 2.5, 4.0, 4.97, 600.0, 899.0])
def test_the_next_lead_is_exactly_the_windows_opening(phase):
    """Wherever in the candle the run is, the next lead is at close - lead, to the microsecond."""

    driver = _driver(LEAD)
    now = OPEN + timedelta(seconds=phase)

    assert driver.next_lead_at(now) == OPEN + CANDLE - LEAD


def test_a_window_already_asked_is_not_named_again():
    driver = _driver(LEAD)
    opens_at = OPEN + CANDLE - LEAD
    driver._lead_window_asked = OPEN + CANDLE

    assert driver.next_lead_at(opens_at + timedelta(seconds=1)) == OPEN + 2 * CANDLE - LEAD


def test_a_strategy_without_a_lead_has_no_lead_moment():
    assert _driver(timedelta(0)).next_lead_at(OPEN) is None


async def test_the_lead_timer_fires_at_the_opening_and_only_once_per_window(
    tmp_path, demo_credentials, monkeypatch
):
    """The scheduler runs the lead exactly at the opening, and once per candle."""

    driver = _driver(LEAD)
    asked: list[datetime] = []
    clock = FixedClock(OPEN)
    app = _app(tmp_path, clock, driver)

    async def decide(strategies, trigger, now, **_):
        assert trigger == "lead"
        asked.append(now)
        # What `on_lead` records first: the window it was asked for.
        driver._lead_window_asked = now + LEAD

    monkeypatch.setattr(app, "_decide", decide)
    app._live_context = _context(app)
    app._schedule_lead(driver, OPEN)

    for index in range(1, CANDLES + 1):
        opens_at = OPEN + CANDLE * index - LEAD
        assert app._scheduler.timer_at(("lead", "leading")) == opens_at
        clock.set(opens_at - timedelta(milliseconds=10))
        assert await app._scheduler.run_due() == 0
        clock.set(opens_at)
        assert await app._scheduler.run_due() == 1
        # The same moment again runs nothing: the window has been asked.
        assert await app._scheduler.run_due() == 0

    assert asked == [OPEN + CANDLE * index - LEAD for index in range(1, CANDLES + 1)]


async def test_only_the_leading_strategy_is_asked_at_the_opening(
    tmp_path, demo_credentials, monkeypatch
):
    """A strategy without a lead is not woken for another's window."""

    leading = _driver(LEAD, "leading")
    steady = _driver(timedelta(0), "steady")
    clock = FixedClock(OPEN)
    app = _app(tmp_path, clock, leading, steady)
    app._live_context = _context(app)
    asked: list[tuple[str, str]] = []

    async def decide(strategies, trigger, now, **_):
        asked.extend((strategy.strategy_id, trigger) for strategy in strategies)
        for strategy in strategies:
            strategy._lead_window_asked = now + LEAD

    monkeypatch.setattr(app, "_decide", decide)
    for strategy in (leading, steady):
        app._schedule_lead(strategy, OPEN)

    assert app._scheduler.timer_at(("lead", "steady")) is None
    clock.set(OPEN + CANDLE - LEAD)
    await app._scheduler.run_due()

    assert asked == [("leading", "lead")]


async def test_the_close_is_decided_a_moment_after_the_boundary_for_every_strategy(
    tmp_path, demo_credentials, monkeypatch
):
    """Both strategies' candles close together, so they are asked together, once."""

    first = _driver(timedelta(0), "first")
    second = _driver(LEAD, "second")
    clock = FixedClock(OPEN + timedelta(seconds=1))
    app = _app(tmp_path, clock, first, second)
    app._live_context = _context(app)
    rounds: list[tuple[tuple[str, ...], str, datetime]] = []

    async def decide(strategies, trigger, now, **_):
        rounds.append((tuple(s.strategy_id for s in strategies), trigger, now))

    monkeypatch.setattr(app, "_decide", decide)
    for strategy in (first, second):
        app._schedule_candle(strategy, clock.now())

    due = OPEN + CANDLE + CANDLE_CLOSE_GRACE
    assert app._scheduler.timer_at(("candle", "first")) == due
    assert app._scheduler.timer_at(("candle", "second")) == due
    clock.set(due - timedelta(milliseconds=1))
    assert await app._scheduler.run_due() == 0
    clock.set(due)
    assert await app._scheduler.run_due() == 1

    assert rounds == [(("first", "second"), "candle", due)]
    # And the next close is set, for both, before anything else happens.
    assert app._scheduler.timer_at(("candle", "first")) == due + CANDLE
    assert app._scheduler.timer_at(("candle", "second")) == due + CANDLE


async def test_a_protective_task_runs_before_a_decision_due_at_the_same_moment(
    tmp_path, demo_credentials, monkeypatch
):
    """Two things due: what takes risk off goes first, whatever order they were set in."""

    driver = _driver(timedelta(0))
    clock = FixedClock(OPEN)
    app = _app(tmp_path, clock, driver)
    app._live_context = _context(app)
    order: list[str] = []

    async def decide(*args, **kwargs):
        order.append("decision")

    async def protect(now, payloads):
        order.append("protect")

    monkeypatch.setattr(app, "_decide", decide)
    app._schedule_candle(driver, OPEN - CANDLE)
    app._scheduler.at(("protect",), OPEN, protect, priority=Priority.PROTECT, label="protect")
    clock.set(OPEN + CANDLE)

    await app._scheduler.run_due()

    assert order == ["protect", "decision"]


def _context(app: LiveApplication):
    from types import SimpleNamespace

    from ohlryn.application.live.handler import LiveContext

    return LiveContext(
        now=app._clock.now(),
        market=SimpleNamespace(),  # type: ignore[arg-type]
        order_book=SimpleNamespace(get=lambda _id: None),  # type: ignore[arg-type]
        orders_enabled=True,
        store=SimpleNamespace(),  # type: ignore[arg-type]
        ledger=SimpleNamespace(positions_of=lambda _sid: ()),  # type: ignore[arg-type]
    )
