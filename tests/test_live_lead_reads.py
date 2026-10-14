"""Routine venue reads wait out a lead window rather than the decision waiting on them.

The account audit is a timer, and a resting-order poll is the coordinator's.
A routine one that comes due inside a lead window is a round trip the early
decision would sit behind, so it is moved to just after the close. Only the
routine is held: a reason to look now -- a failed audit, a replaced socket, a
book read the stream asked for -- is never held.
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
from ohlryn.application.live.driver import CANDLE_CLOSE_GRACE
from ohlryn.application.live.runner import LiveApplication
from ohlryn.application.live.schedule import Priority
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


def _app(tmp_path, *strategies, at: datetime = CLOSE) -> LiveApplication:
    composition = compose_live_run(
        load_live_run_config(_enabled_config(tmp_path, audit_interval=60))
    )
    app = LiveApplication(replace(composition, strategies=strategies), clock=FixedClock(at))
    app._coordinator = SimpleNamespace(orders=lambda: ())  # type: ignore[assignment]
    app._safety = object()  # type: ignore[assignment]
    app._live_context = SimpleNamespace(ledger=object())  # type: ignore[assignment]
    return app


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
    monkeypatch.setattr(app, "_reconcile_stream_gap", AsyncMock())
    return observe


async def _audit_timer(app: LiveApplication, now: datetime) -> None:
    app._clock.set(now)  # type: ignore[attr-defined]
    await app._run_audit(now, ())


# -- the account audit --------------------------------------------------------


async def test_an_audit_due_by_its_interval_alone_waits_out_the_window(
    tmp_path, demo_credentials, monkeypatch
):
    app = _app(tmp_path, _driver())
    _healthy(app)
    observe = _observed(monkeypatch, app)

    await _audit_timer(app, IN_WINDOW)

    observe.assert_not_awaited()
    # Moved to just after the close, not dropped.
    assert app._scheduler.timer_at(("audit",)) == CLOSE + CANDLE_CLOSE_GRACE

    await _audit_timer(app, AFTER_CLOSE + CANDLE_CLOSE_GRACE)

    observe.assert_awaited_once()
    assert app._scheduler.timer_at(("audit",)) == (
        AFTER_CLOSE + CANDLE_CLOSE_GRACE + timedelta(seconds=60)
    )


def _never_audited(app, manager):
    app._account_audited_at = None


def _book_read_requested(app, manager):
    app._order_audit_requested = True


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
        _book_read_requested,
        _last_audit_failed,
        _last_audit_refused,
        _stand_down_just_ended,
    ],
)
async def test_a_reason_to_look_now_is_not_held_for_a_window(
    tmp_path, demo_credentials, monkeypatch, reason
):
    app = _app(tmp_path, _driver())
    manager = _healthy(app)
    reason(app, manager)
    observe = _observed(monkeypatch, app)

    await _audit_timer(app, IN_WINDOW)

    observe.assert_awaited_once()


async def test_a_book_read_the_stream_asked_for_is_brought_forward(
    tmp_path, demo_credentials, monkeypatch
):
    """An order this run did not place moved: the audit is now, not in a minute."""

    app = _app(tmp_path, _driver(), at=BEFORE_WINDOW)
    _healthy(app)
    app._scheduler.at(
        ("audit",),
        BEFORE_WINDOW + timedelta(seconds=50),
        app._run_audit,
        priority=Priority.MAINTENANCE,
        label="account audit",
    )

    app._request_order_audit()

    assert app._scheduler.timer_at(("audit",)) == BEFORE_WINDOW


# -- which moments hold ---------------------------------------------------------


def test_only_moments_inside_a_lead_window_hold_and_the_close_releases_them(
    tmp_path, demo_credentials
):
    app = _app(tmp_path, _driver())

    assert app._lead_window_open(BEFORE_WINDOW) is False
    assert app._lead_window_open(IN_WINDOW) is True
    assert app._lead_window_open(CLOSE - timedelta(seconds=1)) is True
    assert app._lead_window_open(AFTER_CLOSE) is False


# -- the resting-order poll ------------------------------------------------------


class _Coordinator:
    def __init__(self) -> None:
        self.holds: list[bool] = []

    def poll_resting_every(self, interval) -> None:
        return None

    async def tick(self, now: datetime, *, hold_resting_polls: bool = False, **_keywords):
        self.holds.append(hold_resting_polls)
        return ()

    def next_due_at(self, now: datetime):
        return None


async def test_the_coordinator_holds_routine_polls_in_the_window_while_the_stream_is_healthy(
    tmp_path, demo_credentials, monkeypatch
):
    app = _app(tmp_path, _driver())
    manager = _healthy(app)
    coordinator = _Coordinator()
    app._coordinator = coordinator  # type: ignore[assignment]
    monkeypatch.setattr(app, "_resume_operator_commands", AsyncMock())

    await app._run_coordinator(IN_WINDOW, ())
    await app._run_coordinator(AFTER_CLOSE, ())
    # The resting poll is held only while the stream is reporting fills.
    manager.connected = False
    await app._run_coordinator(IN_WINDOW + CANDLE, ())

    assert coordinator.holds == [True, False, False]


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


async def test_the_coordinator_is_asked_again_exactly_when_an_order_is_due():
    """The coordinator names its next moment, and the run sets a timer for it, not a period."""

    venue = _CountingVenue()
    clock = FixedClock(CLOSE - timedelta(minutes=30))
    coordinator = LiveExecutionCoordinator(
        venue, MemoryRepository(), MemoryEventSink(), clock=clock
    )
    assert coordinator.next_due_at(clock.now()) is None

    await coordinator.submit(
        OrderIntent(
            client_order_id="entry-1",
            symbol=PAIR,
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=1.0,
            price=90.0,
            timeout=timedelta(seconds=30),
        )
    )

    assert coordinator.next_due_at(clock.now()) == clock.now() + timedelta(seconds=30)


async def test_an_undelivered_fill_is_retried_at_a_fixed_moment_not_relative_to_every_ask():
    """Seen in review: asked often, a retry of now+5s on every ask never came."""

    class _Refusing(MemoryEventSink):
        failures = 0

        async def emit(self, event):
            if event.kind.value == "fill_applied" and self.failures < 3:
                self.failures += 1
                raise RuntimeError("the sink is away")
            await super().emit(event)

    venue = ReplayVenue(candles(), defer_fills=False)
    clock = FixedClock(CLOSE - timedelta(minutes=30))
    coordinator = LiveExecutionCoordinator(venue, MemoryRepository(), _Refusing(), clock=clock)
    await coordinator.submit(
        OrderIntent(
            client_order_id="entry-1",
            symbol=PAIR,
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            amount=1.0,
        )
    )
    assert coordinator.has_pending_fill_projection("entry-1")
    failed_at = clock.now()
    due = coordinator.next_due_at(failed_at)
    assert due == failed_at + timedelta(seconds=5)
    clock.set(failed_at + timedelta(seconds=3))
    assert coordinator.next_due_at(clock.now()) == due, "asked later, the moment is the same"
