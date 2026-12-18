"""What a live run remembers about what it holds, across a restart.

The checkpoint beside this store keeps orders -- what was asked for and what
came back. This keeps *trades*, which is what a strategy means when it asks
what it holds, and what a person means when they ask what the bot did.

Every check here restarts the store, because a store that only answers while
the process is alive is the in-memory one it replaces.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from ohlryn.application.live.trade_store import (
    SqliteTradeStore,
    read_cost_reconcile_snapshot,
    read_live_trade_snapshot,
)
from ohlryn.live import ObservedCostEvent
from ohlryn.models.trade import (
    Order,
    OrderType,
    PositionEffect,
    PositionSide,
    TakeProfitRequest,
    Trade,
)

_ENTRY = datetime(2026, 3, 1, 12, tzinfo=UTC)


def _trade(**changes) -> Trade:
    fields: dict = {
        "pair": "BTC/USDT:USDT",
        "entry_date": _ENTRY,
        "entry_price": 100.0,
        "side": PositionSide.LONG,
        "stake_amount": 1_000.0,
        "amount": 10.0,
        "leverage": 1,
        "strategy_id": "momentum",
    }
    fields.update(changes)
    return Trade(**fields)


def _reopened(path: Path, store: SqliteTradeStore) -> SqliteTradeStore:
    """The same file, opened by a process that kept nothing."""

    store.close()
    return SqliteTradeStore(path)


async def test_a_trade_saved_by_one_process_is_read_by_the_next(tmp_path: Path) -> None:
    """The whole point: a restart knows what it holds."""

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    await store.save_trade(_trade())

    store = _reopened(path, store)
    (restored,) = await store.get_trades()

    assert restored.pair == "BTC/USDT:USDT"
    assert restored.side is PositionSide.LONG
    assert restored.amount == 10.0
    assert restored.entry_date == _ENTRY
    assert restored.strategy_id == "momentum"
    assert restored.is_open
    store.close()


async def test_saving_a_trade_that_was_read_back_updates_it(tmp_path: Path) -> None:
    """A closed position must not become a second row.

    A trade with no id is new and is given one. Saving the object again -- as a
    run does when the position closes -- has to find the row it already wrote.
    """

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    trade = _trade()
    await store.save_trade(trade)

    assert trade.id is not None

    trade.is_open = False
    trade.exit_date = _ENTRY + timedelta(hours=2)
    trade.exit_price = 110.0
    trade.pnl = 100.0
    trade.duration = timedelta(hours=2)
    await store.save_trade(trade)

    store = _reopened(path, store)
    (restored,) = await store.get_trades()

    assert not restored.is_open
    assert restored.exit_price == 110.0
    assert restored.pnl == 100.0
    assert restored.duration == timedelta(hours=2)
    store.close()


async def test_a_restored_trade_keeps_the_totals_it_was_built_with(tmp_path: Path) -> None:
    """A `Trade` with no id treats itself as new and resets its running totals.

    So a row read back has to arrive with its id, or a position scaled into
    three times comes back looking like it was entered once.
    """

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    trade = _trade()
    trade.current_amount = 30.0
    trade.current_stake_amount = 3_000.0
    trade.current_average_price = 105.0
    trade.max_stake_amount = 3_000.0
    trade.nr_of_successful_entries = 3
    await store.save_trade(trade)

    store = _reopened(path, store)
    (restored,) = await store.get_trades()

    assert restored.current_amount == 30.0
    assert restored.current_average_price == 105.0
    assert restored.nr_of_successful_entries == 3
    store.close()


async def test_the_optional_shapes_a_trade_carries_survive(tmp_path: Path) -> None:
    """Take profit requests and custom data are objects, not columns."""

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    trade = _trade(
        take_profit_request=TakeProfitRequest(price=120.0, percent=0.5, tag="half"),
        custom_data={"enter_tag": "breakout", "risk_pct": 0.012},
        stop_loss=95.0,
    )
    await store.save_trade(trade)

    store = _reopened(path, store)
    (restored,) = await store.get_trades()

    assert restored.take_profit_request == TakeProfitRequest(price=120.0, percent=0.5, tag="half")
    assert restored.custom_data == {"enter_tag": "breakout", "risk_pct": 0.012}
    assert restored.stop_loss == 95.0
    store.close()


async def test_a_note_a_strategy_leaves_never_stops_the_fill_from_being_recorded(
    tmp_path: Path,
) -> None:
    """`custom_data` is the strategy's own slot, so the ledger takes what lands in it.

    A value read out of a candle column is a `pandas.Timestamp`. It is a
    `datetime` subclass the JSON encoder does not know, and handing it straight
    to `json.dumps` raised inside the fill projection -- so the fill went
    unrecorded and the ledger disagreed with the venue over a note nobody but
    the strategy reads. In production that retried and raised again, hundreds of
    thousands of times.
    """

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    entered_at = datetime(2026, 9, 15, 4, 0, tzinfo=UTC)
    trade = _trade(
        custom_data={
            "grid_entry_time": pd.Timestamp(entered_at),
            "adjust_count": np.int64(3),
            "stake_ratio": np.float64(0.5),
            "enter_tag": "grid",
        }
    )

    await store.save_trade(trade)

    store = _reopened(path, store)
    (restored,) = await store.get_trades()
    assert restored.custom_data["grid_entry_time"] == entered_at.isoformat(timespec="microseconds")
    assert restored.custom_data["adjust_count"] == 3
    assert restored.custom_data["stake_ratio"] == 0.5
    assert restored.custom_data["enter_tag"] == "grid"
    store.close()


async def test_a_note_that_cannot_be_stored_is_dropped_alone(tmp_path: Path) -> None:
    """One unusable note does not take the rest of them, or the trade, with it."""

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    trade = _trade(
        custom_data={
            # Naive: `json_value` refuses an instant that names no timezone.
            "opened_at": datetime(2026, 9, 15, 4, 0),
            "enter_tag": "grid",
        }
    )

    await store.save_trade(trade)

    store = _reopened(path, store)
    (restored,) = await store.get_trades()
    assert restored.custom_data == {"enter_tag": "grid"}
    store.close()


async def test_initial_and_current_take_profit_survive_as_distinct_values(
    tmp_path: Path,
) -> None:
    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    trade = _trade(
        initial_take_profit_request=TakeProfitRequest(price=120.0, tag="initial"),
        take_profit_request=TakeProfitRequest(
            price=125.0, percent=0.5, tag="trailing", order_type=OrderType.LIMIT
        ),
        initial_stop_loss=90.0,
        stop_loss=95.0,
    )
    await store.save_trade(trade)

    store = _reopened(path, store)
    (restored,) = await store.get_trades()

    assert restored.initial_stop_loss == 90.0
    assert restored.stop_loss == 95.0
    assert restored.initial_take_profit == 120.0
    assert restored.take_profit == 125.0
    assert restored.initial_take_profit_request.tag == "initial"
    assert restored.take_profit_request.tag == "trailing"
    assert restored.take_profit_request.order_type is OrderType.LIMIT
    assert restored.initial_take_profit_request.order_type is OrderType.MARKET
    store.close()


async def test_schema_one_is_migrated_without_reinterpreting_the_trade(
    tmp_path: Path,
) -> None:
    import sqlite3

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    await store.save_trade(
        _trade(
            initial_stop_loss=90.0,
            stop_loss=95.0,
            take_profit_request=TakeProfitRequest(price=125.0, tag="legacy-current"),
        )
    )
    store.close()

    legacy = sqlite3.connect(path)
    legacy.execute("DROP TABLE managed_fill_projections")
    legacy.execute("ALTER TABLE trades DROP COLUMN initial_take_profit_request")
    legacy.close()

    migrated = SqliteTradeStore(path)
    (restored,) = await migrated.get_trades()

    assert restored.initial_stop_loss == 90.0
    assert restored.stop_loss == 95.0
    assert restored.initial_take_profit is None
    assert restored.take_profit == 125.0
    projection_table = migrated._connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'managed_fill_projections'"
    ).fetchone()
    assert projection_table is not None
    for table in (
        "cost_ledger",
        "commission_reconcile_jobs",
        "cost_reconcile_state",
        "position_residual_evidence",
    ):
        assert migrated._connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()
    migrated.close()


async def test_manual_cash_flow_windows_are_absent_not_erroring_before_the_table_exists(
    tmp_path: Path,
) -> None:
    """A reader opening a ledger no writer of this release touched sees "none recorded".

    The table carries no schema version of its own -- a ledger that has it must
    still open under an older release, so a rollback stays possible -- so its
    absence is read from the catalog rather than from ``PRAGMA user_version``.
    """

    import sqlite3

    path = tmp_path / "trades.db"
    SqliteTradeStore(path).close()

    legacy = sqlite3.connect(path)
    legacy.execute("DROP TABLE manual_cash_flow_windows")
    legacy.close()

    reader = SqliteTradeStore(path, read_only=True)
    try:
        assert await reader.list_manual_cash_flow_windows() == []
    finally:
        reader.close()

    migrated = SqliteTradeStore(path)
    try:
        window_id = await migrated.add_manual_cash_flow_window(
            {
                "observed_from": _ENTRY.isoformat(),
                "observed_to": (_ENTRY + timedelta(hours=1)).isoformat(),
                "flows": [],
            },
            currency="USDT",
            now=_ENTRY + timedelta(hours=2),
        )
        windows = await migrated.list_manual_cash_flow_windows()
    finally:
        migrated.close()
    assert [w["id"] for w in windows] == [window_id]


async def test_projected_trade_and_watermark_rollback_together_on_failure(
    tmp_path: Path,
) -> None:
    import sqlite3

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TRIGGER reject_projection BEFORE INSERT ON managed_fill_projections "
        "BEGIN SELECT RAISE(ABORT, 'projection rejected'); END"
    )
    connection.close()
    trade = _trade()

    with pytest.raises(sqlite3.IntegrityError, match="projection rejected"):
        await store.save_projected_fill(
            trade,
            event_id="managed:2",
            client_order_id="managed",
            cumulative_quantity=1.0,
            applied_at=_ENTRY,
        )

    assert trade.id is None
    assert await store.get_trades() == []
    assert not await store.fill_projection_applied(
        event_id="managed:2",
        client_order_id="managed",
        cumulative_quantity=1.0,
    )
    store.close()


async def test_terminal_fill_trade_watermark_and_cost_intent_rollback_together(
    tmp_path: Path,
) -> None:
    import sqlite3

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TRIGGER reject_cost_intent BEFORE INSERT ON commission_reconcile_jobs "
        "BEGIN SELECT RAISE(ABORT, 'cost intent rejected'); END"
    )
    connection.close()
    trade = _trade()
    trade.add_order(_order())

    with pytest.raises(sqlite3.IntegrityError, match="cost intent rejected"):
        await store.save_projected_fill(
            trade,
            event_id="managed:terminal",
            client_order_id="momentum:BTC:el:1",
            cumulative_quantity=10.0,
            applied_at=_ENTRY,
            terminal=True,
        )

    assert trade.id is None
    assert await store.get_trades() == []
    assert (
        store._connection.execute("SELECT COUNT(*) FROM managed_fill_projections").fetchone()[0]
        == 0
    )
    store.close()


async def test_trades_are_filtered_the_way_the_contract_says(tmp_path: Path) -> None:
    """`get_trades` is what a strategy asks; its filters have to mean something."""

    store = SqliteTradeStore(tmp_path / "trades.db")
    await store.save_trade(_trade(strategy_id="momentum"))
    await store.save_trade(
        _trade(
            pair="ETH/USDT:USDT", strategy_id="reversion", entry_date=_ENTRY + timedelta(hours=1)
        )
    )
    closed = _trade(strategy_id="momentum", entry_date=_ENTRY + timedelta(hours=2))
    closed.is_open = False
    await store.save_trade(closed)

    assert len(await store.get_trades()) == 3
    assert len(await store.get_trades(strategy_id="momentum")) == 2
    assert len(await store.get_trades(pair="ETH/USDT:USDT")) == 1
    assert len(await store.get_trades(is_open=True)) == 2
    assert len(await store.get_trades(is_open=False)) == 1
    assert len(await store.get_trades(strategy_id="momentum", is_open=True)) == 1
    # Oldest entry first, so a reader walks a run in the order it happened.
    assert [trade.entry_date for trade in await store.get_trades()] == [
        _ENTRY,
        _ENTRY + timedelta(hours=1),
        _ENTRY + timedelta(hours=2),
    ]
    store.close()


async def test_strategy_state_survives_a_restart_and_deletes(tmp_path: Path) -> None:
    """The other half of the contract: what a strategy chose to remember."""

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    await store.set_kv("last_signal", {"pair": "BTC/USDT:USDT", "bars": 3})
    await store.set_kv("armed", True)

    store = _reopened(path, store)

    assert await store.get_kv("last_signal") == {"pair": "BTC/USDT:USDT", "bars": 3}
    assert await store.get_kv("armed") is True
    assert await store.get_kv("never_set") is None

    await store.set_kv("armed", False)
    await store.delete_kv("last_signal")
    store = _reopened(path, store)

    assert await store.get_kv("armed") is False
    assert await store.get_kv("never_set") is None
    assert await store.get_kv("last_signal") is None
    store.close()


async def test_a_ledger_a_newer_release_stamped_still_opens(tmp_path: Path) -> None:
    """A rollback has to be able to open the file the newer release left.

    The shape is read from the file itself -- missing tables and columns are
    added -- so no number stamped on it can refuse it. The old schema version
    did: a release that bumped it made every earlier release unable to open
    the ledger, and rolling back meant losing the trading history.
    """

    import sqlite3

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    await store.save_trade(_trade())
    store.close()
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA user_version = 99")
    connection.close()

    reopened = SqliteTradeStore(path)
    try:
        assert len(await reopened.get_trades()) == 1
    finally:
        reopened.close()
    assert len(await read_live_trade_snapshot(path)) == 1


async def test_a_ledger_from_before_cost_reconciliation_reads_its_trades(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    await store.save_trade(_trade())
    store.close()
    legacy = sqlite3.connect(path)
    for table in ("cost_ledger", "commission_reconcile_jobs", "cost_reconcile_state"):
        legacy.execute(f"DROP TABLE {table}")
    legacy.close()

    ((trade, cost),) = await read_live_trade_snapshot(path)
    assert cost.commission is None and cost.commission_status == "not-recorded"
    status = await read_cost_reconcile_snapshot(path)
    assert (status.pending, status.failed, status.last_success_at) == (0, 0, None)


def _order(**changes) -> Order:
    fields: dict = {
        "order_id": "1",
        "client_order_id": "momentum:BTC:el:1",
        "timestamp": _ENTRY,
        "order_type": OrderType.MARKET,
        "position_effect": PositionEffect.OPEN,
        "symbol": "BTC/USDT:USDT",
        "side": PositionSide.LONG,
        "price": 100.0,
        "avg_price": 100.0,
        "amount": 10.0,
        "stake_amount": 1_000.0,
    }
    fields.update(changes)
    return Order(**fields)


async def test_a_position_scaled_in_comes_back_with_the_fills_that_built_it(
    tmp_path: Path,
) -> None:
    """A partial entry *is* a trade whose totals more than one fill built.

    A restart that forgot the orders would restore a position it could no
    longer account for -- the amount would be there and nothing would say how
    it got there.
    """

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    trade = _trade()
    trade.add_order(_order())
    trade.add_order(
        _order(
            client_order_id="momentum:BTC:el:2",
            order_id="2",
            position_effect=PositionEffect.ADD,
            avg_price=110.0,
            amount=10.0,
            stake_amount=1_100.0,
        )
    )
    await store.save_trade(trade)

    store = _reopened(path, store)
    (restored,) = await store.get_trades()

    assert [order.position_effect for order in restored.orders] == [
        PositionEffect.OPEN,
        PositionEffect.ADD,
    ]
    assert restored.current_amount == 20.0
    assert restored.current_average_price == 105.0
    assert restored.nr_of_successful_entries == 2
    store.close()


async def test_a_partial_exit_keeps_what_it_realized(tmp_path: Path) -> None:
    """분할 청산: the reduction and the realized PnL it produced both survive."""

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    trade = _trade()
    trade.add_order(_order())
    trade.add_order(
        _order(
            client_order_id="momentum:BTC:x:1",
            order_id="2",
            position_effect=PositionEffect.REDUCE,
            avg_price=120.0,
            amount=4.0,
            stake_amount=480.0,
        )
    )
    await store.save_trade(trade)
    realized = trade.pnl

    store = _reopened(path, store)
    (restored,) = await store.get_trades()

    assert realized == pytest.approx(80.0)
    assert restored.pnl == pytest.approx(80.0)
    assert restored.current_amount == pytest.approx(6.0)
    assert restored.nr_of_successful_exits == 1
    reduction = restored.orders[-1]
    assert reduction.position_effect is PositionEffect.REDUCE
    assert reduction.realized_pnl == pytest.approx(80.0)
    store.close()


async def test_saving_a_trade_again_does_not_grow_its_orders(tmp_path: Path) -> None:
    """A run saves on every change, and a fill happened once."""

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    trade = _trade()
    trade.add_order(_order())

    await store.save_trade(trade)
    await store.save_trade(trade)
    await store.save_trade(trade)

    store = _reopened(path, store)
    (restored,) = await store.get_trades()

    assert len(restored.orders) == 1
    store.close()


async def test_partial_order_fills_and_confirmed_fees_survive_restart_and_resave(tmp_path):
    from ohlryn.application.live.position_ledger import LivePositionLedger
    from ohlryn.application.live.trade_store import read_open_trades, read_trades_snapshot
    from ohlryn.live import OrderSide

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    try:
        ledger = LivePositionLedger(store)

        async def fill(label, side, amount, cumulative, fee, *, terminal=False):
            return await ledger.apply_fill(
                pair="BTC/USDT:USDT",
                strategy_id="momentum",
                side=side,
                quantity=amount,
                price=100,
                at=_ENTRY,
                order_id=label,
                client_order_id=label,
                fees=fee,
                event_id=f"{label}:{cumulative}",
                cumulative_filled_quantity=cumulative,
                terminal=terminal,
            )

        await fill("entry", OrderSide.BUY, 0.3, 0.3, 7)
        await fill("entry", OrderSide.BUY, 0.5, 0.8, 9, terminal=True)
        store = _reopened(path, store)
        ledger = LivePositionLedger(store)
        await ledger.restore()
        trade = ledger.position("BTC/USDT:USDT", "momentum")
        assert trade.current_amount == 0.8
        assert [order.amount for order in trade.orders] == [0.3, 0.5]
        assert trade.fees == 16
        await store.save_trade(trade)
        await store.save_trade(trade)
        await fill("exit", OrderSide.SELL, 0.3, 0.3, 2)
        await fill("exit", OrderSide.SELL, 0.4, 0.7, 3)
        await fill("exit", OrderSide.SELL, 0.4, 0.7, 3)
        (snapshot,) = await read_open_trades(path)
        assert snapshot.current_amount == 0.1
        assert [order.amount for order in snapshot.orders] == [0.3, 0.5, 0.3, 0.4]
        assert snapshot.fees == 21
        store = _reopened(path, store)
        ledger = LivePositionLedger(store)
        await ledger.restore()
        closed = await fill("exit", OrderSide.SELL, 0.1, 0.8, 1, terminal=True)
        await fill("exit", OrderSide.SELL, 0.1, 0.8, 1, terminal=True)
        assert ledger.position("BTC/USDT:USDT", "momentum") is None
        assert [order.position_effect for order in closed.orders] == [
            PositionEffect.OPEN,
            PositionEffect.ADD,
            PositionEffect.REDUCE,
            PositionEffect.REDUCE,
            PositionEffect.CLOSE,
        ]
        assert closed.current_amount == 0
        assert closed.fees == 22
        jobs = await store.claim_due_commission_jobs(
            now=_ENTRY + timedelta(minutes=1),
            scheduled_before=_ENTRY + timedelta(minutes=1),
            limit=10,
            lease=timedelta(minutes=1),
        )
        assert len(jobs) == 2
        for job in jobs:
            assert await store.commission_expected_quantity(job) == 0.8
            await store.complete_commission_reconcile(
                job,
                exchange="binance",
                events=[
                    ObservedCostEvent(
                        exchange="binance",
                        symbol="BTCUSDT",
                        event_type="commission",
                        event_id=f"fee:{job.venue_order_id}",
                        amount=2.5 if job.venue_order_id == "entry" else 0.7,
                        asset="USDT",
                        event_time=_ENTRY,
                        order_id=job.venue_order_id,
                    )
                ],
                observed_at=_ENTRY + timedelta(minutes=1),
            )
        # A stale in-memory trade must not overwrite the confirmed order costs.
        await store.save_trade(closed)
        await store.save_trade(closed)
        store = _reopened(path, store)
        for restored in (
            (await store.get_trades())[0],
            (await read_trades_snapshot(path))[0],
            (await read_live_trade_snapshot(path))[0][0],
        ):
            assert [order.amount for order in restored.orders] == [0.3, 0.5, 0.3, 0.4, 0.1]
            assert restored.fees == pytest.approx(3.2)
            assert sum(order.fees for order in restored.orders) == pytest.approx(3.2)
            assert sum(o.fees for o in restored.orders if o.order_id == "entry") == 2.5
            assert sum(o.fees for o in restored.orders if o.order_id == "exit") == 0.7
    finally:
        store.close()


async def test_a_later_fill_invalidates_old_confirmed_costs_before_saving(tmp_path):
    from ohlryn.application.live.position_ledger import LivePositionLedger
    from ohlryn.live import OrderSide

    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    try:

        async def fill(quantity, cumulative, fees):
            await ledger.apply_fill(
                pair="BTC/USDT:USDT",
                strategy_id="momentum",
                side=OrderSide.BUY,
                quantity=quantity,
                price=100,
                at=_ENTRY,
                order_id="entry",
                client_order_id="entry",
                event_id=f"entry:{cumulative}",
                cumulative_filled_quantity=cumulative,
                fees=fees,
                terminal=True,
            )

        await fill(0.3, 0.3, 7)
        (job,) = await store.claim_due_commission_jobs(
            now=_ENTRY + timedelta(minutes=1),
            scheduled_before=_ENTRY + timedelta(minutes=1),
            limit=10,
            lease=timedelta(minutes=1),
        )
        await store.complete_commission_reconcile(
            job,
            exchange="binance",
            events=[
                ObservedCostEvent(
                    exchange="binance",
                    symbol="BTCUSDT",
                    event_type="commission",
                    event_id="fee-1",
                    amount=0.5,
                    asset="USDT",
                    event_time=_ENTRY,
                    order_id="entry",
                )
            ],
            observed_at=_ENTRY + timedelta(minutes=1),
        )
        await ledger.restore()
        await fill(0.5, 0.8, 9)
        (persisted,) = await store.get_trades()
        assert persisted.current_amount == 0.8
        assert [order.fees for order in persisted.orders] == [0.5, 9]
        assert persisted.fees == 9.5
    finally:
        store.close()


async def test_legacy_order_identity_is_upgraded_before_a_later_partial_fill(tmp_path):
    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    trade = _trade(amount=0.3, stake_amount=30)
    trade.add_order(_order(amount=0.3, stake_amount=30))
    await store.save_trade(trade)
    store.close()
    with sqlite3.connect(path) as legacy:
        legacy.execute("DROP INDEX orders_identity")
        legacy.execute("ALTER TABLE orders DROP COLUMN fill_index")
        legacy.execute("CREATE UNIQUE INDEX orders_identity ON orders (trade_id, client_order_id)")
        before = legacy.execute("SELECT id, amount FROM orders").fetchall()
    read_only = SqliteTradeStore(path, read_only=True)
    try:
        assert (await read_only.get_trades())[0].orders[0].amount == 0.3
    finally:
        read_only.close()
    store = SqliteTradeStore(path)
    try:
        (restored,) = await store.get_trades()
        await store.save_trade(restored)
        restored.add_order(_order(position_effect=PositionEffect.ADD, amount=0.5, stake_amount=50))
        await store.save_trade(restored)
        await store.save_trade(restored)
        store = _reopened(path, store)
        (saved,) = await store.get_trades()
        assert saved.current_amount == 0.8
        assert [order.amount for order in saved.orders] == [0.3, 0.5]
        # A real later increment can repeat the prior timestamp and quantity.
        saved.add_order(_order(position_effect=PositionEffect.ADD, amount=0.5, stake_amount=50))
        await store.save_trade(saved)
        await store.save_trade(saved)
        store = _reopened(path, store)
        (saved,) = await store.get_trades()
        assert saved.current_amount == 1.3
        assert [order.amount for order in saved.orders] == [0.3, 0.5, 0.5]
        with sqlite3.connect(path) as rows:
            assert (
                rows.execute("SELECT id, amount FROM orders ORDER BY id").fetchall()[0] == before[0]
            )
    finally:
        store.close()


async def test_a_later_partial_fill_rolls_back_its_rows_and_watermark_together(tmp_path):
    from ohlryn.application.live.position_ledger import LivePositionLedger
    from ohlryn.live import OrderSide

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    ledger = LivePositionLedger(store)
    try:

        async def fill(quantity, cumulative):
            await ledger.apply_fill(
                pair="BTC/USDT:USDT",
                strategy_id="momentum",
                side=OrderSide.BUY,
                quantity=quantity,
                price=100,
                at=_ENTRY,
                order_id="entry",
                client_order_id="entry",
                event_id=f"entry:{cumulative}",
                cumulative_filled_quantity=cumulative,
            )

        await fill(0.3, 0.3)
        with sqlite3.connect(path) as broken:
            broken.execute(
                "CREATE TRIGGER reject_partial BEFORE INSERT ON orders "
                "WHEN NEW.amount = 0.5 BEGIN SELECT RAISE(ABORT, 'partial rejected'); END"
            )
        with pytest.raises(sqlite3.IntegrityError, match="partial rejected"):
            await fill(0.5, 0.8)
        assert ledger.position("BTC/USDT:USDT", "momentum").current_amount == 0.3
        (persisted,) = await store.get_trades()
        assert persisted.current_amount == 0.3
        assert [order.amount for order in persisted.orders] == [0.3]
        assert not await store.fill_projection_applied(
            event_id="entry:0.8", client_order_id="entry", cumulative_quantity=0.8
        )
        with sqlite3.connect(path) as repaired:
            repaired.execute("DROP TRIGGER reject_partial")
        await fill(0.5, 0.8)
        assert (await store.get_trades())[0].current_amount == 0.8
    finally:
        store.close()


async def test_partial_commission_reconcile_keeps_trade_fee_until_every_order_is_known(
    tmp_path: Path,
) -> None:
    store = SqliteTradeStore(tmp_path / "trades.db")
    trade = _trade()
    trade.add_order(_order(fees=7.0))
    trade.add_order(
        _order(
            order_id="2",
            client_order_id="momentum:BTC:el:2",
            position_effect=PositionEffect.ADD,
            fees=9.0,
        )
    )
    provisional_fee = trade.fees
    await store.save_projected_fill(
        trade,
        event_id="fill-1",
        client_order_id="momentum:BTC:el:1",
        cumulative_quantity=10.0,
        applied_at=_ENTRY,
        terminal=True,
    )
    await store.save_projected_fill(
        trade,
        event_id="fill-2",
        client_order_id="momentum:BTC:el:2",
        cumulative_quantity=10.0,
        applied_at=_ENTRY,
        terminal=True,
    )
    jobs = await store.claim_due_commission_jobs(
        now=_ENTRY + timedelta(minutes=1),
        scheduled_before=_ENTRY + timedelta(minutes=1),
        limit=10,
        lease=timedelta(minutes=1),
    )
    first = next(job for job in jobs if job.venue_order_id == "1")
    await store.complete_commission_reconcile(
        first,
        exchange="binance",
        events=[
            ObservedCostEvent(
                exchange="binance",
                symbol="BTCUSDT",
                event_type="commission",
                event_id="execution-1",
                amount=0.5,
                asset="USDT",
                event_time=_ENTRY,
                order_id="1",
            )
        ],
        observed_at=_ENTRY + timedelta(minutes=1),
    )

    (restored,) = await store.get_trades()
    assert restored.fees == pytest.approx(provisional_fee)
    assert [order.fees for order in restored.orders] == pytest.approx([0.5, 9.0])
    store.close()


async def test_terminal_transition_schedules_cost_job_even_without_new_fill_quantity(
    tmp_path: Path,
) -> None:
    store = SqliteTradeStore(tmp_path / "trades.db")
    trade = _trade()
    trade.add_order(_order())
    await store.save_projected_fill(
        trade,
        event_id="same-fill",
        client_order_id="momentum:BTC:el:1",
        cumulative_quantity=10.0,
        applied_at=_ENTRY,
        terminal=False,
    )
    trade.current_amount = 99.0
    trade.fees = 99.0

    assert not await store.save_projected_fill(
        trade,
        event_id="same-fill",
        client_order_id="momentum:BTC:el:1",
        cumulative_quantity=10.0,
        applied_at=_ENTRY + timedelta(seconds=1),
        terminal=True,
    )
    jobs = await store.claim_due_commission_jobs(
        now=_ENTRY + timedelta(minutes=1),
        scheduled_before=_ENTRY + timedelta(minutes=1),
        limit=10,
        lease=timedelta(minutes=1),
    )
    assert [(job.symbol, job.venue_order_id) for job in jobs] == [("BTC/USDT:USDT", "1")]
    (restored,) = await store.get_trades()
    assert restored.current_amount == 10.0
    assert restored.fees != 99.0
    store.close()


async def test_funding_replay_that_becomes_orphan_removes_the_old_projection(
    tmp_path: Path,
) -> None:
    store = SqliteTradeStore(tmp_path / "trades.db")
    trade = _trade()
    await store.save_trade(trade)
    event_time = _ENTRY + timedelta(hours=1)
    before = event_time - timedelta(minutes=1)
    after = event_time + timedelta(minutes=1)
    for observed_at in (before, after):
        await store.record_position_residual(
            symbol=trade.pair, observed_at=observed_at, residual=0.0
        )
    event = ObservedCostEvent(
        exchange="binance",
        symbol="BTCUSDT",
        event_type="funding_fee",
        event_id="funding-replayed",
        amount=1.25,
        asset="USDT",
        event_time=event_time,
    )
    await store.ingest_funding_events(
        exchange="binance",
        events=[event],
        symbols={"BTCUSDT": trade.pair},
        observed_at=after,
    )
    await store.record_position_residual(symbol=trade.pair, observed_at=before, residual=1.0)
    await store.ingest_funding_events(
        exchange="binance",
        events=[event],
        symbols={"BTCUSDT": trade.pair},
        observed_at=after + timedelta(minutes=1),
    )

    (restored,) = await store.get_trades()
    assert restored.funding_fee == 0.0
    store.close()


async def test_stale_zero_residual_snapshots_do_not_prove_funding_ownership(
    tmp_path: Path,
) -> None:
    store = SqliteTradeStore(tmp_path / "trades.db")
    trade = _trade()
    await store.save_trade(trade)
    event_time = _ENTRY + timedelta(days=2)
    await store.record_position_residual(symbol=trade.pair, observed_at=_ENTRY, residual=0.0)
    await store.record_position_residual(
        symbol=trade.pair,
        observed_at=_ENTRY + timedelta(days=4),
        residual=0.0,
    )
    await store.ingest_funding_events(
        exchange="binance",
        events=[
            ObservedCostEvent(
                exchange="binance",
                symbol="BTCUSDT",
                event_type="funding_fee",
                event_id="funding-stale-evidence",
                amount=1.25,
                asset="USDT",
                event_time=event_time,
            )
        ],
        symbols={"BTCUSDT": trade.pair},
        observed_at=_ENTRY + timedelta(days=4),
    )

    row = store._connection.execute(
        "SELECT trade_id, attribution_status FROM cost_ledger "
        "WHERE event_id = 'funding-stale-evidence'"
    ).fetchone()
    assert row["trade_id"] is None
    assert row["attribution_status"] == "orphan"
    store.close()


async def test_unchanged_residual_evidence_is_checkpointed_at_most_once_per_minute(
    tmp_path: Path,
) -> None:
    store = SqliteTradeStore(tmp_path / "trades.db")
    for offset in (0, 5, 59, 60):
        await store.record_position_residual(
            symbol="BTC/USDT:USDT",
            observed_at=_ENTRY + timedelta(seconds=offset),
            residual=0.0,
        )

    count = store._connection.execute("SELECT COUNT(*) FROM position_residual_evidence").fetchone()[
        0
    ]
    assert count == 2
    store.close()


async def test_same_venue_order_id_on_two_symbols_keeps_two_reconcile_jobs(tmp_path: Path) -> None:
    store = SqliteTradeStore(tmp_path / "trades.db")
    for pair, client_id in (
        ("BTC/USDT:USDT", "momentum:BTC:el:1"),
        ("ETH/USDT:USDT", "momentum:ETH:el:1"),
    ):
        trade = _trade(pair=pair)
        trade.add_order(_order(order_id="1", client_order_id=client_id, symbol=pair))
        await store.save_projected_fill(
            trade,
            event_id=f"fill:{pair}",
            client_order_id=client_id,
            cumulative_quantity=10.0,
            applied_at=_ENTRY,
            terminal=True,
        )

    jobs = await store.claim_due_commission_jobs(
        now=_ENTRY + timedelta(minutes=1),
        scheduled_before=_ENTRY + timedelta(minutes=1),
        limit=10,
        lease=timedelta(minutes=1),
    )
    assert {(job.symbol, job.venue_order_id) for job in jobs} == {
        ("BTC/USDT:USDT", "1"),
        ("ETH/USDT:USDT", "1"),
    }
    store.close()


async def test_non_settlement_commission_asset_is_durable_but_not_scalar_projected(
    tmp_path: Path,
) -> None:
    store = SqliteTradeStore(tmp_path / "trades.db")
    trade = _trade()
    trade.add_order(_order(fees=7.0))
    provisional_fee = trade.fees
    await store.save_projected_fill(
        trade,
        event_id="fill-bnb",
        client_order_id="momentum:BTC:el:1",
        cumulative_quantity=10.0,
        applied_at=_ENTRY,
        terminal=True,
    )
    (job,) = await store.claim_due_commission_jobs(
        now=_ENTRY + timedelta(minutes=1),
        scheduled_before=_ENTRY + timedelta(minutes=1),
        limit=10,
        lease=timedelta(minutes=1),
    )
    await store.complete_commission_reconcile(
        job,
        exchange="binance",
        events=[
            ObservedCostEvent(
                exchange="binance",
                symbol="BTCUSDT",
                event_type="commission",
                event_id="execution-bnb",
                amount=0.00042,
                asset="BNB",
                event_time=_ENTRY,
                order_id="1",
            )
        ],
        observed_at=_ENTRY + timedelta(minutes=1),
    )

    (restored,) = await store.get_trades()
    status = store._connection.execute(
        "SELECT status FROM commission_reconcile_jobs WHERE symbol = ? AND venue_order_id = ?",
        (trade.pair, "1"),
    ).fetchone()[0]
    ledger = store._connection.execute(
        "SELECT trade_id, attribution_status FROM cost_ledger WHERE event_id = 'execution-bnb'"
    ).fetchone()
    assert restored.fees == provisional_fee
    assert status == "unavailable"
    assert ledger["trade_id"] is None
    assert ledger["attribution_status"] == "unavailable-asset"
    store.close()


async def test_manual_cash_flow_windows_leave_the_schema_version_an_older_release_reads(
    tmp_path: Path,
) -> None:
    import sqlite3

    def stamped() -> int:
        connection = sqlite3.connect(path)
        try:
            return int(connection.execute("PRAGMA user_version").fetchone()[0])
        finally:
            connection.close()

    path = tmp_path / "trades.db"
    SqliteTradeStore(path).close()
    before = stamped()
    store = SqliteTradeStore(path)
    try:
        await store.add_manual_cash_flow_window(
            {
                "observed_from": _ENTRY.isoformat(),
                "observed_to": (_ENTRY + timedelta(hours=1)).isoformat(),
                "flows": [],
            },
            currency="USDT",
            now=_ENTRY + timedelta(hours=2),
        )
    finally:
        store.close()
    assert stamped() == before


class _HeldConnections:
    """Connections whose first trades query, once armed, waits on its thread.

    A store's statements run on worker threads. These record what the tests
    below are about: whether two threads were ever in a statement on one
    connection at once, and whether it was closed while one was.
    """

    def __init__(self) -> None:
        self.armed = False
        self.entered = threading.Event()
        self.release = threading.Event()
        self.closed = threading.Event()
        self.closed_mid_statement: list[bool] = []
        self.most_at_once = 0
        self._in_statement = 0
        self._count = threading.Lock()

    def factory(self) -> type[sqlite3.Connection]:
        held = self

        class HeldConnection(sqlite3.Connection):
            def execute(self, sql, *arguments):
                with held._count:
                    held._in_statement += 1
                    held.most_at_once = max(held.most_at_once, held._in_statement)
                try:
                    if held.armed and "FROM trades" in sql and not held.entered.is_set():
                        held.entered.set()
                        held.release.wait(5)
                    return super().execute(sql, *arguments)
                finally:
                    with held._count:
                        held._in_statement -= 1

            def close(self) -> None:
                held.closed_mid_statement.append(held._in_statement > 0)
                super().close()
                held.closed.set()

        return HeldConnection


async def _held_store(tmp_path: Path, monkeypatch) -> tuple[SqliteTradeStore, _HeldConnections]:
    held = _HeldConnections()
    connect = sqlite3.connect
    # Only the ledger's own connection is held: the store also opens an
    # in-memory copy of its schema to compare columns, and that one is not
    # the connection these tests are about.
    monkeypatch.setattr(
        sqlite3,
        "connect",
        lambda database, *args, **kwargs: (
            connect(database, *args, **kwargs)
            if database == ":memory:"
            else connect(database, *args, factory=held.factory(), **kwargs)
        ),
    )
    store = SqliteTradeStore(tmp_path / "trades.db")
    await store.save_trade(_trade())
    held.armed = True
    return store, held


async def _cancelled_mid_statement(store: SqliteTradeStore, held: _HeldConnections) -> None:
    reading = asyncio.create_task(store.get_trades(is_open=True))
    assert await asyncio.to_thread(held.entered.wait, 5)
    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading


async def test_closing_after_a_cancelled_read_waits_for_the_statement(
    tmp_path: Path, monkeypatch
) -> None:
    """A ``finally: store.close()`` runs the moment its await is cancelled.

    The thread under that await cannot be stopped and is still in the
    statement. Closing the connection under it took the console's process
    down; the close waits for the statement instead.
    """

    store, held = await _held_store(tmp_path, monkeypatch)
    await _cancelled_mid_statement(store, held)

    threading.Timer(0.2, held.release.set).start()
    store.close()

    assert held.closed.is_set()
    assert held.closed_mid_statement == [False]


async def test_a_cancelled_call_does_not_let_the_next_one_share_the_connection(
    tmp_path: Path, monkeypatch
) -> None:
    """Cancelling a call lets go of the store's asyncio lock before its thread is done.

    The next call then sends its own thread to the connection the first one is
    still in. One connection, two threads, one statement each: the condition
    the same-thread check exists to stop.
    """

    store, held = await _held_store(tmp_path, monkeypatch)
    await _cancelled_mid_statement(store, held)

    following = asyncio.create_task(store.get_trades(is_open=True))
    await asyncio.sleep(0.2)
    assert held.most_at_once == 1
    held.release.set()

    trades = await following
    assert [trade.pair for trade in trades] == ["BTC/USDT:USDT"]
    assert held.most_at_once == 1
    store.close()


async def test_an_older_ledger_gains_every_column_the_schema_has_added(tmp_path: Path) -> None:
    """스키마에 컬럼을 더하면 그것으로 끝이다. 옛 장부는 열 때 그 컬럼을 얻는다.

    진입 시점 계정 자본을 기록하기 전에 쓴 장부: 컬럼이 없고, 열면 생기며, 이미
    있던 거래는 그 값을 모른다(`None`).
    """

    import sqlite3

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    await store.save_trade(_trade(initial_stop_loss=90.0))
    store.close()

    legacy = sqlite3.connect(path)
    for column in (
        "entry_account_capital",
        "entry_account_unrealized_pnl",
        "entry_capital_weight",
    ):
        legacy.execute(f"ALTER TABLE trades DROP COLUMN {column}")
    legacy.commit()
    legacy.close()

    reopened = SqliteTradeStore(path)
    try:
        (restored,) = await reopened.get_trades()
        assert restored.entry_account_capital is None
        restored.entry_account_capital = 1_000.0
        restored.entry_account_unrealized_pnl = -25.0
        restored.entry_capital_weight = 0.5
        await reopened.save_trade(restored)
        (saved,) = await reopened.get_trades()
        assert (
            saved.entry_account_capital,
            saved.entry_account_unrealized_pnl,
            saved.entry_capital_weight,
        ) == (1_000.0, -25.0, 0.5)
    finally:
        reopened.close()


def test_a_schema_column_that_cannot_be_added_in_place_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """기존 행에 붙일 수 없는 컬럼은 반쯤 적용하지 않고 거부한다."""

    import sqlite3

    from ohlryn.application.live import trade_store

    path = tmp_path / "trades.db"
    SqliteTradeStore(path).close()
    monkeypatch.setattr(
        trade_store,
        "_SCHEMA",
        trade_store._SCHEMA.replace(
            "custom_data TEXT,", "custom_data TEXT,\n    required_later REAL NOT NULL,"
        ),
    )

    with pytest.raises(RuntimeError, match="trades.required_later"):
        SqliteTradeStore(path)
    assert "required_later" not in {
        row[1] for row in sqlite3.connect(path).execute("PRAGMA table_info(trades)")
    }
