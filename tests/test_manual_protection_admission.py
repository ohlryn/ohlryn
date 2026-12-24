from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _control_fixtures import PAIR, venue_order
from test_live_manual_exits import _exits_setup

from ohlryn.application.live.external_manual_orders import observe_account_order
from ohlryn.application.live.manual_protection_admission import manual_protection_hold_reason
from ohlryn.application.live.position_ledger import LivePositionLedger
from ohlryn.live import ExchangePositionSide, OrderSide, OrderStatus
from ohlryn.models.trade import OrderType


async def _external_protector(store, ledger, coordinator, app, *, executed=0, original=1):
    protector = replace(
        venue_order(
            client_order_id="web_tp",
            order_id="tp",
            status=OrderStatus.PENDING,
            executed=executed,
            original=original,
        ),
        symbol=PAIR,
        type=OrderType.TAKE_PROFIT_MARKET,
        side=OrderSide.SELL,
        reduce_only=True,
        close_position_known=True,
        position_side_known=True,
    )
    row = await observe_account_order(
        store, ledger, coordinator, protector, PAIR, path="rest", identity_complete=True
    )
    app._external_account_orders[(PAIR, protector.order_family, protector.order_id)] = row
    app._remember_external_orders(coordinator, [protector])
    return protector


@pytest.mark.parametrize(
    "case,expected",
    [
        ("safe", None),
        ("two_partial", None),
        ("unknown", "manual_protection_flags_unknown"),
        ("unknown_side", "manual_protection_flags_unknown"),
        ("hedge", "manual_protection_ownership_unverified"),
        ("wrong_direction", "manual_protection_direction_conflict"),
        ("plain", "manual_protection_netting_policy_required"),
        ("close_all", "manual_protection_netting_policy_required"),
        ("overbooked", "manual_protection_quantity_exceeds_holding"),
        ("holding_gone", "manual_protection_holding_missing"),
        ("net_flip", "manual_protection_net_quantity_conflict"),
        ("pending_conflict", "manual_protection_net_quantity_conflict"),
        ("unverified_owner", "manual_protection_ownership_unverified"),
        ("restart", None),
    ],
)
async def test_manual_protection_checks_all_remaining_quantities_and_survives_restart(
    tmp_path, case, expected
):
    store, ledger, _, coordinator, context, _, _, _ = await _exits_setup(tmp_path)
    try:
        first = replace(
            venue_order(
                client_order_id="web_tp1",
                order_id="tp1",
                status=OrderStatus.PENDING,
                executed=0,
                original=0.4,
            ),
            symbol=PAIR,
            type=OrderType.TAKE_PROFIT_MARKET,
            side=OrderSide.SELL,
            order_family="algo",
            reduce_only=True,
            close_position_known=True,
            position_side_known=True,
        )
        changes = {
            "unknown": {"reduce_only": None},
            "unknown_side": {"position_side_known": False},
            "hedge": {"position_side": ExchangePositionSide.LONG},
            "wrong_direction": {"side": OrderSide.BUY},
            "plain": {"reduce_only": False},
            "close_all": {"close_position": True},
            "overbooked": {"orig_qty": 1.2},
        }
        first = replace(first, **changes.get(case, {}))
        orders = [first]
        if case == "two_partial":
            orders = [
                replace(first, orig_qty=0.7, exec_qty=0.3),
                replace(
                    first, order_id="tp2", client_order_id="web_tp2", orig_qty=0.8, exec_qty=0.3
                ),
            ]
        rows = {}
        for order in orders:
            row = await observe_account_order(
                store, ledger, coordinator, order, PAIR, path="rest", identity_complete=True
            )
            rows[(PAIR, order.order_family, order.order_id)] = row
        if case == "unverified_owner":
            next(iter(rows.values()))["origin"] = "unknown"
        if case == "holding_gone":
            await ledger.release(
                PAIR, price=100, at=context.now, client_order_id="manual-position-gone"
            )
        if case == "restart":
            restored = LivePositionLedger(store)
            await restored.restore()
            context = replace(context, ledger=restored)
            rows = {
                (r["instrument_id"], r["order_family"], r["venue_order_id"]): r
                for r in await store.account_orders(include_open=True)
            }
        intent = SimpleNamespace(side=OrderSide.BUY, amount=0.2)
        if case == "net_flip":
            intent = SimpleNamespace(side=OrderSide.SELL, amount=1.8)
        if case == "pending_conflict":
            context = replace(
                context,
                order_book=SimpleNamespace(
                    pending=lambda *a, **k: [
                        SimpleNamespace(
                            side=OrderSide.SELL, amount=1.8, cumulative_filled_quantity=0
                        )
                    ]
                ),
            )
        before = [(p.strategy_id, p.current_amount) for p in context.ledger.positions()]
        assert manual_protection_hold_reason(PAIR, orders, rows, context, intent) == expected
        assert [(p.strategy_id, p.current_amount) for p in context.ledger.positions()] == before
    finally:
        store.close()


async def test_admitted_manual_protection_is_restored_after_restart_and_reassessed(tmp_path):
    store, ledger, _, coordinator, context, _, _, app = await _exits_setup(tmp_path)
    try:
        await _external_protector(store, ledger, coordinator, app)
        await app._remember_manual_protection_admission(PAIR)
        app._admitted_manual_protection_symbols.clear()
        await ledger.release(
            PAIR, price=100, at=context.now, client_order_id="manual-position-gone"
        )

        await app._reassess_admitted_manual_protections()

        assert app._state_notifier.notify.await_count == 1
        assert "manual_protection_holding_missing" in app._state_notifier.notify.await_args.args[1]
    finally:
        store.close()


async def test_fired_manual_protector_is_rechecked_before_unsafe_alert(tmp_path):
    store, ledger, _, coordinator, context, _, _, app = await _exits_setup(tmp_path)
    try:
        await _external_protector(store, ledger, coordinator, app)
        app._admitted_manual_protection_symbols.add(PAIR)
        app._composition.venue.get_open_orders_strict = AsyncMock(return_value=[])
        await ledger.release(PAIR, price=100, at=context.now, client_order_id="tp-filled")

        await app._reassess_admitted_manual_protections()

        assert app._state_notifier.notify.await_count == 0
        assert not app._unowned_conditionals
    finally:
        store.close()


async def test_still_resting_protector_keeps_the_hold_and_alerts_after_refresh(tmp_path):
    store, ledger, _, coordinator, context, _, _, app = await _exits_setup(tmp_path)
    try:
        protector = await _external_protector(store, ledger, coordinator, app)
        await app._remember_manual_protection_admission(PAIR)
        app._composition.venue.get_open_orders_strict = AsyncMock(return_value=[protector])
        await ledger.release(
            PAIR, price=100, at=context.now, client_order_id="manual-position-gone"
        )

        await app._reassess_admitted_manual_protections()

        assert app._state_notifier.notify.await_count == 1
        assert any(symbol == PAIR for symbol, *_ in app._unowned_conditionals)
        assert PAIR in app._admitted_manual_protection_symbols
    finally:
        store.close()


async def test_partial_tp_refresh_updates_remaining_protection_before_alerting(tmp_path):
    store, ledger, _, coordinator, context, _, _, app = await _exits_setup(tmp_path)
    try:
        protector = await _external_protector(store, ledger, coordinator, app)
        app._admitted_manual_protection_symbols.add(PAIR)
        await ledger.attribute_external(
            PAIR,
            order_id="manual-close",
            side=OrderSide.SELL,
            cumulative_quantity=0.6,
            cumulative_quote=60,
            at=context.now,
        )
        partial = replace(protector, exec_qty=0.6, exec_quote=60)
        app._composition.venue.get_open_orders_strict = AsyncMock(return_value=[partial])

        await app._reassess_admitted_manual_protections()

        assert app._state_notifier.notify.await_count == 0
        held = next(iter(app._unowned_conditionals.values()))
        assert held.exec_qty == pytest.approx(0.6)
    finally:
        store.close()


async def test_startup_snapshot_omission_does_not_delete_admission_record(tmp_path):
    store, ledger, _, coordinator, context, _, _, app = await _exits_setup(tmp_path)
    try:
        protector = await _external_protector(store, ledger, coordinator, app)
        await app._remember_manual_protection_admission(PAIR)
        app._admitted_manual_protection_symbols.clear()
        app._unowned_conditionals.clear()
        app._observed_external_conditionals.clear()

        await app._reassess_admitted_manual_protections()

        assert await store.get_kv("manual_protection_admission:" + PAIR) is True
        app._remember_external_orders(coordinator, [protector])
        await ledger.release(
            PAIR, price=100, at=context.now, client_order_id="manual-position-gone"
        )
        await app._reassess_admitted_manual_protections()
        assert app._state_notifier.notify.await_count == 1
    finally:
        store.close()
