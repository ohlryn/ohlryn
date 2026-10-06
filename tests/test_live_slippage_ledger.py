"""Slippage evidence crosses execution, durable fill ownership and Console."""

import pytest
from _execution_doubles import MutableClock, RecordingExchange, exchange_order
from test_server_console import runtime as runtime

from ohlryn.application.live.persistence import FileExecutionRepository
from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import LiveExecutionCoordinator, OrderIntent, OrderSide, OrderStatus
from ohlryn.models.trade import OrderType
from ohlryn.server.console.stats import ObservedCosts, trade_history

COST = ObservedCosts(0, 0, 0, 0, 0, 0, False, False)


async def test_market_decision_reference_survives_store_console_and_restart(tmp_path):
    from test_live_trade_notifications import apply_local_protection, confirm_fee, notifier

    clock, messages = MutableClock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    repository = FileExecutionRepository(tmp_path / "checkpoint.json")
    ledger = LivePositionLedger(store)
    coordinator = LiveExecutionCoordinator(
        RecordingExchange(),
        repository,
        LedgerFedSink(ledger, adapter, {"breakout": 1}),
        clock=clock,
    )
    try:
        await coordinator.submit(
            OrderIntent(
                client_order_id="client-1",
                symbol="BTC/USDT:USDT",
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                amount=1,
                reference_price=99,
                strategy_id="breakout",
            )
        )
        await coordinator.on_exchange_update(
            exchange_order(
                status=OrderStatus.FILLED,
                executed_quantity=1,
                order_type=OrderType.MARKET,
            )
        )
        trade = (await store.get_trades())[0]
        assert trade.slippage == pytest.approx(1)
        assert trade.orders[0].slippage == pytest.approx(1)
        assert trade.orders[0].reference_price == 99
        view = trade_history(trade, COST)
        assert view["slippage_availability"] == "available"
        assert view["slippage_pct"] == pytest.approx(100 / 99)
        assert view["orders"][0]["slippage_pct"] == pytest.approx(100 / 99)
        await confirm_fee(store, clock)
        await apply_local_protection(store, clock.now())
        # No observed order book: notifications use the durable fill evidence.
        await adapter.process_pending()
        assert "슬리피지 +1.0101%" in messages[-1]
        store.close()
        store = SqliteTradeStore(tmp_path / "trades.db", read_only=True)
        restored = LivePositionLedger(store)
        await restored.restore()
        recovered = trade_history(restored.positions()[0], COST)
        for key in ("slippage", "slippage_pct", "slippage_availability", "orders"):
            assert recovered[key] == view[key]
        checkpoint = await repository.load_checkpoint()
        assert checkpoint.orders[0].reference_price == 99
    finally:
        store.close()


@pytest.mark.parametrize(
    "side,reference,price,expected_pct",
    [
        (OrderSide.BUY, 100, 101, 1),
        (OrderSide.BUY, 100, 99, -1),
        (OrderSide.SELL, 100, 99, 1),
        (OrderSide.SELL, 100, 101, -1),
        (OrderSide.BUY, 100, 100, 0),
        (OrderSide.BUY, None, 100, None),
    ],
)
async def test_fill_amount_direction_multiplier_and_availability(
    tmp_path,
    side,
    reference,
    price,
    expected_pct,
):
    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        ledger = LivePositionLedger(store)
        await ledger.apply_fill(
            pair="BTC/USDT:USDT",
            strategy_id="s",
            side=side,
            quantity=2,
            price=price,
            reference_price=reference,
            at=MutableClock().now(),
            order_id="venue",
            client_order_id="c",
            multiplier=10,
            leverage=4,
        )
        trade = (await store.get_trades())[0]
        amount = 0 if reference is None else abs(price - reference) * 20
        assert trade.slippage == amount
        assert trade.orders[0].slippage == amount
        view = trade_history(trade, COST)
        assert view["slippage_availability"] == (
            "unavailable" if reference is None else "available"
        )
        assert view["orders"][0]["slippage_pct"] == pytest.approx(expected_pct)
        assert view["slippage_pct"] == pytest.approx(
            None if reference is None else amount / (reference * 20) * 100
        )
    finally:
        store.close()


async def test_partial_add_reduce_close_duplicate_restart_and_fee_resave(tmp_path):
    from test_live_trade_notifications import confirm_fee

    store = SqliteTradeStore(tmp_path / "trades.db")
    clock = MutableClock()
    ledger = LivePositionLedger(store)

    async def apply(client, cumulative, quantity, price, side, reference=100):
        return await ledger.apply_fill(
            pair="BTC/USDT:USDT",
            strategy_id="breakout",
            side=side,
            quantity=quantity,
            price=price,
            reference_price=reference,
            at=clock.now(),
            order_id=client,
            client_order_id=client,
            event_id=f"{client}:{cumulative}",
            cumulative_filled_quantity=cumulative,
            terminal=True,
        )

    try:
        await apply("entry", 1, 1, 101, OrderSide.BUY)
        await apply("entry", 3, 2, 102, OrderSide.BUY)
        await apply("entry", 3, 2, 102, OrderSide.BUY)
        assert ledger.positions()[0].slippage == 5
        store.close()
        store = SqliteTradeStore(tmp_path / "trades.db")
        ledger = LivePositionLedger(store)
        await ledger.restore()
        await apply("entry", 3, 2, 102, OrderSide.BUY)
        await apply("reduce", 1, 1, 103, OrderSide.SELL)
        await apply("close", 2, 2, 104, OrderSide.SELL)
        await apply("close", 2, 2, 104, OrderSide.SELL)
        trade = (await store.get_trades())[0]
        assert [o.position_effect.value for o in trade.orders] == ["open", "add", "reduce", "close"]
        assert [o.slippage for o in trade.orders] == [1, 4, 3, 8]
        assert trade.slippage == 16
        assert trade.pnl == pytest.approx(6)
        view = trade_history(trade, COST)
        assert view["net_pnl"] == pytest.approx(6)
        assert view["slippage_pct"] == pytest.approx(16 / 600 * 100)
        await confirm_fee(store, clock, 0.2)
        trade = (await store.get_trades())[0]
        await store.save_trade(trade)
        again = (await store.get_trades())[0]
        assert again.slippage == 16
        assert [o.reference_price for o in again.orders] == [100] * 4
        assert again.pnl == pytest.approx(6)
        assert again.fees == pytest.approx(0.6)
    finally:
        store.close()


async def test_legacy_read_only_database_does_not_certify_zero_and_mixed_is_partial(tmp_path):
    import sqlite3

    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    try:
        await ledger.apply_fill(
            pair="BTC/USDT:USDT",
            strategy_id="s",
            side=OrderSide.BUY,
            quantity=1,
            price=100,
            at=MutableClock().now(),
            order_id="legacy",
            client_order_id="legacy",
        )
    finally:
        store.close()
    with sqlite3.connect(tmp_path / "trades.db") as db:
        db.execute("ALTER TABLE orders DROP COLUMN reference_price")
    store = SqliteTradeStore(tmp_path / "trades.db", read_only=True)
    try:
        trade = (await store.get_trades())[0]
        assert trade_history(trade, COST)["slippage_availability"] == "unavailable"
        assert trade_history(trade, COST)["slippage_pct"] is None
    finally:
        store.close()
    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        ledger = LivePositionLedger(store)
        await ledger.restore()
        await ledger.apply_fill(
            pair="BTC/USDT:USDT",
            strategy_id="s",
            side=OrderSide.BUY,
            quantity=1,
            price=101,
            reference_price=100,
            at=MutableClock().now(),
            order_id="measured",
            client_order_id="measured",
        )
        trade = (await store.get_trades())[0]
        assert trade.slippage == 1
        view = trade_history(trade, COST)
        assert view["slippage_availability"] == "partial"
        assert view["slippage_pct"] is None
        assert view["orders"][0]["slippage_availability"] == "unavailable"
        assert view["orders"][1]["slippage_availability"] == "available"
    finally:
        store.close()


@pytest.mark.parametrize("reference,price", [(0, 100), (-1, 100), (float("nan"), 100), (99, 0)])
async def test_missing_or_invalid_price_evidence_is_not_measured(tmp_path, reference, price):
    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        await LivePositionLedger(store).apply_fill(
            pair="BTC/USDT:USDT",
            strategy_id="s",
            side=OrderSide.BUY,
            quantity=1,
            price=price,
            reference_price=reference,
            at=MutableClock().now(),
            order_id="v",
            client_order_id="c",
        )
        view = trade_history((await store.get_trades())[0], COST)
        assert view["slippage_availability"] == "unavailable"
        assert view["slippage_pct"] is None
    finally:
        store.close()


async def test_limit_precedence_incremental_quotes_rollback_and_outbox_replay(tmp_path):
    import sqlite3

    from _execution_doubles import MemoryEventSink

    clock = MutableClock()
    path = tmp_path / "trades.db"
    repository = FileExecutionRepository(tmp_path / "checkpoint.json")
    store = SqliteTradeStore(path)
    ledger = LivePositionLedger(store)
    coordinator = LiveExecutionCoordinator(
        RecordingExchange(),
        repository,
        LedgerFedSink(ledger, MemoryEventSink(), {"s": 1}),
        clock=clock,
    )
    try:
        await coordinator.submit(
            OrderIntent(
                client_order_id="client-1",
                symbol="BTC/USDT:USDT",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                amount=3,
                price=99,
                reference_price=90,
                strategy_id="s",
            )
        )
        first = exchange_order(status=OrderStatus.PARTIALLY_FILLED, executed_quantity=1)
        await coordinator.on_exchange_update(first)
        assert ledger.positions()[0].slippage == 1
        with sqlite3.connect(path) as db:
            db.execute(
                "CREATE TRIGGER fail_fill BEFORE INSERT ON orders "
                "WHEN NEW.fill_index = 1 BEGIN SELECT RAISE(ABORT, 'fixture failure'); END"
            )
        second = exchange_order(
            status=OrderStatus.FILLED,
            executed_quantity=3,
            executed_quote=304,
        )
        await coordinator.on_exchange_update(second)
        # Both SQLite and in-memory aggregate roll back, while the outbox carries provenance.
        assert ledger.positions()[0].slippage == 1
        assert (await store.get_trades())[0].slippage == 1
        checkpoint = await repository.load_checkpoint()
        assert checkpoint.pending_events[0].reference_price == 99
        assert checkpoint.pending_events[0].fill_quantity == 2
        assert checkpoint.pending_events[0].fill_price == 102
        store.close()
        with sqlite3.connect(path) as db:
            db.execute("DROP TRIGGER fail_fill")
        store = SqliteTradeStore(path)
        ledger = LivePositionLedger(store)
        await ledger.restore()
        restored = LiveExecutionCoordinator(
            RecordingExchange(),
            repository,
            LedgerFedSink(ledger, MemoryEventSink(), {"s": 1}),
            clock=clock,
        )
        await restored.recover([])
        await restored.on_exchange_update(second)
        trade = (await store.get_trades())[0]
        assert [o.reference_price for o in trade.orders] == [99, 99]
        assert [o.avg_price for o in trade.orders] == [100, 102]
        assert [o.slippage for o in trade.orders] == [1, 6]
        assert trade.slippage == 7
        assert trade_history(trade, COST)["slippage_pct"] == pytest.approx(700 / 297)
        assert (await repository.load_checkpoint()).pending_events == ()
    finally:
        store.close()


async def test_console_http_reads_measured_evidence_after_restart(runtime):  # noqa: F811 - shared fixture
    from test_server_console import client_for

    config, root, now = runtime
    store = SqliteTradeStore(root / "trades.db")
    try:
        await LivePositionLedger(store).apply_fill(
            pair="BTC/USDT:USDT",
            strategy_id="fixture",
            side=OrderSide.BUY,
            quantity=1,
            price=100,
            reference_price=99,
            at=now,
            order_id="venue",
            client_order_id="managed",
        )
    finally:
        store.close()
    async with client_for(config) as client:
        response = await client.get("/api/v1/console/trades")
    assert response.status_code == 200, response.text
    trade = response.json()[0]
    assert trade["slippage"] == 1
    assert trade["slippage_availability"] == "available"
    assert trade["slippage_pct"] == pytest.approx(100 / 99)
    assert trade["orders"][0]["reference_price"] == 99
    assert trade["orders"][0]["slippage_pct"] == pytest.approx(100 / 99)


@pytest.mark.parametrize(
    "side,price,expected",
    [
        (OrderSide.BUY, 101, "+1.0000%"),
        (OrderSide.BUY, 99, "-1.0000%"),
        (OrderSide.SELL, 99, "+1.0000%"),
        (OrderSide.SELL, 101, "-1.0000%"),
        (OrderSide.BUY, 100, "+0.0000%"),
    ],
)
async def test_notification_uses_same_persisted_signed_measurement(tmp_path, side, price, expected):
    from test_live_trade_notifications import (
        Clock,
        apply_local_protection,
        confirm_fee,
        fill,
        notifier,
    )

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        adapter = notifier(tmp_path, clock, messages)
        await LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 1}).emit(
            fill(clock, side=side, fill_price=price, fill_quote=price, reference_price=100)
        )
        await confirm_fee(store, clock)
        await apply_local_protection(store, clock.now())
        await adapter.process_pending()
        assert f"슬리피지 {expected}" in messages[-1]
        view = trade_history((await store.get_trades())[0], COST)
        assert view["orders"][0]["slippage_pct"] == pytest.approx(float(expected[:-1]))
        assert view["slippage"] == abs(price - 100)
    finally:
        store.close()


async def test_capped_close_and_terminal_cost_confirmation_do_not_add_slippage(tmp_path):
    clock = MutableClock()
    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        ledger = LivePositionLedger(store)
        arguments = {
            "pair": "BTC/USDT:USDT",
            "strategy_id": "s",
            "at": clock.now(),
            "reference_price": 100,
            "terminal": True,
        }
        await ledger.apply_fill(
            **arguments,
            side=OrderSide.BUY,
            quantity=2,
            price=99,
            order_id="entry",
            client_order_id="entry",
            event_id="entry:1",
            cumulative_filled_quantity=2,
        )
        await ledger.apply_fill(
            **arguments,
            side=OrderSide.SELL,
            quantity=3,
            price=104,
            order_id="close",
            client_order_id="close",
            event_id="close:1",
            cumulative_filled_quantity=3,
        )
        await ledger.apply_fill(
            **arguments,
            side=OrderSide.SELL,
            quantity=0,
            price=0,
            order_id="close",
            client_order_id="close",
            event_id="close:terminal",
            cumulative_filled_quantity=3,
        )
        trade = (await store.get_trades())[0]
        assert [o.amount for o in trade.orders] == [2, 2]
        assert [o.slippage for o in trade.orders] == [2, 8]
        assert trade.slippage == 10
        assert trade.pnl == 10
    finally:
        store.close()
