"""The run without a tick: each moment reaches the real driver and the coordinator.

These drive the real driver, coordinator and ledger through the runner's own
tasks -- the price watch, an order settling, the sweep, the safety latch --
rather than through a strategy double, so a moment that stops reaching the
driver is caught here and not on a venue.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _live_driver_fixtures import PAIR
from test_live_protection_runner import STOP, _EnteringWithBracket, _EnteringWithStop, _Run

from ohlryn.application.live.control_runner import ControlRejection
from ohlryn.application.live.runner import COORDINATOR_FLOOR
from ohlryn.application.live.schedule import Priority
from ohlryn.live import MarkPrice, OrderSide, OrderStatus
from ohlryn.live.exchange.stream import BaseStreamManager
from ohlryn.live.models import StreamType
from ohlryn.models.trade import OrderType, TakeProfitRequest

pytestmark = pytest.mark.usefixtures("demo_credentials")


class _Notifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def notify(self, level: str, message: str) -> None:
        self.sent.append((level, message))


def _price(run: _Run, price: float) -> MarkPrice:
    run.venue.price_override = price
    return MarkPrice(
        symbol=run.venue.clean_symbol(PAIR),
        price=price,
        index_price=price,
        funding_rate=0.0,
        next_funding_time=0,
        timestamp=int(run.now.timestamp() * 1000),
    )


def _ran(run: _Run, label: str) -> int:
    return run.app._scheduler.stats()["by_label"].get(label, {}).get("ran", 0)


# -- the price watch ------------------------------------------------------------


async def test_a_pushed_price_closes_a_local_stop_through_the_queue(tmp_path, monkeypatch):
    """A local stop is held against the price the venue pushed, and closes at market."""

    run = _Run(tmp_path, monkeypatch, defer_fills=False, placement="local")
    await run.driver.start(run.context())
    await run.tick()
    held = run.ledger.position(PAIR, run.driver.strategy_id)
    assert held is not None and held.stop_loss == STOP
    assert run.stops() == []
    stop_callbacks = len(_EnteringWithStop.__dict__)  # untouched below

    run.app._prices_moved(_price(run, STOP + 5))
    await run.app._scheduler.run_due(run.now)
    assert _ran(run, "price watch") == 1
    assert run.ledger.position(PAIR, run.driver.strategy_id) is not None

    # The spacing has passed: the next pushed price is looked at.
    run.now += timedelta(seconds=1)
    run.clock.set(run.now)
    run.app._prices_moved(_price(run, STOP - 1))
    await run.app._scheduler.run_due(run.now)
    assert _ran(run, "price watch") == 2

    closes = [
        order
        for order in run.venue.orders.values()
        if order.type is OrderType.MARKET and order.side is OrderSide.SELL
    ]
    assert len(closes) == 1
    assert closes[0].status is OrderStatus.FILLED
    assert run.ledger.position(PAIR, run.driver.strategy_id) is None
    assert stop_callbacks == len(_EnteringWithStop.__dict__)


async def test_a_busy_price_stream_posts_one_watch_at_a_time(tmp_path, monkeypatch):
    run = _Run(tmp_path, monkeypatch, defer_fills=False, placement="local")
    await run.driver.start(run.context())
    await run.tick()

    for _ in range(5):
        run.app._prices_moved(_price(run, STOP + 5))

    assert run.app._scheduler.timer_at(("prices",)) is not None
    await run.app._scheduler.run_due(run.now)
    assert _ran(run, "price watch") == 1
    # The next look is no sooner than the spacing allows.
    run.app._prices_moved(_price(run, STOP + 5))
    assert run.app._scheduler.timer_at(("prices",)) > run.now


# -- an order settling ----------------------------------------------------------


async def test_a_stop_fill_withdraws_the_resting_target_the_moment_it_settles(
    tmp_path, monkeypatch
):
    from ohlryn.live.trace import TraceStage, trace_run

    run = _Run(
        tmp_path,
        monkeypatch,
        defer_fills=True,
        placement="venue",
        target_placement="venue",
        strategy_type=_EnteringWithBracket,
    )
    await run.driver.start(run.context())
    await run.tick()
    (entry,) = run.venue.orders.values()
    records = []
    with trace_run(records.append):
        await run.fill(entry)
    # The fill's projection posted the protection; the queue runs it.
    assert run.app._scheduler.has_events
    with trace_run(records.append):
        await run.app._scheduler.run_due(run.now)
    assert _ran(run, "protection after fill") == 1
    (stop,) = run.stops()
    (target,) = run.targets()
    assert target.status is OrderStatus.PENDING

    (projection,) = [row for row in records if row["stage"] == TraceStage.POSITION_FILL]
    (protection,) = [row for row in records if row["stage"] == TraceStage.POSITION_PROTECTION]
    assert (
        projection["attributes"]["ohlryn.position.key"]
        == protection["attributes"]["ohlryn.position.key"]
    )
    protector_calls = [row for row in records if row["stage"] == TraceStage.ORDER_CONNECTOR]
    assert len(protector_calls) == 2
    assert all(row["parent_span_id"] == protection["span_id"] for row in protector_calls)

    await run.fill(stop)
    settled = run.coordinator.get_order(stop.client_order_id)
    assert settled is not None and settled.status.is_terminal
    await run.app._after_order_change(PAIR, settled)

    assert run.ledger.position(PAIR, run.driver.strategy_id) is None
    assert run.venue.orders[target.client_order_id].status is OrderStatus.CANCELED


async def test_a_settlement_pulls_a_cut_short_close_forward_but_never_puts_one_off(
    tmp_path, monkeypatch
):
    """A close the driver wants again now comes forward; one standing sooner stays."""

    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.driver.start(run.context())
    await run.tick()
    key = ("candle", run.driver.strategy_id)

    monkeypatch.setattr(run.driver, "next_decision_at", lambda context, now: now)
    run.app._pull_candle_forward(run.driver, run.now)
    assert run.app._scheduler.timer_at(key) == run.now + COORDINATOR_FLOOR

    # A settlement that runs while a close is already due must not put it off.
    monkeypatch.setattr(
        run.driver, "next_decision_at", lambda context, now: now + timedelta(hours=1)
    )
    run.app._pull_candle_forward(run.driver, run.now)
    assert run.app._scheduler.timer_at(key) == run.now + COORDINATOR_FLOOR


async def test_account_audit_failures_only_alert_while_the_order_stream_is_healthy(
    tmp_path, monkeypatch
):
    """The audit is observation only while the stream is what the run learns from.

    A run that cannot audit its account has lost nothing it acts on while the
    stream pushes its fills: the threshold is said, not acted on. With the
    stream down the audit is the run's eyes, and the threshold trips the latch
    as it always did.
    """

    from unittest.mock import AsyncMock

    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    config = run.app._composition.config
    run.app._composition = replace(
        run.app._composition,
        config=replace(
            config, runtime=replace(config.runtime, account_observation_failure_threshold=2)
        ),
    )
    tripped = AsyncMock()
    alerted = AsyncMock()
    monkeypatch.setattr(run.app, "_trip_safety", tripped)
    monkeypatch.setattr(run.app, "_alert", alerted)

    monkeypatch.setattr(run.app, "_order_stream_healthy", lambda: True)
    for _ in range(3):
        await run.app._count_account_observation_failure(run.safety)
    tripped.assert_not_awaited()
    # Said once, not on every failure past the threshold.
    alerted.assert_awaited_once()
    assert "stream is healthy" in alerted.await_args.args[0]

    # The streak is past the threshold already; the stream going down is
    # what trips the latch -- the next failure, not one that happens to land
    # exactly on the threshold again.
    monkeypatch.setattr(run.app, "_order_stream_healthy", lambda: False)
    await run.app._count_account_observation_failure(run.safety)
    tripped.assert_awaited_once()
    await run.app._count_account_observation_failure(run.safety)
    tripped.assert_awaited_once()


async def test_an_order_settling_reads_the_drivers_next_decision(tmp_path, monkeypatch):
    """The settlement path is where a cut-short close is brought back."""

    run = _Run(
        tmp_path,
        monkeypatch,
        defer_fills=True,
        placement="venue",
        target_placement="venue",
        strategy_type=_EnteringWithBracket,
    )
    await run.driver.start(run.context())
    await run.tick()
    (entry,) = run.venue.orders.values()
    await run.fill(entry)
    await run.app._scheduler.run_due(run.now)
    (stop,) = run.stops()
    pulled: list = []
    monkeypatch.setattr(
        run.app, "_pull_candle_forward", lambda strategy, now: pulled.append(strategy.strategy_id)
    )

    await run.fill(stop)
    settled = run.coordinator.get_order(stop.client_order_id)
    assert settled is not None and settled.status.is_terminal
    await run.app._after_order_change(PAIR, settled)

    assert pulled == [run.driver.strategy_id]


async def test_a_stop_the_venue_refuses_reaches_the_driver_and_is_not_asked_again_on_every_price(
    tmp_path, monkeypatch
):
    """Seen on a paper run: a refused venue stop was submitted again on every price.

    The refusal recorded at submission is an order outcome like any other, so
    it reaches `on_order_settled`; the driver then waits before asking the
    venue again and holds the level against the price itself meanwhile.
    """

    from ohlryn.live import DefinitiveOrderRejection

    run = _Run(tmp_path, monkeypatch, defer_fills=False, placement="venue")
    original = run.venue.create_order
    stops: list[str] = []

    async def refusing(symbol, side, order_type, amount, *args, **kwargs):
        if order_type.upper() == "STOP_MARKET":
            stops.append(order_type)
            raise DefinitiveOrderRejection("venue", "E2E", "no stops today")
        return await original(symbol, side, order_type, amount, *args, **kwargs)

    monkeypatch.setattr(run.venue, "create_order", refusing)
    await run.driver.start(run.context())
    await run.tick()
    # The entry filled at once; its protection is posted and refused.
    await run.app._scheduler.run_due(run.now)
    assert stops == ["STOP_MARKET"]
    assert (PAIR, "vsl") in run.driver._protective_refusals

    for _ in range(3):
        run.now += timedelta(seconds=1)
        run.clock.set(run.now)
        run.app._prices_moved(_price(run, STOP + 5))
        await run.app._scheduler.run_due(run.now)
    assert stops == ["STOP_MARKET"], "not asked again on the next prices"

    # The level is still held by the engine: reached, the position is closed at market.
    run.now += timedelta(seconds=1)
    run.clock.set(run.now)
    run.app._prices_moved(_price(run, STOP - 1))
    await run.app._scheduler.run_due(run.now)
    assert run.ledger.position(PAIR, run.driver.strategy_id) is None


async def test_failed_fill_protection_retries_before_the_next_candle_even_when_paused(
    tmp_path, monkeypatch
):
    run = _Run(tmp_path, monkeypatch, defer_fills=False, placement="venue")
    original = _EnteringWithStop.custom_stop_loss
    attempts = 0

    async def failing_stop(self, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise TimeoutError("temporary stop callback failure")
        return await original(self, **kwargs)

    monkeypatch.setattr(_EnteringWithStop, "custom_stop_loss", failing_stop)
    await run.driver.start(run.context())
    await run.tick()
    await run.app._scheduler.run_due(run.now)
    assert run.stops() == []
    assert attempts == 1, "a failed callback must not spin in the queue"
    run.venue._defer_fills = True  # The replacement stop rests instead of firing at submission.
    monkeypatch.setattr(run.app, "_read_paused", lambda: True)

    for expected_attempts in (2, 3):
        run.now += timedelta(seconds=1)
        run.clock.set(run.now)
        run.venue.now = run.now
        await run.app._scheduler.run_due(run.now)
        assert attempts == expected_attempts
    assert len(run.stops()) == 1
    assert run.ledger.position(PAIR, run.driver.strategy_id).stop_loss == STOP


class _SteppedPartialTarget(_EnteringWithStop):
    async def custom_take_profit(self, current_time, trade, current_rate, side, context):
        return TakeProfitRequest(
            price=trade.entry_price * (1.2 if trade.nr_of_successful_exits == 0 else 2.0),
            percent=0.5,
        )


async def test_unfilled_stop_cancellation_does_not_run_fill_callbacks(tmp_path, monkeypatch):
    run = _Run(tmp_path, monkeypatch, defer_fills=True)
    await run.driver.start(run.context())
    await run.tick()
    (entry,) = run.venue.orders.values()
    await run.fill(entry)
    await run.app._scheduler.run_due(run.now)
    (stop,) = run.stops()
    protected = AsyncMock(wraps=run.driver.protect_position)
    monkeypatch.setattr(run.driver, "protect_position", protected)

    await run.coordinator.cancel(stop.client_order_id)
    await run.coordinator.on_exchange_update(run.venue.orders[stop.client_order_id])
    assert run.coordinator.get_order(stop.client_order_id).status.is_terminal
    await run.app._scheduler.run_due(run.now)
    protected.assert_not_awaited()


@pytest.mark.parametrize("target_placement", ["local", "venue"])
@pytest.mark.parametrize("fail_refresh", [False, True])
async def test_partial_target_fill_refreshes_the_next_target_before_another_price_watch(
    tmp_path, monkeypatch, target_placement, fail_refresh
):
    run = _Run(
        tmp_path,
        monkeypatch,
        defer_fills=True,
        placement="local",
        target_placement=target_placement,
        strategy_type=_SteppedPartialTarget,
    )
    await run.driver.start(run.context())
    await run.tick()
    (entry,) = run.venue.orders.values()
    await run.fill(entry)
    await run.app._scheduler.run_due(run.now)
    held = run.ledger.position(PAIR, run.driver.strategy_id)
    whole, entry_price = held.current_amount, held.entry_price
    original = _SteppedPartialTarget.custom_take_profit
    failed = False

    async def refresh(self, **kwargs):
        nonlocal failed
        if fail_refresh and kwargs["trade"].nr_of_successful_exits and not failed:
            failed = True
            raise TimeoutError("temporary target refresh failure")
        return await original(self, **kwargs)

    monkeypatch.setattr(_SteppedPartialTarget, "custom_take_profit", refresh)

    if target_placement == "local":
        run.app._prices_moved(_price(run, entry_price * 1.3))
        await run.app._scheduler.run_due(run.now)
        (target,) = [o for o in run.venue.orders.values() if o.side is OrderSide.SELL]
    else:
        (target,) = run.targets()
    await run.fill(target)
    settled = run.coordinator.get_order(target.client_order_id)
    await run.app._after_order_change(PAIR, settled)
    # A price timer already due has precedence over the queued fill task.
    # It must not take the old target again before the callback moves it.
    run.now += timedelta(seconds=1)
    run.clock.set(run.now)
    run.app._prices_moved(_price(run, entry_price * 1.3))
    await run.app._scheduler.run_due(run.now)
    if fail_refresh:
        assert failed
        assert held.take_profit_request.price == pytest.approx(entry_price * 1.2)
        # The old level stays in storage, but cannot be used while its fill
        # callback is outstanding, including by a price watch before the retry.
        run.now += timedelta(milliseconds=500)
        run.clock.set(run.now)
        run.app._prices_moved(_price(run, entry_price * 1.3))
        await run.app._scheduler.run_due(run.now)
        assert len([o for o in run.venue.orders.values() if o.side is OrderSide.SELL]) == 1
        run.now += timedelta(milliseconds=500)
        run.clock.set(run.now)
        await run.app._scheduler.run_due(run.now)

    assert held.current_amount == pytest.approx(whole / 2)
    assert held.take_profit_request.price == pytest.approx(entry_price * 2.0)
    if target_placement == "local":
        assert len([o for o in run.venue.orders.values() if o.side is OrderSide.SELL]) == 1
    else:
        assert [o.price for o in run.targets()][-1] == pytest.approx(entry_price * 2.0)


class _EnteringThenTrimming(_EnteringWithStop):
    """Enters, then asks to trim the position to half until it is there."""

    position_adjustment_enable = True

    async def adjust_trade_position(
        self,
        current_time,
        trade,
        current_rate,
        current_profit,
        min_stake=None,
        max_stake=None,
        **kw,
    ):
        target = trade.amount * 0.5
        excess = trade.current_amount - target
        if excess <= trade.amount * 0.02:
            return None
        return -abs(excess * current_rate)


async def test_a_trim_the_venue_filled_in_part_is_asked_for_again_on_its_result(
    tmp_path, monkeypatch
):
    """Seen on a paper run: a decrease filled in part waited for the next close to be asked again.

    The result of a decrease -- refused, or filled in part -- reaches the
    strategy when it is known, and the remainder is asked for then.
    """

    run = _Run(
        tmp_path,
        monkeypatch,
        defer_fills=False,
        placement="local",
        strategy_type=_EnteringThenTrimming,
    )
    original = run.venue.create_order
    sells: list[float] = []

    async def partial(symbol, side, order_type, amount, *args, **kwargs):
        if side.upper() == "SELL" and order_type.upper() == "MARKET":
            sells.append(amount)
            if len(sells) == 1:
                # Half of what was asked, and the venue is done with it.
                half = amount / 2
                order = await original(symbol, side, order_type, half, *args, **kwargs)
                done = replace(order, orig_qty=amount, status=OrderStatus.EXPIRED)
                run.venue.orders[order.client_order_id] = done
                return done
        return await original(symbol, side, order_type, amount, *args, **kwargs)

    monkeypatch.setattr(run.venue, "create_order", partial)
    await run.driver.start(run.context())
    await run.tick()
    assert run.ledger.position(PAIR, run.driver.strategy_id) is not None
    whole = max(o.orig_qty for o in run.venue.orders.values() if o.side is OrderSide.BUY)

    # The fill's own turn: protection, then the entry candle's management asks
    # the trim; its result comes back through the queue, a moment later when
    # the fill was still being projected.
    await run.app._scheduler.run_due(run.now)
    for _ in range(3):
        run.now += timedelta(seconds=1)
        run.clock.set(run.now)
        await run.app._scheduler.run_due(run.now)

    assert len(sells) == 2, "the remainder was asked for on the partial fill's result"
    # Half was asked; a quarter filled; the quarter left of that ask was asked again.
    assert sells == [pytest.approx(whole / 2), pytest.approx(whole / 4)]
    held = run.ledger.position(PAIR, run.driver.strategy_id)
    assert held is not None
    assert held.current_amount == pytest.approx(whole / 2, rel=0.05)


async def test_a_price_stream_faster_than_the_floor_does_not_push_the_order_deadline_back(
    tmp_path, monkeypatch
):
    """Seen in review: the deadline timer was re-set to now+1s on every price, forever."""

    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.driver.start(run.context())
    await run.tick()
    due = run.now + max(timedelta(seconds=2), COORDINATOR_FLOOR)
    monkeypatch.setattr(run.coordinator, "next_due_at", lambda now: due)

    run.app._schedule_coordinator(run.now)
    assert run.app._scheduler.timer_at(("coordinator",)) == due
    for tenths in range(1, 30):
        later = run.now + timedelta(milliseconds=100 * tenths)
        run.app._schedule_coordinator(later)
    assert run.app._scheduler.timer_at(("coordinator",)) == due, "an earlier timer stands"

    # Moved earlier, it is brought forward -- no sooner than the floor allows.
    sooner = run.now + timedelta(milliseconds=500)
    monkeypatch.setattr(run.coordinator, "next_due_at", lambda now: sooner)
    run.app._schedule_coordinator(run.now)
    assert run.app._scheduler.timer_at(("coordinator",)) == run.now + COORDINATOR_FLOOR
    # Once it has run (the timer is gone), the floor applies to the next one.
    run.app._scheduler.cancel(("coordinator",))
    monkeypatch.setattr(run.coordinator, "next_due_at", lambda now: now)
    run.app._schedule_coordinator(run.now + timedelta(seconds=5))
    assert run.app._scheduler.timer_at(("coordinator",)) == (
        run.now + timedelta(seconds=5) + COORDINATOR_FLOOR
    )


def test_the_price_poll_stands_under_a_stream_and_is_the_watch_without_one(tmp_path, monkeypatch):
    """Seen in review: a stream that failed to open, or dropped, silenced the poll for good.

    The 5s poll stands whether or not a stream is held: with a healthy stream
    it reads the cached price and costs no request; with the stream down it is
    what keeps the registered levels watched.
    """

    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    run.app._streamed_prices = SimpleNamespace(expected_streams=())
    run.app._schedule_startup(run.now)
    assert run.app._scheduler.timer_at(("prices",)) is not None
    run.app._scheduler.cancel(("prices",))
    run.app._live_context = run.context()
    labels = [item[0] for item in run.app._overdue_work(run.now)]
    assert "price watch" in labels, "the sweep registers a missing poll even under a stream"


async def test_a_price_pushed_while_the_watch_runs_is_not_put_off_by_the_poll(
    tmp_path, monkeypatch
):
    """Seen in review: the watch's own re-registration of the poll overwrote a push's timer."""

    run = _Run(tmp_path, monkeypatch, defer_fills=False, placement="local")
    await run.driver.start(run.context())
    await run.tick()
    pushed_at: list = []
    original = run.driver.watch_prices

    async def watch_and_push(context):
        commands = await original(context)
        # A price arrives while the watch is still running.
        run.app._prices_moved(_price(run, STOP + 5))
        pushed_at.append(run.app._scheduler.timer_at(("prices",)))
        return commands

    monkeypatch.setattr(run.driver, "watch_prices", watch_and_push)
    run.app._schedule_startup(run.now)
    await run.app._scheduler.run_due(run.now)
    run.now += timedelta(seconds=5)
    run.clock.set(run.now)
    await run.app._scheduler.run_due(run.now)

    assert pushed_at and pushed_at[-1] is not None
    assert run.app._scheduler.timer_at(("prices",)) == pushed_at[-1], "the push's timer stands"
    assert pushed_at[-1] <= run.now + timedelta(milliseconds=250)


# -- the sweep -------------------------------------------------------------------


async def test_the_sweep_finds_a_moment_with_no_timer_runs_it_and_says_so(
    tmp_path, monkeypatch, caplog
):
    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.driver.start(run.context())
    await run.tick()
    notifier = _Notifier()
    run.app._state_notifier = notifier  # type: ignore[assignment]
    run.app._schedule_startup(run.now)
    await run.app._scheduler.run_due(run.now)
    # A healthy run finds nothing.
    with caplog.at_level(logging.WARNING, logger="ohlryn.live"):
        await run.app._run_sweep(run.now, ())
    assert run.app._sweep_recovered == 0
    assert notifier.sent == []

    run.app._scheduler.cancel(("candle", run.driver.strategy_id))
    with caplog.at_level(logging.WARNING, logger="ohlryn.live"):
        await run.app._run_sweep(run.now, ())

    assert run.app._sweep_recovered == 1
    assert run.app._scheduler.timer_at(("candle", run.driver.strategy_id)) == run.now
    assert any("internal sweep" in record.getMessage() for record in caplog.records)
    assert len(notifier.sent) == 1 and "sweep" in notifier.sent[0][1]
    # And it set itself again.
    assert run.app._scheduler.timer_at(("sweep",)) == run.now + timedelta(seconds=30)


async def test_the_sweep_asks_the_venue_nothing(tmp_path, monkeypatch):
    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.driver.start(run.context())
    await run.tick()
    run.app._schedule_startup(run.now)
    await run.app._scheduler.run_due(run.now)
    asked: list[str] = []
    for name in ("get_positions", "get_open_orders", "get_order", "get_current_price"):
        original = getattr(run.venue, name)

        async def counted(*args, _name=name, _original=original, **kwargs):
            asked.append(_name)
            return await _original(*args, **kwargs)

        monkeypatch.setattr(run.venue, name, counted)

    await run.app._run_sweep(run.now, ())

    assert asked == []


async def test_the_sweep_converges_on_a_latch_closed_from_outside(tmp_path, monkeypatch):
    """A CLI with no API to reach writes the ledger; the run notices within a sweep."""

    run = _Run(tmp_path, monkeypatch, defer_fills=True)
    await run.driver.start(run.context())
    await run.tick()
    (entry,) = run.venue.orders.values()
    assert entry.status is OrderStatus.PENDING
    run.app._schedule_startup(run.now)
    await run.app._scheduler.run_due(run.now)

    halted = await run.safety.halt(trigger="manual", source="operator-cli", reason="drill")
    await run.app._run_sweep(run.now, ())
    assert run.app._scheduler.has_events
    await run.app._scheduler.run_due(run.now)

    assert run.venue.orders[entry.client_order_id].status is OrderStatus.CANCELED
    assert run.app._converged_incident == halted.incident_id
    # Converged once: the next sweep cancels nothing again.
    await run.app._run_sweep(run.now, ())
    assert not run.app._scheduler.has_events


async def test_an_automatic_trip_cancels_resting_entries_through_the_queue(tmp_path, monkeypatch):
    run = _Run(tmp_path, monkeypatch, defer_fills=True)
    await run.driver.start(run.context())
    await run.tick()
    (entry,) = run.venue.orders.values()
    assert entry.status is OrderStatus.PENDING

    await run.app._trip_safety(run.safety, trigger="drawdown", reason="drill")

    assert run.app._scheduler.has_events
    await run.app._scheduler.run_due(run.now)
    assert _ran(run, "safety convergence") == 1
    assert run.venue.orders[entry.client_order_id].status is OrderStatus.CANCELED


async def test_a_rebalance_fill_resumes_the_portfolio_through_the_queue(tmp_path, monkeypatch):
    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.driver.start(run.context())
    await run.tick()
    resumed = AsyncMock()
    monkeypatch.setattr(run.app, "_resume_portfolios", resumed)

    run.app._fill_projected(
        SimpleNamespace(
            strategy_id=run.driver.strategy_id,
            tag="portfolio_rebalance",
            logical_risk=None,
            symbol=PAIR,
        )
    )

    assert run.app._scheduler.has_events
    await run.app._scheduler.run_due(run.now)
    assert _ran(run, "portfolio resume") == 1
    resumed.assert_awaited_once()


async def test_a_dynamic_universe_is_re_read_on_its_own_timer(tmp_path, monkeypatch):
    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.driver.start(run.context())
    await run.tick()
    refreshed = AsyncMock()
    monkeypatch.setattr(run.app, "_refresh_dynamic_universes", refreshed)
    run.app._costs = object()  # type: ignore[assignment]
    moments = iter([run.now, run.now + timedelta(minutes=10)])
    monkeypatch.setattr(run.driver, "next_universe_refresh_at", lambda: next(moments))

    run.app._schedule_universe(run.driver, run.now)
    assert run.app._scheduler.timer_at(("universe", run.driver.strategy_id)) == run.now
    await run.app._scheduler.run_due(run.now)

    assert _ran(run, "universe refresh") == 1
    refreshed.assert_awaited_once()
    assert refreshed.await_args.kwargs["only"] == [run.driver]
    # And the next moment the strategy names is the next timer.
    assert run.app._scheduler.timer_at(("universe", run.driver.strategy_id)) == (
        run.now + timedelta(minutes=10)
    )


async def test_the_monitor_captures_on_its_own_timer_and_sets_the_next(tmp_path, monkeypatch):
    from ohlryn.application.live.monitoring import RuntimeMonitorRecorder
    from ohlryn.application.live.trade_store import SqliteTradeStore

    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.driver.start(run.context())
    await run.tick()
    store = SqliteTradeStore(tmp_path / "monitor.db")
    try:
        run.app._monitor = RuntimeMonitorRecorder(store)
        run.app._scheduler.at(
            ("monitor",),
            run.now,
            run.app._run_monitor,
            priority=Priority.MAINTENANCE,
            label="monitor",
        )

        await run.app._scheduler.run_due(run.now)

        assert _ran(run, "monitor") == 1
        captured = await run.app._monitor.read()
        assert captured.value is not None
        assert captured.value.captured_at == run.now
        assert run.app._scheduler.timer_at(("monitor",)) > run.now
    finally:
        store.close()


# -- the safety latch as an operator command --------------------------------------


async def test_the_operator_halt_command_latches_and_cancels_resting_entries_at_once(
    tmp_path, monkeypatch
):
    run = _Run(tmp_path, monkeypatch, defer_fills=True)
    await run.driver.start(run.context())
    await run.tick()
    (entry,) = run.venue.orders.values()

    status, result = await run.app._safety_halt_command({"reason": "operator drill"}, run.context())

    assert status == "completed"
    assert result["safety"]["state"] == "entry-halted"
    assert result["safety"]["source"] == "operator-api"
    assert run.venue.orders[entry.client_order_id].status is OrderStatus.CANCELED
    latched = await run.safety.status()
    assert not latched.exposure_allowed

    with pytest.raises(ControlRejection, match="safety_rearm_refused"):
        await run.app._safety_rearm_command({"incident_id": "stale"}, run.context())
    status, result = await run.app._safety_rearm_command(
        {"incident_id": latched.incident_id}, run.context()
    )
    assert status == "completed"
    assert result["safety"]["state"] == "running"
    assert (await run.safety.status()).exposure_allowed


# -- what the run says about its own timing --------------------------------------


async def test_each_decision_is_timed_for_the_operator(tmp_path, monkeypatch):
    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.driver.start(run.context())
    await run.tick()

    timing = run.app._decision_timings[(run.driver.strategy_id, "candle")]
    assert timing["started_at"] is not None
    assert timing["decided_at"] is not None
    assert timing["submitted_at"] is not None
    observed = run.app._schedule_observation()
    (decision,) = observed["decisions"]
    assert decision["strategy_id"] == run.driver.strategy_id
    assert decision["trigger"] == "candle"
    assert observed["exposure_ready"] is True
    assert observed["sweep_recovered"] == 0


# -- the order stream announces a replaced socket --------------------------------


class _Stream(BaseStreamManager):
    def __init__(self) -> None:
        super().__init__(StreamType.FUTURES)

    async def start(self) -> None:
        return None

    def _parse_message(self, message: str):
        return None

    async def _handle_exchange_message(self, data: dict) -> None:
        return None

    async def subscribe(self, stream: str) -> int:
        return 1

    async def unsubscribe(self, stream: str) -> int:
        return 1

    def parse_order_streams(self, stream_data):
        return []

    def parse_mark_price_stream(self, stream_data):
        return None


def test_a_stream_manager_tells_its_listeners_the_socket_count_on_reconnection() -> None:
    stream = _Stream()
    heard: list[int] = []
    stream.add_connection_listener(heard.append)
    stream.add_connection_listener(heard.append)  # once
    stream.connection_manager._connection_epoch = 3

    stream._announce_reconnection()

    assert heard == [3]


def test_a_runner_without_a_stream_answers_exposure_from_its_audit(tmp_path, monkeypatch):
    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    assert run.app._exposure_ready
    run.app._audit_ok = False
    assert not run.app._exposure_ready
    run.app._audit_ok = True
    manager = SimpleNamespace(connection_epoch=2, connected=True)
    run.app._order_binding = SimpleNamespace(manager=manager)
    run.app._account_audited_stream_epoch = 1
    assert not run.app._exposure_ready, "a replaced socket holds exposure until reconciled"
    run.app._account_audited_stream_epoch = 2
    assert run.app._exposure_ready
    manager.connected = False
    assert not run.app._exposure_ready, "a dropped socket holds exposure"


async def test_a_queued_protect_runs_before_a_decision_due_at_the_same_moment(
    tmp_path, monkeypatch
):
    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.driver.start(run.context())
    await run.tick()
    order: list[str] = []

    async def decide(*args, **kwargs):
        order.append("decide")

    async def protect(now, payloads):
        order.append("protect")

    monkeypatch.setattr(run.app, "_decide", decide)
    run.app._schedule_candle(run.driver, run.now - timedelta(hours=2))
    run.app._scheduler.at(("protect",), run.now, protect, priority=Priority.PROTECT, label="p")

    await run.app._scheduler.run_due(run.now)

    assert order == ["protect", "decide"]


def test_the_placement_summary_says_what_the_venue_lets_the_run_do(tmp_path, monkeypatch):
    run = _Run(tmp_path, monkeypatch, defer_fills=False, placement="venue")
    assert run.driver.placement_summary() == {
        "stop_loss": "venue",
        "take_profit": "local",
        "entry_target": "venue",
    }
    unsupported = replace(run.driver, _venue_conditionals=False) if False else run.driver
    unsupported._venue_conditionals = False
    assert unsupported.placement_summary()["stop_loss"].startswith("local (venue holds")
    assert unsupported.placement_summary()["entry_target"].startswith("local (venue holds")
    assert not unsupported.stop_at_venue and not unsupported.entry_target_at_venue
