"""External fills are continuous Manual activity, independent of net residuals."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _control_fixtures import NOW, PAIR, venue_order
from test_live_manual_holdings import _manual_setup, _venue_long

from ohlryn.application.live.config import MANUAL_OWNER
from ohlryn.live import OrderSide, OrderStatus
from ohlryn.models.trade import OrderType


def external_order(order_id, side, quantity, price, at):
    return replace(
        venue_order(status=OrderStatus.FILLED, executed=quantity),
        order_id=order_id,
        client_order_id="web_" + order_id,
        symbol=PAIR,
        type=OrderType.LIMIT,
        side=side,
        orig_qty=quantity,
        exec_qty=quantity,
        avg_price=price,
        price=price,
        exec_quote=quantity * price,
        updated_at=at,
    )


def execution(order, execution_id):
    return SimpleNamespace(
        symbol=PAIR,
        order_id=order.order_id,
        execution_id=execution_id,
        price=order.avg_price,
        amount=order.exec_qty,
        quote_amount=order.exec_quote,
        commission=0.01,
        commission_asset="USDT",
        realized_pnl=None,
        side=order.side,
        is_maker=False,
        executed_at=order.updated_at,
    )


async def test_round_trip_is_recorded_even_when_account_net_already_matches(tmp_path):
    bought = external_order("buy", OrderSide.BUY, 0.2, 100, NOW - timedelta(minutes=2))
    sold = external_order("sell", OrderSide.SELL, 0.2, 110, NOW - timedelta(minutes=1))
    store, ledger, _, coordinator, _, _, _, app = await _manual_setup(tmp_path, [_venue_long(1)])
    app._trade_store = store
    venue = app._composition.venue
    venue.get_open_orders = AsyncMock(return_value=[])
    venue.get_account_order_history = AsyncMock(
        return_value=SimpleNamespace(
            orders=(bought, sold),
            executions=(execution(bought, "1"), execution(sold, "2")),
        )
    )
    try:
        await app._observe_account(coordinator, ledger)
        manual = await store.get_trades(pair=PAIR, strategy_id=MANUAL_OWNER)
        assert len(manual) == 1
        assert not manual[0].is_open
        assert manual[0].pnl == pytest.approx(2)
        assert [o.order_id for o in manual[0].orders] == ["buy", "sell"]
        from ohlryn.server.console.manual_fills import read_manual_fills

        page = await read_manual_fills(
            store._path,
            PAIR,
            int((NOW - timedelta(days=1)).timestamp()),
            int(NOW.timestamp()) + 1,
            100,
        )
        assert [f["provenance"]["origin"] for f in page["fills"]] == ["venue_external"] * 2
        assert [f["provenance"]["origin_detail"] for f in page["fills"]] == ["binance_app_web"] * 2

        assert ledger.strategy_net(PAIR) == 1
        assert ledger.net(PAIR) == 1
    finally:
        store.close()


@pytest.mark.parametrize(
    ("client_order_id", "created_by", "expected"),
    [
        ("web_order", "", "binance_app_web"),
        ("ios_order", "", "binance_app_ios"),
        ("android_order", "", "binance_app_android"),
        ("api_order", "", "api_other"),
        ("opaque_order", "CreateByUser", "bybit_create_by_user"),
        ("opaque_order", "", "unknown"),
    ],
)
async def test_origin_detail_is_informational_and_does_not_change_external_manual_ownership(
    tmp_path, client_order_id, created_by, expected
):
    from ohlryn.application.live.external_manual_orders import observe_account_order

    order = replace(
        external_order("origin", OrderSide.BUY, 0.2, 100, NOW),
        client_order_id=client_order_id,
        created_by=created_by,
    )
    store, ledger, _, coordinator, _, _, _, _ = await _manual_setup(tmp_path, [_venue_long(1)])
    try:
        row = await observe_account_order(
            store, ledger, coordinator, order, PAIR, path="rest", identity_complete=True
        )
        assert row["origin_detail"] == expected
        assert (row["origin"], row["owner"]) == ("venue_external", MANUAL_OWNER)
    finally:
        store.close()


async def test_external_full_close_that_reverses_manual_share_alerts_once_without_ordering(
    tmp_path,
):
    sold = external_order("app-full-close", OrderSide.SELL, 2, 100, NOW + timedelta(minutes=1))
    store, ledger, _, coordinator, context, _, _, app = await _manual_setup(
        tmp_path, [_venue_long(0)]
    )
    await ledger.adopt(PAIR, 1, price=100, at=context.now, client_order_id="manual-long")
    app._trade_store = store
    venue = app._composition.venue
    venue.get_account_order_history = AsyncMock(
        return_value=SimpleNamespace(orders=(sold,), executions=(execution(sold, "1"),))
    )
    try:
        await app._collect_external_manual(coordinator, ledger, [_venue_long(0)], [])
        await app._collect_external_manual(coordinator, ledger, [_venue_long(0)], [])

        manual = ledger.position(PAIR, MANUAL_OWNER)
        assert (await store.external_manual_fill(PAIR, "1"))["state"] == "applied"
        assert manual is not None and manual.current_amount == pytest.approx(1)
        assert manual.side.name == "SHORT"
        alerts = [
            message
            for level, message in app._state_notifier.sent
            if level == "warning" and "Manual share crossed through zero" in message
        ]
        assert len(alerts) == 1
        assert "strategy holdings 1" in alerts[0]
        await ledger.attribute_external(
            PAIR,
            order_id="app-close-short",
            side=OrderSide.BUY,
            cumulative_quantity=1,
            cumulative_quote=100,
            at=NOW + timedelta(minutes=2),
        )
        await app._observe_manual_share_reversal(PAIR, -1, ledger)
        await ledger.adopt(
            PAIR, 1, price=100, at=NOW + timedelta(minutes=3), client_order_id="manual-long-2"
        )
        await ledger.attribute_external(
            PAIR,
            order_id="app-full-close-again",
            side=OrderSide.SELL,
            cumulative_quantity=2,
            cumulative_quote=200,
            at=NOW + timedelta(minutes=4),
        )
        await app._observe_manual_share_reversal(PAIR, 1, ledger)
        assert (
            sum(
                "Manual share crossed through zero" in message
                for _level, message in app._state_notifier.sent
            )
            == 2
        )
    finally:
        store.close()


async def test_external_close_of_only_the_manual_share_does_not_alert(tmp_path):
    sold = external_order("app-manual-close", OrderSide.SELL, 1, 100, NOW + timedelta(minutes=1))
    store, ledger, _, coordinator, context, _, _, app = await _manual_setup(
        tmp_path, [_venue_long(1)]
    )
    await ledger.adopt(PAIR, 1, price=100, at=context.now, client_order_id="manual-long")
    app._trade_store = store
    venue = app._composition.venue
    venue.get_account_order_history = AsyncMock(
        return_value=SimpleNamespace(orders=(sold,), executions=(execution(sold, "1"),))
    )
    try:
        await app._collect_external_manual(coordinator, ledger, [_venue_long(1)], [])
        assert ledger.position(PAIR, MANUAL_OWNER) is None
        assert not any(
            "Manual share crossed through zero" in message
            for _level, message in app._state_notifier.sent
        )
    finally:
        store.close()


async def test_partial_fills_interleaved_with_an_exit_are_each_applied_once_after_restart(tmp_path):
    bought = external_order("buy", OrderSide.BUY, 0.3, 100, NOW - timedelta(minutes=3))
    sold = external_order("sell", OrderSide.SELL, 0.1, 110, NOW - timedelta(minutes=2))
    buy1 = replace(bought, exec_qty=0.1, exec_quote=10)
    buy2 = replace(bought, exec_qty=0.2, exec_quote=20, updated_at=NOW - timedelta(minutes=1))
    fills = (execution(buy1, "1"), execution(sold, "2"), execution(buy2, "3"))
    store, ledger, _, coordinator, _, _, _, app = await _manual_setup(tmp_path, [_venue_long(1.2)])
    app._trade_store = store
    venue = app._composition.venue
    venue.get_open_orders = AsyncMock(return_value=[])
    venue.get_account_order_history = AsyncMock(
        return_value=SimpleNamespace(
            orders=(bought, sold),
            executions=tuple(reversed(fills)),
        )
    )
    try:
        await app._observe_account(coordinator, ledger)
        from ohlryn.application.live.position_ledger import LivePositionLedger

        restored = LivePositionLedger(store)
        await restored.restore()
        await app._observe_account(coordinator, restored)
        manual = await store.get_trades(pair=PAIR, strategy_id=MANUAL_OWNER)
        assert len(manual) == 2
        assert not manual[0].is_open and manual[0].pnl == pytest.approx(1)
        assert manual[1].current_amount == pytest.approx(0.2)
        records = [o for t in manual for o in t.orders]
        assert [o.provenance["origin"] for o in records] == ["venue_external"] * 3
        assert [o.provenance["execution_id"] for o in records] == ["1", "2", "3"]
        assert all(o.provenance["venue_client_order_id"].startswith("web_") for o in records)
    finally:
        store.close()


async def test_registered_quantity_is_not_reimported_but_new_external_fill_is(tmp_path):
    old = external_order("old", OrderSide.BUY, 0.241, 100, NOW - timedelta(hours=2))
    added = external_order("added", OrderSide.BUY, 0.245, 102, NOW - timedelta(minutes=1))
    store, ledger, _, coordinator, _, _, _, app = await _manual_setup(
        tmp_path, [_venue_long(1.486)]
    )
    await ledger.adopt(
        PAIR, 0.241, price=100, at=NOW - timedelta(hours=1), client_order_id="registration"
    )
    app._trade_store = store
    venue = app._composition.venue
    venue.get_open_orders = AsyncMock(return_value=[])
    venue.get_account_order_history = AsyncMock(
        return_value=SimpleNamespace(
            orders=(old, added),
            executions=(execution(old, "1"), execution(added, "2")),
        )
    )
    try:
        await app._observe_account(coordinator, ledger)
        await app._observe_account(coordinator, ledger)
        held = ledger.position(PAIR, MANUAL_OWNER)
        assert held.current_amount == pytest.approx(0.486)
        assert [o.order_id for o in held.orders][1:] == ["added"]
        assert PAIR not in app._position_mismatch_symbols
    finally:
        store.close()


async def test_legacy_external_watermark_covers_old_partial_but_not_new_partial(tmp_path):
    first = external_order("buy", OrderSide.BUY, 0.1, 100, NOW - timedelta(hours=1))
    second = replace(
        first, exec_qty=0.2, exec_quote=22, avg_price=110, updated_at=NOW - timedelta(minutes=1)
    )
    store, ledger, _, coordinator, _, _, _, app = await _manual_setup(tmp_path, [_venue_long(1.3)])
    await ledger.attribute_external(
        PAIR,
        order_id="buy",
        side=OrderSide.BUY,
        cumulative_quantity=0.1,
        cumulative_quote=10,
        at=first.updated_at,
    )
    app._trade_store = store
    venue = app._composition.venue
    venue.get_open_orders = AsyncMock(return_value=[])
    venue.get_account_order_history = AsyncMock(
        return_value=SimpleNamespace(
            orders=(replace(second, exec_qty=0.3, exec_quote=32),),
            executions=(execution(first, "1"), execution(second, "2")),
        )
    )
    try:
        await app._observe_account(coordinator, ledger)
        await app._observe_account(coordinator, ledger)
        held = ledger.position(PAIR, MANUAL_OWNER)
        assert held.current_amount == pytest.approx(0.3)
        assert held.current_average_price == pytest.approx(32 / 0.3)
        assert len(held.orders) == 2
        assert held.orders[0].provenance == {}
        assert held.orders[1].provenance["origin"] == "venue_external"
    finally:
        store.close()


async def test_mid_reversal_failure_replays_only_unbooked_remainder(tmp_path):
    sold = external_order("reverse", OrderSide.SELL, 0.5, 110, NOW - timedelta(minutes=1))
    store, ledger, _, coordinator, _, _, _, app = await _manual_setup(tmp_path, [_venue_long(0.7)])
    await ledger.adopt(
        PAIR, 0.2, price=100, at=NOW - timedelta(hours=1), client_order_id="registration"
    )
    app._trade_store = store
    venue = app._composition.venue
    venue.get_open_orders = AsyncMock(return_value=[])
    venue.get_account_order_history = AsyncMock(
        return_value=SimpleNamespace(
            orders=(sold,),
            executions=(execution(sold, "1"),),
        )
    )
    saved = store.save_trade
    calls = 0

    async def fail_second(trade):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("power lost before new side persisted")
        await saved(trade)

    store.save_trade = fail_second
    try:
        await app._observe_account(coordinator, ledger)
        assert ledger.position(PAIR, MANUAL_OWNER) is None
        assert len(await store.pending_external_manual_fills(PAIR)) == 1
        store.save_trade = saved
        from ohlryn.application.live.position_ledger import LivePositionLedger

        restored = LivePositionLedger(store)
        await restored.restore()
        await app._observe_account(coordinator, restored)
        held = restored.position(PAIR, MANUAL_OWNER)
        assert held.side.name == "SHORT" and held.current_amount == pytest.approx(0.3)
        manual = await store.get_trades(pair=PAIR, strategy_id=MANUAL_OWNER)
        assert sum(
            o.amount for t in manual for o in t.orders if o.order_id == "reverse"
        ) == pytest.approx(0.5)
        assert sum(o.fees for t in manual for o in t.orders) == pytest.approx(0.01)
        assert not await store.pending_external_manual_fills(PAIR)
    finally:
        store.close()


@pytest.mark.parametrize(
    "changes",
    [
        {"client_order_id": "oh1_other_run"},
        {"parent_client_order_id": "oh1_owned_parent"},
        {"created_by": "LIQUIDATION"},
        {"authorship_known": False},
    ],
)
async def test_foreign_strategy_system_and_unknown_authors_are_not_manual(tmp_path, changes):
    order = replace(
        external_order("x", OrderSide.BUY, 0.245, 100, NOW - timedelta(minutes=1)), **changes
    )
    store, ledger, _, coordinator, _, _, _, app = await _manual_setup(
        tmp_path, [_venue_long(1.245)]
    )
    app._trade_store = store
    venue = app._composition.venue
    venue.get_open_orders = AsyncMock(return_value=[])
    venue.get_account_order_history = AsyncMock(
        return_value=SimpleNamespace(orders=(order,), executions=(execution(order, "1"),))
    )
    try:
        await app._observe_account(coordinator, ledger)
        assert ledger.manual_positions() == ()
        assert PAIR in app._position_mismatch_symbols
        row = (await store.account_orders(PAIR))[0]
        assert row["owner"] != MANUAL_OWNER
        assert row["origin"] != "manual_tab"
    finally:
        store.close()


async def test_pending_unverified_fill_is_not_applied_after_parent_is_identified_as_strategy(
    tmp_path,
):
    order = external_order("x", OrderSide.BUY, 0.245, 100, NOW - timedelta(minutes=1))
    account = [_venue_long(1.3)]
    store, ledger, _, coordinator, _, _, _, app = await _manual_setup(tmp_path, account)
    app._trade_store = store
    venue = app._composition.venue
    venue.get_open_orders = AsyncMock(return_value=[])
    venue.get_account_order_history = AsyncMock(
        return_value=SimpleNamespace(orders=(order,), executions=(execution(order, "1"),))
    )
    try:
        await app._observe_account(coordinator, ledger)
        assert ledger.manual_positions() == ()
        venue.get_account_order_history.return_value = SimpleNamespace(
            orders=(replace(order, parent_client_order_id="oh1_parent"),),
            executions=(execution(order, "1"),),
        )
        account[:] = [_venue_long(1.245)]
        await app._observe_account(coordinator, ledger)
        assert ledger.manual_positions() == ()
    finally:
        store.close()


async def test_same_millisecond_executions_use_numeric_trade_sequence(tmp_path):
    at = NOW - timedelta(minutes=1)
    bought = external_order("b", OrderSide.BUY, 0.2, 90, at)
    sold = external_order("s", OrderSide.SELL, 0.2, 110, at)
    store, ledger, _, coordinator, _, _, _, app = await _manual_setup(tmp_path, [_venue_long(1.2)])
    await ledger.adopt(
        PAIR, 0.2, price=100, at=NOW - timedelta(hours=1), client_order_id="registration"
    )
    app._trade_store = store
    venue = app._composition.venue
    venue.get_open_orders = AsyncMock(return_value=[])
    venue.get_account_order_history = AsyncMock(
        return_value=SimpleNamespace(
            orders=(bought, sold),
            executions=(execution(sold, "BTCUSDT:10"), execution(bought, "BTCUSDT:9")),
        )
    )
    try:
        await app._observe_account(coordinator, ledger)
        held = ledger.position(PAIR, MANUAL_OWNER)
        assert held.current_average_price == pytest.approx(95)
        assert held.pnl == pytest.approx(3)
    finally:
        store.close()


async def test_unknown_author_execution_is_durable_until_identity_is_resolved(tmp_path):
    order = external_order("x", OrderSide.BUY, 0.2, 100, NOW - timedelta(minutes=1))
    store, ledger, _, coordinator, _, _, _, app = await _manual_setup(tmp_path, [_venue_long(1.2)])
    await ledger.adopt(
        PAIR, 0.1, price=100, at=NOW - timedelta(hours=1), client_order_id="registration"
    )
    app._trade_store = store
    venue = app._composition.venue
    venue.get_open_orders = AsyncMock(return_value=[])
    venue.get_account_order_history = AsyncMock(
        return_value=SimpleNamespace(
            orders=(replace(order, authorship_known=False),),
            executions=(execution(order, "1"),),
        )
    )
    try:
        await app._observe_account(coordinator, ledger)
        pending = await store.external_manual_fill(PAIR, "1")
        assert pending is not None and pending["state"] == "unresolved"
        progress = await store.get_kv("external_manual_cursor:" + PAIR)
        assert progress["read_cursor"] == NOW.isoformat()
        assert "cursor" not in progress
        venue.get_account_order_history.return_value = SimpleNamespace(
            orders=(order,), executions=()
        )
        await app._observe_account(coordinator, ledger)
        assert venue.get_account_order_history.await_args.args[1] == NOW - timedelta(minutes=5)
        assert ledger.position(PAIR, MANUAL_OWNER).current_amount == pytest.approx(0.3)
        assert (await store.external_manual_fill(PAIR, "1"))["state"] == "applied"
    finally:
        store.close()


async def test_deferred_history_rotates_symbols_and_preserves_incomplete_state(tmp_path):
    from ohlryn.live.errors import HistoryReadDeferred

    store, ledger, _, coordinator, _, _, _, app = await _manual_setup(tmp_path, [])
    app._trade_store = store
    venue = app._composition.venue
    venue.get_account_order_history = AsyncMock(side_effect=HistoryReadDeferred("batch_budget"))
    venue.begin_account_order_history_batch = lambda: None
    app._manual_watchlist.extend(["AAA/USDT:USDT", "ZZZ/USDT:USDT"])
    try:
        await app._collect_external_manual(coordinator, ledger, [], [])
        first = [call.args[0] for call in venue.get_account_order_history.await_args_list]
        venue.get_account_order_history.reset_mock()
        await app._collect_external_manual(coordinator, ledger, [], [])
        second = [call.args[0] for call in venue.get_account_order_history.await_args_list]
        assert second == first[1:] + first[:1]
        assert all(
            app._external_tracking_errors[symbol] == "history_deferred:batch_budget"
            for symbol in first
        )
    finally:
        store.close()


async def test_legacy_order_metadata_is_unknown_and_additive_schema_restores_it(tmp_path):
    import sqlite3

    from ohlryn.application.live.position_ledger import LivePositionLedger
    from ohlryn.application.live.trade_store import SqliteTradeStore
    from ohlryn.server.console.manual_fills import read_manual_fills

    path = tmp_path / "legacy.db"
    store = SqliteTradeStore(path)
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=MANUAL_OWNER,
        side=OrderSide.BUY,
        quantity=0.2,
        price=100,
        at=NOW,
        order_id="legacy",
        client_order_id="legacy",
    )
    store.close()
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE orders DROP COLUMN provenance")
    page = await read_manual_fills(
        path, PAIR, int(NOW.timestamp()) - 1, int(NOW.timestamp()) + 1, 10
    )
    assert page["fills"][0]["provenance"] == {"origin": "unknown"}
    assert page["fills"][0]["fees"] is None
    upgraded = SqliteTradeStore(path)
    try:
        restored = LivePositionLedger(upgraded)
        await restored.restore()
        await restored.attribute_external(
            PAIR,
            order_id="new",
            side=OrderSide.BUY,
            cumulative_quantity=0.1,
            cumulative_quote=11,
            at=NOW,
            provenance={"origin": "venue_external"},
        )
        orders = (await upgraded.get_trades(pair=PAIR, strategy_id=MANUAL_OWNER))[0].orders
        assert orders[0].provenance == {}
        assert orders[1].provenance["origin"] == "venue_external"
    finally:
        upgraded.close()


async def test_incomplete_execution_time_is_enriched_by_later_evidence(tmp_path):
    order = external_order("x", OrderSide.BUY, 0.2, 100, NOW - timedelta(minutes=1))
    store, ledger, _, coordinator, _, _, _, app = await _manual_setup(tmp_path, [_venue_long(1.3)])
    await ledger.adopt(
        PAIR, 0.1, price=100, at=NOW - timedelta(hours=1), client_order_id="registration"
    )
    app._trade_store = store
    fill = execution(order, "1")
    fill.executed_at = None
    venue = app._composition.venue
    venue.get_open_orders = AsyncMock(return_value=[])
    venue.get_account_order_history = AsyncMock(
        return_value=SimpleNamespace(orders=(order,), executions=(fill,))
    )
    try:
        await app._observe_account(coordinator, ledger)
        assert (await store.external_manual_fill(PAIR, "1"))["at"] is None
        venue.get_account_order_history.return_value = SimpleNamespace(
            orders=(order,), executions=(execution(order, "1"),)
        )
        await app._observe_account(coordinator, ledger)
        assert ledger.position(PAIR, MANUAL_OWNER).current_amount == pytest.approx(0.3)
        assert (await store.external_manual_fill(PAIR, "1"))["state"] == "applied"
    finally:
        store.close()


async def test_unresolved_stream_child_cannot_freeze_incorrect_external_origin(tmp_path):
    from ohlryn.application.live.external_manual_orders import observe_account_order

    order = external_order("child", OrderSide.BUY, 0.2, 100, NOW)
    store, ledger, _, coordinator, _, _, _, app = await _manual_setup(tmp_path, [_venue_long(1)])
    try:
        pushed = await observe_account_order(store, ledger, coordinator, order, PAIR, path="ws")
        assert pushed["origin"] == "unknown"
        assert pushed["owner"] == "uncertain"
        parent = replace(order, parent_client_order_id="oh1_strategy_parent")
        confirmed = await observe_account_order(
            store, ledger, coordinator, parent, PAIR, path="rest", identity_complete=True
        )
        assert confirmed["owner"] == "ohlryn"
        assert confirmed["origin"] == "unknown"
    finally:
        store.close()


async def test_older_rest_identity_enriches_source_without_regressing_stream_lifecycle(tmp_path):
    from ohlryn.application.live.external_manual_orders import observe_account_order

    order = external_order("child", OrderSide.BUY, 0.2, 100, NOW)
    store, ledger, _, coordinator, _, _, _, app = await _manual_setup(tmp_path, [_venue_long(1)])
    try:
        await observe_account_order(store, ledger, coordinator, order, PAIR, path="ws")
        stale = replace(order, updated_at=NOW - timedelta(seconds=1), status=OrderStatus.PENDING)
        row = await observe_account_order(
            store, ledger, coordinator, stale, PAIR, path="rest", identity_complete=True
        )
        assert row["origin"] == "venue_external" and row["owner"] == MANUAL_OWNER
        assert row["identity_complete"]
        assert row["status"] == "filled"
        assert row["updated_at"] == NOW.isoformat()
    finally:
        store.close()


@pytest.mark.usefixtures("demo_credentials")
async def test_external_history_is_projected_before_strategy_startup(tmp_path):
    from test_live_runner import _enabled_config, _FixedClock

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication

    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path, orders=False)))
    venue = composition.venue
    bought = external_order("b", OrderSide.BUY, 0.2, 100, NOW - timedelta(minutes=1))
    venue.get_positions = AsyncMock(return_value=[_venue_long(0.2)])
    venue.get_account_order_history = AsyncMock(
        return_value=SimpleNamespace(orders=(bought,), executions=(execution(bought, "1"),))
    )
    started = composition.strategies[0].start

    async def start(context):
        held = context.ledger.position(PAIR, MANUAL_OWNER)
        assert held is not None and held.current_amount == pytest.approx(0.2)
        assert held.orders[0].provenance["origin"] == "venue_external"
        await started(context)

    composition.strategies[0].start = start
    application = LiveApplication(composition, clock=_FixedClock(NOW))
    await application.run(rounds=0)


@pytest.mark.parametrize("kind", [OrderType.TAKE_PROFIT_MARKET, OrderType.STOP_MARKET])
async def test_external_algo_parent_and_actual_child_are_projected_once(tmp_path, kind):
    at = NOW - timedelta(minutes=1)
    child = replace(
        external_order("child", OrderSide.SELL, 0.1, 110, at),
        type=OrderType.MARKET,
        parent_order_id="parent",
        parent_client_order_id="web_parent",
    )
    parent = replace(
        child,
        order_id="parent",
        client_order_id="web_parent",
        type=kind,
        order_family="algo",
        parent_order_id="",
        parent_client_order_id="",
        actual_order_id="child",
        conditional_triggered=True,
    )
    store, ledger, _, coordinator, _, _, _, app = await _manual_setup(tmp_path, [_venue_long(1.3)])
    await ledger.adopt(
        PAIR, 0.4, price=100, at=NOW - timedelta(hours=1), client_order_id="registration"
    )
    app._trade_store = store
    venue = app._composition.venue
    venue.get_open_orders = AsyncMock(return_value=[])
    venue.get_account_order_history = AsyncMock(
        return_value=SimpleNamespace(orders=(parent, child), executions=(execution(child, "1"),))
    )
    try:
        await app._observe_account(coordinator, ledger)
        await app._observe_account(coordinator, ledger)
        held = ledger.position(PAIR, MANUAL_OWNER)
        assert held.current_amount == pytest.approx(0.3)
        assert len(held.orders) == 2
        assert held.orders[-1].order_id == "child"
        assert held.orders[-1].provenance["parent_order_id"] == "parent"
        assert held.orders[-1].provenance["origin"] == "venue_external"
        assert ledger.strategy_net(PAIR) == 1
    finally:
        store.close()
