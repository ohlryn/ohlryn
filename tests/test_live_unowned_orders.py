"""A venue order this run does not own is reported; only a conditional one holds entries back.

An operator's manual order rests on the same symbol a strategy trades. The run
names it and leaves it alone, and the strategy still enters. A stop someone
else left there is different: it can fire on the position a new entry opens
and close it behind the ledger's back -- the 2026-10-04 incident -- so it holds
back exposure-increasing orders on its symbol until a complete read shows it
gone. The account disagreeing with the strategies' positions holds them back as
well, as before.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _execution_doubles import exchange_order
from _live_driver_fixtures import PAIR
from test_live_protection_runner import STRATEGY_ID, _Run
from test_live_runner import _enabled_config

from ohlryn.application.live.composition import compose_live_run
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.handler import CancelOrder, SubmitOrder
from ohlryn.application.live.runner import LiveApplication
from ohlryn.live import (
    InstrumentSymbols,
    OrderIntent,
    OrderSide,
    OrderStatus,
    StrategyRisk,
    SystemClock,
)
from ohlryn.live._order_identity import new_grid_order_id
from ohlryn.models.trade import OrderType


def _bound(run: _Run) -> str:
    """Bind the run's symbols as a started run does; answer the venue's spelling."""

    run.app._instrument_symbols = InstrumentSymbols.bind([PAIR], run.venue.clean_symbol)
    return run.venue.clean_symbol(PAIR)


def _unowned(run: _Run, order_type: OrderType, *, venue_id: str = "venue-1"):
    """An order someone else rests on the run's symbol, as the venue lists it."""

    return replace(
        exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0, order_type=order_type),
        symbol=_bound(run),
        client_order_id=f"someone-{venue_id}",
        order_id=venue_id,
    )


def _entries(run: _Run) -> list:
    return [
        order
        for order in run.venue.orders.values()
        if order.type is OrderType.MARKET
        and run.coordinator.get_order(order.client_order_id).strategy_id == STRATEGY_ID
    ]


async def test_an_unowned_plain_order_on_the_symbol_does_not_hold_back_an_entry(
    tmp_path, monkeypatch, demo_credentials
) -> None:
    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.driver.start(run.context())
    run.app._remember_external_orders(run.coordinator, [_unowned(run, OrderType.LIMIT)])

    await run.tick()

    assert len(_entries(run)) == 1


async def test_an_unowned_conditional_order_on_the_symbol_holds_back_an_entry(
    tmp_path, monkeypatch, demo_credentials
) -> None:
    """Listed in the venue's spelling, held against the configured one."""

    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.driver.start(run.context())
    run.app._remember_external_orders(run.coordinator, [_unowned(run, OrderType.STOP_MARKET)])

    await run.tick()

    assert _entries(run) == []


async def test_a_complete_read_without_the_conditional_order_lets_entries_through(
    tmp_path, monkeypatch, demo_credentials
) -> None:
    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.driver.start(run.context())
    run.app._remember_external_orders(run.coordinator, [_unowned(run, OrderType.STOP_MARKET)])

    run.app._remember_external_orders(run.coordinator, [], complete=True)
    await run.tick()

    assert len(_entries(run)) == 1


async def test_verified_bounded_manual_tp_allows_strategy_entry_without_cancelling_tp(
    tmp_path, monkeypatch, demo_credentials
):
    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.ledger.adopt(PAIR, 1, price=100, at=run.now, client_order_id="manual")
    run.app._live_context = run.context()
    await run.driver.start(run.context())
    tp = replace(
        _unowned(run, OrderType.TAKE_PROFIT_MARKET),
        side=OrderSide.SELL,
        orig_qty=0.1,
        exec_qty=0,
        reduce_only=True,
        close_position_known=True,
        position_side_known=True,
    )
    run.app._remember_external_orders(run.coordinator, [tp])
    run.app._external_account_orders[(PAIR, tp.order_family, tp.order_id)] = {
        "owner": "manual",
        "origin": "venue_external",
        "identity_complete": True,
        "client_order_id": tp.client_order_id,
    }
    await run.tick()
    assert len(_entries(run)) == 1
    assert any(symbol == PAIR for symbol, *_ in run.app._unowned_conditionals)
    assert run.ledger.position(PAIR, "manual").current_amount == 1


async def test_a_permitted_manual_protector_is_rechecked_after_a_manual_fill_once(
    tmp_path, monkeypatch, demo_credentials
):
    """A Manual reduction after an exception entry must alarm before the TP can flip it."""

    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    notifier = SimpleNamespace(notify=AsyncMock())
    run.app._state_notifier = notifier
    run.ledger.on_manual_change = run.app._manual_holding_changed
    await run.ledger.adopt(PAIR, 1, price=100, at=run.now, client_order_id="manual")
    run.app._live_context = run.context()
    await run.driver.start(run.context())
    tp = replace(
        _unowned(run, OrderType.TAKE_PROFIT_MARKET),
        side=OrderSide.SELL,
        orig_qty=1,
        exec_qty=0,
        reduce_only=True,
        close_position_known=True,
        position_side_known=True,
    )
    run.app._remember_external_orders(run.coordinator, [tp])
    run.app._external_account_orders[(PAIR, tp.order_family, tp.order_id)] = {
        "owner": "manual",
        "origin": "venue_external",
        "identity_complete": True,
        "client_order_id": tp.client_order_id,
    }

    await run.tick()
    assert len(_entries(run)) == 1
    await run.app._scheduler.run_due(run.now)
    notifier.notify.assert_not_awaited()

    await run.ledger.apply_fill(
        pair=PAIR,
        strategy_id="manual",
        side=OrderSide.SELL,
        quantity=0.8,
        price=100,
        at=run.now,
        order_id="manual-reduce",
        client_order_id="manual-reduce",
        order_type=OrderType.MARKET,
    )
    await run.app._scheduler.run_due(run.now)

    notifier.notify.assert_awaited_once()
    _level, message = notifier.notify.await_args.args
    assert PAIR in message and "manual_protection_quantity_exceeds_holding" in message
    assert "not changed" in message

    blocked = await run.app._route(
        run.coordinator,
        run.safety,
        SubmitOrder(
            OrderIntent(
                client_order_id="blocked-after-manual-reduce",
                symbol=PAIR,
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                amount=0.1,
                strategy_id=STRATEGY_ID,
                logical_risk=StrategyRisk.INCREASE,
            )
        ),
        run.now,
    )
    assert blocked is False

    await run.ledger.apply_fill(
        pair=PAIR,
        strategy_id="manual",
        side=OrderSide.SELL,
        quantity=0.1,
        price=100,
        at=run.now,
        order_id="manual-reduce-again",
        client_order_id="manual-reduce-again",
        order_type=OrderType.MARKET,
    )
    await run.app._scheduler.run_due(run.now)
    notifier.notify.assert_awaited_once()


async def test_an_account_audit_rechecks_a_permitted_manual_protector_once(
    tmp_path, monkeypatch, demo_credentials
):
    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    notifier = SimpleNamespace(notify=AsyncMock())
    run.app._state_notifier = notifier
    await run.ledger.adopt(PAIR, 1, price=100, at=run.now, client_order_id="manual")
    run.app._live_context = run.context()
    tp = replace(
        _unowned(run, OrderType.TAKE_PROFIT_MARKET),
        side=OrderSide.SELL,
        orig_qty=0.1,
        exec_qty=0,
        reduce_only=True,
        close_position_known=True,
        position_side_known=True,
    )
    run.app._remember_external_orders(run.coordinator, [tp])
    run.app._external_account_orders[(PAIR, tp.order_family, tp.order_id)] = {
        "owner": "manual",
        "origin": "venue_external",
        "identity_complete": True,
        "client_order_id": tp.client_order_id,
    }
    admitted = await run.app._route(
        run.coordinator,
        run.safety,
        SubmitOrder(
            OrderIntent(
                client_order_id="entry-before-protection-growth",
                symbol=PAIR,
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                amount=0.1,
                strategy_id=STRATEGY_ID,
                logical_risk=StrategyRisk.INCREASE,
            )
        ),
        run.now,
    )
    assert admitted is True
    expanded = replace(tp, orig_qty=1.2)

    async def open_orders(*_args, **_kwargs):
        return [expanded]

    monkeypatch.setattr(run.venue, "get_open_orders", open_orders)
    monkeypatch.setattr(run.app, "_reconcile_positions", AsyncMock())
    await run.app._observe_account(run.coordinator, run.ledger)
    await run.app._observe_account(run.coordinator, run.ledger)

    alerts = [
        call.args[1]
        for call in notifier.notify.await_args_list
        if "manual_protection_quantity_exceeds_holding" in call.args[1]
    ]
    assert len(alerts) == 1, notifier.notify.await_args_list


@pytest.mark.parametrize("strict_answer", ["still-listed", "gone", "fails"])
async def test_a_partial_read_asks_a_complete_one_before_releasing_the_hold(
    tmp_path, monkeypatch, demo_credentials, strict_answer
) -> None:
    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.driver.start(run.context())
    stop = _unowned(run, OrderType.STOP_MARKET)
    run.app._remember_external_orders(run.coordinator, [stop])
    asked: list[str | None] = []

    async def strict(symbol=None):
        asked.append(symbol)
        if strict_answer == "fails":
            raise TimeoutError("the conditional order endpoint did not answer")
        return [stop] if strict_answer == "still-listed" else []

    monkeypatch.setattr(run.venue, "get_open_orders_strict", strict)

    # A non-strict read that left the conditional half out.
    unlisted = run.app._remember_external_orders(run.coordinator, [])
    await run.app._confirm_conditionals_gone(run.coordinator, unlisted)
    await run.tick()

    assert asked == [PAIR]
    assert len(_entries(run)) == (1 if strict_answer == "gone" else 0)


def _venue_lists(monkeypatch, run: _Run, listed: list) -> None:
    """Have the venue's plain and complete open-order reads both list ``listed``."""

    async def plain(symbol=None, *, retry_rate_limit=True):
        return list(listed)

    async def strict(symbol=None):
        return list(listed)

    monkeypatch.setattr(run.venue, "get_open_orders", plain)
    monkeypatch.setattr(run.venue, "get_open_orders_strict", strict)


async def test_the_account_audit_holds_and_then_releases_through_its_own_reads(
    tmp_path, monkeypatch, demo_credentials
) -> None:
    """The operator cancels the stop; the next audit lets entries through again."""

    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.driver.start(run.context())
    listed = [_unowned(run, OrderType.STOP_MARKET)]
    _venue_lists(monkeypatch, run, listed)

    await run.app._observe_account(run.coordinator, run.ledger)
    await run.tick()
    assert _entries(run) == []

    listed.clear()
    await run.app._observe_account(run.coordinator, run.ledger)
    assert run.app._unowned_conditionals == {}
    # The held entry was this candle's decision; the next candle decides again.
    run.now += timedelta(hours=1)
    run.clock.set(run.now)
    run.venue.now = run.now
    await run.tick()
    assert len(_entries(run)) == 1


async def test_startup_recovery_holds_from_the_first_tick(
    tmp_path, monkeypatch, demo_credentials
) -> None:
    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.driver.start(run.context())
    _venue_lists(monkeypatch, run, [_unowned(run, OrderType.STOP_MARKET)])

    await run.app._recover(run.coordinator, run.venue)
    await run.tick()

    assert _entries(run) == []


async def test_a_position_the_venue_disagrees_with_still_holds_back_an_entry(
    tmp_path, monkeypatch, demo_credentials
) -> None:
    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.driver.start(run.context())
    run.app._position_mismatch_symbols.add(PAIR)

    await run.tick()

    assert _entries(run) == []


async def test_an_unowned_conditional_order_does_not_hold_back_cancelling_own_grid_order(
    tmp_path, demo_credentials
) -> None:
    application = LiveApplication(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        clock=SystemClock(),
    )
    application._audit_ok = True
    application._unowned_conditionals[(PAIR, "someone", "venue-1")] = SimpleNamespace(
        symbol=PAIR, type=OrderType.STOP_MARKET
    )
    cancelled: list[str] = []

    async def cancel(client_order_id: str) -> None:
        cancelled.append(client_order_id)

    coordinator = SimpleNamespace(
        get_order=lambda client_order_id: SimpleNamespace(symbol=PAIR), cancel=cancel
    )
    grid_id = new_grid_order_id()

    routed = await application._route(  # type: ignore[arg-type]
        coordinator, object(), CancelOrder(grid_id), datetime.now(UTC)
    )

    assert routed is True
    assert cancelled == [grid_id]
