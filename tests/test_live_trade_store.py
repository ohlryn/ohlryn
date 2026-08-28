"""What a live run remembers about what it holds, across a restart.

The checkpoint beside this store keeps orders -- what was asked for and what
came back. This keeps *trades*, which is what a strategy means when it asks
what it holds, and what a person means when they ask what the bot did.

Every check here restarts the store, because a store that only answers while
the process is alive is the in-memory one it replaces.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ohlryn.application.live.trade_store import (
    SCHEMA_VERSION,
    SqliteTradeStore,
    UnsupportedTradeStoreError,
)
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


async def test_initial_and_current_take_profit_survive_as_distinct_values(
    tmp_path: Path,
) -> None:
    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    trade = _trade(
        initial_take_profit_request=TakeProfitRequest(price=120.0, tag="initial"),
        take_profit_request=TakeProfitRequest(price=125.0, percent=0.5, tag="trailing"),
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
    legacy.execute("PRAGMA user_version = 1")
    legacy.close()

    migrated = SqliteTradeStore(path)
    (restored,) = await migrated.get_trades()

    assert restored.initial_stop_loss == 90.0
    assert restored.stop_loss == 95.0
    assert restored.initial_take_profit is None
    assert restored.take_profit == 125.0
    version = migrated._connection.execute("PRAGMA user_version").fetchone()[0]
    assert version == SCHEMA_VERSION
    projection_table = migrated._connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'managed_fill_projections'"
    ).fetchone()
    assert projection_table is not None
    migrated.close()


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


def test_a_file_from_a_shape_this_engine_does_not_read_is_refused(tmp_path: Path) -> None:
    """A store is durable, so it outlives the code that wrote it.

    Reading a newer file with older code would answer about columns that no
    longer mean what they did. Refusing names the two versions.
    """

    import sqlite3

    path = tmp_path / "trades.db"
    SqliteTradeStore(path).close()
    connection = sqlite3.connect(path)
    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    connection.close()

    with pytest.raises(UnsupportedTradeStoreError, match=str(SCHEMA_VERSION + 1)):
        SqliteTradeStore(path)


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
