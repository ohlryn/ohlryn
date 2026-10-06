"""Routine venue reads wait out a lead window rather than the decision waiting on them.

A tick audits the account and polls resting orders before it asks any strategy
anything, so a routine read that comes due inside a lead window is a round trip
the early decision sits behind. Only the routine is held: a reason to look now
-- a failed audit, a replaced socket, an order still owed its confirmation --
is never held, and the reads held for one window run on the tick after its
close.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _live_driver_fixtures import (
    PAIR,
    CrossoverStrategy,
    FixedClock,
    MemoryEventSink,
    MemoryRepository,
    ReplayVenue,
    candles,
)
from test_live_runner import _enabled_config

from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements
from ohlryn.application.live.composition import compose_live_run
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.runner import AccountObservation, LiveApplication
from ohlryn.live import (
    ExecutionOrderRole,
    ExecutionStatus,
    LiveExecutionCoordinator,
    OrderIntent,
    OrderSide,
)
from ohlryn.models.trade import OrderType

CANDLE = timedelta(minutes=15)
LEAD = timedelta(seconds=5)
CLOSE = datetime(2026, 10, 6, 11, 45, tzinfo=UTC)
IN_WINDOW = CLOSE - LEAD + timedelta(seconds=0.05)
AFTER_CLOSE = CLOSE + timedelta(seconds=0.05)
BEFORE_WINDOW = CLOSE - timedelta(seconds=30)


def _driver(lead: timedelta = LEAD) -> LiveStrategyDriver:
    return LiveStrategyDriver(
        strategy_id="leading",
        strategy_type=CrossoverStrategy,
        params={},
        instrument_ids=(PAIR,),
        requirements=StrategyDataRequirements(primary_timeframe="15m", required_history_bars=10),
        capital_weight=1.0,
        entry_lead_seconds=lead.total_seconds(),
    )


def _app(tmp_path, *strategies) -> LiveApplication:
    composition = compose_live_run(
        load_live_run_config(_enabled_config(tmp_path, audit_interval=60))
    )
    return LiveApplication(replace(composition, strategies=strategies), clock=FixedClock(CLOSE))


def _healthy(app: LiveApplication, *, audited_ago: float = 61.0) -> SimpleNamespace:
    """A run whose stream is up on the socket the last audit covered, and that audit old."""

    import time

    manager = SimpleNamespace(connection_epoch=1, connected=True)
    app._order_binding = SimpleNamespace(manager=manager)
    app._account_audited_stream_epoch = 1
    app._account_audited_at = time.monotonic() - audited_ago
    app._orders_audited_at = time.monotonic() - audited_ago
    return manager


def _observed(monkeypatch, app: LiveApplication) -> AsyncMock:
    observe = AsyncMock()
    monkeypatch.setattr(app, "_observe_account", observe)
    # What a replaced socket asks for first; its own checks cover it.
    monkeypatch.setattr(app, "_reconcile_stream_gap", AsyncMock())
    return observe


async def _audit(app: LiveApplication, *, hold: bool) -> AccountObservation:
    context = SimpleNamespace(ledger=object())
    return await app._observe_account_if_due(  # type: ignore[arg-type]
        object(), object(), context, hold=hold
    )


# -- the account audit --------------------------------------------------------


async def test_an_audit_due_by_its_interval_alone_waits_out_the_window(
    tmp_path, demo_credentials, monkeypatch
):
    app = _app(tmp_path)
    _healthy(app)
    observe = _observed(monkeypatch, app)

    held = await _audit(app, hold=True)
    observe.assert_not_awaited()
    ran = await _audit(app, hold=False)

    # The last reading succeeded; it stands until the decision is in.
    assert held is AccountObservation.NOT_DUE
    assert ran is AccountObservation.FRESH
    observe.assert_awaited_once()


def _never_audited(app, manager):
    app._account_audited_at = None


def _reconnected(app, manager):
    manager.connection_epoch = 2


def _book_read_requested(app, manager):
    app._request_order_audit()


def _stream_down(app, manager):
    manager.connected = False


def _last_audit_failed(app, manager):
    app._account_observation_failure_streak = 1


def _last_audit_refused(app, manager):
    app._account_observation_stand_downs = 1


def _stand_down_just_ended(app, manager):
    app._account_observation_stand_down_until = 0.0


@pytest.mark.parametrize(
    "reason",
    [
        _never_audited,
        _reconnected,
        _book_read_requested,
        _stream_down,
        _last_audit_failed,
        _last_audit_refused,
        _stand_down_just_ended,
    ],
)
async def test_a_reason_to_look_now_is_not_held_for_a_window(
    tmp_path, demo_credentials, monkeypatch, reason
):
    app = _app(tmp_path)
    manager = _healthy(app)
    reason(app, manager)
    observe = _observed(monkeypatch, app)

    await _audit(app, hold=True)

    observe.assert_awaited_once()


# -- which ticks hold ---------------------------------------------------------


def test_only_ticks_inside_a_lead_window_hold_and_the_close_releases_them(
    tmp_path, demo_credentials
):
    app = _app(tmp_path, _driver())

    assert app._holds_routine_reads(BEFORE_WINDOW) is False
    assert app._holds_routine_reads(IN_WINDOW) is True
    assert app._holds_routine_reads(CLOSE - timedelta(seconds=1)) is True
    assert app._holds_routine_reads(AFTER_CLOSE) is False


def test_a_window_straight_after_a_held_one_does_not_hold(tmp_path, demo_credentials):
    """Back-to-back windows must not keep the reads away for good."""

    nearly_whole = CANDLE - timedelta(seconds=1)
    app = _app(tmp_path, _driver(nearly_whole))
    first = CLOSE - timedelta(seconds=10)
    second = CLOSE + timedelta(seconds=10)
    third = CLOSE + CANDLE + timedelta(seconds=10)

    assert app._holds_routine_reads(first) is True
    assert app._holds_routine_reads(second) is False
    assert app._holds_routine_reads(second + timedelta(seconds=5)) is False
    assert app._holds_routine_reads(third) is True


# -- through the tick ---------------------------------------------------------


class _Coordinator:
    def __init__(self) -> None:
        self.holds: list[bool] = []

    def poll_resting_every(self, interval) -> None:
        return None

    async def tick(self, now: datetime, *, hold_resting_polls: bool = False):
        self.holds.append(hold_resting_polls)
        return ()


async def test_the_tick_holds_both_reads_in_the_window_and_runs_them_after_the_close(
    tmp_path, demo_credentials, monkeypatch
):
    driver = _driver()
    monkeypatch.setattr(driver, "on_tick", AsyncMock(return_value=()))
    app = _app(tmp_path, driver)
    for name in ("_converge_safety", "_refresh_risk", "_converge_risk"):
        monkeypatch.setattr(app, name, AsyncMock())
    manager = _healthy(app)
    observe = _observed(monkeypatch, app)
    coordinator = _Coordinator()
    context = SimpleNamespace(
        market=object(), order_book=object(), orders_enabled=True, store=object(), ledger=object()
    )

    await app._tick(coordinator, object(), context, IN_WINDOW)  # type: ignore[arg-type]
    observe.assert_not_awaited()
    await app._tick(coordinator, object(), context, AFTER_CLOSE)  # type: ignore[arg-type]
    observe.assert_awaited_once()

    # The resting poll is held only while the stream is reporting fills.
    manager.connected = False
    app._read_window = None
    await app._tick(coordinator, object(), context, IN_WINDOW + CANDLE)  # type: ignore[arg-type]

    assert coordinator.holds == [True, False, False]
    driver.on_tick.assert_awaited()


# -- the resting-order poll ---------------------------------------------------


class _CountingVenue(ReplayVenue):
    def __init__(self) -> None:
        super().__init__(candles(), defer_fills=True)
        self.lookups = 0

    async def get_order(self, symbol, order_id=None, client_order_id=None):
        self.lookups += 1
        return await super().get_order(symbol, order_id, client_order_id)


async def test_only_a_resting_orders_routine_poll_is_held():
    """A stop the venue acknowledged and has been polled since waits; its first look does not."""

    venue = _CountingVenue()
    clock = FixedClock(CLOSE - timedelta(minutes=30))
    coordinator = LiveExecutionCoordinator(
        venue, MemoryRepository(), MemoryEventSink(), clock=clock
    )
    coordinator.poll_resting_every(timedelta(minutes=5))
    await coordinator.submit(
        OrderIntent(
            client_order_id="stop-1",
            symbol=PAIR,
            side=OrderSide.SELL,
            order_type=OrderType.STOP_MARKET,
            amount=1.0,
            price=90.0,
            role=ExecutionOrderRole.PROTECTIVE,
            rests=True,
        )
    )

    async def tick_at(moment: datetime, *, hold: bool) -> int:
        clock.set(moment)
        before = venue.lookups
        await coordinator.tick(moment, hold_resting_polls=hold)
        return venue.lookups - before

    # The confirmation a fresh submission is owed is never held.
    assert await tick_at(clock.now() + timedelta(minutes=1), hold=True) == 1
    # Polled once, it is now only routine: held while asked to, then asked.
    routine = clock.now() + timedelta(minutes=6)
    assert await tick_at(routine, hold=True) == 0
    assert await tick_at(routine + timedelta(seconds=5), hold=False) == 1

    # A cancel still owed its confirmation is never held either.
    await coordinator.cancel("stop-1")
    assert coordinator.get_order("stop-1").status is ExecutionStatus.CANCEL_PENDING
    assert await tick_at(clock.now() + timedelta(minutes=1), hold=True) == 1


async def test_a_recovery_look_after_the_venue_lost_the_order_is_not_held():
    """Routine once does not make it routine for good.

    The venue answering "no such order" moves the deadline to a recovery look on
    the cancel-confirmation interval. The order is still open to this run and
    was polled routinely before, but that look is not routine.
    """

    venue = _CountingVenue()
    clock = FixedClock(CLOSE - timedelta(minutes=30))
    coordinator = LiveExecutionCoordinator(
        venue, MemoryRepository(), MemoryEventSink(), clock=clock
    )
    coordinator.poll_resting_every(timedelta(minutes=5))
    await coordinator.submit(
        OrderIntent(
            client_order_id="stop-1",
            symbol=PAIR,
            side=OrderSide.SELL,
            order_type=OrderType.STOP_MARKET,
            amount=1.0,
            price=90.0,
            role=ExecutionOrderRole.PROTECTIVE,
            rests=True,
        )
    )

    async def tick_at(moment: datetime, *, hold: bool) -> int:
        clock.set(moment)
        before = venue.lookups
        await coordinator.tick(moment, hold_resting_polls=hold)
        return venue.lookups - before

    assert await tick_at(clock.now() + timedelta(minutes=1), hold=False) == 1
    lost = clock.now() + timedelta(minutes=6)
    del venue.orders["stop-1"]
    assert await tick_at(lost, hold=False) == 1
    assert coordinator.get_order("stop-1").status is ExecutionStatus.PENDING

    assert await tick_at(lost + timedelta(minutes=1), hold=True) == 1
