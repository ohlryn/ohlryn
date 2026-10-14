"""The exchange stop follows the quantity owned by one strategy."""

import math
from datetime import timedelta
from decimal import ROUND_DOWN, Decimal

import pytest
import test_live_strategy_driver as fixture

from ohlryn.live import (
    BinanceFuturesClient,
    ExchangePosition,
    ExchangePositionDirection,
    ExchangePositionSide,
    OrderSide,
    Secret,
)
from ohlryn.live.exchange.base import floor_to_step
from ohlryn.models.trade import OrderType


class HoldWithStop(fixture._StoppedStrategy):
    can_short = True

    async def calculate_exit_trend(self, pair, dataframe):
        result = dataframe.copy()
        result["exit_long"] = result["exit_short"] = 0
        return result

    async def calculate_entry_trend(self, pair, dataframe):
        result = dataframe.copy()
        result["enter_long"] = result["enter_short"] = 0
        return result


class GridWithStop(HoldWithStop):
    """Exercise shared ladder and protection paths using a synthetic strategy."""

    async def grid_entries(self, current_time, pair):
        return [fixture._level(1, 90.0), fixture._level(2, 80.0)]


async def test_opted_in_grid_ladder_restores_then_protects_owned_fill():
    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    book = fixture._RestingBook()
    store = fixture.MemoryTradeStore()
    ledger = fixture.LivePositionLedger(store)
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    first = await fixture._started(
        venue,
        frame,
        book,
        strategy_type=GridWithStop,
        stop_loss_placement="venue",
        store=store,
    )
    ladder = await first.on_candle_close(
        fixture._context(venue, book, now, ledger=ledger, store=store)
    )
    assert len(ladder) == 2
    book.rest(ladder)
    filled = next(command.intent for command in ladder if command.intent.price == 90.0)
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=filled.amount,
        price=90.0,
        at=now,
        order_id="grid-fill",
        client_order_id=filled.client_order_id,
        tag=filled.tag,
    )
    book.terminal(
        filled.client_order_id,
        fixture.ExecutionStatus.FILLED,
        cumulative_filled_quantity=filled.amount,
    )

    ledger = fixture.LivePositionLedger(store)
    await ledger.restore()
    restarted = await fixture._started(
        venue,
        frame,
        book,
        strategy_type=GridWithStop,
        stop_loss_placement="venue",
        store=store,
    )
    commands = await restarted.on_candle_close(
        fixture._context(venue, book, now + timedelta(seconds=1), ledger=ledger, store=store)
    )
    assert len(commands) == 1
    (stop,) = commands
    assert isinstance(stop, fixture.SubmitOrder)
    assert stop.intent.order_type is fixture.OrderType.STOP_MARKET
    assert stop.intent.role is fixture.ExecutionOrderRole.PROTECTIVE
    assert stop.intent.price == 90.0
    assert stop.intent.amount == pytest.approx(filled.amount)
    assert any(order.client_order_id != filled.client_order_id for order in book.pending())
    book.rest((stop,))
    assert (
        await restarted.on_candle_close(
            fixture._context(venue, book, now + timedelta(seconds=2), ledger=ledger, store=store)
        )
        == ()
    )


@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SELL], ids=["long", "short"])
@pytest.mark.parametrize("change", ["quantity_only", "price_and_quantity", "unchanged"])
async def test_stop_covers_latest_owned_quantity(side, change):
    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    book = fixture._RestingBook()
    ledger = await fixture._holding(frame, entry_side=side)
    driver = await fixture._started(
        venue, frame, book, strategy_type=HoldWithStop, stop_loss_placement="venue"
    )
    driver._strategy.stop_at = 90.0 if side is OrderSide.BUY else 130.0
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    initial = await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger))
    assert len(initial) == 1 and initial[0].intent.amount == pytest.approx(1.0)
    book.rest(initial)
    if change != "unchanged":
        await ledger.apply_fill(
            pair=fixture.PAIR,
            strategy_id=fixture.STRATEGY_ID,
            side=side,
            quantity=0.4,
            price=120.0,
            at=now,
            order_id="remaining-entry-fill",
            client_order_id="remaining-entry-fill",
        )
    if change == "price_and_quantity":
        driver._strategy.stop_at += 1 if side is OrderSide.BUY else -1
    result = await driver.on_candle_close(
        fixture._context(venue, book, now + timedelta(seconds=1), ledger=ledger)
    )
    if change == "unchanged":
        assert result == ()  # no per-tick cancel/recreate churn
        return

    # Two full-size stops may both fire. Wait for terminal cancellation before
    # submitting the latest ledger quantity.
    assert len(result) == 1 and isinstance(result[0], fixture.CancelOrder)
    assert result[0].client_order_id == initial[0].intent.client_order_id
    book.cancel_pending(result[0].client_order_id)
    waiting = await driver.on_candle_close(
        fixture._context(venue, book, now + timedelta(seconds=2), ledger=ledger)
    )
    assert waiting == ()
    book.terminal(result[0].client_order_id, fixture.ExecutionStatus.CANCELED)
    (replacement,) = await driver.on_candle_close(
        fixture._context(venue, book, now + timedelta(seconds=3), ledger=ledger)
    )
    assert isinstance(replacement, fixture.SubmitOrder)
    assert replacement.intent.amount == pytest.approx(1.4)
    assert not replacement.intent.reduce_only


@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SELL], ids=["long", "short"])
async def test_stop_decrease_waits_for_cancellation_and_uses_remaining_ledger(side):
    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    book = fixture._RestingBook()
    ledger = await fixture._holding(frame, entry_side=side)
    driver = await fixture._started(
        venue, frame, book, strategy_type=HoldWithStop, stop_loss_placement="venue"
    )
    driver._strategy.stop_at = 90.0 if side is OrderSide.BUY else 130.0
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (initial,) = await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger))
    book.rest((initial,))
    closing_side = OrderSide.SELL if side is OrderSide.BUY else OrderSide.BUY
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=closing_side,
        quantity=0.4,
        price=120.0,
        at=now,
        order_id="partial-exit",
        client_order_id="partial-exit",
    )
    (cancel,) = await driver.on_candle_close(
        fixture._context(venue, book, now + timedelta(seconds=1), ledger=ledger)
    )
    assert isinstance(cancel, fixture.CancelOrder)
    book.cancel_pending(cancel.client_order_id)
    assert (
        await driver.on_candle_close(
            fixture._context(venue, book, now + timedelta(seconds=2), ledger=ledger)
        )
        == ()
    )
    book.terminal(cancel.client_order_id, fixture.ExecutionStatus.CANCELED)
    (replacement,) = await driver.on_candle_close(
        fixture._context(venue, book, now + timedelta(seconds=3), ledger=ledger)
    )
    assert replacement.intent.amount == pytest.approx(0.6)


async def test_partially_filled_stop_with_matching_ledger_remainder_is_reused():
    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    book = fixture._RestingBook()
    ledger = await fixture._holding(frame)
    driver = await fixture._started(
        venue, frame, book, strategy_type=HoldWithStop, stop_loss_placement="venue"
    )
    driver._strategy.stop_at = 90.0
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (initial,) = await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger))
    book.rest((initial,))
    book.partially_filled(initial.intent.client_order_id, 0.4)
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.SELL,
        quantity=0.4,
        price=90.0,
        at=now,
        order_id="stop-fill",
        client_order_id=initial.intent.client_order_id,
    )
    assert (
        await driver.on_candle_close(
            fixture._context(venue, book, now + timedelta(seconds=1), ledger=ledger)
        )
        == ()
    )


async def test_triggered_partial_stop_waits_for_child_terminal_then_protects_remainder():
    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    book = fixture._RestingBook()
    ledger = await fixture._holding(frame)
    driver = await fixture._started(
        venue, frame, book, strategy_type=HoldWithStop, stop_loss_placement="venue"
    )
    driver._strategy.stop_at = 90.0
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (initial,) = await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger))
    book.rest((initial,))
    book.partially_filled(initial.intent.client_order_id, 0.4)
    book.triggered(initial.intent.client_order_id)
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.SELL,
        quantity=0.4,
        price=90.0,
        at=now,
        order_id="partial-child",
        client_order_id=initial.intent.client_order_id,
    )
    driver._strategy.stop_at = 91.0
    # The strategy is asked again at the next close.
    now = venue.now = now + fixture.STEP

    # The triggered child can still fill; never submit another stop against it.
    assert await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger)) == ()
    book.terminal(
        initial.intent.client_order_id,
        fixture.ExecutionStatus.CANCELED,
        cumulative_filled_quantity=0.4,
    )
    (replacement,) = await driver.on_candle_close(
        fixture._context(venue, book, now + timedelta(seconds=1), ledger=ledger)
    )
    assert replacement.intent.amount == pytest.approx(0.6)
    assert replacement.intent.price == 91.0


@pytest.mark.parametrize(
    "terminal_status",
    [fixture.ExecutionStatus.CANCELED, fixture.ExecutionStatus.REJECTED],
)
async def test_a_venue_stop_that_ends_part_filled_has_its_residual_closed_by_the_engine(
    terminal_status,
):
    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    book = fixture._RestingBook()
    ledger = await fixture._holding(frame)
    driver = await fixture._started(
        venue, frame, book, strategy_type=HoldWithStop, stop_loss_placement="venue"
    )
    driver._strategy.stop_at = 90.0
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (stop,) = await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger))
    book.rest((stop,))
    book.partially_filled(stop.intent.client_order_id, 0.4)
    book.triggered(stop.intent.client_order_id)
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.SELL,
        quantity=0.4,
        price=90.0,
        at=now,
        order_id="triggered-partial-fill",
        client_order_id=stop.intent.client_order_id,
    )
    venue.price_override = 80.0

    # The triggered child may still fill, so local fallback must wait.
    assert (
        await driver.on_candle_close(
            fixture._context(venue, book, now + timedelta(seconds=1), ledger=ledger)
        )
        == ()
    )
    book.terminal(
        stop.intent.client_order_id,
        terminal_status,
        cumulative_filled_quantity=0.4,
    )
    (local,) = await driver.on_candle_close(
        fixture._context(venue, book, now + timedelta(seconds=2), ledger=ledger)
    )
    assert local.intent.order_type is fixture.OrderType.MARKET
    assert local.intent.amount == pytest.approx(0.6)
    assert local.intent.tag == "stop_loss"
    book.rest((local,))
    assert (
        await driver.on_candle_close(
            fixture._context(venue, book, now + timedelta(seconds=3), ledger=ledger)
        )
        == ()
    )


async def test_rejected_replacement_retries_with_a_fresh_identity():
    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    book = fixture._RestingBook()
    ledger = await fixture._holding(frame)
    driver = await fixture._started(
        venue, frame, book, strategy_type=HoldWithStop, stop_loss_placement="venue"
    )
    driver._strategy.stop_at = 90.0
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (first,) = await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger))
    book.rest((first,))
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=0.4,
        price=100.0,
        at=now,
        order_id="later-entry",
        client_order_id="later-entry",
    )
    (cancel,) = await driver.on_candle_close(
        fixture._context(venue, book, now + timedelta(seconds=1), ledger=ledger)
    )
    assert isinstance(cancel, fixture.CancelOrder)
    book.terminal(first.intent.client_order_id, fixture.ExecutionStatus.CANCELED)
    (rejected,) = await driver.on_candle_close(
        fixture._context(venue, book, now + timedelta(seconds=2), ledger=ledger)
    )
    book.rest((rejected,))
    book.terminal(rejected.intent.client_order_id, fixture.ExecutionStatus.REJECTED)
    (retry,) = await driver.on_candle_close(
        fixture._context(venue, book, now + timedelta(seconds=3), ledger=ledger)
    )
    assert retry.intent.client_order_id not in {
        first.intent.client_order_id,
        rejected.intent.client_order_id,
    }
    assert retry.intent.amount == pytest.approx(1.4)
    book.rest((retry,))
    assert (
        await driver.on_candle_close(
            fixture._context(venue, book, now + timedelta(seconds=4), ledger=ledger)
        )
        == ()
    )


@pytest.mark.parametrize("first", ["long", "short"])
@pytest.mark.parametrize("long_qty,short_qty", [(3.0, 2.0), (1.0, 0.6), (1.0, 1.0)])
async def test_opposing_strategy_stops_close_only_their_ledger_owner(first, long_qty, short_qty):
    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    book = fixture._RestingBook()
    store = fixture.MemoryTradeStore()
    ledger = fixture.LivePositionLedger(store)
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    for strategy_id, side, quantity in (
        ("long", OrderSide.BUY, long_qty),
        ("short", OrderSide.SELL, short_qty),
    ):
        await ledger.apply_fill(
            pair=fixture.PAIR,
            strategy_id=strategy_id,
            side=side,
            quantity=quantity,
            price=100.0,
            at=fixture.EPOCH,
            order_id=f"{strategy_id}-entry",
            client_order_id=f"{strategy_id}-entry",
        )
    stops = {}
    drivers = {}
    for strategy_id, level in (("long", 90.0), ("short", 130.0)):
        driver = await fixture._started(
            venue,
            frame,
            book,
            strategy_type=HoldWithStop,
            strategy_id=strategy_id,
            stop_loss_placement="venue",
        )
        driver._strategy.stop_at = level
        drivers[strategy_id] = driver
        (stop,) = await driver.on_candle_close(
            fixture._context(venue, book, now, ledger=ledger, store=store)
        )
        stops[strategy_id] = stop
        book.rest((stop,))
    assert stops["long"].intent.side is OrderSide.SELL
    assert stops["long"].intent.amount == pytest.approx(long_qty)
    assert stops["short"].intent.side is OrderSide.BUY
    assert stops["short"].intent.amount == pytest.approx(short_qty)
    assert all(not stop.intent.reduce_only for stop in stops.values())

    selected = stops[first].intent
    book.terminal(
        selected.client_order_id,
        fixture.ExecutionStatus.FILLED,
        cumulative_filled_quantity=selected.amount,
    )
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=first,
        side=selected.side,
        quantity=selected.amount,
        price=selected.price,
        at=now,
        order_id=f"{first}-stop-fill",
        client_order_id=selected.client_order_id,
    )
    other = "short" if first == "long" else "long"
    assert ledger.position(fixture.PAIR, first) is None
    remaining = short_qty if other == "short" else long_qty
    assert ledger.position(fixture.PAIR, other).current_amount == pytest.approx(remaining)
    # The account is netted, while the surviving strategy's ledger is not.
    assert ledger.net(fixture.PAIR) == pytest.approx(-remaining if other == "short" else remaining)
    assert (
        await drivers[other].on_candle_close(
            fixture._context(venue, book, now + timedelta(seconds=1), ledger=ledger, store=store)
        )
        == ()
    )


async def test_same_direction_strategies_keep_distinct_stop_levels_and_quantities():
    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    book = fixture._RestingBook()
    store = fixture.MemoryTradeStore()
    ledger = fixture.LivePositionLedger(store)
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    placed = {}
    for strategy_id, quantity, level in (("a", 1.0, 90.0), ("b", 2.0, 80.0)):
        await ledger.apply_fill(
            pair=fixture.PAIR,
            strategy_id=strategy_id,
            side=OrderSide.BUY,
            quantity=quantity,
            price=100.0,
            at=fixture.EPOCH,
            order_id=f"{strategy_id}-entry",
            client_order_id=f"{strategy_id}-entry",
        )
        driver = await fixture._started(
            venue,
            frame,
            book,
            strategy_type=HoldWithStop,
            strategy_id=strategy_id,
            stop_loss_placement="venue",
        )
        driver._strategy.stop_at = level
        (stop,) = await driver.on_candle_close(
            fixture._context(venue, book, now, ledger=ledger, store=store)
        )
        placed[strategy_id] = stop.intent
        book.rest((stop,))

    assert (placed["a"].amount, placed["a"].price) == (1.0, 90.0)
    assert (placed["b"].amount, placed["b"].price) == (2.0, 80.0)
    assert placed["a"].client_order_id != placed["b"].client_order_id
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id="a",
        side=OrderSide.SELL,
        quantity=1.0,
        price=90.0,
        at=now,
        order_id="a-stop-fill",
        client_order_id=placed["a"].client_order_id,
    )
    assert ledger.position(fixture.PAIR, "a") is None
    assert ledger.position(fixture.PAIR, "b").current_amount == pytest.approx(2.0)


@pytest.mark.parametrize("external_quantity", [2.0, -2.0], ids=["external-long", "external-short"])
async def test_manual_account_position_does_not_change_strategy_stop_or_external_residual(
    external_quantity,
):
    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    book = fixture._RestingBook()
    ledger = await fixture._holding(frame)
    driver = await fixture._started(
        venue, frame, book, strategy_type=HoldWithStop, stop_loss_placement="venue"
    )
    driver._strategy.stop_at = 90.0
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    def account_position(net_quantity):
        return ExchangePosition(
            symbol=fixture.PAIR,
            leverage=1.0,
            mark_price=120.0,
            avg_price=100.0,
            position_side=ExchangePositionSide.BOTH,
            direction=(
                ExchangePositionDirection.LONG
                if net_quantity > 0
                else ExchangePositionDirection.SHORT
            ),
            position_amount=abs(net_quantity),
            initial_margin=abs(net_quantity) * 100.0,
            maintenance_margin=0.0,
            unrealized_pnl=0.0,
        )

    venue.positions[fixture.PAIR] = account_position(1.0 + external_quantity)
    assert ledger.external_residual(fixture.PAIR, venue.positions[fixture.PAIR]) == pytest.approx(
        external_quantity
    )
    (stop,) = await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger))
    assert stop.intent.side is OrderSide.SELL
    assert stop.intent.amount == pytest.approx(1.0)
    assert not stop.intent.reduce_only
    book.rest((stop,))

    # A manual trade reverses the account's net position, but not this
    # strategy's one-unit ownership or the stop protecting it.
    venue.positions[fixture.PAIR] = account_position(1.0 - external_quantity)
    assert (
        await driver.on_candle_close(
            fixture._context(venue, book, now + timedelta(seconds=1), ledger=ledger)
        )
        == ()
    )
    remaining_external = ledger.external_residual(fixture.PAIR, venue.positions[fixture.PAIR])
    book.terminal(
        stop.intent.client_order_id,
        fixture.ExecutionStatus.FILLED,
        cumulative_filled_quantity=1.0,
    )
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.SELL,
        quantity=1.0,
        price=90.0,
        at=now,
        order_id="manual-interference-stop-fill",
        client_order_id=stop.intent.client_order_id,
    )
    venue.positions[fixture.PAIR] = account_position(-external_quantity)
    assert ledger.position(fixture.PAIR, fixture.STRATEGY_ID) is None
    assert ledger.external_residual(fixture.PAIR, venue.positions[fixture.PAIR]) == pytest.approx(
        remaining_external
    )


async def test_stop_compares_venue_quantized_price_and_remaining_quantity():
    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    venue.round_price = lambda _symbol, value: str(
        Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_DOWN)
    )
    venue.round_amount_down = lambda _symbol, value: str(
        Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_DOWN)
    )
    book = fixture._RestingBook()
    ledger = await fixture._holding(frame)
    driver = await fixture._started(
        venue, frame, book, strategy_type=HoldWithStop, stop_loss_placement="venue"
    )
    driver._strategy.stop_at = 90.09
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (first,) = await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger))
    assert first.intent.price == 90.0
    assert (
        ledger.position(fixture.PAIR, fixture.STRATEGY_ID).get_custom_data("live_venue_stop_level")
        == 90.0
    )
    book.rest((first,))
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=0.04,
        price=100.0,
        at=now,
        order_id="dust-add",
        client_order_id="dust-add",
    )
    driver._strategy.stop_at = 90.04
    assert (
        await driver.on_candle_close(
            fixture._context(venue, book, now + timedelta(seconds=1), ledger=ledger)
        )
        == ()
    )
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=0.16,
        price=100.0,
        at=now,
        order_id="step-add",
        client_order_id="step-add",
    )
    (cancel,) = await driver.on_candle_close(
        fixture._context(venue, book, now + timedelta(seconds=2), ledger=ledger)
    )
    assert isinstance(cancel, fixture.CancelOrder)
    book.terminal(cancel.client_order_id, fixture.ExecutionStatus.CANCELED)
    (replacement,) = await driver.on_candle_close(
        fixture._context(venue, book, now + timedelta(seconds=3), ledger=ledger)
    )
    assert replacement.intent.amount == pytest.approx(1.2)
    assert replacement.intent.price == 90.0


async def test_restarted_driver_reuses_confirmed_stop_then_replaces_stale_quantity():
    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    book = fixture._RestingBook()
    store = fixture.MemoryTradeStore()
    ledger = fixture.LivePositionLedger(store)
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=fixture.EPOCH,
        order_id="restart-entry",
        client_order_id="restart-entry",
    )
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    async def started():
        driver = await fixture._started(
            venue, frame, book, strategy_type=HoldWithStop, stop_loss_placement="venue"
        )
        driver._strategy.stop_at = 90.0
        return driver

    first_driver = await started()
    (first,) = await first_driver.on_candle_close(
        fixture._context(venue, book, now, ledger=ledger, store=store)
    )
    book.rest((first,))
    restarted = await started()
    assert (
        await restarted.on_candle_close(
            fixture._context(venue, book, now + timedelta(seconds=1), ledger=ledger, store=store)
        )
        == ()
    )
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=0.4,
        price=100.0,
        at=now,
        order_id="late-entry",
        client_order_id="late-entry",
    )
    # The additional fill is durable, but the process exits before the driver
    # sees it. Recovery must still retire the old one-unit stop first.
    ledger = fixture.LivePositionLedger(store)
    await ledger.restore()
    after_fill_restart = await started()
    (cancel,) = await after_fill_restart.on_candle_close(
        fixture._context(venue, book, now + timedelta(seconds=2), ledger=ledger, store=store)
    )
    assert cancel.client_order_id == first.intent.client_order_id
    book.cancel_pending(cancel.client_order_id)
    assert (
        await after_fill_restart.on_candle_close(
            fixture._context(venue, book, now + timedelta(seconds=3), ledger=ledger, store=store)
        )
        == ()
    )
    book.terminal(cancel.client_order_id, fixture.ExecutionStatus.CANCELED)
    ledger = fixture.LivePositionLedger(store)
    await ledger.restore()
    later_restart = await started()
    (replacement,) = await later_restart.on_candle_close(
        fixture._context(venue, book, now + timedelta(seconds=4), ledger=ledger, store=store)
    )
    assert replacement.intent.amount == pytest.approx(1.4)


async def test_first_fill_survives_process_exit_before_the_first_stop_is_submitted():
    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    book = fixture._RestingBook()
    store = fixture.MemoryTradeStore()
    ledger = fixture.LivePositionLedger(store)
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    await fixture._started(
        venue,
        frame,
        book,
        strategy_type=HoldWithStop,
        stop_loss_placement="venue",
        store=store,
    )
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=fixture.EPOCH,
        order_id="first-fill",
        client_order_id="first-fill",
    )

    # No driver tick occurs in the first process after its fill is recorded.
    ledger = fixture.LivePositionLedger(store)
    await ledger.restore()
    restarted = await fixture._started(
        venue,
        frame,
        book,
        strategy_type=HoldWithStop,
        stop_loss_placement="venue",
        store=store,
    )
    restarted._strategy.stop_at = 90.0
    (stop,) = await restarted.on_candle_close(
        fixture._context(venue, book, now, ledger=ledger, store=store)
    )
    assert stop.intent.amount == pytest.approx(1.0)
    book.rest((stop,))
    assert (
        await restarted.on_candle_close(
            fixture._context(venue, book, now + timedelta(seconds=1), ledger=ledger, store=store)
        )
        == ()
    )


async def test_fill_during_stop_replacement_is_projected_before_new_stop():
    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    book = fixture._RestingBook()
    ledger = await fixture._holding(frame)
    driver = await fixture._started(
        venue, frame, book, strategy_type=HoldWithStop, stop_loss_placement="venue"
    )
    driver._strategy.stop_at = 90.0
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (initial,) = await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger))
    book.rest((initial,))
    driver._strategy.stop_at = 95.0
    # The moved stop is answered at the next close.
    now = venue.now = now + fixture.STEP
    (cancel,) = await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger))
    assert isinstance(cancel, fixture.CancelOrder)
    book.cancel_pending(cancel.client_order_id)
    book.pending_fill_projection(cancel.client_order_id)
    book.terminal(
        cancel.client_order_id,
        fixture.ExecutionStatus.CANCELED,
        cumulative_filled_quantity=0.4,
    )
    assert (
        await driver.on_candle_close(
            fixture._context(venue, book, now + timedelta(seconds=1), ledger=ledger)
        )
        == ()
    )
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.SELL,
        quantity=0.4,
        price=90.0,
        at=now,
        order_id="late-stop-fill",
        client_order_id=initial.intent.client_order_id,
    )
    book._pending_fill_projections.remove(cancel.client_order_id)
    (replacement,) = await driver.on_candle_close(
        fixture._context(venue, book, now + timedelta(seconds=2), ledger=ledger)
    )
    assert replacement.intent.amount == pytest.approx(0.6)
    assert replacement.intent.price == 95.0


async def test_stop_below_venue_minimum_is_reported_without_submission(caplog):
    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    venue.min_order_quantity_override = 0.2
    book = fixture._RestingBook()
    store = fixture.MemoryTradeStore()
    ledger = fixture.LivePositionLedger(store)
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=0.1,
        price=100.0,
        at=fixture.EPOCH,
        order_id="small-entry",
        client_order_id="small-entry",
    )
    driver = await fixture._started(
        venue, frame, book, strategy_type=HoldWithStop, stop_loss_placement="venue"
    )
    driver._strategy.stop_at = 90.0
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    assert await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger)) == ()
    assert "unprotected" in caplog.text
    assert (
        ledger.position(fixture.PAIR, fixture.STRATEGY_ID).get_custom_data(
            "live_venue_protection_shortfall:vsl"
        )
        == "90:0.1"
    )


async def _restarted_with_a_recorded_shortfall(*, price: float, minimum: float | None):
    """A 0.1 lot whose stop an earlier release recorded as too small to place.

    The shape a live account restarted into on 2026-10-04: its previous release
    had sized the venue stop of a float-residue lot to zero and recorded the
    shortfall; the new one sizes the same lot to a full step.
    """

    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = price
    if minimum is not None:
        venue.min_order_quantity_override = minimum
    book = fixture._RestingBook()
    store = fixture.MemoryTradeStore()
    ledger = fixture.LivePositionLedger(store)
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=0.1,
        price=100.0,
        at=fixture.EPOCH,
        order_id="entry",
        client_order_id="entry",
    )
    position = ledger.position(fixture.PAIR, fixture.STRATEGY_ID)
    position.set_custom_data("live_venue_protection_shortfall:vsl", "90:0")
    await store.save_trade(position)
    driver = await fixture._started(
        venue, frame, book, strategy_type=HoldWithStop, stop_loss_placement="venue"
    )
    driver._strategy.stop_at = 90.0
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    commands = await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger))
    return commands, ledger.position(fixture.PAIR, fixture.STRATEGY_ID), now


async def _protection_alerts(tmp_path, position, now) -> list[str]:
    from ohlryn.application.live.trade_notifications import (
        NotificationJournal,
        project_protection,
    )

    sent: list[str] = []
    await project_protection(
        NotificationJournal(tmp_path / "notifications.sqlite3"),
        position,
        (),
        now,
        sent.append,
        suppress_change=False,
    )
    return [message for message in sent if "보호 실패" in message]


@pytest.mark.parametrize(
    ("price", "placed"),
    [(120.0, OrderType.STOP_MARKET), (80.0, OrderType.MARKET)],
    ids=["above-the-stop", "stop-breached"],
)
async def test_a_shortfall_recorded_by_an_earlier_release_raises_no_alert_once_placeable(
    tmp_path, price, placed
):
    """The stop is placeable now; the record of it being too small is not the news.

    Breached, the venue stop is never looked at again -- the local close takes
    over -- so nothing else would have cleared the record before the alert
    read it, minutes before the lot was closed.
    """

    commands, position, now = await _restarted_with_a_recorded_shortfall(price=price, minimum=None)

    assert [command.intent.order_type for command in commands] == [placed]
    assert position.get_custom_data("live_venue_protection_shortfall:vsl") is None
    assert await _protection_alerts(tmp_path, position, now) == []


async def test_a_stop_still_below_the_venue_minimum_after_a_restart_is_still_reported(tmp_path):
    commands, position, now = await _restarted_with_a_recorded_shortfall(price=120.0, minimum=0.2)

    assert commands == ()
    assert position.get_custom_data("live_venue_protection_shortfall:vsl") == "90:0.1"
    (alert,) = await _protection_alerts(tmp_path, position, now)
    assert "최소 주문 수량" in alert


async def test_lot_step_stop_follows_partial_exits_down_to_the_last_lot():
    """0.013 - 0.006 is 0.006999999999999999 in floats; the stop must still cover 0.007.

    A float remainder floored to the venue step left one lot outside the stop,
    and the last lot then read as dust the venue refused to close.
    """

    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    venue.round_amount_down = lambda _symbol, value: str(
        Decimal(str(value)).quantize(Decimal("0.001"), rounding=ROUND_DOWN)
    )
    book = fixture._RestingBook()
    ledger = fixture.LivePositionLedger(fixture.MemoryTradeStore())
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=0.013,
        price=100.0,
        at=fixture.EPOCH,
        order_id="entry",
        client_order_id="entry",
    )
    driver = await fixture._started(
        venue, frame, book, strategy_type=HoldWithStop, stop_loss_placement="venue"
    )
    driver._strategy.stop_at = 90.0
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (stop,) = await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger))
    assert stop.intent.amount == 0.013

    for step, remaining in enumerate((0.007, 0.001), start=1):
        book.rest((stop,))
        await ledger.apply_fill(
            pair=fixture.PAIR,
            strategy_id=fixture.STRATEGY_ID,
            side=OrderSide.SELL,
            quantity=0.006,
            price=120.0,
            at=now,
            order_id=f"partial-exit-{step}",
            client_order_id=f"partial-exit-{step}",
        )
        assert ledger.position(fixture.PAIR, fixture.STRATEGY_ID).current_amount == remaining
        tick = now + timedelta(seconds=10 * step)
        (cancel,) = await driver.on_candle_close(fixture._context(venue, book, tick, ledger=ledger))
        assert isinstance(cancel, fixture.CancelOrder)
        book.terminal(cancel.client_order_id, fixture.ExecutionStatus.CANCELED)
        (stop,) = await driver.on_candle_close(
            fixture._context(venue, book, tick + timedelta(seconds=1), ledger=ledger)
        )
        assert isinstance(stop, fixture.SubmitOrder)
        assert stop.intent.amount == remaining

    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.SELL,
        quantity=0.001,
        price=90.0,
        at=now,
        order_id="last-lot",
        client_order_id=stop.intent.client_order_id,
    )
    assert ledger.position(fixture.PAIR, fixture.STRATEGY_ID) is None


@pytest.mark.parametrize(
    ("held", "step", "covered"),
    [
        (0.0009999999999999992, "0.001", 0.001),
        (0.006999999999999999, "0.001", 0.007),
        (0.0069, "0.001", 0.006),
        (math.nextafter(1_000_000, 0), "0.0001", 1_000_000),
        (math.nextafter(10_000, 0), "0.000001", 10_000),
        (1_000_000.00009, "0.0001", 1_000_000),
        (6.999999999999, "1", 6),
    ],
)
async def test_the_venue_stop_covers_a_ledger_amount_a_float_hair_under_a_lot(held, step, covered):
    """A live ledger held 0.0009999999999999992 and its stop was sized 0.

    The stop reads float residue the way submission does -- as the lot it
    misses -- while a real remainder under a lot still floors.
    """

    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    normalizer = BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s"))
    normalizer.precisions = {normalizer.clean_symbol(fixture.PAIR): {"quantity_step": step}}
    venue.round_amount = normalizer.round_amount
    venue.round_amount_down = normalizer.round_amount_down
    book = fixture._RestingBook()
    ledger = fixture.LivePositionLedger(fixture.MemoryTradeStore())
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=held,
        price=100.0,
        at=fixture.EPOCH,
        order_id="entry",
        client_order_id="entry",
    )
    driver = await fixture._started(
        venue, frame, book, strategy_type=HoldWithStop, stop_loss_placement="venue"
    )
    driver._strategy.stop_at = 90.0
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    (stop,) = await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger))

    assert stop.intent.amount == covered
    assert not stop.intent.reduce_only
    position = ledger.position(fixture.PAIR, fixture.STRATEGY_ID)
    assert position.get_custom_data("live_notification_stop_loss")["venue_amount"] == covered

    # The stop it placed is recognised as the one wanted, not replaced every tick.
    book.rest((stop,))
    assert (
        await driver.on_candle_close(
            fixture._context(venue, book, now + timedelta(seconds=10), ledger=ledger)
        )
        == ()
    )


async def test_a_venue_that_rounds_quantities_up_never_gets_a_stop_above_the_holding():
    """A connector's `round_amount` may round to nearest; the held amount is the cap."""

    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    venue.round_amount = lambda _symbol, value: str(Decimal(str(value)).quantize(Decimal("0.01")))
    venue.round_amount_down = lambda _symbol, value: str(
        Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    )
    book = fixture._RestingBook()
    ledger = fixture.LivePositionLedger(fixture.MemoryTradeStore())
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=0.016,
        price=100.0,
        at=fixture.EPOCH,
        order_id="entry",
        client_order_id="entry",
    )
    driver = await fixture._started(
        venue, frame, book, strategy_type=HoldWithStop, stop_loss_placement="venue"
    )
    driver._strategy.stop_at = 90.0
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    (stop,) = await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger))

    assert stop.intent.amount == 0.01


async def test_a_venue_that_does_not_quantize_gets_the_holding_exactly():
    """With no step to floor to, nothing is lifted: the stop is what is held."""

    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    venue.round_amount_down = lambda _symbol, value: str(value)
    book = fixture._RestingBook()
    ledger = fixture.LivePositionLedger(fixture.MemoryTradeStore())
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=0.016,
        price=100.0,
        at=fixture.EPOCH,
        order_id="entry",
        client_order_id="entry",
    )
    driver = await fixture._started(
        venue, frame, book, strategy_type=HoldWithStop, stop_loss_placement="venue"
    )
    driver._strategy.stop_at = 90.0
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    (stop,) = await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger))

    assert stop.intent.amount == 0.016


async def test_a_partly_filled_stop_still_covering_the_holding_is_kept():
    """0.011 placed, 0.001 filled, 0.01 held: its remainder is 0.01, not one lot less.

    Read as a float difference the remainder floors to 0.009, and the stop
    is cancelled and replaced every tick.
    """

    step = Decimal("0.001")
    frame = fixture.candles()
    venue = fixture.ReplayVenue(frame)
    venue.price_override = 120.0
    venue.round_amount_down = lambda _symbol, value: f"{floor_to_step(value, step):f}"
    book = fixture._RestingBook()
    ledger = fixture.LivePositionLedger(fixture.MemoryTradeStore())
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=0.011,
        price=100.0,
        at=fixture.EPOCH,
        order_id="entry",
        client_order_id="entry",
    )
    driver = await fixture._started(
        venue, frame, book, strategy_type=HoldWithStop, stop_loss_placement="venue"
    )
    driver._strategy.stop_at = 90.0
    now = frame.index[fixture._EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (stop,) = await driver.on_candle_close(fixture._context(venue, book, now, ledger=ledger))
    assert stop.intent.amount == 0.011
    book.rest((stop,))
    book.partial_fill(stop.intent.client_order_id, 0.001)
    await ledger.apply_fill(
        pair=fixture.PAIR,
        strategy_id=fixture.STRATEGY_ID,
        side=OrderSide.SELL,
        quantity=0.001,
        price=90.0,
        at=now,
        order_id="stop-partial",
        client_order_id=stop.intent.client_order_id,
    )

    assert (
        await driver.on_candle_close(
            fixture._context(venue, book, now + timedelta(seconds=10), ledger=ledger)
        )
        == ()
    )
