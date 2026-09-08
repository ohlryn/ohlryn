from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import ohlryn.application.live.vector_migration as migration_module
from ohlryn.application.live.trade_store import read_live_trade_snapshot
from ohlryn.application.live.vector_migration import (
    inspect_live_database,
    migrate_vector_live_database,
)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _vector_database(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pair TEXT NOT NULL,
            strategy_id TEXT,
            side TEXT NOT NULL,
            is_open BOOLEAN NOT NULL,
            entry_price REAL NOT NULL,
            exit_price REAL,
            amount REAL NOT NULL,
            stake_amount REAL NOT NULL,
            leverage INTEGER NOT NULL,
            entry_date DATETIME NOT NULL,
            exit_date DATETIME,
            pnl REAL NOT NULL,
            pnl_pct REAL NOT NULL,
            fees REAL NOT NULL,
            funding_fee REAL NOT NULL,
            slippage REAL NOT NULL,
            stop_loss REAL,
            take_profit REAL,
            take_profit_request JSON,
            current_amount REAL NOT NULL,
            current_stake_amount REAL NOT NULL,
            current_average_price REAL NOT NULL,
            max_stake_amount REAL NOT NULL,
            nr_of_successful_entries INTEGER NOT NULL,
            nr_of_successful_exits INTEGER NOT NULL,
            custom_data JSON
        );
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT NOT NULL,
            client_order_id TEXT NOT NULL,
            trade_id INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            order_type TEXT NOT NULL,
            position_effect TEXT NOT NULL,
            status TEXT NOT NULL,
            price REAL NOT NULL,
            avg_price REAL NOT NULL,
            amount REAL NOT NULL,
            stake_amount REAL NOT NULL,
            fees REAL NOT NULL,
            slippage REAL NOT NULL,
            timestamp DATETIME NOT NULL,
            tag TEXT,
            realized_pnl REAL NOT NULL
        );
        CREATE TABLE key_values (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT NOT NULL,
            value JSON,
            type TEXT NOT NULL,
            created_at DATETIME NOT NULL
        );
        CREATE TABLE cost_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            exchange TEXT NOT NULL,
            account TEXT NOT NULL,
            symbol TEXT NOT NULL,
            event_type TEXT NOT NULL,
            event_id TEXT NOT NULL,
            amount REAL NOT NULL,
            asset TEXT NOT NULL,
            event_time DATETIME NOT NULL,
            order_id TEXT,
            trade_id INTEGER,
            raw JSON,
            created_at DATETIME NOT NULL
        );
        INSERT INTO trades VALUES (
            7, 'BTC/USDT:USDT', 'momentum', 'LONG', 0,
            100.0, 110.0, 2.0, 200.0, 2,
            '2026-08-01T00:00:00+00:00', '2026-08-02T00:00:00+00:00',
            20.0, 10.0, 1.5, -0.25, 0.1, 90.0, 120.0,
            '{"price":120.0,"percent":null,"amount":null,"tag":"target"}',
            0.0, 0.0, 110.0, 200.0, 1, 1, '{"private":"drop"}'
        );
        INSERT INTO orders VALUES (
            11, 'venue-1', 'client-1', 7, 'BTC/USDT:USDT', 'LONG', 'MARKET',
            'open', 'FILLED', 100.0, 100.0, 2.0, 200.0, 1.5, 0.1,
            '2026-08-01T00:00:00+00:00', 'entry', 0.0
        );
        INSERT INTO key_values VALUES
            (1, 'momentum:cursor', '{"at":1}', 'dict', '2026-08-01T00:00:00+00:00'),
            (2, 'momentum:cursor', '{"at":2}', 'dict', '2026-08-02T00:00:00+00:00');
        INSERT INTO cost_ledger VALUES (
            1, 'binance', 'private-account', 'BTC/USDT:USDT', 'commission', 'exec-1',
            1.5, 'USDT', '2026-08-01T00:00:00+00:00', 'venue-1', 7,
            '{"secret":"drop"}', '2026-08-01T00:01:00+00:00'
        );
        """
    )
    connection.close()


def test_vector_database_is_not_mistaken_for_a_native_ohlryn_store(tmp_path: Path) -> None:
    source = tmp_path / "vector.db"
    _vector_database(source)

    report = inspect_live_database(source)

    assert report.kind == "vector"
    assert report.directly_readable is False
    assert report.trade_count == 1
    assert report.order_count == 1
    assert "orders.is_filled" in report.incompatibilities


@pytest.mark.asyncio
async def test_migration_preserves_source_and_public_accounting_facts(tmp_path: Path) -> None:
    source = tmp_path / "vector.db"
    target = tmp_path / "ohlryn.db"
    backup = tmp_path / "vector.backup.db"
    _vector_database(source)
    before = _digest(source)

    dry_run = await migrate_vector_live_database(source, target, dry_run=True)

    assert dry_run.migrated is False
    assert not target.exists()
    assert _digest(source) == before

    report = await migrate_vector_live_database(source, target, backup=backup)

    assert report.migrated is True
    assert report.trade_count == 1
    assert report.order_count == 1
    assert report.strategy_state_count == 1
    assert report.cost_event_count == 1
    assert _digest(source) == before
    assert _digest(backup) == before

    target_before_repeat = _digest(target)
    repeated = await migrate_vector_live_database(source, target)
    assert repeated.migrated is False
    assert _digest(target) == target_before_repeat

    snapshots = await read_live_trade_snapshot(target)
    trade, costs = snapshots[0]
    assert trade.id == 7
    assert trade.strategy_id == "momentum"
    assert trade.duration.total_seconds() == 86400
    assert trade.custom_data == {"private": "drop"}
    assert trade.orders[0].is_filled is True
    assert costs.commission == pytest.approx(1.5)
    assert costs.commission_status == "succeeded"
    assert costs.funding == pytest.approx(-0.25)

    connection = sqlite3.connect(target)
    assert connection.execute(
        "SELECT value FROM strategy_state WHERE key = 'momentum:cursor'"
    ).fetchone() == ('{"at":2}',)
    assert connection.execute("SELECT COUNT(*) FROM cost_ledger").fetchone() == (1,)
    connection.close()


@pytest.mark.asyncio
async def test_migration_refuses_in_place_or_overwrite(tmp_path: Path) -> None:
    source = tmp_path / "vector.db"
    target = tmp_path / "existing.db"
    _vector_database(source)
    target.write_text("owned", encoding="utf-8")

    with pytest.raises(ValueError, match="source and output"):
        await migrate_vector_live_database(source, source)
    with pytest.raises(FileExistsError):
        await migrate_vector_live_database(source, target)
    with pytest.raises(ValueError, match="backup"):
        await migrate_vector_live_database(source, tmp_path / "new.db", backup=source)


@pytest.mark.asyncio
async def test_migration_refuses_a_live_wal_source_that_cannot_be_backed_up_exactly(
    tmp_path: Path,
) -> None:
    source = tmp_path / "vector.db"
    target = tmp_path / "ohlryn.db"
    _vector_database(source)
    source.with_name(source.name + "-wal").write_bytes(b"uncheckpointed transaction")

    with pytest.raises(ValueError, match="quiescent"):
        await migrate_vector_live_database(source, target)

    assert not target.exists()


@pytest.mark.asyncio
async def test_migration_does_not_publish_a_database_rejected_by_ohlryn_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "vector.db"
    target = tmp_path / "ohlryn.db"
    _vector_database(source)

    async def reject(_path: Path) -> object:
        raise ValueError("invalid converted database")

    monkeypatch.setattr(migration_module, "read_live_trade_snapshot", reject)

    with pytest.raises(ValueError, match="invalid converted"):
        await migrate_vector_live_database(source, target)

    assert not target.exists()
    assert not tuple(tmp_path.glob(".ohlryn.db.*.tmp"))


@pytest.mark.asyncio
async def test_migration_keeps_unknown_take_profit_as_null(tmp_path: Path) -> None:
    source = tmp_path / "vector.db"
    target = tmp_path / "ohlryn.db"
    _vector_database(source)
    connection = sqlite3.connect(source)
    connection.execute("UPDATE trades SET take_profit_request = NULL WHERE id = 7")
    connection.commit()
    connection.close()

    await migrate_vector_live_database(source, target)

    snapshots = await read_live_trade_snapshot(target)
    assert snapshots[0][0].take_profit_request is None


def test_migration_cli_requires_backup_for_writes_but_not_dry_run(tmp_path: Path) -> None:
    source = tmp_path / "vector.db"
    target = tmp_path / "ohlryn.db"
    backup = tmp_path / "vector.backup.db"
    _vector_database(source)
    command = [sys.executable, "scripts/migrate_vector_live_db.py", str(source)]

    refused = subprocess.run(
        [*command, "--output", str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert refused.returncode == 2
    assert "--backup is required" in refused.stderr

    dry_run = subprocess.run(
        [*command, "--output", str(target), "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry_run.returncode == 0
    assert json.loads(dry_run.stdout)["migrated"] is False

    migrated = subprocess.run(
        [*command, "--output", str(target), "--backup", str(backup)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert migrated.returncode == 0
    assert json.loads(migrated.stdout)["backup_created"] is True
    assert target.is_file() and backup.is_file()
