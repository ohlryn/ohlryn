"""The orders that close the operator's own holding, and how the venue is kept to them."""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _control_fixtures import NOW, PAIR, execute_accepted, setup_control, venue_order

from ohlryn.application.live.config import MANUAL_OWNER
from ohlryn.application.live.control import parse_command
from ohlryn.application.live.handler import CancelOrder, SubmitOrder
from ohlryn.application.live.manual_exits import (
    ExitRejection,
    ManualExit,
    ManualExits,
    plan,
    validate_new,
    validate_trigger,
)
from ohlryn.live import (
    ExchangePositionSide,
    ExecutionOrderRole,
    ExecutionStatus,
    InstrumentSymbols,
    OrderSide,
    OrderStatus,
)
from ohlryn.models.trade import OrderType, PositionSide, Trade


def _holding(amount: float, side=PositionSide.LONG, entry: float = 100.0) -> Trade:
    return Trade(
        pair=PAIR,
        entry_date=NOW,
        entry_price=entry,
        side=side,
        stake_amount=amount * entry,
        amount=amount,
        leverage=1,
        strategy_id=MANUAL_OWNER,
    )


def _level(exit_id, role, price, quantity=None, kind="market") -> ManualExit:
    return ManualExit(exit_id, role, kind, price, quantity)


# --- what each level covers ------------------------------------------------


def test_fixed_levels_shrink_furthest_from_the_entry_first_and_full_takes_the_rest():
    levels = [
        _level("near", "tp", 110.0, 0.4, "limit"),
        _level("far", "tp", 130.0, 0.4, "limit"),
        _level("rest", "tp", 150.0),
        _level("stop", "sl", 90.0),
    ]

    planned, kept = plan(_holding(0.6), levels)

    covers = {item.level.exit_id: item.quantity for item in planned}
    assert covers == {
        "near": pytest.approx(0.4),
        "far": pytest.approx(0.2),
        "stop": pytest.approx(0.6),
    }
    # The whole-holding target has nothing left to cover and is not sent; the
    # far level is kept at what it covers now.
    assert {level.exit_id: level.quantity for level in kept}["far"] == pytest.approx(0.2)


def test_a_level_keeps_what_it_counted_across_a_restart():
    import json

    level = ManualExit(
        "e1", "sl", "market", 90.0, 0.3, "new", counted=0.1, retiring=(("old", 0.2),)
    )
    assert ManualExit.from_dict(json.loads(json.dumps(level.to_dict()))) == level


def test_a_full_level_follows_the_holding_as_it_grows():
    planned, _ = plan(
        _holding(2.0), [_level("tp-half", "tp", 120.0, 0.5), _level("tp-rest", "tp", 140.0)]
    )

    covers = {item.level.exit_id: item.quantity for item in planned}
    assert covers == {"tp-half": pytest.approx(0.5), "tp-rest": pytest.approx(1.5)}


@pytest.mark.parametrize(
    ("side", "role", "kind", "price", "code"),
    [
        (PositionSide.LONG, "tp", "limit", 95.0, "exit_on_the_wrong_side"),
        (PositionSide.LONG, "sl", "market", 105.0, "exit_on_the_wrong_side"),
        (PositionSide.SHORT, "tp", "market", 105.0, "exit_on_the_wrong_side"),
        (PositionSide.LONG, "sl", "limit", 95.0, "stop_loss_is_stop_market"),
        # Below the entry and still above where the market is: it would fire now.
        (PositionSide.LONG, "sl", "market", 99.0, "exit_would_fire_now"),
    ],
)
def test_a_new_level_sits_on_its_own_side_and_does_not_fire_at_once(side, role, kind, price, code):
    with pytest.raises(ExitRejection) as refused:
        validate_new(side, 100.0, 98.0, role, kind, price)
    assert refused.value.code == code


def test_a_stop_moved_past_the_entry_stays_a_stop_that_locks_profit():
    """Moved, only the mark matters: 105 is above the entry and below a mark of 110."""

    validate_trigger(PositionSide.LONG, 110.0, "sl", 105.0)
    with pytest.raises(ExitRejection):
        validate_trigger(PositionSide.LONG, 110.0, "sl", 111.0)


# --- kept true on the venue -------------------------------------------------


async def _exits_setup(tmp_path):
    """The operator long 1 BTC of their own, beside the fixture's strategy long 1."""

    store, ledger, venue, coordinator, admission, context, inbox, control = await setup_control(
        tmp_path
    )
    app = control.route.__self__
    await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0))
    app._instrument_symbols = InstrumentSymbols.passthrough()
    app._operator_control = control
    app._ledger = ledger
    app._trade_store = store
    app._live_context = context
    app._composition.venue = SimpleNamespace(
        get_positions=AsyncMock(return_value=[]),
        round_amount_down=lambda _symbol, quantity: (
            f"{math.floor(quantity * 1000 + 1e-9) / 1000:.3f}"
        ),
        get_min_order_quantity=lambda _symbol: 0.001,
    )
    app._state_notifier = SimpleNamespace(notify=AsyncMock())

    async def route(command):
        order = CancelOrder(command) if isinstance(command, str) else SubmitOrder(command)
        return await app._route(coordinator, control.safety, order, NOW)

    app._manual_exits = ManualExits(
        store=store,
        ledger=ledger,
        coordinator=coordinator,
        route=route,
        round_quantity=app._round_down,
        minimum_quantity=app._minimum_quantity,
        now=lambda: NOW,
        alert=app._alert,
    )
    control.handlers.update(
        {
            "manual_exit_set": app._manual_exit_set,
            "manual_exit_remove": app._manual_exit_remove,
            "release_manual": app._release_manual,
        }
    )
    context.market.get_current_price = AsyncMock(return_value=100.0)
    await ledger.adopt(PAIR, 1.0, price=100.0, at=NOW, client_order_id="adopt")
    return store, ledger, venue, coordinator, context, inbox, control, app


def _set(request_id: str, **fields) -> dict:
    return parse_command(
        {"request_id": request_id, "action": "manual_exit_set", "instrument_id": PAIR, **fields}
    )


def _resting(coordinator):
    return {
        order.tag: order
        for order in coordinator.pending_orders(
            PAIR, strategy_id=MANUAL_OWNER, include_protective=True
        )
        if order.role is ExecutionOrderRole.PROTECTIVE
    }


async def test_levels_rest_on_the_venue_in_the_operators_name_reduce_only(tmp_path):
    store, ledger, venue, coordinator, context, inbox, control, _ = await _exits_setup(tmp_path)
    try:
        inbox.accept(_set("tp", role="tp", kind="limit", price=120.0, size=0.5))
        inbox.accept(_set("sl", role="sl", kind="market", price=90.0))
        await execute_accepted(control, context)

        assert inbox.get("tp")["status"] == "completed", inbox.get("tp")
        resting = _resting(coordinator)
        tp, sl = resting["manual_exit:tp"], resting["manual_exit:sl"]
        assert (tp.order_type, tp.amount, tp.price, tp.reduce_only) == (
            OrderType.LIMIT,
            0.5,
            120.0,
            True,
        )
        assert (sl.order_type, sl.amount, sl.price, sl.reduce_only) == (
            OrderType.STOP_MARKET,
            1.0,
            90.0,
            True,
        )
        assert tp.side is OrderSide.SELL and sl.side is OrderSide.SELL
        assert tp.strategy_id == sl.strategy_id == MANUAL_OWNER
    finally:
        store.close()


async def test_after_a_level_fills_the_stop_follows_and_is_replaced_before_the_old_goes(tmp_path):
    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        inbox.accept(_set("tp", role="tp", kind="limit", price=120.0, size=0.5))
        inbox.accept(_set("sl", role="sl", kind="market", price=90.0))
        await execute_accepted(control, context)
        resting = _resting(coordinator)
        tp, old_stop = resting["manual_exit:tp"], resting["manual_exit:sl"]
        venue_ids = {
            created["client_order_id"]: f"venue-{n}" for n, created in enumerate(venue.created, 1)
        }

        await coordinator.on_exchange_update(
            venue_order(
                client_order_id=tp.client_order_id,
                order_id=venue_ids[tp.client_order_id],
                order_type=OrderType.LIMIT,
                side=OrderSide.SELL,
                status=OrderStatus.FILLED,
                executed=0.5,
                original=0.5,
            )
        )
        await app._converge_manual_exits(PAIR)

        assert ledger.position(PAIR, MANUAL_OWNER).current_amount == pytest.approx(0.5)
        new_stop = _resting(coordinator)["manual_exit:sl"]
        assert new_stop.amount == pytest.approx(0.5)
        assert new_stop.client_order_id != old_stop.client_order_id
        # Protection first: the new stop was sent, then the old one cancelled.
        assert venue.cancelled[-1] == venue_ids[old_stop.client_order_id]
        # The take profit did its job and is gone: sent again at 120 it would
        # close the rest of the holding too.
        assert "manual_exit:tp" not in _resting(coordinator)
        assert [level.role for level in app._manual_exits.cached(PAIR)] == ["sl"]
    finally:
        store.close()


async def test_a_partly_filled_level_keeps_its_order_and_covers_only_what_is_left(tmp_path):
    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        inbox.accept(_set("tp", role="tp", kind="limit", price=120.0, size=0.5))
        await execute_accepted(control, context)
        tp = _resting(coordinator)["manual_exit:tp"]
        venue_id = {c["client_order_id"]: f"venue-{n}" for n, c in enumerate(venue.created, 1)}
        sent = len(venue.created)

        await coordinator.on_exchange_update(
            venue_order(
                client_order_id=tp.client_order_id,
                order_id=venue_id[tp.client_order_id],
                order_type=OrderType.LIMIT,
                side=OrderSide.SELL,
                status=OrderStatus.PARTIALLY_FILLED,
                executed=0.2,
                original=0.5,
            )
        )
        await app._converge_manual_exits(PAIR)
        await app._converge_manual_exits(PAIR)

        assert ledger.position(PAIR, MANUAL_OWNER).current_amount == pytest.approx(0.8)
        (level,) = app._manual_exits.cached(PAIR)
        assert level.quantity == pytest.approx(0.3)
        assert _resting(coordinator)["manual_exit:tp"].client_order_id == tp.client_order_id
        assert len(venue.created) == sent

        # An internal replacement cancels the rest: only the 0.3 left goes back.
        await coordinator.cancel(tp.client_order_id)
        await coordinator.on_exchange_update(
            venue_order(
                client_order_id=tp.client_order_id,
                order_id=venue_id[tp.client_order_id],
                order_type=OrderType.LIMIT,
                side=OrderSide.SELL,
                status=OrderStatus.CANCELED,
                executed=0.2,
                original=0.5,
            )
        )
        await app._converge_manual_exits(PAIR)
        again = _resting(coordinator)["manual_exit:tp"]
        assert again.client_order_id != tp.client_order_id
        assert again.amount == pytest.approx(0.3)
        assert app._manual_exits.cached(PAIR)[0].quantity == pytest.approx(0.3)

        # The new order's fills count from its own zero.
        venue_id = {c["client_order_id"]: f"venue-{n}" for n, c in enumerate(venue.created, 1)}
        await coordinator.on_exchange_update(
            venue_order(
                client_order_id=again.client_order_id,
                order_id=venue_id[again.client_order_id],
                order_type=OrderType.LIMIT,
                side=OrderSide.SELL,
                status=OrderStatus.PARTIALLY_FILLED,
                executed=0.1,
                original=0.3,
            )
        )
        await app._converge_manual_exits(PAIR)
        await app._converge_manual_exits(PAIR)
        assert app._manual_exits.cached(PAIR)[0].quantity == pytest.approx(0.2)
        assert _resting(coordinator)["manual_exit:tp"].client_order_id == again.client_order_id
    finally:
        store.close()


async def test_an_order_filling_while_its_replacement_already_rests_spends_the_level(tmp_path):
    """A stop dragged near the price: the old one fills before its cancel lands."""

    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        inbox.accept(_set("sl", role="sl", kind="market", price=90.0, size=0.5))
        await execute_accepted(control, context)
        old = _resting(coordinator)["manual_exit:sl"]
        (level,) = app._manual_exits.cached(PAIR)
        inbox.accept(
            _set("move", role="sl", kind="market", price=92.0, size=0.5, exit_id=level.exit_id)
        )
        await execute_accepted(control, context)
        await app._converge_manual_exits(PAIR)
        new = _resting(coordinator)["manual_exit:sl"]
        assert new.client_order_id != old.client_order_id
        assert coordinator.get_order(old.client_order_id).status is ExecutionStatus.CANCEL_PENDING
        venue_id = {c["client_order_id"]: f"venue-{n}" for n, c in enumerate(venue.created, 1)}

        await coordinator.on_exchange_update(
            venue_order(
                client_order_id=old.client_order_id,
                order_id=venue_id[old.client_order_id],
                order_type=OrderType.STOP_MARKET,
                side=OrderSide.SELL,
                status=OrderStatus.FILLED,
                executed=0.5,
                original=0.5,
            )
        )
        await app._converge_manual_exits(PAIR)
        await app._converge_manual_exits(PAIR)

        # The old stop closed the 0.5 the level was for: the level is spent and
        # its replacement goes, so the 0.5 the operator kept stays open.
        assert ledger.position(PAIR, MANUAL_OWNER).current_amount == pytest.approx(0.5)
        assert app._manual_exits.cached(PAIR) == []
        assert coordinator.get_order(new.client_order_id).status is ExecutionStatus.CANCEL_PENDING
    finally:
        store.close()


async def test_a_full_stop_outlives_its_orders_while_anything_is_held(tmp_path):
    """The holding grows, the stop is resent for 1.5, and the old 1.0 fills first."""

    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        inbox.accept(_set("sl", role="sl", kind="market", price=90.0))
        await execute_accepted(control, context)
        old = _resting(coordinator)["manual_exit:sl"]
        await ledger.adopt(PAIR, 0.5, price=100.0, at=NOW, client_order_id="adopt-more")
        await app._converge_manual_exits(PAIR)
        assert _resting(coordinator)["manual_exit:sl"].amount == pytest.approx(1.5)
        venue_id = {c["client_order_id"]: f"venue-{n}" for n, c in enumerate(venue.created, 1)}

        await coordinator.on_exchange_update(
            venue_order(
                client_order_id=old.client_order_id,
                order_id=venue_id[old.client_order_id],
                order_type=OrderType.STOP_MARKET,
                side=OrderSide.SELL,
                status=OrderStatus.FILLED,
                executed=1.0,
                original=1.0,
            )
        )
        await app._converge_manual_exits(PAIR)
        await app._converge_manual_exits(PAIR)

        # A whole-holding level has no quantity to spend: it stays, and the 0.5
        # still held keeps a stop.
        assert ledger.position(PAIR, MANUAL_OWNER).current_amount == pytest.approx(0.5)
        (level,) = app._manual_exits.cached(PAIR)
        assert level.full and level.role == "sl"
        stop = _resting(coordinator)["manual_exit:sl"]
        assert (stop.amount, stop.price) == (pytest.approx(0.5), 90.0)
    finally:
        store.close()


async def test_against_a_strategy_leaning_the_other_way_levels_go_plain_and_flip_back(tmp_path):
    """PAXG, mirrored: the strategy long 1, the operator short 0.002 of their own."""

    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        await ledger.release(PAIR, price=100.0, at=NOW, client_order_id="release")
        await ledger.adopt(PAIR, -0.002, price=100.0, at=NOW, client_order_id="adopt-short")
        inbox.accept(_set("sl", role="sl", kind="market", price=110.0))
        await execute_accepted(control, context)

        stop = _resting(coordinator)["manual_exit:sl"]
        assert stop.side is OrderSide.BUY and stop.amount == pytest.approx(0.002)
        assert stop.reduce_only is False

        # The strategy closes: reduce-only is honest again. The plain stop goes
        # first -- beside its replacement it could fill twice -- then returns.
        await ledger.apply_fill(
            pair=PAIR,
            strategy_id="strategy-a",
            side=OrderSide.SELL,
            quantity=1.0,
            price=100.0,
            at=NOW,
            order_id="flat",
            client_order_id="flat",
        )
        sent = len(venue.created)
        await app._converge_manual_exits(PAIR)
        assert coordinator.get_order(stop.client_order_id).status is ExecutionStatus.CANCEL_PENDING
        assert len(venue.created) == sent
        venue_id = {c["client_order_id"]: f"venue-{n}" for n, c in enumerate(venue.created, 1)}
        await coordinator.on_exchange_update(
            venue_order(
                client_order_id=stop.client_order_id,
                order_id=venue_id[stop.client_order_id],
                order_type=OrderType.STOP_MARKET,
                side=OrderSide.BUY,
                status=OrderStatus.CANCELED,
                executed=0.0,
                original=0.002,
            )
        )
        await app._converge_manual_exits(PAIR)
        assert _resting(coordinator)["manual_exit:sl"].reduce_only is True
    finally:
        store.close()


async def test_against_a_strategy_leaning_the_other_way_both_rest_and_one_fill_moves_the_other(
    tmp_path,
):
    """Plain orders are not netted, so whichever fills first takes the other down with it."""

    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        await ledger.release(PAIR, price=100.0, at=NOW, client_order_id="release")
        await ledger.adopt(PAIR, -0.002, price=100.0, at=NOW, client_order_id="adopt-short")
        inbox.accept(_set("sl", role="sl", kind="market", price=110.0))
        inbox.accept(_set("tp", role="tp", kind="limit", price=90.0, size=0.5))
        await execute_accepted(control, context)

        resting = _resting(coordinator)
        tp, stop = resting["manual_exit:tp"], resting["manual_exit:sl"]
        assert (tp.reduce_only, tp.amount) == (False, pytest.approx(0.001))
        assert (stop.reduce_only, stop.amount) == (False, pytest.approx(0.002))
        assert all(row["not_sent"] is None for row in app._manual_exits.observation(PAIR))
        venue_id = {c["client_order_id"]: f"venue-{n}" for n, c in enumerate(venue.created, 1)}

        await coordinator.on_exchange_update(
            venue_order(
                client_order_id=tp.client_order_id,
                order_id=venue_id[tp.client_order_id],
                order_type=OrderType.LIMIT,
                side=OrderSide.BUY,
                status=OrderStatus.FILLED,
                executed=0.001,
                original=0.001,
            )
        )
        sent = len(venue.created)
        await app._converge_manual_exits(PAIR)

        # The plain stop for 0.002 would now open a long of 0.001: it goes first,
        # and nothing is sent beside it.
        assert ledger.position(PAIR, MANUAL_OWNER).current_amount == pytest.approx(0.001)
        assert coordinator.get_order(stop.client_order_id).status is ExecutionStatus.CANCEL_PENDING
        assert len(venue.created) == sent
        await coordinator.on_exchange_update(
            venue_order(
                client_order_id=stop.client_order_id,
                order_id=venue_id[stop.client_order_id],
                order_type=OrderType.STOP_MARKET,
                side=OrderSide.BUY,
                status=OrderStatus.CANCELED,
                executed=0.0,
                original=0.002,
            )
        )
        await app._converge_manual_exits(PAIR)
        resting = _resting(coordinator)
        assert set(resting) == {"manual_exit:sl"}
        assert (resting["manual_exit:sl"].reduce_only, resting["manual_exit:sl"].amount) == (
            False,
            pytest.approx(0.001),
        )
    finally:
        store.close()


async def test_a_stop_the_venue_will_not_hold_is_alerted_once(tmp_path):
    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        venue.create_order = AsyncMock(side_effect=RuntimeError("too many conditional orders"))
        inbox.accept(_set("sl", role="sl", kind="market", price=90.0))
        await execute_accepted(control, context)
        await app._converge_manual_exits(PAIR)

        alerts = [
            call.args
            for call in app._state_notifier.notify.await_args_list
            if "manual stop loss" in call.args[1]
        ]
        assert len(alerts) == 1
        level, message = alerts[0]
        assert level == "warning"
        assert "too many conditional orders" in message and "no stop" in message
    finally:
        store.close()


async def test_a_stop_too_small_for_the_venue_is_alerted_once_not_every_pass(tmp_path):
    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        await ledger.release(PAIR, price=100.0, at=NOW, client_order_id="release")
        await ledger.adopt(PAIR, 0.0005, price=100.0, at=NOW, client_order_id="dust")
        inbox.accept(_set("sl", role="sl", kind="market", price=90.0))
        await execute_accepted(control, context)
        await app._converge_manual_exits(PAIR)
        await app._converge_manual_exits(PAIR)

        alerts = [
            call.args[1]
            for call in app._state_notifier.notify.await_args_list
            if "manual stop loss" in call.args[1]
        ]
        assert len(alerts) == 1 and "minimum quantity" in alerts[0]
        assert _resting(coordinator) == {}
    finally:
        store.close()


async def test_when_the_holding_is_gone_every_level_and_its_order_goes(tmp_path):
    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        inbox.accept(_set("sl", role="sl", kind="market", price=90.0))
        await execute_accepted(control, context)
        created = len(venue.cancelled)

        inbox.accept(
            parse_command(
                {"request_id": "release", "action": "release_manual", "instrument_id": PAIR}
            )
        )
        await execute_accepted(control, context)

        assert inbox.get("release")["status"] == "completed", inbox.get("release")
        assert len(venue.cancelled) == created + 1
        assert await app._manual_exits.levels(PAIR) == []
    finally:
        store.close()


async def test_levels_refuse_what_cannot_be_held(tmp_path):
    store, _, venue, _, context, inbox, control, _ = await _exits_setup(tmp_path)
    try:
        inbox.accept(_set("tp1", role="tp", kind="limit", price=120.0, size=0.7))
        inbox.accept(_set("tp2", role="tp", kind="limit", price=130.0, size=0.5))
        inbox.accept(_set("sl1", role="sl", kind="market", price=90.0))
        inbox.accept(_set("sl2", role="sl", kind="market", price=80.0))
        inbox.accept(_set("dust", role="tp", kind="limit", price=140.0, size=0.0005))
        inbox.accept(_set("missing", exit_id="nope", role="tp", kind="limit", price=140.0))
        await execute_accepted(control, context)

        assert inbox.get("tp1")["status"] == "completed"
        assert inbox.get("tp2")["error"]["code"] == "exits_exceed_holding"
        assert inbox.get("sl1")["status"] == "completed"
        assert inbox.get("sl2")["error"]["code"] == "full_level_exists"
        assert inbox.get("dust")["error"]["code"] == "below_venue_minimum"
        assert inbox.get("missing")["error"]["code"] == "exit_not_found"
    finally:
        store.close()


async def test_a_dragged_level_moves_in_place_and_a_refused_one_is_not_resent(tmp_path):
    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        inbox.accept(_set("sl", role="sl", kind="market", price=90.0))
        await execute_accepted(control, context)
        (level,) = await app._manual_exits.levels(PAIR)

        inbox.accept(_set("drag", exit_id=level.exit_id, role="tp", kind="market", price=95.0))
        await execute_accepted(control, context)
        (moved,) = await app._manual_exits.levels(PAIR)
        assert (moved.exit_id, moved.role, moved.price) == (level.exit_id, "sl", 95.0)

        sent = len(venue.created)
        venue.create_order = AsyncMock(side_effect=RuntimeError("venue said no"))
        inbox.accept(_set("again", exit_id=level.exit_id, role="sl", kind="market", price=94.0))
        await execute_accepted(control, context)
        refused = (await app._manual_exits.levels(PAIR))[0].refused
        assert refused is not None
        await app._converge_manual_exits(PAIR)
        await app._converge_manual_exits(PAIR)
        assert venue.create_order.await_count == 1
        assert len(venue.created) == sent
    finally:
        store.close()


async def test_an_entrys_levels_rest_once_it_fills_sized_by_what_it_filled(tmp_path):
    from ohlryn.application.live.control_runner import ManualInstruments

    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        control.manual_instruments = ManualInstruments(
            refusal=lambda _instrument: None,
            prepare=AsyncMock(),
            leverage=lambda _instrument, _requested, _context: 1,
            attach=app._attach_manual_exits,
        )
        inbox.accept(_set("sl-old", role="sl", kind="market", price=90.0))
        inbox.accept(
            parse_command(
                {
                    "request_id": "add",
                    "action": "manual_entry",
                    "strategy_id": MANUAL_OWNER,
                    "instrument_id": PAIR,
                    "side": "long",
                    "amount": 1.0,
                    "exits": [
                        {"role": "tp", "kind": "limit", "price": 120.0, "size": 0.5},
                        {"role": "sl", "kind": "market", "price": 85.0},
                    ],
                }
            )
        )
        await execute_accepted(control, context)
        (entry,) = [
            o
            for o in coordinator.pending_orders(PAIR, strategy_id=MANUAL_OWNER)
            if o.role is ExecutionOrderRole.PRIMARY
        ]
        await coordinator.on_exchange_update(
            venue_order(
                client_order_id=entry.client_order_id,
                order_id=f"venue-{len(venue.created)}",
                order_type=OrderType.MARKET,
                side=OrderSide.BUY,
                status=OrderStatus.FILLED,
                executed=1.0,
                original=1.0,
            )
        )
        await app._converge_manual_exits(PAIR)

        levels = await app._manual_exits.levels(PAIR)
        (tp,) = [level for level in levels if level.role == "tp"]
        stops = [level for level in levels if level.role == "sl"]
        # Half of the 1.0 the entry filled; the entry's whole-holding stop
        # replaced the one already there rather than resting beside it.
        assert tp.quantity == pytest.approx(0.5)
        assert [(stop.price, stop.full) for stop in stops] == [(85.0, True)]
    finally:
        store.close()


async def test_an_entry_filling_more_grows_its_levels_without_undoing_what_they_closed(tmp_path):
    from ohlryn.application.live.control_runner import ManualInstruments

    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        await ledger.release(PAIR, price=100.0, at=NOW, client_order_id="release")
        control.manual_instruments = ManualInstruments(
            refusal=lambda _instrument: None,
            prepare=AsyncMock(),
            leverage=lambda _instrument, _requested, _context: 1,
            attach=app._attach_manual_exits,
        )
        inbox.accept(
            parse_command(
                {
                    "request_id": "entry",
                    "action": "manual_entry",
                    "strategy_id": MANUAL_OWNER,
                    "instrument_id": PAIR,
                    "side": "long",
                    "amount": 1.0,
                    "order_type": "limit",
                    "price": 95.0,
                    "exits": [{"role": "tp", "kind": "limit", "price": 120.0, "size": 0.5}],
                }
            )
        )
        await execute_accepted(control, context)
        (entry,) = [
            o
            for o in coordinator.pending_orders(PAIR, strategy_id=MANUAL_OWNER)
            if o.role is ExecutionOrderRole.PRIMARY
        ]

        def venue_id(client_order_id):
            ids = {c["client_order_id"]: f"venue-{n}" for n, c in enumerate(venue.created, 1)}
            return ids[client_order_id]

        entry_venue_id = venue_id(entry.client_order_id)

        async def entry_fills(executed, status):
            await coordinator.on_exchange_update(
                venue_order(
                    client_order_id=entry.client_order_id,
                    order_id=entry_venue_id,
                    order_type=OrderType.LIMIT,
                    side=OrderSide.BUY,
                    status=status,
                    executed=executed,
                    original=1.0,
                )
            )
            await app._converge_manual_exits(PAIR)

        await entry_fills(0.4, OrderStatus.PARTIALLY_FILLED)
        tp = _resting(coordinator)["manual_exit:tp"]
        assert tp.amount == pytest.approx(0.2)
        await coordinator.on_exchange_update(
            venue_order(
                client_order_id=tp.client_order_id,
                order_id=venue_id(tp.client_order_id),
                order_type=OrderType.LIMIT,
                side=OrderSide.SELL,
                status=OrderStatus.PARTIALLY_FILLED,
                executed=0.1,
                original=0.2,
            )
        )
        await app._converge_manual_exits(PAIR)
        assert app._manual_exits.cached(PAIR)[0].quantity == pytest.approx(0.1)

        # The entry's last 0.6 adds 0.3 to the 0.1 still to close -- not the
        # 0.5 of the whole entry, which would undo the 0.1 already closed.
        await entry_fills(1.0, OrderStatus.FILLED)
        assert app._manual_exits.cached(PAIR)[0].quantity == pytest.approx(0.4)
    finally:
        store.close()


async def test_an_exit_level_needs_a_manual_holding_and_a_strategy_entry_takes_none(tmp_path):
    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        await ledger.release(PAIR, price=100.0, at=NOW + timedelta(seconds=1), client_order_id="r")
        inbox.accept(_set("none", role="sl", kind="market", price=90.0))
        inbox.accept(
            parse_command(
                {
                    "request_id": "strategy-exits",
                    "action": "manual_add",
                    "strategy_id": "strategy-a",
                    "instrument_id": PAIR,
                    "stake_amount": 10,
                    "exits": [{"role": "sl", "kind": "market", "price": 90.0}],
                }
            )
        )
        await execute_accepted(control, context)

        assert inbox.get("none")["error"]["code"] == "manual_not_held"
        assert inbox.get("strategy-exits")["error"]["code"] == "exits_require_manual_owner"
    finally:
        store.close()


# --- the risk at the stops, as a history ------------------------------------


def test_stops_risk_what_they_would_cost_nearest_the_entry_first():
    from ohlryn.application.live.manual_risk import stop_risk

    holding = _holding(1.0)
    assessed = stop_risk(holding, [_level("near", "sl", 95.0, 0.4), _level("rest", "sl", 90.0)])

    # 0.4 at 95 and the remaining 0.6 at 90: 0.4*5 + 0.6*10.
    assert assessed.risk == pytest.approx(8.0)
    assert assessed.coverage == pytest.approx(1.0)
    assert [stop["quantity"] for stop in assessed.stops] == [pytest.approx(0.4), pytest.approx(0.6)]


def test_a_stop_past_the_entry_locks_profit_and_no_stop_states_no_risk():
    from ohlryn.application.live.manual_risk import stop_risk

    short = _holding(2.0, side=PositionSide.SHORT, entry=100.0)
    assert stop_risk(short, [_level("sl", "sl", 98.0)]).risk == pytest.approx(-4.0)
    unprotected = stop_risk(short, [_level("tp", "tp", 90.0, kind="limit")])
    assert unprotected.risk is None and unprotected.coverage == 0.0


async def test_every_change_of_the_holding_appends_its_risk_and_the_history_outlives_it(
    tmp_path,
):
    from ohlryn.application.live.manual_risk import ManualRiskRecorder

    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        app._manual_risk = ManualRiskRecorder(
            record=store.record_manual_risk_event,
            levels=app._manual_exits.working,
            account=lambda: (1000.0, 50.0),
            mark=lambda _symbol: 100.0,
        )
        ledger.on_manual_change = app._manual_holding_changed
        position_id = ledger.position(PAIR, MANUAL_OWNER).id

        inbox.accept(_set("sl", role="sl", kind="market", price=90.0))
        await execute_accepted(control, context)
        (stop,) = await app._manual_exits.levels(PAIR)
        inbox.accept(_set("move", exit_id=stop.exit_id, role="sl", kind="market", price=95.0))
        await execute_accepted(control, context)
        await ledger.adopt(
            PAIR, 0.5, price=100.0, at=NOW + timedelta(minutes=1), client_order_id="more"
        )
        await ledger.release(
            PAIR, price=100.0, at=NOW + timedelta(minutes=2), client_order_id="gone"
        )

        events = await store.manual_risk_events(position_id=position_id)
        assert [(e["kind"], e["cause"]) for e in events] == [
            ("sl_set", "dashboard"),
            ("sl_moved", "dashboard"),
            ("quantity", "registered"),
            ("closed", "released"),
        ]
        first, moved, grown, closed = events
        assert first["risk"] == pytest.approx(10.0)
        assert first["risk_pct_capital"] == pytest.approx(0.01)
        assert first["risk_pct_equity"] == pytest.approx(10.0 / 1050.0)
        assert moved["risk"] == pytest.approx(5.0)
        assert (grown["quantity"], grown["risk"]) == (pytest.approx(1.5), pytest.approx(5.0))
        assert closed["quantity"] == 0.0 and closed["risk"] is None
        # The next holding is a new position with its own history.
        await ledger.adopt(
            PAIR, 0.3, price=100.0, at=NOW + timedelta(minutes=3), client_order_id="new"
        )
        reopened = ledger.position(PAIR, MANUAL_OWNER).id
        assert reopened != position_id
        assert len(await store.manual_risk_events(position_id=position_id)) == 4
        (opened,) = await store.manual_risk_events(position_id=reopened)
        assert (opened["kind"], opened["cause"], opened["risk"]) == ("opened", "registered", None)
    finally:
        store.close()


def test_a_ledger_made_before_the_risk_history_gains_its_table_on_open(tmp_path):
    import sqlite3

    from ohlryn.application.live.trade_store import SqliteTradeStore

    path = tmp_path / "trades.db"
    SqliteTradeStore(path).close()
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE manual_risk_events")
    reopened = SqliteTradeStore(path)
    try:
        tables = {
            row[0]
            for row in reopened._connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "manual_risk_events" in tables
    finally:
        reopened.close()


@pytest.mark.parametrize("status", [OrderStatus.CANCELED, OrderStatus.EXPIRED])
@pytest.mark.parametrize("executed", [0.0, 0.2])
async def test_venue_canceled_level_is_forgotten_and_not_resubmitted_after_reload(
    tmp_path, status, executed
):
    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        inbox.accept(_set("sl", role="sl", kind="market", price=90.0))
        await execute_accepted(control, context)
        stop = _resting(coordinator)["manual_exit:sl"]
        created = len(venue.created)
        await coordinator.on_exchange_update(
            venue_order(
                client_order_id=stop.client_order_id,
                order_id=stop.order_id,
                status=status,
                executed=executed,
                original=stop.amount,
            )
        )
        await app._converge_manual_exits(PAIR)
        assert app._manual_exits.observation(PAIR) == []
        assert len(venue.created) == created
        app._manual_exits._cache.clear()
        await app._manual_exits.load()
        await app._converge_manual_exits(PAIR)
        assert app._manual_exits.cached(PAIR) == []
        assert len(venue.created) == created
    finally:
        store.close()


async def test_external_tp_is_read_only_and_tracks_complete_venue_snapshots(tmp_path):
    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        external = replace(
            venue_order(
                client_order_id="venue-app",
                order_id="external-tp",
                order_type=OrderType.TAKE_PROFIT_MARKET,
                side=OrderSide.SELL,
                status=OrderStatus.PENDING,
                executed=0,
                original=0.4,
            ),
            price=120.0,
            symbol=PAIR,
        )
        app._instrument_symbols = InstrumentSymbols.bind([PAIR], lambda _: "BTCUSDT")
        external = replace(external, symbol="BTCUSDT")
        before = len(venue.created)
        app._remember_external_orders(coordinator, [external], complete=True)
        rows = app._manual_exits.observation(PAIR)
        assert [(row["role"], row["price"], row["quantity"], row["source"]) for row in rows] == [
            ("tp", 120.0, 0.4, "venue")
        ]
        assert rows[0]["covers"] == 0  # account order, ownership not established
        assert app._manual_exits.working(PAIR) == []
        await app._converge_manual_exits(PAIR)
        assert len(venue.created) == before
        assert coordinator.get_order("venue-app") is None
        app._remember_external_orders(coordinator, [], complete=False)
        assert len(app._manual_exits.observation(PAIR)) == 1  # partial read is not absence
        app._remember_external_orders(coordinator, [], complete=True)
        assert app._manual_exits.observation(PAIR) == []
    finally:
        store.close()


async def test_risk_uses_only_the_quantity_still_resting_on_the_venue(tmp_path):
    from ohlryn.application.live.manual_risk import stop_risk

    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        inbox.accept(_set("sl", role="sl", kind="market", price=90.0))
        await execute_accepted(control, context)
        holding = ledger.position(PAIR, MANUAL_OWNER)
        assert stop_risk(holding, app._manual_exits.working(PAIR)).coverage == 1
        stop = _resting(coordinator)["manual_exit:sl"]
        await coordinator.on_exchange_update(
            venue_order(
                client_order_id=stop.client_order_id,
                order_id=stop.order_id,
                status=OrderStatus.CANCELED,
                executed=0,
                original=stop.amount,
            )
        )
        assert stop_risk(holding, app._manual_exits.working(PAIR)).risk is None
    finally:
        store.close()


@pytest.mark.parametrize(
    "changes",
    [
        {"side": OrderSide.BUY},
        {"position_side": ExchangePositionSide.SHORT},
        {"status": OrderStatus.CANCELED},
        {"type": OrderType.LIMIT},
        {"conditional_triggered": True},
        {"symbol": "ETHUSDT"},
        {"price": float("nan")},
    ],
)
async def test_unrelated_or_ended_external_orders_are_not_manual_exit_observations(
    tmp_path, changes
):
    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        order = replace(
            venue_order(
                client_order_id="external",
                order_id="external",
                status=OrderStatus.PENDING,
                executed=0,
                original=0.4,
            ),
            **{"symbol": PAIR, **changes},
        )
        app._manual_exits.observe_venue_orders([order])
        assert app._manual_exits.observation(PAIR) == []
    finally:
        store.close()


async def test_close_all_venue_tp_is_visible_without_inventing_its_quantity(tmp_path):
    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        order = replace(
            venue_order(
                client_order_id="external",
                order_id="external",
                order_type=OrderType.TAKE_PROFIT_MARKET,
                status=OrderStatus.PENDING,
                executed=0,
                original=0,
            ),
            symbol=PAIR,
            close_position=True,
        )
        app._manual_exits.observe_venue_orders([order])
        (row,) = app._manual_exits.observation(PAIR)
        assert row["quantity"] is None
        assert row["source"] == "venue" and row["covers"] == 0
    finally:
        store.close()


async def test_advisory_audit_updates_tp_view_without_changing_entry_holds(tmp_path):
    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        order = replace(
            venue_order(
                client_order_id="external",
                order_id="external",
                order_type=OrderType.TAKE_PROFIT_MARKET,
                status=OrderStatus.PENDING,
                executed=0,
                original=0.4,
            ),
            symbol=PAIR,
            price=120,
        )
        app._remember_external_orders(coordinator, [order], advisory=True)
        assert app._manual_exits.observation(PAIR)[0]["price"] == 120
        assert app._unowned_conditionals == {}
        app._remember_external_orders(coordinator, [replace(order, price=125)], advisory=True)
        assert app._manual_exits.observation(PAIR)[0]["price"] == 125
        unlisted = app._remember_external_orders(coordinator, [], advisory=True)
        assert len(app._manual_exits.observation(PAIR)) == 1
        app._composition.venue.get_open_orders_strict = AsyncMock(return_value=[])
        app._composition.venue.get_open_orders_strict.side_effect = RuntimeError("offline")
        await app._confirm_conditionals_gone(coordinator, unlisted)
        assert app._manual_exits.observation(PAIR)[0]["price"] == 125
        app._composition.venue.get_open_orders_strict.side_effect = None
        await app._confirm_conditionals_gone(coordinator, unlisted)
        assert app._manual_exits.observation(PAIR) == []
    finally:
        store.close()


async def test_triggered_managed_stop_is_not_counted_as_resting_protection(tmp_path):
    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        inbox.accept(_set("sl", role="sl", kind="market", price=90))
        await execute_accepted(control, context)
        stop = _resting(coordinator)["manual_exit:sl"]
        await coordinator.on_exchange_update(
            replace(
                venue_order(
                    client_order_id=stop.client_order_id,
                    order_id=stop.order_id,
                    status=OrderStatus.PENDING,
                    executed=0,
                    original=stop.amount,
                ),
                conditional_triggered=True,
            )
        )
        assert app._manual_exits.working(PAIR) == []
    finally:
        store.close()


async def test_external_stop_cancellation_records_unprotected_risk(tmp_path, monkeypatch):
    from ohlryn.application.live.manual_risk import ManualRiskRecorder

    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        app._manual_risk = ManualRiskRecorder(
            record=store.record_manual_risk_event,
            levels=app._manual_exits.working,
            account=lambda: (1000, 0),
            mark=lambda _: 100,
        )
        inbox.accept(_set("sl", role="sl", kind="market", price=90))
        await execute_accepted(control, context)
        stop = _resting(coordinator)["manual_exit:sl"]
        done = await coordinator.on_exchange_update(
            venue_order(
                client_order_id=stop.client_order_id,
                order_id=stop.order_id,
                status=OrderStatus.CANCELED,
                executed=0,
                original=stop.amount,
            )
        )
        # A status may precede its fill projection. Neither the desired level
        # nor its removal history changes until that projection has settled.
        with monkeypatch.context() as patch:
            patch.setattr(coordinator, "has_pending_fill_projection", lambda _: True)
            await app._converge_manual_exits(PAIR)
            assert app._manual_exits.cached(PAIR)
            events = await store.manual_risk_events(
                position_id=ledger.position(PAIR, MANUAL_OWNER).id
            )
            assert len(events) == 1
        await app._after_order_change(PAIR, done)
        await app._after_order_change(PAIR, done)
        events = await store.manual_risk_events(position_id=ledger.position(PAIR, MANUAL_OWNER).id)
        assert [(event["kind"], event["cause"], event["risk"]) for event in events] == [
            ("sl_set", "dashboard", 10),
            ("sl_removed", "venue_app", None),
        ]
    finally:
        store.close()


async def test_operator_can_cancel_one_external_tp_without_adopting_it(tmp_path):
    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        external = replace(
            venue_order(
                client_order_id="venue-app",
                order_id="external-tp",
                order_type=OrderType.TAKE_PROFIT_MARKET,
                status=OrderStatus.PENDING,
                executed=0,
                original=0.4,
            ),
            symbol=PAIR,
            price=120,
        )
        app._remember_external_orders(coordinator, [external], complete=True)
        target = app._composition.venue
        target.get_open_orders_strict = AsyncMock(side_effect=[[external], []])
        target.cancel_algo_order = AsyncMock(return_value={})
        request = parse_command(
            {
                "request_id": "cancel-external",
                "action": "manual_venue_exit_cancel",
                "instrument_id": PAIR,
                "venue_order_id": "external-tp",
                "client_order_id": "venue-app",
            }
        )
        control.handlers["manual_venue_exit_cancel"] = app._manual_venue_exit_cancel
        inbox.accept(request)
        await execute_accepted(control, context)
        assert inbox.get("cancel-external")["status"] == "completed"
        target.cancel_algo_order.assert_awaited_once_with(symbol=PAIR, algo_id="external-tp")
        assert coordinator.get_order("venue-app") is None
        assert app._manual_exits.observation(PAIR) == []
        observed = await store.account_order(PAIR, external.order_family, external.order_id)
        assert observed["origin"] == "venue_external"
        assert observed["actions"] == [
            {
                "request_id": "cancel-external",
                "action": "cancel",
                "via": "manual_tab",
                "at": NOW.isoformat(),
                "status": "completed",
            }
        ]
    finally:
        store.close()


@pytest.mark.parametrize(
    "case",
    [
        "disabled",
        "managed",
        "wrong_id",
        "wrong_side",
        "triggered",
        "read_failed",
        "lost_ack",
        "still_open",
    ],
)
async def test_external_exit_cancel_is_exact_and_uncertain_attempts_are_not_retried(tmp_path, case):
    store, ledger, venue, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        external = replace(
            venue_order(
                client_order_id="external",
                order_id="outside",
                order_type=OrderType.TAKE_PROFIT_MARKET,
                status=OrderStatus.PENDING,
                executed=0,
                original=0.4,
            ),
            symbol=PAIR,
            price=120,
        )
        if case == "managed":
            external = replace(external, client_order_id="protector")
        if case == "wrong_side":
            external = replace(external, side=OrderSide.BUY)
        if case == "triggered":
            external = replace(external, conditional_triggered=True)
        target = app._composition.venue
        target.get_open_orders_strict = AsyncMock(
            side_effect=[[external], [external] if case == "still_open" else []]
        )
        if case == "read_failed":
            target.get_open_orders_strict.side_effect = RuntimeError("offline")
        target.cancel_algo_order = AsyncMock(
            side_effect=TimeoutError() if case == "lost_ack" else None
        )
        request = parse_command(
            {
                "request_id": "cancel-once",
                "action": "manual_venue_exit_cancel",
                "instrument_id": PAIR,
                "venue_order_id": "other" if case == "wrong_id" else "outside",
                "client_order_id": external.client_order_id,
            }
        )
        control.handlers["manual_venue_exit_cancel"] = app._manual_venue_exit_cancel
        inbox.accept(request)
        active_context = replace(context, orders_enabled=False) if case == "disabled" else context
        await execute_accepted(control, active_context)
        await control.execute("cancel-once", active_context)
        attempted = case in ("lost_ack", "still_open")
        assert inbox.get("cancel-once")["status"] == ("uncertain" if attempted else "rejected")
        assert target.cancel_algo_order.await_count == (1 if attempted else 0)
    finally:
        store.close()
