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
import math
import sqlite3
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

from ohlryn.live import ExchangeExecution, ObservedCostEvent
from ohlryn.live._quantity import quantity_total
from ohlryn.models.trade import (
    Order,
    OrderType,
    PositionEffect,
    PositionSide,
    TakeProfitRequest,
    Trade,
)

#: The ``capital_basis`` row that speaks for the whole account rather than one
#: strategy. Operator-imported evidence lands in the same row, so whichever was
#: certified first is the one a projection measures from.
ACCOUNT_BASIS_SCOPE = "account"

_MAX_FUNDING_EVIDENCE_DISTANCE = timedelta(minutes=5)
_RESIDUAL_EVIDENCE_INTERVAL = timedelta(minutes=1)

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
    custom_data TEXT,
    entry_account_capital REAL,
    entry_account_unrealized_pnl REAL,
    entry_capital_weight REAL
);
CREATE INDEX IF NOT EXISTS trades_open ON trades (is_open, pair, strategy_id);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id INTEGER NOT NULL REFERENCES trades (id) ON DELETE CASCADE,
    fill_index INTEGER NOT NULL DEFAULT 0,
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
    reference_price REAL,
    is_filled INTEGER NOT NULL,
    realized_pnl REAL NOT NULL,
    tag TEXT,
    provenance TEXT
);
CREATE INDEX IF NOT EXISTS orders_trade ON orders (trade_id, id);
CREATE TABLE IF NOT EXISTS account_order_observations (
    symbol TEXT NOT NULL,
    order_family TEXT NOT NULL,
    venue_order_id TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (symbol, order_family, venue_order_id)
);
CREATE TABLE IF NOT EXISTS external_manual_fills (
    symbol TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    event_at TEXT NOT NULL,
    state TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (symbol, execution_id)
);
CREATE INDEX IF NOT EXISTS external_manual_fills_pending
    ON external_manual_fills (symbol, state, event_at);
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
CREATE TABLE IF NOT EXISTS commission_reconcile_jobs (
    venue_order_id TEXT NOT NULL,
    trade_id INTEGER NOT NULL REFERENCES trades (id) ON DELETE CASCADE,
    symbol TEXT NOT NULL,
    status TEXT NOT NULL,
    scheduled_at TEXT NOT NULL,
    next_attempt_at TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TEXT,
    last_success_at TEXT,
    last_error TEXT,
    PRIMARY KEY (symbol, venue_order_id)
);
CREATE INDEX IF NOT EXISTS commission_reconcile_due
    ON commission_reconcile_jobs (status, next_attempt_at, scheduled_at);
CREATE TABLE IF NOT EXISTS cost_ledger (
    exchange TEXT NOT NULL,
    event_type TEXT NOT NULL,
    event_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    amount REAL NOT NULL,
    asset TEXT NOT NULL,
    event_time TEXT NOT NULL,
    venue_order_id TEXT,
    trade_id INTEGER REFERENCES trades (id) ON DELETE SET NULL,
    attribution_status TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (exchange, event_type, event_id)
);
CREATE INDEX IF NOT EXISTS cost_ledger_trade
    ON cost_ledger (trade_id, event_type, venue_order_id);
CREATE TABLE IF NOT EXISTS cost_reconcile_state (
    key TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    cursor_at TEXT,
    next_attempt_at TEXT,
    last_success_at TEXT,
    last_error TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS position_residual_evidence (
    symbol TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    residual REAL NOT NULL,
    PRIMARY KEY (symbol, observed_at)
);
CREATE INDEX IF NOT EXISTS position_residual_time
    ON position_residual_evidence (symbol, observed_at);
-- The risk of the operator's own holding, each time it changed: a stop set,
-- moved or removed, or the holding grown, cut or closed. Append-only, so the
-- history of one holding -- open to close, one position_id -- stays readable
-- after it is closed.
CREATE TABLE IF NOT EXISTS manual_risk_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    cause TEXT NOT NULL,
    quantity REAL NOT NULL,
    average_price REAL NOT NULL,
    stops TEXT NOT NULL,
    mark_price REAL,
    capital REAL,
    unrealized_pnl REAL,
    risk REAL,
    risk_pct_capital REAL,
    risk_pct_equity REAL,
    coverage REAL
);
CREATE INDEX IF NOT EXISTS manual_risk_position ON manual_risk_events (position_id, id);
-- What the account was worth, over time. A single reading answers "how much is
-- there now"; only the series answers "how far below its peak", which is the
-- question an operator actually asks of a live account. It lives here rather
-- than beside the observation artefacts because it is durable evidence about
-- the account, in the same file as the trades that moved it.
CREATE TABLE IF NOT EXISTS capital_history (
    captured_at TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);
-- The certified starting point the series is measured from, and the evidence
-- that certified it. Separate from the series because one is re-observed every
-- tick and the other is established once and then checked for conflicts.
CREATE TABLE IF NOT EXISTS capital_basis (
    scope TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS capital_basis_history (
    digest TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);
-- An operator-entered cash-flow log an operator can revise at any time, unlike
-- the one-time certified evidence in ``capital_basis_history``. Each row is one
-- attested window: "these are every deposit/withdrawal between these two
-- instants", which lets it close a coverage gap the automatic venue-observed
-- windows never reached, not just record an isolated event.
CREATE TABLE IF NOT EXISTS manual_cash_flow_windows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

#: The operator inbox, stated once. The control store may open this file before
#: the ledger has been prepared -- the API is built before the run acquires its
#: runtime directory -- so both apply it, and writing it twice would be two
#: definitions to keep in step.
#:
#: Add new statements **before** ``control_state``, never after it.
#: ``safety._write`` skips this script when ``control_state`` already exists,
#: using the last statement as a sentinel for the whole of it: every ledger in
#: existence already has that table, so anything added behind it would be
#: applied on one path and silently skipped on the other. `executescript` is
#: not atomic either -- each statement autocommits on its own -- so the sentinel
#: has to be the one that lands last.
CONTROL_SCHEMA = """
-- What an operator asked for, and what came of it. Durable because the one
-- answer that matters is the one nobody can reconstruct: a request that was
-- being executed when the process died may or may not have reached the venue,
-- and "we do not know" is the only honest thing to say about it. A queue that
-- lived only in memory would come back empty, and that request would read as
-- though it had never been made.
CREATE TABLE IF NOT EXISTS commands (
    request_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    accepted_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    result TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS control_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

_SCHEMA += CONTROL_SCHEMA

_ORDER_COLUMNS = (
    "trade_id",
    "fill_index",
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
    "reference_price",
    "is_filled",
    "realized_pnl",
    "tag",
    "provenance",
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
    "entry_account_capital",
    "entry_account_unrealized_pnl",
    "entry_capital_weight",
)


@dataclass(frozen=True, slots=True)
class CommissionReconcileJob:
    """One durable request to replace a stream fee with venue-ledger facts."""

    venue_order_id: str
    trade_id: int
    symbol: str
    status: str
    scheduled_at: datetime
    next_attempt_at: datetime
    attempt_count: int


@dataclass(frozen=True, slots=True)
class TradeCostSnapshot:
    """Public-safe projection trust for one persisted trade."""

    trade_id: int
    commission: float | None
    commission_status: str
    funding: float
    confirmed_commission: float
    confirmed_funding: float
    matched_commission: bool
    matched_funding: bool


@dataclass(frozen=True, slots=True)
class ReconcileState:
    key: str
    status: str
    cursor_at: datetime | None
    next_attempt_at: datetime | None
    last_success_at: datetime | None


@dataclass(frozen=True, slots=True)
class CostReconcileSnapshot:
    pending: int
    failed: int
    unavailable: int
    unmatched: int
    orphan: int
    last_success_at: datetime | None


_T = TypeVar("_T")


class SqliteTradeStore:
    """One runtime directory's trades and strategy key/value state.

    Answers the ``Repository`` protocol, so it is handed to a strategy exactly
    where a backtest hands it an in-memory one.
    """

    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self._path = path
        self._lock = asyncio.Lock()
        # Every statement runs on a worker thread, and exactly one thread
        # touches this connection at a time -- the condition the same-thread
        # check exists to enforce, met by a lock instead of by the thread
        # identity. Not the lock above: a coroutine cancelled while its thread
        # is in a statement lets go of that lock at once, and the thread, which
        # cannot be stopped, goes on using the connection. This one is held by
        # the thread itself, and by `close`.
        self._in_use = threading.Lock()
        target: str | Path = f"{path.resolve().as_uri()}?mode=ro" if read_only else path
        self._connection = sqlite3.connect(
            target,
            uri=read_only,
            isolation_level=None,
            check_same_thread=False,
        )
        self._connection.row_factory = sqlite3.Row
        try:
            if not read_only:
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
        # The shape is what the file holds, not a number stamped on it. Every
        # table is created if missing and every added column is added if
        # missing, so an older ledger is brought forward on open -- and a
        # ledger a newer release wrote still opens here. The fill identity
        # upgrade below preserves reads, but older two-column upserts cannot
        # write this index; rollback then needs the pre-upgrade database.
        self._connection.executescript(_SCHEMA)
        _add_missing_columns(self._connection)
        # Create this only after an older orders table has acquired fill_index.
        # Existing rows remain the first known fill; missing history is not inferred.
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            columns = [
                row[2] for row in self._connection.execute("PRAGMA index_info(orders_identity)")
            ]
            if columns != ["trade_id", "client_order_id", "fill_index"]:
                self._connection.execute("DROP INDEX IF EXISTS orders_identity")
                self._connection.execute(
                    "CREATE UNIQUE INDEX orders_identity "
                    "ON orders (trade_id, client_order_id, fill_index)"
                )
            self._connection.execute("COMMIT")
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise

    def close(self) -> None:
        """Release the file. A closed store answers nothing.

        Waits out a statement still running on a worker thread. A caller that
        closes in a ``finally`` runs it the moment its await is cancelled,
        while the thread is still in the statement; closing the connection
        under it took the whole process down.
        """

        with self._in_use:
            self._connection.close()

    def _held(self, function: Callable[..., _T], *arguments: Any) -> _T:
        """Run one unit of connection work on this thread, alone on the connection."""

        with self._in_use:
            return function(*arguments)

    # ---- the strategy's key/value state ----------------------------------

    async def get_kv(self, key: str) -> Any | None:
        row = await self._read("SELECT value FROM strategy_state WHERE key = ?", (key,))
        return None if not row else json.loads(row[0]["value"])

    async def get_kv_by_prefix(self, prefix: str) -> dict[str, Any]:
        """Find durable strategy state even when its symbol left the current universe."""

        rows = await self._read(
            "SELECT key, value FROM strategy_state "
            "WHERE substr(key, 1, length(?)) = ? ORDER BY key",
            (prefix, prefix),
        )
        return {row["key"]: json.loads(row["value"]) for row in rows}

    async def set_kv(self, key: str, value: Any) -> None:
        await self._write(
            "INSERT INTO strategy_state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )

    async def set_kv_many(self, values: dict[str, Any]) -> None:
        """Commit one execution plan and its compatibility fence atomically."""
        rows = [(key, json.dumps(value)) for key, value in values.items()]

        def write() -> None:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                self._connection.executemany(
                    "INSERT INTO strategy_state (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    rows,
                )
                self._connection.execute("COMMIT")
            except BaseException:
                self._connection.execute("ROLLBACK")
                raise

        async with self._lock:
            await asyncio.to_thread(self._held, write)

    async def delete_kv(self, key: str) -> None:
        await self._write("DELETE FROM strategy_state WHERE key = ?", (key,))

    async def delete_kv_prefix(self, prefix: str) -> None:
        """Delete one literal namespace, including symbols containing SQL wildcards."""

        await self._write(
            "DELETE FROM strategy_state WHERE substr(key, 1, length(?)) = ?", (prefix, prefix)
        )

    # ---- trades ----------------------------------------------------------

    async def save_trade(self, trade: Trade) -> None:
        """Insert a trade, or update the row it was read back from.

        A trade with no id is new and is given the one SQLite assigns, so the
        object the caller still holds can be saved again as the same trade
        rather than as a second one.
        """

        async with self._lock:
            await asyncio.to_thread(self._held, self._save_trade_transaction, trade)

    async def restate_trades(self, trades: Sequence[Trade], state: Mapping[str, Any]) -> None:
        """Rewrite open trades and strategy state together, or not at all.

        For a holding restated by the operator -- a split -- where a crash
        between rewriting one owner's trade and the next, or the trades and the
        portfolio target that counts them, would leave a ledger that disagrees
        with itself. Every trade must already be stored.
        """

        if any(trade.id is None for trade in trades):
            raise ValueError("only stored trades can be restated")
        rows = [(key, json.dumps(value)) for key, value in state.items()]

        def write() -> None:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                for trade in trades:
                    self._save_trade_row(trade)
                    self._save_orders(trade)
                self._connection.executemany(
                    "INSERT INTO strategy_state (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    rows,
                )
                self._connection.execute("COMMIT")
            except BaseException:
                self._connection.execute("ROLLBACK")
                raise

        async with self._lock:
            await asyncio.to_thread(self._held, write)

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
        terminal: bool = False,
    ) -> bool:
        """Commit one strategy fill and its idempotency watermark atomically."""

        async with self._lock:
            return await asyncio.to_thread(
                self._held,
                self._save_trade_transaction,
                trade,
                (
                    event_id,
                    client_order_id,
                    cumulative_quantity,
                    _instant(applied_at),
                    terminal,
                ),
            )

    def _save_trade_transaction(
        self,
        trade: Trade,
        projection: tuple[str, str, float, str, bool] | None = None,
    ) -> bool:
        original_trade_id = trade.id
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            if projection is not None:
                event_id, client_order_id, cumulative_quantity, _applied_at, _terminal = projection
                duplicate = self._connection.execute(
                    "SELECT 1 FROM managed_fill_projections "
                    "WHERE event_id = ? OR "
                    "(client_order_id = ? AND cumulative_quantity >= ?) LIMIT 1",
                    (event_id, client_order_id, cumulative_quantity),
                ).fetchone()
                if duplicate is not None:
                    if projection[4]:
                        # The caller has already applied this fill in memory
                        # and will roll it back when we return False. Persist
                        # only the newly learned terminal intent; rewriting the
                        # mutated trade here would make SQLite double-apply it.
                        self._schedule_commission_reconcile(
                            trade,
                            client_order_id=projection[1],
                            scheduled_at=projection[3],
                        )
                        self._connection.execute("COMMIT")
                    else:
                        self._connection.execute("ROLLBACK")
                    return False
                if trade.id is not None:
                    # A late fill extends the quantity a confirmed fee covered.
                    # Invalidate that confirmation before saving its new costs.
                    self._schedule_commission_reconcile(
                        trade,
                        client_order_id=projection[1],
                        scheduled_at=projection[3],
                        new_fill=True,
                        existing_only=not projection[4],
                    )
            self._save_trade_row(trade)
            self._save_orders(trade)
            if projection is not None:
                self._connection.execute(
                    "INSERT INTO managed_fill_projections "
                    "(event_id, client_order_id, cumulative_quantity, applied_at) "
                    "VALUES (?, ?, ?, ?)",
                    projection[:4],
                )
                if projection[4] and original_trade_id is None:
                    self._schedule_commission_reconcile(
                        trade,
                        client_order_id=projection[1],
                        scheduled_at=projection[3],
                        new_fill=True,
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
        authoritative = self._authoritative_trade_costs(trade.id)
        if authoritative is not None:
            if authoritative[0] is not None:
                values["fees"] = authoritative[0]
            values["funding_fee"] = authoritative[1]
        assignments = ", ".join(f"{column} = ?" for column in _COLUMNS)
        self._connection.execute(
            f"UPDATE trades SET {assignments} WHERE id = ?",
            (*(values[column] for column in _COLUMNS), trade.id),
        )

    def _save_orders(self, trade: Trade) -> None:
        """Write the orders this trade is made of, once each.

        The append-only fill sequence within each client order is its durable
        identity. Re-saving a restored trade updates those same rows; a later
        partial fill appends one, even when its timestamp and quantity repeat.
        """

        fill_indices: dict[str, int] = {}
        confirmed_fees: set[tuple[str, str]] = set()
        for order in trade.orders:
            values = _order_row_of(order, trade_id=trade.id)
            fill_index = fill_indices.get(order.client_order_id, 0)
            values["fill_index"] = fill_index
            fill_indices[order.client_order_id] = fill_index + 1
            authoritative_fee = self._authoritative_order_fee(
                trade.id, order.symbol, order.order_id
            )
            if authoritative_fee is not None:
                identity = (order.symbol, order.order_id)
                values["fees"] = 0.0 if identity in confirmed_fees else authoritative_fee
                confirmed_fees.add(identity)
            columns = ", ".join(_ORDER_COLUMNS)
            placeholders = ", ".join("?" for _ in _ORDER_COLUMNS)
            assignments = ", ".join(
                f"{column} = excluded.{column}"
                for column in _ORDER_COLUMNS
                if column not in ("trade_id", "client_order_id", "fill_index")
            )
            self._connection.execute(
                f"INSERT INTO orders ({columns}) VALUES ({placeholders}) "
                f"ON CONFLICT(trade_id, client_order_id, fill_index) DO UPDATE SET {assignments}",
                tuple(values[column] for column in _ORDER_COLUMNS),
            )

    def _schedule_commission_reconcile(
        self,
        trade: Trade,
        *,
        client_order_id: str,
        scheduled_at: str,
        new_fill: bool = False,
        existing_only: bool = False,
    ) -> None:
        order = next(
            (
                candidate
                for candidate in reversed(trade.orders)
                if candidate.client_order_id == client_order_id
            ),
            None,
        )
        if order is None or not order.order_id or trade.id is None:
            return
        if existing_only:
            # A backfill can confirm a nonterminal partial. A newer fill
            # invalidates that coverage without creating a premature job.
            self._connection.execute(
                "UPDATE commission_reconcile_jobs SET status = 'pending', "
                "scheduled_at = ?, next_attempt_at = ?, attempt_count = 0 "
                "WHERE venue_order_id = ? AND symbol = ? AND status = 'succeeded'",
                (scheduled_at, scheduled_at, order.order_id, trade.pair),
            )
            return
        self._connection.execute(
            "INSERT INTO commission_reconcile_jobs "
            "(venue_order_id, trade_id, symbol, status, scheduled_at, next_attempt_at) "
            "VALUES (?, ?, ?, 'pending', ?, ?) "
            "ON CONFLICT(symbol, venue_order_id) DO UPDATE SET "
            "trade_id = excluded.trade_id, symbol = excluded.symbol, "
            "status = CASE WHEN ? THEN 'pending' ELSE commission_reconcile_jobs.status END, "
            "scheduled_at = CASE WHEN ? THEN excluded.scheduled_at "
            "ELSE commission_reconcile_jobs.scheduled_at END, "
            "next_attempt_at = CASE WHEN ? THEN excluded.next_attempt_at "
            "ELSE commission_reconcile_jobs.next_attempt_at END, "
            "attempt_count = CASE WHEN ? THEN 0 ELSE commission_reconcile_jobs.attempt_count END",
            (
                order.order_id,
                trade.id,
                trade.pair,
                scheduled_at,
                scheduled_at,
                new_fill,
                new_fill,
                new_fill,
                new_fill,
            ),
        )

    def _authoritative_trade_costs(self, trade_id: int | None) -> tuple[float | None, float] | None:
        if trade_id is None:
            return None
        commission_complete = self._commission_projection_complete(trade_id)
        row = self._connection.execute(
            "SELECT "
            "COALESCE((SELECT SUM(amount) FROM cost_ledger "
            "          WHERE event_type = 'commission' AND trade_id = ?), 0), "
            "COALESCE((SELECT SUM(amount) FROM cost_ledger "
            "          WHERE event_type = 'funding_fee' AND trade_id = ?), 0), "
            "EXISTS(SELECT 1 FROM cost_ledger WHERE trade_id = ? AND event_type = 'funding_fee')",
            (trade_id, trade_id, trade_id),
        ).fetchone()
        if row is None or (not commission_complete and not bool(row[2])):
            return None
        current = self._connection.execute(
            "SELECT fees, funding_fee FROM trades WHERE id = ?", (trade_id,)
        ).fetchone()
        commission = float(row[0]) if commission_complete else None
        funding = float(row[1]) if bool(row[2]) else float(current["funding_fee"])
        return commission, funding

    def _commission_projection_complete(self, trade_id: int) -> bool:
        order_count = int(
            self._connection.execute(
                "SELECT COUNT(*) FROM (SELECT symbol, order_id FROM orders "
                "WHERE trade_id = ? AND order_id <> '' GROUP BY symbol, order_id)",
                (trade_id,),
            ).fetchone()[0]
        )
        job = self._connection.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN status = 'succeeded' THEN 1 ELSE 0 END) AS succeeded "
            "FROM commission_reconcile_jobs WHERE trade_id = ?",
            (trade_id,),
        ).fetchone()
        return (
            order_count > 0
            and int(job["total"]) == order_count
            and int(job["succeeded"] or 0) == order_count
        )

    def _authoritative_order_fee(
        self, trade_id: int | None, symbol: str, order_id: str
    ) -> float | None:
        if trade_id is None or not order_id:
            return None
        job = self._connection.execute(
            "SELECT status FROM commission_reconcile_jobs "
            "WHERE trade_id = ? AND symbol = ? AND venue_order_id = ?",
            (trade_id, symbol, order_id),
        ).fetchone()
        if job is None or job["status"] != "succeeded":
            return None
        row = self._connection.execute(
            "SELECT COALESCE(SUM(amount), 0) AS total FROM cost_ledger "
            "WHERE trade_id = ? AND event_type = 'commission' AND venue_order_id = ?",
            (trade_id, order_id),
        ).fetchone()
        return float(row["total"])

    async def commission_expected_quantity(self, job: CommissionReconcileJob) -> float:
        async with self._lock:
            return await asyncio.to_thread(self._held, self._commission_quantity, job)

    def _commission_quantity(self, job: CommissionReconcileJob) -> float:
        rows = self._connection.execute(
            "SELECT client_order_id, amount, "
            "(SELECT MAX(cumulative_quantity) FROM managed_fill_projections "
            "WHERE client_order_id = orders.client_order_id) AS cumulative_quantity "
            "FROM orders WHERE trade_id = ? AND symbol = ? AND order_id = ?",
            (job.trade_id, job.symbol, job.venue_order_id),
        ).fetchall()
        quantities: dict[str, list[float]] = {}
        cumulative: dict[str, float] = {}
        for row in rows:
            client_id = row["client_order_id"]
            quantities.setdefault(client_id, []).append(float(row["amount"]))
            if row["cumulative_quantity"] is not None:
                cumulative[client_id] = float(row["cumulative_quantity"])
        return quantity_total(
            cumulative.get(client_id, quantity_total(fills))
            for client_id, fills in quantities.items()
        )

    async def notification_total_fee(self, trade_id: int) -> float | None:
        async with self._lock:

            def read():
                if not self._commission_projection_complete(trade_id):
                    return None
                missing = self._connection.execute(
                    "SELECT 1 FROM commission_reconcile_jobs job "
                    "WHERE trade_id = ? AND NOT EXISTS ("
                    "SELECT 1 FROM cost_ledger cost WHERE cost.trade_id = job.trade_id "
                    "AND cost.venue_order_id = job.venue_order_id "
                    "AND cost.event_type = 'commission' "
                    "AND cost.attribution_status = 'owned') LIMIT 1",
                    (trade_id,),
                ).fetchone()
                if missing is not None:
                    return None
                row = self._connection.execute(
                    "SELECT SUM(amount) FROM cost_ledger WHERE trade_id = ? "
                    "AND event_type = 'commission' AND attribution_status = 'owned'",
                    (trade_id,),
                ).fetchone()
                return float(row[0]) if row[0] is not None else None

            return await asyncio.to_thread(self._held, read)

    async def notification_funding(self, trade_id: int) -> float | None:
        rows = await self._read(
            "SELECT SUM(amount) AS total FROM cost_ledger WHERE trade_id = ? "
            "AND event_type = 'funding_fee' AND attribution_status = 'owned'",
            (trade_id,),
        )
        return float(rows[0]["total"]) if rows[0]["total"] is not None else None

    async def notification_fill_quantity(self, client_order_id: str) -> float:
        rows = await self._read(
            "SELECT COALESCE(MAX(cumulative_quantity), 0) AS quantity "
            "FROM managed_fill_projections WHERE client_order_id = ?",
            (client_order_id,),
        )
        return float(rows[0]["quantity"])

    async def notification_order_fee(
        self, trade_id: int, symbol: str, order_id: str
    ) -> float | None:
        """Confirmed order total; an empty venue response is not a zero fee fact."""
        async with self._lock:

            def read():
                fee = self._authoritative_order_fee(trade_id, symbol, order_id)
                count = self._connection.execute(
                    # Not by symbol: rows recorded before the symbol was the
                    # trade's own carry the venue's spelling of it.
                    "SELECT COUNT(*) FROM cost_ledger WHERE trade_id = ? "
                    "AND event_type = 'commission' AND venue_order_id = ? "
                    "AND attribution_status = 'owned'",
                    (trade_id, order_id),
                ).fetchone()[0]
                return fee if count else None

            return await asyncio.to_thread(self._held, read)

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
        return await self._with_orders(rows)

    async def get_trades_by_id(self, trade_ids: Iterable[int]) -> list[Trade]:
        """These trades, open or closed, oldest entry first; an unknown id is absent."""

        ids = sorted(set(trade_ids))
        if not ids:
            return []
        rows = await self._read(
            f"SELECT * FROM trades WHERE id IN ({', '.join('?' for _ in ids)}) "
            "ORDER BY entry_date, id",
            tuple(ids),
        )
        return await self._with_orders(rows)

    async def _with_orders(self, rows: list[sqlite3.Row]) -> list[Trade]:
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

    # ---- authoritative live costs ---------------------------------------

    async def claim_due_commission_jobs(
        self,
        *,
        now: datetime,
        scheduled_before: datetime,
        limit: int,
        lease: timedelta,
    ) -> tuple[CommissionReconcileJob, ...]:
        """Lease due jobs so a restart can recover work without duplicate loops."""

        async with self._lock:
            return await asyncio.to_thread(
                self._held,
                self._claim_due_commission_jobs,
                now,
                scheduled_before,
                limit,
                lease,
            )

    def _claim_due_commission_jobs(
        self,
        now: datetime,
        scheduled_before: datetime,
        limit: int,
        lease: timedelta,
    ) -> tuple[CommissionReconcileJob, ...]:
        now_text = _instant(now)
        due = self._connection.execute(
            "SELECT 1 FROM commission_reconcile_jobs "
            "WHERE status IN ('pending', 'retrying', 'running') "
            "AND scheduled_at <= ? AND next_attempt_at <= ? LIMIT 1",
            (_instant(scheduled_before), now_text),
        ).fetchone()
        if due is None:
            return ()
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            rows = self._connection.execute(
                "SELECT * FROM commission_reconcile_jobs "
                "WHERE status IN ('pending', 'retrying', 'running') "
                "AND scheduled_at <= ? AND next_attempt_at <= ? "
                "ORDER BY next_attempt_at, venue_order_id LIMIT ?",
                (_instant(scheduled_before), now_text, limit),
            ).fetchall()
            leased_until = _instant(now + lease)
            for row in rows:
                self._connection.execute(
                    "UPDATE commission_reconcile_jobs SET status = 'running', "
                    "attempt_count = attempt_count + 1, last_attempt_at = ?, "
                    "next_attempt_at = ? WHERE symbol = ? AND venue_order_id = ?",
                    (now_text, leased_until, row["symbol"], row["venue_order_id"]),
                )
            self._connection.execute("COMMIT")
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        return tuple(
            CommissionReconcileJob(
                venue_order_id=str(row["venue_order_id"]),
                trade_id=int(row["trade_id"]),
                symbol=str(row["symbol"]),
                status="running",
                scheduled_at=_moment(row["scheduled_at"]),
                next_attempt_at=_moment(row["next_attempt_at"]),
                attempt_count=int(row["attempt_count"]) + 1,
            )
            for row in rows
        )

    async def complete_commission_reconcile(
        self,
        job: CommissionReconcileJob,
        *,
        exchange: str,
        events: list[ObservedCostEvent],
        observed_at: datetime,
        covered_quantity: float | None = None,
    ) -> tuple[int, int]:
        """Store one order lookup and rebuild its trade projection atomically."""

        async with self._lock:
            return await asyncio.to_thread(
                self._held,
                self._complete_commission_reconcile,
                job,
                exchange,
                events,
                observed_at,
                covered_quantity,
            )

    def _complete_commission_reconcile(
        self,
        job: CommissionReconcileJob,
        exchange: str,
        events: list[ObservedCostEvent],
        observed_at: datetime,
        covered_quantity: float | None = None,
    ) -> tuple[int, int]:
        inserted = 0
        unmatched = 0
        expected_asset = _settlement_asset(job.symbol)
        projectable = all(
            event.order_id != job.venue_order_id or event.asset.upper() == expected_asset
            for event in events
        )
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            if covered_quantity is not None and not math.isclose(
                self._commission_quantity(job),
                covered_quantity,
                rel_tol=1e-8,
                abs_tol=1e-12,
            ):
                # A late fill reopened this job while the old lookup was in flight.
                # Leave its new pending generation untouched for the next lease.
                self._connection.execute("COMMIT")
                return 0, 0
            for event in events:
                owned = event.order_id == job.venue_order_id
                unmatched += int(not owned)
                before = self._connection.total_changes
                self._connection.execute(
                    "INSERT INTO cost_ledger "
                    "(exchange, event_type, event_id, symbol, amount, asset, event_time, "
                    " venue_order_id, trade_id, attribution_status, observed_at) "
                    "VALUES (?, 'commission', ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(exchange, event_type, event_id) DO UPDATE SET "
                    "symbol = excluded.symbol, amount = excluded.amount, asset = excluded.asset, "
                    "event_time = excluded.event_time, venue_order_id = excluded.venue_order_id, "
                    "trade_id = excluded.trade_id, "
                    "attribution_status = excluded.attribution_status, "
                    "observed_at = excluded.observed_at",
                    (
                        exchange,
                        event.event_id,
                        # The job's own symbol rather than the execution's: a venue
                        # spells it its own way (`BTCUSDT`), and the rows of one
                        # trade have to be found under the name the trade has.
                        job.symbol,
                        float(event.amount),
                        event.asset,
                        _instant(event.event_time),
                        event.order_id,
                        job.trade_id if owned and projectable else None,
                        (
                            "owned"
                            if owned and projectable
                            else "unavailable-asset"
                            if owned
                            else "unmatched"
                        ),
                        _instant(observed_at),
                    ),
                )
                inserted += int(self._connection.total_changes > before)
            status = "succeeded" if projectable else "unavailable"
            self._connection.execute(
                "UPDATE commission_reconcile_jobs SET status = ?, "
                "next_attempt_at = ?, last_success_at = ?, last_error = ? "
                "WHERE symbol = ? AND venue_order_id = ?",
                (
                    status,
                    _instant(observed_at),
                    _instant(observed_at) if projectable else None,
                    None if projectable else "unsupported-commission-asset",
                    job.symbol,
                    job.venue_order_id,
                ),
            )
            self._recalculate_trade_costs(job.trade_id)
            self._connection.execute("COMMIT")
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        return inserted, unmatched

    async def defer_commission_reconcile(
        self,
        job: CommissionReconcileJob,
        *,
        next_attempt_at: datetime,
        error: str,
        terminal: bool = False,
    ) -> None:
        status = "failed" if terminal else "retrying"
        await self._write(
            "UPDATE commission_reconcile_jobs SET status = ?, next_attempt_at = ?, "
            "last_error = ? WHERE symbol = ? AND venue_order_id = ?",
            (status, _instant(next_attempt_at), error[:500], job.symbol, job.venue_order_id),
        )

    async def record_position_residual(
        self,
        *,
        symbol: str,
        observed_at: datetime,
        residual: float,
    ) -> None:
        """Persist account-vs-owned quantity evidence without adopting the residual."""

        async with self._lock:
            await asyncio.to_thread(
                self._held,
                self._record_position_residual,
                symbol,
                observed_at,
                float(residual),
            )

    def _record_position_residual(
        self, symbol: str, observed_at: datetime, residual: float
    ) -> None:
        latest = self._connection.execute(
            "SELECT observed_at, residual FROM position_residual_evidence "
            "WHERE symbol = ? ORDER BY observed_at DESC LIMIT 1",
            (symbol,),
        ).fetchone()
        if (
            latest is not None
            and abs(float(latest["residual"]) - residual) <= 1e-9
            and observed_at - _moment(latest["observed_at"]) < _RESIDUAL_EVIDENCE_INTERVAL
        ):
            return
        self._connection.execute(
            "INSERT INTO position_residual_evidence (symbol, observed_at, residual) "
            "VALUES (?, ?, ?) ON CONFLICT(symbol, observed_at) DO UPDATE SET "
            "residual = excluded.residual",
            (symbol, _instant(observed_at), residual),
        )

    async def record_manual_risk_event(self, event: Mapping[str, Any]) -> None:
        """Append one change of the operator's holding and the risk it carried then."""

        columns = (
            "position_id",
            "symbol",
            "side",
            "at",
            "kind",
            "cause",
            "quantity",
            "average_price",
            "stops",
            "mark_price",
            "capital",
            "unrealized_pnl",
            "risk",
            "risk_pct_capital",
            "risk_pct_equity",
            "coverage",
        )
        values = tuple(
            json.dumps(event["stops"]) if column == "stops" else event.get(column)
            for column in columns
        )
        await self._write(
            f"INSERT INTO manual_risk_events ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)})",
            values,
        )

    async def manual_risk_events(
        self, *, position_id: int | None = None, symbol: str | None = None
    ) -> list[dict[str, Any]]:
        """The recorded risk events, oldest first, of one holding or one instrument."""

        clauses: list[str] = []
        arguments: list[Any] = []
        if position_id is not None:
            clauses.append("position_id = ?")
            arguments.append(position_id)
        if symbol is not None:
            clauses.append("symbol = ?")
            arguments.append(symbol)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self._read(
            f"SELECT * FROM manual_risk_events{where} ORDER BY id", tuple(arguments)
        )
        return [{**dict(row), "stops": json.loads(row["stops"])} for row in rows]

    async def confirmed_commissions(self, trade_ids: Sequence[int]) -> dict[int, float | None]:
        def read() -> dict[int, float | None]:
            result = {}
            for trade_id in trade_ids:
                costs = self._authoritative_trade_costs(trade_id)
                result[trade_id] = None if costs is None else costs[0]
            return result

        async with self._lock:
            return await asyncio.to_thread(self._held, read)

    async def latest_manual_booking(self, symbol: str) -> datetime | None:
        rows = await self._read(
            "SELECT o.timestamp FROM orders o JOIN trades t ON t.id = o.trade_id "
            "WHERE t.pair = ? AND t.strategy_id = 'manual' "
            "AND o.tag IN ('manual_adopt', 'manual_release') ORDER BY o.timestamp DESC LIMIT 1",
            (symbol,),
        )
        return _moment(rows[0]["timestamp"]) if rows else None

    async def external_booking_rows(self, symbol: str, client_id: str) -> list[tuple[float, float]]:
        prefix = client_id + ":"
        rows = await self._read(
            "SELECT o.amount, o.price FROM orders o JOIN trades t ON t.id = o.trade_id "
            "WHERE t.pair = ? AND t.strategy_id = 'manual' "
            "AND (o.client_order_id = ? OR substr(o.client_order_id, 1, ?) = ?)",
            (symbol, client_id, len(prefix), prefix),
        )
        return [(row["amount"], row["price"]) for row in rows]

    async def record_account_order(self, row: Mapping[str, Any]) -> None:
        await self._write(
            "INSERT INTO account_order_observations "
            "(symbol, order_family, venue_order_id, updated_at, payload) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(symbol, order_family, venue_order_id) DO UPDATE SET "
            "updated_at = excluded.updated_at, payload = excluded.payload "
            "WHERE excluded.updated_at >= account_order_observations.updated_at",
            (
                row["instrument_id"],
                row["order_family"],
                row["venue_order_id"],
                row["updated_at"],
                json.dumps(row, allow_nan=False),
            ),
        )

    async def account_order(self, symbol: str, family: str, order_id: str) -> dict[str, Any] | None:
        rows = await self._read(
            "SELECT payload FROM account_order_observations "
            "WHERE symbol = ? AND order_family = ? AND venue_order_id = ?",
            (symbol, family, order_id),
        )
        return json.loads(rows[0]["payload"]) if rows else None

    async def account_orders(
        self, symbol: str | None = None, *, limit: int = 200, include_open: bool = False
    ) -> list[dict[str, Any]]:
        where = "" if symbol is None else " WHERE symbol = ?"
        terminal = (
            "LOWER(COALESCE(json_extract(payload, '$.status'),'unknown')) "
            "IN ('filled','canceled','cancelled','rejected','expired')"
        )
        if include_open:
            where += (" WHERE " if symbol is None else " AND ") + terminal
        rows = await self._read(
            "SELECT payload FROM account_order_observations"
            + where
            + " ORDER BY updated_at DESC LIMIT ?",
            (limit,) if symbol is None else (symbol, limit),
        )
        result = [json.loads(row["payload"]) for row in rows]
        if include_open:
            clauses = "NOT (" + terminal + ")"
            if symbol is not None:
                clauses += " AND symbol = ?"
            opened = await self._read(
                "SELECT payload FROM account_order_observations WHERE " + clauses,
                () if symbol is None else (symbol,),
            )
            by_id = {
                (r["instrument_id"], r["order_family"], r["venue_order_id"]): r for r in result
            }
            for row in opened:
                value = json.loads(row["payload"])
                by_id[(value["instrument_id"], value["order_family"], value["venue_order_id"])] = (
                    value
                )
            result = list(by_id.values())
        return result

    async def external_manual_fill(self, symbol: str, execution_id: str) -> dict[str, Any] | None:
        rows = await self._read(
            "SELECT payload FROM external_manual_fills WHERE symbol = ? AND execution_id = ?",
            (symbol, execution_id),
        )
        return json.loads(rows[0]["payload"]) if rows else None

    async def pending_external_manual_fills(self, symbol: str) -> list[dict[str, Any]]:
        rows = await self._read(
            "SELECT payload FROM external_manual_fills WHERE symbol = ? "
            "AND state IN ('pending', 'unresolved') "
            "ORDER BY event_at, execution_id",
            (symbol,),
        )
        return [json.loads(row["payload"]) for row in rows]

    async def record_external_manual_fill(self, row: Mapping[str, Any]) -> None:
        await self._write(
            "INSERT INTO external_manual_fills (symbol, execution_id, event_at, state, payload) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(symbol, execution_id) DO UPDATE SET "
            "state = excluded.state, payload = excluded.payload",
            (
                row["instrument_id"],
                row["execution_id"],
                row.get("at") or row["collected_at"],
                row["state"],
                json.dumps(row, allow_nan=False),
            ),
        )

    async def managed_venue_order(self, symbol: str, order_id: str) -> dict[str, Any] | None:
        rows = await self._read(
            "SELECT t.strategy_id, o.provenance FROM orders o JOIN trades t ON t.id = o.trade_id "
            "WHERE t.pair = ? AND o.order_id = ? "
            "AND o.client_order_id NOT LIKE 'external:%' LIMIT 1",
            (symbol, order_id),
        )
        if not rows:
            return None
        return {
            "owner": rows[0]["strategy_id"],
            "origin": (json.loads(rows[0]["provenance"] or "{}")).get("origin", "unknown"),
        }

    async def owns_venue_order(self, order_id: str) -> bool:
        """Whether a fill of this venue order is booked in this ledger, under any owner."""

        if not order_id:
            return False
        rows = await self._read("SELECT 1 FROM orders WHERE order_id = ? LIMIT 1", (order_id,))
        return bool(rows)

    async def last_fills(self) -> dict[str, datetime]:
        """When each instrument last filled, open holding or closed."""

        rows = await self._read(
            "SELECT t.pair AS pair, max(o.timestamp) AS at FROM orders o "
            "JOIN trades t ON o.trade_id = t.id WHERE o.is_filled = 1 GROUP BY t.pair",
            (),
        )
        return {str(row["pair"]): _moment(row["at"]) for row in rows}

    async def position_disagreements(self) -> dict[str, tuple[datetime, float]]:
        """Each instrument whose latest account reading disagreed with the ledger.

        When that reading was taken and the difference it found. An instrument
        whose latest reading agreed is not listed.
        """

        return _disagreements(await self._read(_DISAGREEMENTS, ()))

    async def residual_episode_start(self, symbol: str) -> datetime | None:
        """When the account last agreed with the ledger on ``symbol``, as evidence recorded.

        A difference standing now began after that reading. With no agreeing
        reading on record, the earliest reading of the difference; with no
        reading at all, ``None``.
        """

        agreed = await self._read(
            "SELECT observed_at FROM position_residual_evidence WHERE symbol = ? "
            "AND abs(residual) <= 1e-9 ORDER BY observed_at DESC LIMIT 1",
            (symbol,),
        )
        if agreed:
            return _moment(agreed[0]["observed_at"])
        earliest = await self._read(
            "SELECT observed_at FROM position_residual_evidence WHERE symbol = ? "
            "ORDER BY observed_at LIMIT 1",
            (symbol,),
        )
        return _moment(earliest[0]["observed_at"]) if earliest else None

    async def get_reconcile_state(self, key: str) -> ReconcileState | None:
        rows = await self._read("SELECT * FROM cost_reconcile_state WHERE key = ?", (key,))
        if not rows:
            return None
        row = rows[0]
        return ReconcileState(
            key=str(row["key"]),
            status=str(row["status"]),
            cursor_at=_optional_moment(row["cursor_at"]),
            next_attempt_at=_optional_moment(row["next_attempt_at"]),
            last_success_at=_optional_moment(row["last_success_at"]),
        )

    async def set_reconcile_state(
        self,
        key: str,
        *,
        status: str,
        updated_at: datetime,
        cursor_at: datetime | None = None,
        next_attempt_at: datetime | None = None,
        last_success_at: datetime | None = None,
        last_error: str | None = None,
    ) -> None:
        await self._write(
            "INSERT INTO cost_reconcile_state "
            "(key, status, cursor_at, next_attempt_at, last_success_at, last_error, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
            "status = excluded.status, cursor_at = excluded.cursor_at, "
            "next_attempt_at = excluded.next_attempt_at, "
            "last_success_at = excluded.last_success_at, last_error = excluded.last_error, "
            "updated_at = excluded.updated_at",
            (
                key,
                status,
                None if cursor_at is None else _instant(cursor_at),
                None if next_attempt_at is None else _instant(next_attempt_at),
                None if last_success_at is None else _instant(last_success_at),
                last_error,
                _instant(updated_at),
            ),
        )

    async def ingest_funding_events(
        self,
        *,
        exchange: str,
        events: list[ObservedCostEvent],
        symbols: Mapping[str, str],
        observed_at: datetime,
    ) -> tuple[int, int]:
        """Store account facts and project only uniquely-owned, zero-residual events."""

        async with self._lock:
            return await asyncio.to_thread(
                self._held,
                self._ingest_funding_events,
                exchange,
                events,
                symbols,
                observed_at,
            )

    def _ingest_funding_events(
        self,
        exchange: str,
        events: list[ObservedCostEvent],
        symbols: Mapping[str, str],
        observed_at: datetime,
    ) -> tuple[int, int]:
        matched = 0
        orphan = 0
        affected: set[int] = set()
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            for event in events:
                previous = self._connection.execute(
                    "SELECT trade_id FROM cost_ledger "
                    "WHERE exchange = ? AND event_type = 'funding_fee' AND event_id = ?",
                    (exchange, event.event_id),
                ).fetchone()
                if previous is not None and previous["trade_id"] is not None:
                    affected.add(int(previous["trade_id"]))
                canonical = symbols.get(event.symbol)
                trade_id = self._funding_owner(canonical, event.event_time) if canonical else None
                if trade_id is None:
                    orphan += 1
                else:
                    matched += 1
                    affected.add(trade_id)
                self._connection.execute(
                    "INSERT INTO cost_ledger "
                    "(exchange, event_type, event_id, symbol, amount, asset, event_time, "
                    " venue_order_id, trade_id, attribution_status, observed_at) "
                    "VALUES (?, 'funding_fee', ?, ?, ?, ?, ?, NULL, ?, ?, ?) "
                    "ON CONFLICT(exchange, event_type, event_id) DO UPDATE SET "
                    "symbol = excluded.symbol, amount = excluded.amount, asset = excluded.asset, "
                    "event_time = excluded.event_time, trade_id = excluded.trade_id, "
                    "attribution_status = excluded.attribution_status, "
                    "observed_at = excluded.observed_at",
                    (
                        exchange,
                        event.event_id,
                        event.symbol,
                        float(event.amount),
                        event.asset,
                        _instant(event.event_time),
                        trade_id,
                        "owned" if trade_id is not None else "orphan",
                        _instant(observed_at),
                    ),
                )
            for trade_id in affected:
                self._recalculate_trade_costs(trade_id)
            self._connection.execute("COMMIT")
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        return matched, orphan

    async def ingest_backfill_commissions(
        self,
        *,
        exchange: str,
        executions: list[ExchangeExecution],
        symbols: Mapping[str, str],
        available_order_keys: set[tuple[str, str]],
        unavailable_order_keys: set[tuple[str, str]],
        observed_at: datetime,
    ) -> tuple[int, int]:
        """Apply window results through the same ledger/projection tables as live."""

        async with self._lock:
            return await asyncio.to_thread(
                self._held,
                self._ingest_backfill_commissions,
                exchange,
                executions,
                symbols,
                available_order_keys,
                unavailable_order_keys,
                observed_at,
            )

    def _ingest_backfill_commissions(
        self,
        exchange: str,
        executions: list[ExchangeExecution],
        symbols: Mapping[str, str],
        available_order_keys: set[tuple[str, str]],
        unavailable_order_keys: set[tuple[str, str]],
        observed_at: datetime,
    ) -> tuple[int, int]:
        owned = 0
        unmatched = 0
        affected: set[int] = set()
        unprojectable_keys: set[tuple[str, str]] = set()
        now_text = _instant(observed_at)
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            for execution in executions:
                canonical = symbols.get(execution.symbol)
                owners = self._connection.execute(
                    "SELECT trade_id, MIN(timestamp) AS timestamp FROM orders "
                    "WHERE symbol = ? AND order_id = ? GROUP BY trade_id",
                    (canonical, execution.order_id),
                ).fetchall()
                owner_trade_id = int(owners[0]["trade_id"]) if len(owners) == 1 else None
                projectable = (
                    owner_trade_id is not None
                    and canonical is not None
                    and execution.commission_asset.upper() == _settlement_asset(canonical)
                )
                trade_id = owner_trade_id if projectable else None
                owned += int(owner_trade_id is not None)
                unmatched += int(owner_trade_id is None)
                if owner_trade_id is not None:
                    affected.add(owner_trade_id)
                if owner_trade_id is not None and not projectable and canonical is not None:
                    unprojectable_keys.add((canonical, execution.order_id))
                self._connection.execute(
                    "INSERT INTO cost_ledger "
                    "(exchange, event_type, event_id, symbol, amount, asset, event_time, "
                    "venue_order_id, trade_id, attribution_status, observed_at) "
                    "VALUES (?, 'commission', ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(exchange, event_type, event_id) DO UPDATE SET "
                    "amount = excluded.amount, asset = excluded.asset, "
                    "trade_id = excluded.trade_id, "
                    "attribution_status = excluded.attribution_status, "
                    "observed_at = excluded.observed_at",
                    (
                        exchange,
                        execution.execution_id,
                        execution.symbol,
                        float(execution.commission),
                        execution.commission_asset,
                        str(owners[0]["timestamp"]) if owners else now_text,
                        execution.order_id,
                        trade_id,
                        (
                            "owned"
                            if trade_id is not None
                            else "unavailable-asset"
                            if owner_trade_id is not None
                            else "unmatched"
                        ),
                        now_text,
                    ),
                )
            for (symbol, order_id), status in (
                *((key, "succeeded") for key in available_order_keys),
                *((key, "unavailable") for key in unavailable_order_keys),
            ):
                owners = self._connection.execute(
                    "SELECT orders.trade_id, trades.pair, MIN(orders.timestamp) AS timestamp "
                    "FROM orders "
                    "JOIN trades ON trades.id = orders.trade_id "
                    "WHERE orders.symbol = ? AND orders.order_id = ? GROUP BY orders.trade_id",
                    (symbol, order_id),
                ).fetchall()
                if len(owners) != 1:
                    continue
                row = owners[0]
                if (symbol, order_id) in unprojectable_keys:
                    status = "unavailable"
                affected.add(int(row["trade_id"]))
                existing = self._connection.execute(
                    "SELECT status FROM commission_reconcile_jobs "
                    "WHERE symbol = ? AND venue_order_id = ?",
                    (symbol, order_id),
                ).fetchone()
                if (
                    status == "unavailable"
                    and (symbol, order_id) not in unprojectable_keys
                    and existing is not None
                    and existing["status"] == "succeeded"
                ):
                    continue
                self._connection.execute(
                    "INSERT INTO commission_reconcile_jobs "
                    "(venue_order_id, trade_id, symbol, status, scheduled_at, next_attempt_at, "
                    "last_success_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(symbol, venue_order_id) DO UPDATE SET "
                    "status = excluded.status, "
                    "last_success_at = excluded.last_success_at",
                    (
                        order_id,
                        int(row["trade_id"]),
                        str(row["pair"]),
                        status,
                        str(row["timestamp"]),
                        now_text,
                        now_text if status == "succeeded" else None,
                    ),
                )
            for trade_id in affected:
                self._recalculate_trade_costs(trade_id)
            self._connection.execute("COMMIT")
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        return owned, unmatched

    def _funding_owner(self, symbol: str, event_time: datetime) -> int | None:
        event_text = _instant(event_time)
        candidates = self._connection.execute(
            "SELECT id FROM trades WHERE pair = ? AND entry_date <= ? "
            "AND (exit_date IS NULL OR exit_date >= ?)",
            (symbol, event_text, event_text),
        ).fetchall()
        if len(candidates) != 1:
            return None
        before = self._connection.execute(
            "SELECT observed_at, residual FROM position_residual_evidence "
            "WHERE symbol = ? AND observed_at <= ? ORDER BY observed_at DESC LIMIT 1",
            (symbol, event_text),
        ).fetchone()
        after = self._connection.execute(
            "SELECT observed_at, residual FROM position_residual_evidence "
            "WHERE symbol = ? AND observed_at >= ? ORDER BY observed_at LIMIT 1",
            (symbol, event_text),
        ).fetchone()
        if before is None or after is None:
            return None
        if (
            event_time - _moment(before["observed_at"]) > _MAX_FUNDING_EVIDENCE_DISTANCE
            or _moment(after["observed_at"]) - event_time > _MAX_FUNDING_EVIDENCE_DISTANCE
        ):
            return None
        if abs(float(before["residual"])) > 1e-9 or abs(float(after["residual"])) > 1e-9:
            return None
        return int(candidates[0]["id"])

    async def cost_reconcile_snapshot(self) -> CostReconcileSnapshot:
        async with self._lock:
            return await asyncio.to_thread(self._held, self._cost_reconcile_snapshot)

    def _cost_reconcile_snapshot(self) -> CostReconcileSnapshot:
        return _cost_reconcile_snapshot_of(self._connection)

    def _recalculate_trade_costs(self, trade_id: int) -> None:
        commission = self._connection.execute(
            "SELECT COALESCE(SUM(amount), 0) AS total FROM cost_ledger "
            "WHERE trade_id = ? AND event_type = 'commission'",
            (trade_id,),
        ).fetchone()
        funding = self._connection.execute(
            "SELECT COALESCE(SUM(amount), 0) AS total FROM cost_ledger "
            "WHERE trade_id = ? AND event_type = 'funding_fee'",
            (trade_id,),
        ).fetchone()
        if self._commission_projection_complete(trade_id):
            self._connection.execute(
                "UPDATE trades SET fees = ?, funding_fee = ? WHERE id = ?",
                (float(commission["total"]), float(funding["total"]), trade_id),
            )
        else:
            self._connection.execute(
                "UPDATE trades SET funding_fee = ? WHERE id = ?",
                (float(funding["total"]), trade_id),
            )
        self._connection.execute(
            "UPDATE orders SET fees = CASE WHEN id = ("
            "SELECT MIN(fill.id) FROM orders fill WHERE fill.trade_id = orders.trade_id "
            "AND fill.symbol = orders.symbol AND fill.order_id = orders.order_id) "
            "THEN COALESCE(("
            "SELECT SUM(cost_ledger.amount) FROM cost_ledger "
            "WHERE cost_ledger.trade_id = orders.trade_id "
            "AND cost_ledger.event_type = 'commission' "
            "AND cost_ledger.venue_order_id = orders.order_id), 0) ELSE 0 END "
            "WHERE trade_id = ? AND order_id IN ("
            "SELECT venue_order_id FROM commission_reconcile_jobs "
            "WHERE trade_id = ? AND status = 'succeeded' "
            "AND symbol = orders.symbol)",
            (trade_id, trade_id),
        )

    # ---- what the account was worth, over time ----------------------------

    async def record_capital(self, observation: Mapping[str, Any]) -> None:
        """Append one reading of the account, unless it says what the last one said.

        An account answers the same thing on most readings and `captured_at` is
        the key, so storing every reading wrote the previous row again under a
        new time -- read every five seconds that is over seventeen thousand
        rows a day, nearly all of them copies. What the series is for is the shape of
        the account over time, and a repeated value adds no shape.
        """

        from ohlryn.application.live.operator_observation import json_value

        captured_at = observation.get("captured_at")
        if captured_at is None:
            return
        # Shaped here rather than trusted from the caller: this is the boundary
        # that owns the bytes, and a datetime reaching `json.dumps` fails the
        # whole tick rather than the one field that was not converted.
        record = {**json_value(observation), "captured_at": _capital_instant(captured_at)}
        payload = json.dumps(record, allow_nan=False)
        rows = await self._read(
            "SELECT payload FROM capital_history ORDER BY captured_at DESC LIMIT 1", ()
        )
        if rows:
            previous = json.loads(rows[0]["payload"])
            previous.pop("captured_at", None)
            current = dict(record)
            current.pop("captured_at", None)
            if previous == current:
                return
        await self._write(
            "INSERT OR REPLACE INTO capital_history VALUES (?,?)",
            (record["captured_at"], payload),
        )

    async def import_capital_evidence(
        self,
        evidence: dict[str, Any],
        *,
        runtime_identity: str,
        exchange: str,
        currency: str,
        strategy_ids: set[str],
        earliest_trade_at: datetime | None,
        now: datetime,
    ) -> dict[str, Any]:
        """Establish the starting point a return is measured from.

        Two conflicts are refused rather than absorbed. The same cashflow event
        arriving with different numbers means one of the two submissions is
        wrong, and silently keeping the newer one would move a published return
        with nothing to show why. An equity reading that disagrees with one
        already stored for the same instant means the same about the series.
        """

        from ohlryn.application.live.capital import validate_capital_evidence

        scope, basis, records = validate_capital_evidence(
            evidence,
            runtime_identity=runtime_identity,
            exchange=exchange,
            currency=currency,
            strategy_ids=strategy_ids,
            earliest_trade_at=earliest_trade_at,
            now=now,
        )
        incoming = {
            event["event_id"]: {**event, "event_time": _capital_instant(event["event_time"])}
            for event in (evidence.get("cashflows") or {}).get("flows", [])
        }
        for row in await self._read("SELECT payload FROM capital_basis_history", ()):
            for event in (json.loads(row["payload"]).get("cashflows") or {}).get("flows", []):
                normalized = {**event, "event_time": _capital_instant(event["event_time"])}
                if event["event_id"] in incoming and incoming[event["event_id"]] != normalized:
                    raise ValueError("capital cashflow evidence conflicts with prior evidence")
        for record in records:
            at = _capital_instant(record["captured_at"])
            record["captured_at"] = at
            existing = await self._read(
                "SELECT payload FROM capital_history WHERE captured_at=?", (at,)
            )
            if existing:
                previous = json.loads(existing[0]["payload"])
                if (
                    previous.get("account", {}).get("total_equity")
                    != record["account"]["total_equity"]
                ):
                    raise ValueError(
                        "capital evidence conflicts with an existing equity observation"
                    )
                continue
            await self._write(
                "INSERT INTO capital_history VALUES (?,?)",
                (at, json.dumps(record, allow_nan=False)),
            )
        await self._write(
            "INSERT OR IGNORE INTO capital_basis_history VALUES (?,?)",
            (basis["evidence_sha256"], json.dumps(evidence, allow_nan=False)),
        )
        await self._write(
            "INSERT OR REPLACE INTO capital_basis VALUES (?,?)",
            (scope, json.dumps(basis, allow_nan=False)),
        )
        return basis

    async def account_baseline(self) -> dict[str, Any] | None:
        """The certified starting point this account's return is measured from.

        Read here rather than from an observation artefact because it is the one
        durable value that a restart must not invent. A run that came up with a
        fresh baseline would move the published return curve with nothing to
        show why, so the answer has to outlive the process that first observed
        it -- which is what this file is for.

        A ledger written before the basis had a row of its own still carries the
        value: every capital reading recorded the baseline it was measured from.
        One of those is adopted once, so the series a live account has already
        published stays measured from the same point. Which one is
        :func:`adopted_account_basis`'s rule, stated there and nowhere else.
        """

        rows = await self._read(
            "SELECT payload FROM capital_basis WHERE scope=?", (ACCOUNT_BASIS_SCOPE,)
        )
        if rows:
            return dict(json.loads(rows[0]["payload"]))
        adopted = await self._adoptable_account_baseline()
        if adopted is None:
            return None
        await self._write(
            "INSERT OR IGNORE INTO capital_basis VALUES (?,?)",
            (ACCOUNT_BASIS_SCOPE, json.dumps(adopted, allow_nan=False)),
        )
        return adopted

    async def establish_account_baseline(
        self, *, at: datetime, equity: float, currency: str
    ) -> dict[str, Any]:
        """Certify the starting point from the first balance a run could read.

        ``INSERT OR IGNORE`` rather than a replace: an operator who imported
        certified evidence has said something this cannot improve on, and a run
        that overwrote it every start-up would silently undo the import.
        """

        basis = _observed_account_basis(at=at, equity=equity, currency=currency)
        await self._write(
            "INSERT OR IGNORE INTO capital_basis VALUES (?,?)",
            (ACCOUNT_BASIS_SCOPE, json.dumps(basis, allow_nan=False)),
        )
        stored = await self.account_baseline()
        return basis if stored is None else stored

    async def _adoptable_account_baseline(self) -> dict[str, Any] | None:
        return adopted_account_basis(
            json.loads(row["payload"])
            for row in await self._read(
                "SELECT payload FROM capital_history ORDER BY captured_at DESC", ()
            )
        )

    async def read_capital_records(self) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        """The series and the bases, in the order a projection expects them."""

        rows = await self._read("SELECT payload FROM capital_history ORDER BY captured_at", ())
        # One payload per tick; parsing them all is not work for the event loop.
        records = await asyncio.to_thread(lambda: [json.loads(row["payload"]) for row in rows])
        return records, await self.read_capital_bases()

    async def read_capital_bases(self) -> dict[str, dict[str, Any]]:
        """The stored bases by scope, without the series measured against them."""

        return {
            row["scope"]: json.loads(row["payload"])
            for row in await self._read("SELECT scope,payload FROM capital_basis", ())
        }

    async def list_manual_cash_flow_windows(self) -> list[dict[str, Any]]:
        """Every operator-entered window, in the order they were created.

        The table is added by the schema script every writer runs, without a
        schema version of its own: a ledger that has it still opens under a
        release that predates it, so rolling back stays possible. A read-only
        reader may therefore open a ledger no writer of this release has
        touched yet. That is "none recorded yet" -- checked by asking whether
        the table exists rather than by catching "no such table", so an
        unrelated read failure (a lock, a corrupt page) still surfaces.
        """

        exists = await self._read(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            ("manual_cash_flow_windows",),
        )
        if not exists:
            return []
        rows = await self._read(
            "SELECT id, payload, created_at, updated_at FROM manual_cash_flow_windows ORDER BY id",
            (),
        )
        return [
            {
                "id": int(row["id"]),
                **json.loads(row["payload"]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    async def add_manual_cash_flow_window(
        self, window: dict[str, Any], *, currency: str, now: datetime
    ) -> int:
        from ohlryn.application.live.capital import validate_manual_cash_flow_window

        normalized = validate_manual_cash_flow_window(window, currency=currency, now=now)
        body = json.dumps(normalized, allow_nan=False)
        at = _instant(now)
        async with self._lock:
            return await asyncio.to_thread(
                self._held, self._insert_manual_cash_flow_window, body, at, normalized
            )

    def _insert_manual_cash_flow_window(
        self, body: str, at: str, normalized: dict[str, Any]
    ) -> int:
        self._reject_overlapping_manual_window(normalized, exclude_id=None)
        cursor = self._connection.execute(
            "INSERT INTO manual_cash_flow_windows (payload, created_at, updated_at) "
            "VALUES (?, ?, ?)",
            (body, at, at),
        )
        return int(cursor.lastrowid or 0)

    async def update_manual_cash_flow_window(
        self, window_id: int, window: dict[str, Any], *, currency: str, now: datetime
    ) -> None:
        from ohlryn.application.live.capital import validate_manual_cash_flow_window

        normalized = validate_manual_cash_flow_window(window, currency=currency, now=now)
        body = json.dumps(normalized, allow_nan=False)
        at = _instant(now)
        async with self._lock:
            updated = await asyncio.to_thread(
                self._held, self._update_manual_cash_flow_window, window_id, body, at, normalized
            )
        if not updated:
            raise KeyError(f"manual cash-flow window {window_id} not found")

    def _update_manual_cash_flow_window(
        self, window_id: int, body: str, at: str, normalized: dict[str, Any]
    ) -> bool:
        self._reject_overlapping_manual_window(normalized, exclude_id=window_id)
        cursor = self._connection.execute(
            "UPDATE manual_cash_flow_windows SET payload = ?, updated_at = ? WHERE id = ?",
            (body, at, window_id),
        )
        return cursor.rowcount > 0

    def _reject_overlapping_manual_window(
        self, normalized: dict[str, Any], *, exclude_id: int | None
    ) -> None:
        """Refuse a window that overlaps another: distinct windows have distinct
        namespaced event ids, so two windows re-asserting the same real flow
        would double it into ``project_capital``'s cashflow total instead of
        being caught as a conflict the way a repeated venue event id is.
        """

        left, right = _moment(normalized["observed_from"]), _moment(normalized["observed_to"])
        statement = "SELECT id, payload FROM manual_cash_flow_windows"
        arguments: tuple[Any, ...] = ()
        if exclude_id is not None:
            statement += " WHERE id != ?"
            arguments = (exclude_id,)
        for row in self._connection.execute(statement, arguments).fetchall():
            existing = json.loads(row["payload"])
            existing_left = _moment(existing["observed_from"])
            existing_right = _moment(existing["observed_to"])
            if left < existing_right and existing_left < right:
                raise ValueError(f"manual cash-flow window overlaps existing window {row['id']}")

    async def delete_manual_cash_flow_window(self, window_id: int) -> None:
        async with self._lock:
            deleted = await asyncio.to_thread(
                self._held, self._delete_manual_cash_flow_window, window_id
            )
        if not deleted:
            raise KeyError(f"manual cash-flow window {window_id} not found")

    def _delete_manual_cash_flow_window(self, window_id: int) -> bool:
        cursor = self._connection.execute(
            "DELETE FROM manual_cash_flow_windows WHERE id = ?", (window_id,)
        )
        return cursor.rowcount > 0

    # ---- the one place that touches the connection ------------------------

    async def _read(self, statement: str, arguments: tuple[Any, ...]) -> list[sqlite3.Row]:
        async with self._lock:
            return await asyncio.to_thread(self._held, self._execute, statement, arguments)

    async def _write(self, statement: str, arguments: tuple[Any, ...]) -> None:
        async with self._lock:
            await asyncio.to_thread(self._held, self._execute, statement, arguments)

    def _execute(self, statement: str, arguments: tuple[Any, ...]) -> list[sqlite3.Row]:
        return self._connection.execute(statement, arguments).fetchall()


async def read_account_basis(path: Path) -> dict[str, Any] | None:
    """The account basis a projection measures from, without opening it to write.

    Same answer the owning run gets, reached without the migration: a reader is
    not the right place to decide that a value becomes durable, and the run that
    holds this file is.
    """

    return await asyncio.to_thread(_read_account_basis, Path(path))


def _read_account_basis(path: Path) -> dict[str, Any] | None:
    connection: sqlite3.Connection | None = None
    try:
        # Opening is inside the guard with the queries. A ledger that is absent,
        # unopenable, or was written before the basis had a table is "not
        # recorded" -- none of them is an error a reader should raise.
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        stored = connection.execute(
            "SELECT payload FROM capital_basis WHERE scope=?", (ACCOUNT_BASIS_SCOPE,)
        ).fetchone()
        if stored is not None:
            return dict(json.loads(stored["payload"]))
        return adopted_account_basis(
            json.loads(row["payload"])
            for row in connection.execute(
                "SELECT payload FROM capital_history ORDER BY captured_at DESC"
            )
        )
    except sqlite3.DatabaseError:
        return None
    finally:
        if connection is not None:
            connection.close()


def adopted_account_basis(records: Iterable[Any]) -> dict[str, Any] | None:
    # Newest first. See below for why the newest is the one that decides.
    """The baseline a capital series is already measured from, if it carries one.

    The **latest** reading decides, not the earliest. Every capital record names
    the baseline it was measured from, and a projection with no stored basis
    reads the newest of them. A ledger whose baseline changed part-way -- a
    runtime directory replaced while this series survived -- therefore has two
    answers in it, and adopting the older one would move a published return
    curve at the moment this value became durable. Adopting what the projection
    is already using moves nothing, which is the whole point of adopting rather
    than certifying afresh.

    Shared with that projection rather than restated beside it, so the two
    cannot drift apart later. ``records`` arrive newest first, so this stops at
    the row that decides instead of reading a series to reach its end -- the
    query says the order rather than this reversing one it was handed.

    A record with no account at all is passed over: the venue refuses a balance
    often enough, and a reading taken while it did carries no baseline to adopt.
    A record that *has* an account whose baseline is missing, mis-typed or not
    finite is the opposite case, and it stops the search rather than sending it
    further back. Reaching past damage to an older baseline would move the
    published curve at the moment this value became durable -- which is the one
    thing adopting exists to avoid -- and it would do it because of corruption,
    silently. No answer is the honest one there.
    """

    for record in records:
        account = record.get("account") if isinstance(record, dict) else None
        if not isinstance(account, dict):
            continue
        at = account.get("baseline_at")
        equity = account.get("baseline_equity")
        currency = account.get("currency")
        if not isinstance(at, str | datetime) or not isinstance(currency, str):
            return None
        if isinstance(equity, bool) or not isinstance(equity, int | float):
            return None
        if not math.isfinite(equity):
            return None
        return _observed_account_basis(
            at=at,
            equity=float(equity),
            currency=currency,
            source_reference="trades.db:capital_history.account.baseline",
        )
    return None


def _observed_account_basis(
    *,
    at: datetime | str,
    equity: float,
    currency: str,
    source_reference: str = "runtime:account_balance",
) -> dict[str, Any]:
    """One venue-observed balance, in the shape a capital projection reads.

    ``source_reference`` names where the number came from, not where it ends up.
    A projection reads this before the row exists as well as after, so pointing
    at the row would be untrue exactly when it is most likely to be read.
    """

    return {
        "amount": float(equity),
        "currency": currency,
        "effective_at": _capital_instant(at),
        "history_scope": "since_baseline",
        "source": "runtime",
        "source_reference": source_reference,
        "certified": True,
        "certification": "venue_observed",
    }


def _capital_instant(value: Any) -> str:
    """One spelling for the key, so the same instant cannot store two rows."""

    moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    if moment.tzinfo is None:
        raise ValueError("capital observation time must state its offset")
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


async def read_cost_reconcile_snapshot(path: Path) -> CostReconcileSnapshot:
    """Read public-safe cost health without migrating or writing the runtime DB."""

    return await asyncio.to_thread(_read_cost_reconcile_snapshot, Path(path))


def ledger_records_history(path: Path) -> bool:
    """Whether the ledger at ``path`` holds a trade or an order.

    Read without writing, before a run adopts the directory. A WAL database
    whose side files are gone -- which is how a clean shutdown leaves it on
    most builds -- cannot be opened read-only, but has nothing pending
    either, so it is read as immutable. A ledger that cannot be read answers
    yes: refusing is what keeps a run from adopting a ledger it could not look
    inside.
    """

    path = Path(path)
    if not path.is_file():
        return False
    wal = path.with_name(path.name + "-wal")
    mode = "mode=ro" if wal.exists() else "immutable=1"
    try:
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?{mode}", uri=True)
        try:
            return any(
                connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None
                for table in ("trades", "orders")
                if has_tables(connection, table)
            )
        finally:
            connection.close()
    except sqlite3.Error:
        return True


def has_tables(connection: sqlite3.Connection, *names: str) -> bool:
    """Whether every named table exists in this file."""

    found = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN "
            f"({', '.join('?' * len(names))})",
            names,
        )
    }
    return found == set(names)


def _read_cost_reconcile_snapshot(path: Path) -> CostReconcileSnapshot:
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        if not has_tables(connection, "commission_reconcile_jobs", "cost_ledger"):
            return CostReconcileSnapshot(0, 0, 0, 0, 0, None)
        return _cost_reconcile_snapshot_of(connection)
    finally:
        connection.close()


def _cost_reconcile_snapshot_of(connection: sqlite3.Connection) -> CostReconcileSnapshot:
    counts = {
        str(row["status"]): int(row["count"])
        for row in connection.execute(
            "SELECT status, COUNT(*) AS count FROM commission_reconcile_jobs GROUP BY status"
        ).fetchall()
    }
    event_counts = {
        str(row["attribution_status"]): int(row["count"])
        for row in connection.execute(
            "SELECT attribution_status, COUNT(*) AS count FROM cost_ledger "
            "GROUP BY attribution_status"
        ).fetchall()
    }
    state_counts = {
        str(row["status"]): int(row["count"])
        for row in connection.execute(
            "SELECT status, COUNT(*) AS count FROM cost_reconcile_state GROUP BY status"
        ).fetchall()
    }
    successes = [
        row[0]
        for row in connection.execute(
            "SELECT last_success_at FROM commission_reconcile_jobs "
            "WHERE last_success_at IS NOT NULL UNION ALL "
            "SELECT last_success_at FROM cost_reconcile_state "
            "WHERE last_success_at IS NOT NULL"
        ).fetchall()
    ]
    last_success = max((_moment(value) for value in successes), default=None)
    return CostReconcileSnapshot(
        pending=sum(
            counts.get(status, 0) + state_counts.get(status, 0)
            for status in ("pending", "retrying", "running")
        ),
        failed=counts.get("failed", 0) + state_counts.get("failed", 0),
        unavailable=counts.get("unavailable", 0) + state_counts.get("unavailable", 0),
        unmatched=event_counts.get("unmatched", 0),
        orphan=event_counts.get("orphan", 0),
        last_success_at=last_success,
    )


async def read_trades_snapshot(path: Path) -> tuple[Trade, ...]:
    """Read every trade in one SQLite snapshot without creating or changing it."""

    rows = await read_live_trade_snapshot(path)
    return tuple(trade for trade, _cost in rows)


async def read_live_trade_snapshot(
    path: Path,
) -> tuple[tuple[Trade, TradeCostSnapshot], ...]:
    """Read trades and cost trust from the same immutable SQLite snapshot."""

    return await asyncio.to_thread(_read_live_trade_snapshot, Path(path))


_DISAGREEMENTS = (
    "SELECT e.symbol, e.observed_at, e.residual FROM position_residual_evidence e "
    "JOIN (SELECT symbol, max(observed_at) AS at FROM position_residual_evidence "
    "GROUP BY symbol) latest ON e.symbol = latest.symbol AND e.observed_at = latest.at "
    "WHERE abs(e.residual) > 1e-9"
)


def _disagreements(rows: Iterable[sqlite3.Row]) -> dict[str, tuple[datetime, float]]:
    return {
        str(row["symbol"]): (_moment(row["observed_at"]), float(row["residual"])) for row in rows
    }


async def read_position_disagreements(path: Path) -> dict[str, tuple[datetime, float]]:
    """:meth:`SqliteTradeStore.position_disagreements`, from one read-only snapshot."""

    return await asyncio.to_thread(_read_position_disagreements, Path(path))


def _read_position_disagreements(path: Path) -> dict[str, tuple[datetime, float]]:
    if not path.exists():
        return {}
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'position_residual_evidence'"
        ).fetchone()
        return {} if exists is None else _disagreements(connection.execute(_DISAGREEMENTS))
    finally:
        connection.close()


async def read_attention_records(path: Path) -> list[dict[str, Any]]:
    """The records a run keeps of what it did instead of stopping (``attention:`` keys)."""

    return await asyncio.to_thread(_read_attention_records, Path(path))


def _read_attention_records(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'strategy_state'"
        ).fetchone()
        if exists is None:
            return []
        rows = connection.execute(
            "SELECT value FROM strategy_state WHERE key LIKE 'attention:%' ORDER BY key"
        ).fetchall()
        return [json.loads(row[0]) for row in rows]
    finally:
        connection.close()


async def read_manual_risk_events(
    path: Path, *, position_id: int | None = None
) -> list[dict[str, Any]]:
    """The operator's holdings' risk events, oldest first, from one read-only snapshot."""

    return await asyncio.to_thread(_read_manual_risk_events, Path(path), position_id)


def _read_manual_risk_events(path: Path, position_id: int | None) -> list[dict[str, Any]]:
    if not path.exists():
        # A run that has not written its ledger yet has no history either.
        return []
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'manual_risk_events'"
        ).fetchone()
        if exists is None:
            return []
        where, arguments = ("WHERE position_id = ?", (position_id,)) if position_id else ("", ())
        rows = connection.execute(
            f"SELECT * FROM manual_risk_events {where} ORDER BY id", arguments
        ).fetchall()
        return [{**dict(row), "stops": json.loads(row["stops"])} for row in rows]
    finally:
        connection.close()


async def read_open_trades(path: Path) -> tuple[Trade, ...]:
    """Open trades with their orders, read from one immutable SQLite snapshot.

    The connection is opened, read and closed on the one worker thread, as
    `read_live_trade_snapshot` does. A reader that opened a store here and
    closed it in a ``finally`` closed it under its own worker thread when the
    awaiting request was cancelled: the thread cannot be stopped, and a
    connection closed mid-statement took the whole process down.
    """

    return await asyncio.to_thread(_read_open_trades, Path(path))


def _read_open_trades(path: Path) -> tuple[Trade, ...]:
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN")
        trades = [
            _trade_of(row)
            for row in connection.execute(
                "SELECT * FROM trades WHERE is_open = 1 ORDER BY entry_date, id"
            ).fetchall()
        ]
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


def _read_trades_snapshot(path: Path) -> tuple[Trade, ...]:
    return tuple(trade for trade, _cost in _read_live_trade_snapshot(path))


def _read_live_trade_snapshot(path: Path) -> tuple[tuple[Trade, TradeCostSnapshot], ...]:
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN")
        # A ledger from before cost reconciliation has no cost tables; its
        # trades are still read, with their costs "not recorded".
        costs = has_tables(connection, "cost_ledger", "commission_reconcile_jobs")
        rows = connection.execute("SELECT * FROM trades ORDER BY entry_date, id").fetchall()
        trades = [_trade_of(row) for row in rows]
        owned_costs: dict[int, dict[str, float]] = {}
        matched_costs: dict[int, set[str]] = {}
        if costs:
            for row in connection.execute(
                "SELECT trade_id, event_type, SUM(amount) AS total FROM cost_ledger "
                "WHERE trade_id IS NOT NULL AND attribution_status = 'owned' "
                "AND event_type IN ('commission', 'funding_fee') "
                "GROUP BY trade_id, event_type"
            ):
                owned_costs.setdefault(int(row["trade_id"]), {})[str(row["event_type"])] = float(
                    row["total"]
                )
            for row in connection.execute(
                "SELECT DISTINCT trade_id, event_type FROM cost_ledger "
                "WHERE trade_id IS NOT NULL AND attribution_status = 'matched' "
                "AND event_type IN ('commission', 'funding_fee')"
            ):
                matched_costs.setdefault(int(row["trade_id"]), set()).add(str(row["event_type"]))
        for trade in trades:
            trade.orders = [
                _order_of(row)
                for row in connection.execute(
                    "SELECT * FROM orders WHERE trade_id = ? ORDER BY id", (trade.id,)
                ).fetchall()
            ]
        snapshots: list[tuple[Trade, TradeCostSnapshot]] = []
        for trade in trades:
            if trade.id is None or not costs:
                cost = TradeCostSnapshot(
                    trade_id=int(trade.id or 0),
                    commission=None,
                    commission_status="not-recorded",
                    funding=float(trade.funding_fee),
                    confirmed_commission=0.0,
                    confirmed_funding=0.0,
                    matched_commission=False,
                    matched_funding=False,
                )
            else:
                confirmed = owned_costs.get(trade.id, {})
                confirmed_commission = confirmed.get("commission", 0.0)
                confirmed_funding = confirmed.get("funding_fee", 0.0)
                jobs = connection.execute(
                    "SELECT status FROM commission_reconcile_jobs WHERE trade_id = ?",
                    (trade.id,),
                ).fetchall()
                order_count = int(
                    connection.execute(
                        "SELECT COUNT(DISTINCT order_id) FROM orders "
                        "WHERE trade_id = ? AND order_id <> ''",
                        (trade.id,),
                    ).fetchone()[0]
                )
                statuses = {str(row["status"]) for row in jobs}
                if not jobs or len(jobs) < order_count:
                    commission_status = "not-recorded"
                    commission = None
                elif statuses <= {"succeeded"}:
                    commission_status = "succeeded"
                    commission = float(trade.fees)
                elif "unavailable" in statuses:
                    commission_status = "unavailable"
                    commission = None
                elif "failed" in statuses:
                    commission_status = "failed"
                    commission = None
                else:
                    commission_status = "pending"
                    commission = None
                cost = TradeCostSnapshot(
                    trade_id=trade.id,
                    commission=commission,
                    commission_status=commission_status,
                    funding=float(trade.funding_fee),
                    confirmed_commission=confirmed_commission,
                    confirmed_funding=confirmed_funding,
                    matched_commission="commission" in matched_costs.get(trade.id, set()),
                    matched_funding="funding_fee" in matched_costs.get(trade.id, set()),
                )
            snapshots.append((trade, cost))
        return tuple(snapshots)
    finally:
        connection.close()


def _add_missing_columns(connection: sqlite3.Connection) -> None:
    """Bring an older ledger's tables up to `_SCHEMA` by adding what they lack.

    `CREATE TABLE IF NOT EXISTS` leaves an existing table as it was, so a
    column added to the schema later would never reach a ledger written
    before it. The schema is built in memory and compared table by table, and
    every column missing on disk is added with its declared type and default
    -- so adding a column is a change to `_SCHEMA` alone.

    Only what `ALTER TABLE ADD COLUMN` can express is added. A column that is
    `NOT NULL` without a default, or a key, cannot be added to rows that
    already exist, and is refused here rather than half-applied: that change
    needs a migration written for it.
    """

    reference = sqlite3.connect(":memory:")
    try:
        reference.executescript(_SCHEMA)
        tables = [
            row[0]
            for row in reference.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        for table in tables:
            present = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            for _cid, name, declared, notnull, default, key in reference.execute(
                f"PRAGMA table_info({table})"
            ):
                if name in present:
                    continue
                if key or (notnull and default is None):
                    raise RuntimeError(
                        f"trade ledger column {table}.{name} cannot be added to existing "
                        "rows; it needs a migration of its own"
                    )
                clause = f"ALTER TABLE {table} ADD COLUMN {name} {declared}"
                if notnull:
                    clause += " NOT NULL"
                if default is not None:
                    clause += f" DEFAULT {default}"
                connection.execute(clause)
    finally:
        reference.close()


def _row_of(trade: Trade) -> dict[str, Any]:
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
        "custom_data": _custom_data_text(trade.custom_data),
        "entry_account_capital": trade.entry_account_capital,
        "entry_account_unrealized_pnl": trade.entry_account_unrealized_pnl,
        "entry_capital_weight": trade.entry_capital_weight,
    }


def _custom_data_text(custom_data: Mapping[str, Any]) -> str | None:
    """A strategy's own notes, in a form the ledger can store.

    The slot is free-form by design, so what arrives is whatever the strategy
    put there. A value read out of a candle column is a `pandas.Timestamp`,
    which is a `datetime` subclass the JSON encoder does not know, and handing
    it straight to `json.dumps` raised -- which stopped the *fill* from being
    recorded and left the ledger disagreeing with the venue over a note nobody
    but the strategy reads.

    `json_value` already maps those onto JSON for the capital series, so this
    reuses it rather than inventing a second answer. A note it cannot map is
    dropped on its own, because losing one is not worth failing to record the
    fill it was attached to.
    """

    if not custom_data:
        return None
    from ohlryn.application.live.operator_observation import json_value

    stored: dict[str, Any] = {}
    for key, value in custom_data.items():
        try:
            stored[str(key)] = json_value(value)
        except ValueError:
            # An instant with no timezone is the one thing `json_value` refuses,
            # and a note is not worth the fill.
            continue
    return json.dumps(stored, allow_nan=False) if stored else None


def _order_row_of(order: Order, *, trade_id: int | None) -> dict[str, Any]:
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
        "reference_price": order.reference_price,
        "is_filled": int(order.is_filled),
        "realized_pnl": float(order.realized_pnl),
        "tag": order.tag,
        "provenance": json.dumps(order.provenance, allow_nan=False),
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
        reference_price=row["reference_price"] if "reference_price" in row.keys() else None,
        is_filled=bool(row["is_filled"]),
        realized_pnl=row["realized_pnl"],
        tag=row["tag"],
        provenance=json.loads(row["provenance"])
        if "provenance" in row.keys() and row["provenance"]
        else {},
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
        entry_account_capital=row["entry_account_capital"],
        entry_account_unrealized_pnl=row["entry_account_unrealized_pnl"],
        entry_capital_weight=row["entry_capital_weight"],
    )


def _settlement_asset(symbol: str) -> str:
    if ":" in symbol:
        return symbol.rsplit(":", 1)[1].upper()
    if "/" in symbol:
        return symbol.split("/", 1)[1].upper()
    return ""


def _instant(value: datetime) -> str:
    """A moment as text that sorts, which is what the index orders on."""

    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat()


def _moment(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _optional_moment(value: str | None) -> datetime | None:
    return None if value is None else _moment(value)


__all__ = [
    "has_tables",
    "CommissionReconcileJob",
    "CostReconcileSnapshot",
    "ReconcileState",
    "SqliteTradeStore",
    "TradeCostSnapshot",
    "read_live_trade_snapshot",
    "read_manual_risk_events",
    "read_open_trades",
    "read_cost_reconcile_snapshot",
    "read_trades_snapshot",
]
