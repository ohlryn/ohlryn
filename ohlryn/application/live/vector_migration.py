"""Inspect and copy a Vector live database into Ohlryn's durable schema.

The source is always opened read-only. Migration creates a new database and
publishes it only after Ohlryn's own reader accepts the converted snapshot.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from ohlryn.application.live.trade_store import SqliteTradeStore, read_live_trade_snapshot


@dataclass(frozen=True, slots=True)
class LiveDatabaseInspection:
    kind: str
    directly_readable: bool
    trade_count: int
    order_count: int
    incompatibilities: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class VectorMigrationReport:
    migrated: bool
    trade_count: int
    order_count: int
    strategy_state_count: int
    cost_event_count: int
    incompatibilities: tuple[str, ...]
    source_sha256: str
    backup_created: bool


_VECTOR_TRADE_MARKERS = frozenset({"take_profit", "funding_fee", "current_average_price"})
_OHLRYN_TRADE_MARKERS = frozenset({"multiplier", "duration_seconds", "initial_stop_loss"})


def inspect_live_database(path: Path) -> LiveDatabaseInspection:
    """Classify a SQLite live store without creating files or changing pragmas."""

    source = Path(path).resolve()
    connection = _read_only(source)
    try:
        tables = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not {"trades", "orders"}.issubset(tables):
            raise ValueError("live database must contain trades and orders tables")
        trades = _columns(connection, "trades")
        orders = _columns(connection, "orders")
        trade_count = int(connection.execute("SELECT COUNT(*) FROM trades").fetchone()[0])
        order_count = int(connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0])
        if _OHLRYN_TRADE_MARKERS.issubset(trades) and "is_filled" in orders:
            return LiveDatabaseInspection("ohlryn", True, trade_count, order_count, ())
        if _VECTOR_TRADE_MARKERS.issubset(trades) and "status" in orders:
            missing = [f"trades.{name}" for name in _OHLRYN_TRADE_MARKERS - trades]
            if "is_filled" not in orders:
                missing.append("orders.is_filled")
            return LiveDatabaseInspection(
                "vector", False, trade_count, order_count, tuple(sorted(missing))
            )
        return LiveDatabaseInspection(
            "unknown",
            False,
            trade_count,
            order_count,
            ("schema fingerprint is neither Vector nor Ohlryn",),
        )
    finally:
        connection.close()


async def migrate_vector_live_database(
    source: Path,
    output: Path,
    *,
    dry_run: bool = False,
    backup: Path | None = None,
) -> VectorMigrationReport:
    """Copy one Vector DB to a new Ohlryn DB, never mutating or replacing input."""

    source_path = Path(source).resolve()
    output_path = Path(output).resolve()
    if source_path == output_path:
        raise ValueError("source and output must be different files")
    backup_path = None if backup is None else Path(backup).resolve()
    if backup_path in {source_path, output_path}:
        raise ValueError("backup must be different from source and output")
    inspection = inspect_live_database(source_path)
    if inspection.kind != "vector":
        raise ValueError(f"source is {inspection.kind}, not a Vector live database")
    if not dry_run:
        _require_quiescent_source(source_path)
    source_sha256 = await asyncio.to_thread(_digest, source_path)
    counts = await asyncio.to_thread(_source_counts, source_path)
    report = VectorMigrationReport(
        migrated=False,
        trade_count=inspection.trade_count,
        order_count=inspection.order_count,
        strategy_state_count=counts[0],
        cost_event_count=counts[1],
        incompatibilities=inspection.incompatibilities,
        source_sha256=source_sha256,
        backup_created=False,
    )
    if dry_run:
        return report
    if output_path.exists():
        if not await asyncio.to_thread(_is_same_migration, output_path, source_sha256):
            raise FileExistsError(output_path)
        await read_live_trade_snapshot(output_path)
        return report
    if not output_path.parent.is_dir():
        raise FileNotFoundError(output_path.parent)
    if backup_path is not None:
        if backup_path.exists():
            raise FileExistsError(backup_path)
        if not backup_path.parent.is_dir():
            raise FileNotFoundError(backup_path.parent)
        await asyncio.to_thread(_backup, source_path, backup_path, source_sha256)
    temporary = await asyncio.to_thread(_build_temporary, source_path, output_path, source_sha256)
    try:
        await asyncio.to_thread(_require_unchanged_source, source_path, source_sha256)
        await read_live_trade_snapshot(temporary)
        await asyncio.to_thread(_publish_without_overwrite, temporary, output_path)
    except BaseException:
        await asyncio.to_thread(_remove_database_files, temporary)
        raise
    return VectorMigrationReport(
        migrated=True,
        trade_count=report.trade_count,
        order_count=report.order_count,
        strategy_state_count=report.strategy_state_count,
        cost_event_count=report.cost_event_count,
        incompatibilities=report.incompatibilities,
        source_sha256=source_sha256,
        backup_created=backup_path is not None,
    )


def _source_counts(path: Path) -> tuple[int, int]:
    connection = _read_only(path)
    try:
        tables = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        states = (
            int(connection.execute("SELECT COUNT(DISTINCT key) FROM key_values").fetchone()[0])
            if "key_values" in tables
            else 0
        )
        costs = (
            int(connection.execute("SELECT COUNT(*) FROM cost_ledger").fetchone()[0])
            if "cost_ledger" in tables
            else 0
        )
        return states, costs
    finally:
        connection.close()


def _build_temporary(source: Path, output: Path, source_sha256: str) -> Path:
    temporary = output.with_name(f".{output.name}.{uuid4().hex}.tmp")
    store = SqliteTradeStore(temporary)
    store.close()
    source_connection = _read_only(source)
    target = sqlite3.connect(temporary)
    target_open = True
    target.row_factory = sqlite3.Row
    try:
        target.execute("PRAGMA foreign_keys = ON")
        target.execute("BEGIN IMMEDIATE")
        for row in source_connection.execute("SELECT * FROM trades ORDER BY id"):
            _insert_trade(target, row)
        for row in source_connection.execute("SELECT * FROM orders ORDER BY id"):
            _insert_order(target, row)
        tables = {
            str(row[0])
            for row in source_connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "key_values" in tables:
            _copy_strategy_state(source_connection, target)
        if "cost_ledger" in tables:
            _copy_cost_ledger(source_connection, target)
        _mark_reconciled_commissions(target)
        target.execute(
            "CREATE TABLE vector_migration_metadata (source_sha256 TEXT PRIMARY KEY, "
            "migrated_at TEXT NOT NULL)"
        )
        target.execute(
            "INSERT INTO vector_migration_metadata VALUES (?, ?)",
            (source_sha256, datetime.now(UTC).isoformat()),
        )
        target.commit()
        target.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        target.execute("PRAGMA journal_mode = DELETE")
        target.close()
        target_open = False
        return temporary
    except BaseException:
        if target_open:
            target.rollback()
            target.close()
        temporary.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            temporary.with_name(temporary.name + suffix).unlink(missing_ok=True)
        raise
    finally:
        source_connection.close()


def _insert_trade(target: sqlite3.Connection, row: sqlite3.Row) -> None:
    entry = _instant(row["entry_date"])
    exit_at = None if row["exit_date"] is None else _instant(row["exit_date"])
    duration = 0.0 if exit_at is None else max((exit_at - entry).total_seconds(), 0.0)
    take_profit = (
        None if row["take_profit_request"] is None else _json_text(row["take_profit_request"])
    )
    target.execute(
        "INSERT INTO trades (id, pair, strategy_id, side, is_open, entry_date, entry_price, "
        "exit_date, exit_price, amount, stake_amount, leverage, multiplier, stop_loss, "
        "initial_stop_loss, initial_take_profit_request, take_profit_request, duration_seconds, "
        "pnl, pnl_pct, fees, slippage, funding_fee, current_amount, current_stake_amount, "
        "current_average_price, max_stake_amount, nr_of_successful_entries, "
        "nr_of_successful_exits, custom_data) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,"
        "?,?,?,?,?,?,?,?,?,?)",
        (
            row["id"],
            row["pair"],
            row["strategy_id"],
            row["side"],
            int(bool(row["is_open"])),
            entry.isoformat(),
            row["entry_price"],
            None if exit_at is None else exit_at.isoformat(),
            row["exit_price"],
            row["amount"],
            row["stake_amount"],
            row["leverage"],
            1.0,
            row["stop_loss"],
            None,
            None,
            take_profit,
            duration,
            row["pnl"],
            row["pnl_pct"],
            row["fees"],
            row["slippage"],
            row["funding_fee"],
            row["current_amount"],
            row["current_stake_amount"],
            row["current_average_price"],
            row["max_stake_amount"],
            row["nr_of_successful_entries"],
            row["nr_of_successful_exits"],
            "{}" if row["custom_data"] is None else _json_text(row["custom_data"]),
        ),
    )


def _insert_order(target: sqlite3.Connection, row: sqlite3.Row) -> None:
    target.execute(
        "INSERT INTO orders (id, trade_id, order_id, client_order_id, timestamp, order_type, "
        "position_effect, symbol, side, price, avg_price, amount, stake_amount, fees, slippage, "
        "is_filled, realized_pnl, tag) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            row["id"],
            row["trade_id"],
            row["order_id"],
            row["client_order_id"],
            _instant(row["timestamp"]).isoformat(),
            row["order_type"],
            str(row["position_effect"]).upper(),
            row["symbol"],
            row["side"],
            row["price"],
            row["avg_price"],
            row["amount"],
            row["stake_amount"],
            row["fees"],
            row["slippage"],
            int(str(row["status"]).upper() == "FILLED"),
            row["realized_pnl"],
            row["tag"],
        ),
    )


def _copy_strategy_state(source: sqlite3.Connection, target: sqlite3.Connection) -> None:
    rows = source.execute(
        "SELECT key, value FROM key_values AS current WHERE id = "
        "(SELECT id FROM key_values WHERE key = current.key "
        "ORDER BY created_at DESC, id DESC LIMIT 1) "
        "ORDER BY key"
    )
    for row in rows:
        target.execute(
            "INSERT INTO strategy_state (key, value) VALUES (?, ?)",
            (row["key"], _json_text(row["value"])),
        )


def _copy_cost_ledger(source: sqlite3.Connection, target: sqlite3.Connection) -> None:
    for row in source.execute("SELECT * FROM cost_ledger ORDER BY id"):
        target.execute(
            "INSERT INTO cost_ledger (exchange, event_type, event_id, symbol, amount, asset, "
            "event_time, venue_order_id, trade_id, attribution_status, observed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                row["exchange"],
                row["event_type"],
                row["event_id"],
                row["symbol"],
                row["amount"],
                row["asset"],
                _instant(row["event_time"]).isoformat(),
                row["order_id"],
                row["trade_id"],
                "matched" if row["trade_id"] is not None else "orphan",
                _instant(row["created_at"] or row["event_time"]).isoformat(),
            ),
        )


def _mark_reconciled_commissions(target: sqlite3.Connection) -> None:
    rows = target.execute(
        "SELECT DISTINCT orders.trade_id, orders.symbol, orders.order_id, orders.timestamp "
        "FROM orders JOIN cost_ledger ON cost_ledger.trade_id = orders.trade_id "
        "AND cost_ledger.venue_order_id = orders.order_id "
        "AND cost_ledger.event_type = 'commission' WHERE orders.order_id <> ''"
    )
    for row in rows:
        target.execute(
            "INSERT INTO commission_reconcile_jobs (venue_order_id, trade_id, symbol, status, "
            "scheduled_at, next_attempt_at, attempt_count, last_attempt_at, last_success_at, "
            "last_error) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                row["order_id"],
                row["trade_id"],
                row["symbol"],
                "succeeded",
                row["timestamp"],
                row["timestamp"],
                1,
                row["timestamp"],
                row["timestamp"],
                None,
            ),
        )


def _read_only(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(path)
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _columns(connection: sqlite3.Connection, table: str) -> frozenset[str]:
    return frozenset(str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})"))


def _instant(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Vector timestamp must be stored as text")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _json_text(value: object) -> str:
    if isinstance(value, str):
        parsed = json.loads(value)
    else:
        parsed = value
    return json.dumps(parsed, sort_keys=True, separators=(",", ":"))


def _publish_without_overwrite(temporary: Path, output: Path) -> None:
    """Atomically expose a validated DB while preserving a concurrent target."""

    os.link(temporary, output)
    temporary.unlink()


def _remove_database_files(path: Path) -> None:
    path.unlink(missing_ok=True)
    for suffix in ("-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _require_quiescent_source(path: Path) -> None:
    """Refuse sidecar-backed state that an exact one-file backup would omit."""

    active = [
        sidecar.name
        for suffix in ("-wal", "-journal")
        if (sidecar := path.with_name(path.name + suffix)).exists() and sidecar.stat().st_size > 0
    ]
    if active:
        raise ValueError(
            "Vector source must be quiescent and checkpointed before migration; "
            f"active SQLite sidecar: {active[0]}"
        )


def _require_unchanged_source(path: Path, expected_digest: str) -> None:
    _require_quiescent_source(path)
    if _digest(path) != expected_digest:
        raise ValueError("Vector source changed during migration; output was not published")


def _backup(source: Path, backup: Path, expected_digest: str) -> None:
    temporary = backup.with_name(f".{backup.name}.{uuid4().hex}.tmp")
    try:
        shutil.copy2(source, temporary)
        if _digest(temporary) != expected_digest:
            raise OSError("backup digest does not match source")
        os.link(temporary, backup)
        temporary.unlink()
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _is_same_migration(output: Path, source_sha256: str) -> bool:
    try:
        connection = _read_only(output)
    except (FileNotFoundError, OSError, sqlite3.DatabaseError):
        return False
    try:
        row = connection.execute("SELECT source_sha256 FROM vector_migration_metadata").fetchone()
        return row is not None and row[0] == source_sha256
    except sqlite3.DatabaseError:
        return False
    finally:
        connection.close()


__all__ = [
    "LiveDatabaseInspection",
    "VectorMigrationReport",
    "inspect_live_database",
    "migrate_vector_live_database",
]
