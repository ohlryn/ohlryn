"""Durable trades and strategy state for one live runtime directory.

A live process that forgets what it holds is a process that reopens it. The
checkpoint beside this file already keeps *orders* -- what was asked for and
what came back -- but an order is not a position, and a strategy asking what it
holds is asking about the round trip rather than about the last message sent.

So this is the second durable thing a run keeps, and it is deliberately the one
a *strategy* reads: it answers the ``Repository`` protocol every ``IStrategy``
is constructed with, unchanged, so a strategy that stores state in a backtest
stores it here without knowing which mode it is in.

SQLite through the standard library rather than a driver: the writes are one
per fill and one per state change, so the thread hop costs nothing measurable,
and a live deployment should not need a dependency to remember what it owns.

A trade owns its orders, so saving one saves the aggregate: the entries that
scaled a position in and the reductions that took it out come back with it.
That is what a partial entry and a partial exit *are* -- a trade whose
``current_amount`` and ``current_average_price`` were built by more than one
fill -- and a restart that forgot them would restore a position it could no
longer account for.

What lives elsewhere rather than here: an order's lifecycle *status* is the
coordinator's, and its checkpoint holds it. What this keeps is the accounting
view a strategy reads -- whether the order filled, at what average, for what
fee, and what it realized.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ohlryn.models.trade import (
    Order,
    OrderType,
    PositionEffect,
    PositionSide,
    TakeProfitRequest,
    Trade,
)

#: Bumped when the stored shape changes in a way a reader has to know about.
#: Held in SQLite's own ``user_version`` so it travels with the file rather
#: than in a table a migration would have to create first.
SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pair TEXT NOT NULL,
    strategy_id TEXT,
    side TEXT NOT NULL,
    is_open INTEGER NOT NULL,
    entry_date TEXT NOT NULL,
    entry_price REAL NOT NULL,
    exit_date TEXT,
    exit_price REAL,
    amount REAL NOT NULL,
    stake_amount REAL NOT NULL,
    leverage INTEGER NOT NULL,
    multiplier REAL NOT NULL,
    stop_loss REAL,
    initial_stop_loss REAL,
    initial_take_profit_request TEXT,
    take_profit_request TEXT,
    duration_seconds REAL NOT NULL,
    pnl REAL NOT NULL,
    pnl_pct REAL NOT NULL,
    fees REAL NOT NULL,
    slippage REAL NOT NULL,
    funding_fee REAL NOT NULL,
    current_amount REAL NOT NULL,
    current_stake_amount REAL NOT NULL,
    current_average_price REAL NOT NULL,
    max_stake_amount REAL NOT NULL,
    nr_of_successful_entries INTEGER NOT NULL,
    nr_of_successful_exits INTEGER NOT NULL,
    custom_data TEXT
);
CREATE INDEX IF NOT EXISTS trades_open ON trades (is_open, pair, strategy_id);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id INTEGER NOT NULL REFERENCES trades (id) ON DELETE CASCADE,
    order_id TEXT NOT NULL,
    client_order_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    order_type TEXT NOT NULL,
    position_effect TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    price REAL NOT NULL,
    avg_price REAL NOT NULL,
    amount REAL NOT NULL,
    stake_amount REAL NOT NULL,
    fees REAL NOT NULL,
    slippage REAL NOT NULL,
    is_filled INTEGER NOT NULL,
    realized_pnl REAL NOT NULL,
    tag TEXT
);
CREATE INDEX IF NOT EXISTS orders_trade ON orders (trade_id, id);
CREATE UNIQUE INDEX IF NOT EXISTS orders_identity ON orders (trade_id, client_order_id);
CREATE TABLE IF NOT EXISTS strategy_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS managed_fill_projections (
    event_id TEXT PRIMARY KEY,
    client_order_id TEXT NOT NULL,
    cumulative_quantity REAL NOT NULL,
    applied_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS managed_fill_watermarks
    ON managed_fill_projections (client_order_id, cumulative_quantity);
"""

_ORDER_COLUMNS = (
    "trade_id",
    "order_id",
    "client_order_id",
    "timestamp",
    "order_type",
    "position_effect",
    "symbol",
    "side",
    "price",
    "avg_price",
    "amount",
    "stake_amount",
    "fees",
    "slippage",
    "is_filled",
    "realized_pnl",
    "tag",
)

_COLUMNS = (
    "pair",
    "strategy_id",
    "side",
    "is_open",
    "entry_date",
    "entry_price",
    "exit_date",
    "exit_price",
    "amount",
    "stake_amount",
    "leverage",
    "multiplier",
    "stop_loss",
    "initial_stop_loss",
    "initial_take_profit_request",
    "take_profit_request",
    "duration_seconds",
    "pnl",
    "pnl_pct",
    "fees",
    "slippage",
    "funding_fee",
    "current_amount",
    "current_stake_amount",
    "current_average_price",
    "max_stake_amount",
    "nr_of_successful_entries",
    "nr_of_successful_exits",
    "custom_data",
)


class UnsupportedTradeStoreError(RuntimeError):
    """The file on disk was written by a shape this reader does not know."""


class SqliteTradeStore:
    """One runtime directory's trades and strategy key/value state.

    Answers the ``Repository`` protocol, so it is handed to a strategy exactly
    where a backtest hands it an in-memory one.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = asyncio.Lock()
        # Every statement runs on a worker thread and every one of them is
        # serialized behind the lock above, so exactly one thread touches this
        # connection at a time -- which is the condition the same-thread check
        # exists to enforce, met by the lock instead of by the thread identity.
        self._connection = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        try:
            self._prepare()
        except Exception:
            self._connection.close()
            raise

    def _prepare(self) -> None:
        cursor = self._connection.cursor()
        # Durability over speed: a live account's ledger is not the place to
        # trade a fsync for throughput, and the write rate is one per fill.
        cursor.execute("PRAGMA journal_mode = WAL")
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.execute("PRAGMA synchronous = FULL")
        version = int(cursor.execute("PRAGMA user_version").fetchone()[0])
        if version not in (0, 1, SCHEMA_VERSION):
            raise UnsupportedTradeStoreError(
                f"{self._path} was written with trade store schema {version}; "
                f"this engine reads {SCHEMA_VERSION}"
            )
        self._connection.executescript(_SCHEMA)
        columns = {row[1] for row in cursor.execute("PRAGMA table_info(trades)").fetchall()}
        if "initial_take_profit_request" not in columns:
            cursor.execute("ALTER TABLE trades ADD COLUMN initial_take_profit_request TEXT")
        if version < SCHEMA_VERSION:
            cursor.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def close(self) -> None:
        """Release the file. A closed store answers nothing."""

        self._connection.close()

    # ---- the strategy's key/value state ----------------------------------

    async def get_kv(self, key: str) -> Any | None:
        row = await self._read("SELECT value FROM strategy_state WHERE key = ?", (key,))
        return None if not row else json.loads(row[0]["value"])

    async def set_kv(self, key: str, value: Any) -> None:
        await self._write(
            "INSERT INTO strategy_state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )

    async def delete_kv(self, key: str) -> None:
        await self._write("DELETE FROM strategy_state WHERE key = ?", (key,))

    # ---- trades ----------------------------------------------------------

    async def save_trade(self, trade: Trade) -> None:
        """Insert a trade, or update the row it was read back from.

        A trade with no id is new and is given the one SQLite assigns, so the
        object the caller still holds can be saved again as the same trade
        rather than as a second one.
        """

        async with self._lock:
            await asyncio.to_thread(self._save_trade_transaction, trade)

    async def fill_projection_applied(
        self,
        *,
        event_id: str,
        client_order_id: str,
        cumulative_quantity: float,
    ) -> bool:
        """Whether this event, or a later watermark for its order, is durable."""

        rows = await self._read(
            "SELECT 1 FROM managed_fill_projections "
            "WHERE event_id = ? OR (client_order_id = ? AND cumulative_quantity >= ?) LIMIT 1",
            (event_id, client_order_id, cumulative_quantity),
        )
        return bool(rows)

    async def save_projected_fill(
        self,
        trade: Trade,
        *,
        event_id: str,
        client_order_id: str,
        cumulative_quantity: float,
        applied_at: datetime,
    ) -> bool:
        """Commit one strategy fill and its idempotency watermark atomically."""

        async with self._lock:
            return await asyncio.to_thread(
                self._save_trade_transaction,
                trade,
                (event_id, client_order_id, cumulative_quantity, _instant(applied_at)),
            )

    def _save_trade_transaction(
        self,
        trade: Trade,
        projection: tuple[str, str, float, str] | None = None,
    ) -> bool:
        original_trade_id = trade.id
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            if projection is not None:
                event_id, client_order_id, cumulative_quantity, _applied_at = projection
                duplicate = self._connection.execute(
                    "SELECT 1 FROM managed_fill_projections "
                    "WHERE event_id = ? OR "
                    "(client_order_id = ? AND cumulative_quantity >= ?) LIMIT 1",
                    (event_id, client_order_id, cumulative_quantity),
                ).fetchone()
                if duplicate is not None:
                    self._connection.execute("ROLLBACK")
                    return False
            self._save_trade_row(trade)
            self._save_orders(trade)
            if projection is not None:
                self._connection.execute(
                    "INSERT INTO managed_fill_projections "
                    "(event_id, client_order_id, cumulative_quantity, applied_at) "
                    "VALUES (?, ?, ?, ?)",
                    projection,
                )
            self._connection.execute("COMMIT")
        except BaseException:
            self._connection.execute("ROLLBACK")
            trade.id = original_trade_id
            raise
        return True

    def _save_trade_row(self, trade: Trade) -> None:
        values = _row_of(trade)
        if trade.id is None:
            columns = ", ".join(_COLUMNS)
            placeholders = ", ".join("?" for _ in _COLUMNS)
            cursor = self._connection.execute(
                f"INSERT INTO trades ({columns}) VALUES ({placeholders})",
                tuple(values[column] for column in _COLUMNS),
            )
            trade.id = int(cursor.lastrowid or 0)
            return
        assignments = ", ".join(f"{column} = ?" for column in _COLUMNS)
        self._connection.execute(
            f"UPDATE trades SET {assignments} WHERE id = ?",
            (*(values[column] for column in _COLUMNS), trade.id),
        )

    def _save_orders(self, trade: Trade) -> None:
        """Write the orders this trade is made of, once each.

        Keyed on the client order id within the trade, so saving a trade twice
        -- which a run does on every change -- records each fill once rather
        than growing the aggregate every time it is written.
        """

        for order in trade.orders:
            values = _order_row_of(order, trade_id=trade.id)
            columns = ", ".join(_ORDER_COLUMNS)
            placeholders = ", ".join("?" for _ in _ORDER_COLUMNS)
            assignments = ", ".join(
                f"{column} = excluded.{column}"
                for column in _ORDER_COLUMNS
                if column not in ("trade_id", "client_order_id")
            )
            self._connection.execute(
                f"INSERT INTO orders ({columns}) VALUES ({placeholders}) "
                f"ON CONFLICT(trade_id, client_order_id) DO UPDATE SET {assignments}",
                tuple(values[column] for column in _ORDER_COLUMNS),
            )

    async def get_trades(
        self,
        pair: str | None = None,
        is_open: bool | None = None,
        strategy_id: str | None = None,
    ) -> list[Trade]:
        """Every trade matching the filters, oldest entry first."""

        clauses: list[str] = []
        arguments: list[Any] = []
        for column, value in (("pair", pair), ("strategy_id", strategy_id)):
            if value is not None:
                clauses.append(f"{column} = ?")
                arguments.append(value)
        if is_open is not None:
            clauses.append("is_open = ?")
            arguments.append(int(is_open))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self._read(
            f"SELECT * FROM trades{where} ORDER BY entry_date, id", tuple(arguments)
        )
        trades = [_trade_of(row) for row in rows]
        for trade in trades:
            # Assigned rather than added: ``add_order`` would replay each fill's
            # arithmetic onto totals the row already carries.
            trade.orders = [
                _order_of(row)
                for row in await self._read(
                    "SELECT * FROM orders WHERE trade_id = ? ORDER BY id", (trade.id,)
                )
            ]
        return trades

    # ---- the one place that touches the connection ------------------------

    async def _read(self, statement: str, arguments: tuple[Any, ...]) -> list[sqlite3.Row]:
        async with self._lock:
            return await asyncio.to_thread(self._execute, statement, arguments)

    async def _write(self, statement: str, arguments: tuple[Any, ...]) -> None:
        async with self._lock:
            await asyncio.to_thread(self._execute, statement, arguments)

    def _execute(self, statement: str, arguments: tuple[Any, ...]) -> list[sqlite3.Row]:
        return self._connection.execute(statement, arguments).fetchall()


async def read_trades_snapshot(path: Path) -> tuple[Trade, ...]:
    """Read every trade in one SQLite snapshot without creating or changing it."""

    return await asyncio.to_thread(_read_trades_snapshot, Path(path))


def _read_trades_snapshot(path: Path) -> tuple[Trade, ...]:
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN")
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version not in (1, SCHEMA_VERSION):
            raise UnsupportedTradeStoreError(
                f"trade store schema {version} is not supported; expected {SCHEMA_VERSION}"
            )
        rows = connection.execute("SELECT * FROM trades ORDER BY entry_date, id").fetchall()
        trades = [_trade_of(row) for row in rows]
        for trade in trades:
            trade.orders = [
                _order_of(row)
                for row in connection.execute(
                    "SELECT * FROM orders WHERE trade_id = ? ORDER BY id", (trade.id,)
                ).fetchall()
            ]
        return tuple(trades)
    finally:
        connection.close()


def _row_of(trade: Trade) -> Mapping[str, Any]:
    """One trade as the columns above, with every value a SQLite type."""

    return {
        "pair": trade.pair,
        "strategy_id": trade.strategy_id,
        "side": trade.side.name,
        "is_open": int(trade.is_open),
        "entry_date": _instant(trade.entry_date),
        "entry_price": float(trade.entry_price),
        "exit_date": None if trade.exit_date is None else _instant(trade.exit_date),
        "exit_price": None if trade.exit_price is None else float(trade.exit_price),
        "amount": float(trade.amount),
        "stake_amount": float(trade.stake_amount),
        "leverage": int(trade.leverage),
        "multiplier": float(trade.multiplier),
        "stop_loss": trade.stop_loss,
        "initial_stop_loss": trade.initial_stop_loss,
        "initial_take_profit_request": (
            None
            if trade.initial_take_profit_request is None
            else json.dumps(trade.initial_take_profit_request.to_dict())
        ),
        "take_profit_request": (
            None
            if trade.take_profit_request is None
            else json.dumps(trade.take_profit_request.to_dict())
        ),
        "duration_seconds": trade.duration.total_seconds(),
        "pnl": float(trade.pnl),
        "pnl_pct": float(trade.pnl_pct),
        "fees": float(trade.fees),
        "slippage": float(trade.slippage),
        "funding_fee": float(trade.funding_fee),
        "current_amount": float(trade.current_amount),
        "current_stake_amount": float(trade.current_stake_amount),
        "current_average_price": float(trade.current_average_price),
        "max_stake_amount": float(trade.max_stake_amount),
        "nr_of_successful_entries": int(trade.nr_of_successful_entries),
        "nr_of_successful_exits": int(trade.nr_of_successful_exits),
        "custom_data": json.dumps(trade.custom_data) if trade.custom_data else None,
    }


def _order_row_of(order: Order, *, trade_id: int | None) -> Mapping[str, Any]:
    return {
        "trade_id": trade_id,
        "order_id": order.order_id,
        "client_order_id": order.client_order_id,
        "timestamp": _instant(order.timestamp),
        "order_type": order.order_type.name,
        "position_effect": order.position_effect.name,
        "symbol": order.symbol,
        "side": order.side.name,
        "price": float(order.price),
        "avg_price": float(order.avg_price),
        "amount": float(order.amount),
        "stake_amount": float(order.stake_amount),
        "fees": float(order.fees),
        "slippage": float(order.slippage),
        "is_filled": int(order.is_filled),
        "realized_pnl": float(order.realized_pnl),
        "tag": order.tag,
    }


def _order_of(row: sqlite3.Row) -> Order:
    return Order(
        order_id=row["order_id"],
        client_order_id=row["client_order_id"],
        timestamp=_moment(row["timestamp"]),
        order_type=OrderType[row["order_type"]],
        position_effect=PositionEffect[row["position_effect"]],
        symbol=row["symbol"],
        side=PositionSide[row["side"]],
        price=row["price"],
        avg_price=row["avg_price"],
        amount=row["amount"],
        stake_amount=row["stake_amount"],
        id=row["id"],
        fees=row["fees"],
        slippage=row["slippage"],
        is_filled=bool(row["is_filled"]),
        realized_pnl=row["realized_pnl"],
        tag=row["tag"],
    )


def _trade_of(row: sqlite3.Row) -> Trade:
    """One stored row back as the object a strategy was given.

    ``id`` is set in the constructor call rather than afterwards, because a
    ``Trade`` built without one treats itself as new and overwrites the running
    totals this row exists to carry.
    """

    request = row["take_profit_request"]
    initial_request = (
        row["initial_take_profit_request"] if "initial_take_profit_request" in row.keys() else None
    )
    return Trade(
        pair=row["pair"],
        entry_date=_moment(row["entry_date"]),
        entry_price=row["entry_price"],
        side=PositionSide[row["side"]],
        stake_amount=row["stake_amount"],
        amount=row["amount"],
        leverage=row["leverage"],
        multiplier=row["multiplier"],
        id=row["id"],
        exit_date=None if row["exit_date"] is None else _moment(row["exit_date"]),
        exit_price=row["exit_price"],
        stop_loss=row["stop_loss"],
        initial_stop_loss=row["initial_stop_loss"],
        initial_take_profit_request=(
            None if initial_request is None else TakeProfitRequest(**json.loads(initial_request))
        ),
        take_profit_request=(None if request is None else TakeProfitRequest(**json.loads(request))),
        is_open=bool(row["is_open"]),
        duration=timedelta(seconds=row["duration_seconds"]),
        pnl=row["pnl"],
        pnl_pct=row["pnl_pct"],
        fees=row["fees"],
        slippage=row["slippage"],
        funding_fee=row["funding_fee"],
        current_amount=row["current_amount"],
        current_stake_amount=row["current_stake_amount"],
        current_average_price=row["current_average_price"],
        max_stake_amount=row["max_stake_amount"],
        nr_of_successful_entries=row["nr_of_successful_entries"],
        nr_of_successful_exits=row["nr_of_successful_exits"],
        custom_data=json.loads(row["custom_data"]) if row["custom_data"] else {},
        strategy_id=row["strategy_id"],
    )


def _instant(value: datetime) -> str:
    """A moment as text that sorts, which is what the index orders on."""

    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat()


def _moment(value: str) -> datetime:
    return datetime.fromisoformat(value)


__all__ = ["SCHEMA_VERSION", "SqliteTradeStore", "UnsupportedTradeStoreError"]
