"""Where a paper venue keeps its account between processes.

One SQLite file in the run's own directory, written in the same transaction as
the change it records. A restart reads back exactly what the last process
answered, which is what lets a recovering run ask its usual questions -- which
orders rest, what is held, what the account is worth -- and get the answers it
got before it stopped.

Quantities and prices of a position are kept as the decimal text they were
computed in, so a position built and closed in lots returns to zero rather
than to a float residue that reads as one lot still open.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from ohlryn.live import OrderSide, OrderStatus, TimeInForce
from ohlryn.models.trade import OrderType

#: Bumped when a table changes shape. A book written by another version is
#: refused rather than read into the wrong columns.
SCHEMA_VERSION = "1"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS book (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    client_order_id TEXT NOT NULL UNIQUE,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    type TEXT NOT NULL,
    price REAL NOT NULL,
    orig_qty REAL NOT NULL,
    time_in_force TEXT NOT NULL,
    reduce_only INTEGER NOT NULL,
    status TEXT NOT NULL,
    exec_qty REAL NOT NULL,
    exec_quote REAL NOT NULL,
    commission REAL NOT NULL,
    conditional_triggered INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS orders_open ON orders (status, symbol);
CREATE INDEX IF NOT EXISTS orders_window ON orders (symbol, created_at);
CREATE TABLE IF NOT EXISTS executions (
    execution_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    price REAL NOT NULL,
    amount REAL NOT NULL,
    quote REAL NOT NULL,
    commission REAL NOT NULL,
    realized_pnl REAL NOT NULL,
    is_maker INTEGER NOT NULL,
    executed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS executions_order ON executions (order_id);
CREATE INDEX IF NOT EXISTS executions_window ON executions (symbol, executed_at);
CREATE TABLE IF NOT EXISTS positions (
    symbol TEXT PRIMARY KEY,
    amount TEXT NOT NULL,
    avg_price TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS leverage (
    symbol TEXT PRIMARY KEY,
    leverage INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS funding (
    event_id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    rate REAL NOT NULL,
    mark_price REAL NOT NULL,
    position TEXT NOT NULL,
    amount REAL NOT NULL,
    funding_time TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS funding_window ON funding (funding_time);
CREATE TABLE IF NOT EXISTS funding_cursor (
    symbol TEXT PRIMARY KEY,
    settled_through TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dividends (
    symbol TEXT NOT NULL,
    ex_date TEXT NOT NULL,
    kind TEXT NOT NULL,
    per_share TEXT NOT NULL,
    shares TEXT NOT NULL,
    amount TEXT NOT NULL,
    credited_at TEXT NOT NULL,
    PRIMARY KEY (symbol, ex_date, kind)
);
"""


@dataclass(slots=True)
class PaperOrder:
    """One order as the paper book holds it."""

    order_id: str
    client_order_id: str
    symbol: str
    side: OrderSide
    type: OrderType
    #: The limit price, or the trigger of a conditional order. Zero for a
    #: market order.
    price: float
    orig_qty: float
    time_in_force: TimeInForce
    reduce_only: bool
    status: OrderStatus
    created_at: datetime
    updated_at: datetime
    exec_qty: float = 0.0
    exec_quote: float = 0.0
    commission: float = 0.0
    conditional_triggered: bool = False


@dataclass(frozen=True, slots=True)
class PaperExecution:
    execution_id: str
    order_id: str
    symbol: str
    side: OrderSide
    price: float
    amount: float
    quote: float
    commission: float
    realized_pnl: float
    is_maker: bool
    executed_at: datetime


@dataclass(frozen=True, slots=True)
class PaperFunding:
    event_id: str
    symbol: str
    rate: float
    mark_price: float
    #: The signed position the rate was charged on.
    position: Decimal
    #: Positive when the position paid, negative when it received.
    amount: float
    funding_time: datetime


@dataclass(frozen=True, slots=True)
class PaperPosition:
    #: Signed: long above zero, short below.
    amount: Decimal
    avg_price: Decimal


class PaperBookStore:
    """The file, and nothing about what the numbers in it mean."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._connection: sqlite3.Connection | None = None

    @property
    def path(self) -> Path:
        return self._path

    def open(self, *, starting_balance: float, opened_at: datetime) -> bool:
        """Open the file, creating the book when there is none. True when it was new."""

        self._path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self._path, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        connection.executescript(_SCHEMA)
        self._connection = connection
        version = self.meta("schema_version")
        if version is not None and version != SCHEMA_VERSION:
            connection.close()
            self._connection = None
            raise RuntimeError(
                f"paper book {self._path} has schema {version}, this engine reads {SCHEMA_VERSION}"
            )
        if version is not None:
            return False
        with self.transaction():
            self._set("schema_version", SCHEMA_VERSION)
            self._set("starting_balance", repr(float(starting_balance)))
            self._set("wallet", str(Decimal(str(starting_balance))))
            self._set("next_order_id", "1")
            self._set("next_execution_id", "1")
            self._set("opened_at", _instant(opened_at))
        return True

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    @property
    def _db(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError("the paper book is not open; initialize the venue first")
        return self._connection

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    # ---- book --------------------------------------------------------------

    def meta(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM book WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def _set(self, key: str, value: str) -> None:
        self._db.execute(
            "INSERT INTO book (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def wallet(self) -> Decimal:
        return Decimal(self.meta("wallet") or "0")

    def set_wallet(self, wallet: Decimal) -> None:
        self._set("wallet", str(wallet))

    def next_id(self, kind: str) -> str:
        key = f"next_{kind}_id"
        current = int(self.meta(key) or "1")
        self._set(key, str(current + 1))
        return str(current)

    # ---- orders ------------------------------------------------------------

    def save_order(self, order: PaperOrder) -> None:
        self._db.execute(
            "INSERT INTO orders (order_id, client_order_id, symbol, side, type, price, orig_qty, "
            "time_in_force, reduce_only, status, exec_qty, exec_quote, commission, "
            "conditional_triggered, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(order_id) DO UPDATE SET status = excluded.status, "
            "exec_qty = excluded.exec_qty, exec_quote = excluded.exec_quote, "
            "commission = excluded.commission, "
            "conditional_triggered = excluded.conditional_triggered, "
            "updated_at = excluded.updated_at",
            (
                order.order_id,
                order.client_order_id,
                order.symbol,
                order.side.value,
                order.type.value,
                order.price,
                order.orig_qty,
                order.time_in_force.value,
                int(order.reduce_only),
                order.status.value,
                order.exec_qty,
                order.exec_quote,
                order.commission,
                int(order.conditional_triggered),
                _instant(order.created_at),
                _instant(order.updated_at),
            ),
        )

    def open_orders(self) -> list[PaperOrder]:
        rows = self._db.execute(
            "SELECT * FROM orders WHERE status = ? ORDER BY CAST(order_id AS INTEGER)",
            (OrderStatus.PENDING.value,),
        ).fetchall()
        return [_order(row) for row in rows]

    def find_order(self, *, order_id: str | None, client_order_id: str | None) -> PaperOrder | None:
        row = None
        if order_id:
            row = self._db.execute(
                "SELECT * FROM orders WHERE order_id = ?", (order_id,)
            ).fetchone()
        if row is None and client_order_id:
            row = self._db.execute(
                "SELECT * FROM orders WHERE client_order_id = ?", (client_order_id,)
            ).fetchone()
        return None if row is None else _order(row)

    def client_order_id_taken(self, client_order_id: str) -> bool:
        return (
            self._db.execute(
                "SELECT 1 FROM orders WHERE client_order_id = ?", (client_order_id,)
            ).fetchone()
            is not None
        )

    def orders_between(
        self, symbol: str, start: datetime | None, end: datetime | None, limit: int
    ) -> list[PaperOrder]:
        rows = self._db.execute(
            "SELECT * FROM orders WHERE symbol = ? AND created_at >= ? AND created_at <= ? "
            "ORDER BY created_at DESC, CAST(order_id AS INTEGER) DESC LIMIT ?",
            (
                symbol,
                _instant(start) if start is not None else "",
                _instant(end) if end is not None else "~",
                limit,
            ),
        ).fetchall()
        return [_order(row) for row in reversed(rows)]

    # ---- executions --------------------------------------------------------

    def add_execution(self, execution: PaperExecution) -> None:
        self._db.execute(
            "INSERT INTO executions (execution_id, order_id, symbol, side, price, amount, quote, "
            "commission, realized_pnl, is_maker, executed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                execution.execution_id,
                execution.order_id,
                execution.symbol,
                execution.side.value,
                execution.price,
                execution.amount,
                execution.quote,
                execution.commission,
                execution.realized_pnl,
                int(execution.is_maker),
                _instant(execution.executed_at),
            ),
        )

    def executions_of(self, order_id: str) -> list[PaperExecution]:
        rows = self._db.execute(
            "SELECT * FROM executions WHERE order_id = ? ORDER BY CAST(execution_id AS INTEGER)",
            (order_id,),
        ).fetchall()
        return [_execution(row) for row in rows]

    def executions_between(
        self, symbol: str, start: datetime, end: datetime
    ) -> list[PaperExecution]:
        rows = self._db.execute(
            "SELECT * FROM executions WHERE symbol = ? AND executed_at >= ? AND executed_at <= ? "
            "ORDER BY executed_at, CAST(execution_id AS INTEGER)",
            (symbol, _instant(start), _instant(end)),
        ).fetchall()
        return [_execution(row) for row in rows]

    def position_at(self, symbol: str, moment: datetime) -> Decimal:
        """The signed position after every fill at or before ``moment``."""

        rows = self._db.execute(
            "SELECT side, amount FROM executions WHERE symbol = ? AND executed_at <= ?",
            (symbol, _instant(moment)),
        ).fetchall()
        total = Decimal(0)
        for row in rows:
            amount = Decimal(str(row["amount"]))
            total += amount if row["side"] == OrderSide.BUY.value else -amount
        return total

    def first_execution(self, symbol: str) -> datetime | None:
        row = self._db.execute(
            "SELECT MIN(executed_at) AS first FROM executions WHERE symbol = ?", (symbol,)
        ).fetchone()
        return None if row is None or row["first"] is None else _moment(row["first"])

    def traded_symbols(self) -> list[str]:
        rows = self._db.execute("SELECT DISTINCT symbol FROM executions ORDER BY symbol").fetchall()
        return [str(row["symbol"]) for row in rows]

    # ---- positions and settings -------------------------------------------

    def positions(self) -> dict[str, PaperPosition]:
        rows = self._db.execute("SELECT * FROM positions").fetchall()
        return {
            str(row["symbol"]): PaperPosition(Decimal(row["amount"]), Decimal(row["avg_price"]))
            for row in rows
        }

    def save_position(self, symbol: str, position: PaperPosition) -> None:
        if position.amount == 0:
            self._db.execute("DELETE FROM positions WHERE symbol = ?", (symbol,))
            return
        self._db.execute(
            "INSERT INTO positions (symbol, amount, avg_price) VALUES (?, ?, ?) "
            "ON CONFLICT(symbol) DO UPDATE SET amount = excluded.amount, "
            "avg_price = excluded.avg_price",
            (symbol, str(position.amount), str(position.avg_price)),
        )

    def leverages(self) -> dict[str, int]:
        rows = self._db.execute("SELECT * FROM leverage").fetchall()
        return {str(row["symbol"]): int(row["leverage"]) for row in rows}

    def save_leverage(self, symbol: str, leverage: int) -> None:
        self._db.execute(
            "INSERT INTO leverage (symbol, leverage) VALUES (?, ?) "
            "ON CONFLICT(symbol) DO UPDATE SET leverage = excluded.leverage",
            (symbol, leverage),
        )

    # ---- funding -----------------------------------------------------------

    def funding_cursor(self, symbol: str) -> datetime | None:
        row = self._db.execute(
            "SELECT settled_through FROM funding_cursor WHERE symbol = ?", (symbol,)
        ).fetchone()
        return None if row is None else _moment(row["settled_through"])

    def set_funding_cursor(self, symbol: str, moment: datetime) -> None:
        self._db.execute(
            "INSERT INTO funding_cursor (symbol, settled_through) VALUES (?, ?) "
            "ON CONFLICT(symbol) DO UPDATE SET settled_through = excluded.settled_through",
            (symbol, _instant(moment)),
        )

    def add_funding(self, funding: PaperFunding) -> bool:
        """Record one settlement. False when it was already recorded."""

        cursor = self._db.execute(
            "INSERT OR IGNORE INTO funding (event_id, symbol, rate, mark_price, position, amount, "
            "funding_time) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                funding.event_id,
                funding.symbol,
                funding.rate,
                funding.mark_price,
                str(funding.position),
                funding.amount,
                _instant(funding.funding_time),
            ),
        )
        return cursor.rowcount == 1

    # ---- dividends ---------------------------------------------------------

    def add_dividend(
        self,
        symbol: str,
        ex_date: date,
        *,
        kind: str,
        per_share: Decimal,
        shares: Decimal,
        credited_at: datetime,
    ) -> bool:
        """Record one dividend paid on the book's shares. False when it already was.

        One per symbol, ex-date and kind: a special dividend going ex the same
        day as a regular one is a second payment, not the first one again.
        """

        cursor = self._db.execute(
            "INSERT OR IGNORE INTO dividends (symbol, ex_date, kind, per_share, shares, "
            "amount, credited_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                symbol,
                ex_date.isoformat(),
                kind,
                str(per_share),
                str(shares),
                str(per_share * shares),
                _instant(credited_at),
            ),
        )
        return cursor.rowcount == 1

    def funding_between(
        self, start: datetime, end: datetime, symbol: str | None = None
    ) -> list[PaperFunding]:
        query = "SELECT * FROM funding WHERE funding_time >= ? AND funding_time <= ?"
        parameters: list[str] = [_instant(start), _instant(end)]
        if symbol is not None:
            query += " AND symbol = ?"
            parameters.append(symbol)
        rows = self._db.execute(query + " ORDER BY funding_time, symbol", parameters).fetchall()
        return [
            PaperFunding(
                event_id=str(row["event_id"]),
                symbol=str(row["symbol"]),
                rate=float(row["rate"]),
                mark_price=float(row["mark_price"]),
                position=Decimal(row["position"]),
                amount=float(row["amount"]),
                funding_time=_moment(row["funding_time"]),
            )
            for row in rows
        ]


def _order(row: sqlite3.Row) -> PaperOrder:
    return PaperOrder(
        order_id=str(row["order_id"]),
        client_order_id=str(row["client_order_id"]),
        symbol=str(row["symbol"]),
        side=OrderSide(row["side"]),
        type=OrderType(row["type"]),
        price=float(row["price"]),
        orig_qty=float(row["orig_qty"]),
        time_in_force=TimeInForce(row["time_in_force"]),
        reduce_only=bool(row["reduce_only"]),
        status=OrderStatus(row["status"]),
        created_at=_moment(row["created_at"]),
        updated_at=_moment(row["updated_at"]),
        exec_qty=float(row["exec_qty"]),
        exec_quote=float(row["exec_quote"]),
        commission=float(row["commission"]),
        conditional_triggered=bool(row["conditional_triggered"]),
    )


def _execution(row: sqlite3.Row) -> PaperExecution:
    return PaperExecution(
        execution_id=str(row["execution_id"]),
        order_id=str(row["order_id"]),
        symbol=str(row["symbol"]),
        side=OrderSide(row["side"]),
        price=float(row["price"]),
        amount=float(row["amount"]),
        quote=float(row["quote"]),
        commission=float(row["commission"]),
        realized_pnl=float(row["realized_pnl"]),
        is_maker=bool(row["is_maker"]),
        executed_at=_moment(row["executed_at"]),
    )


def _instant(moment: datetime) -> str:
    """A UTC instant as text that sorts the way time does."""

    if moment.tzinfo is None:
        raise ValueError("paper book instants must be timezone-aware")
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _moment(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


__all__ = [
    "PaperBookStore",
    "PaperExecution",
    "PaperFunding",
    "PaperOrder",
    "PaperPosition",
]
