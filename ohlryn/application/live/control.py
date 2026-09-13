"""Durable operator inbox, outside the runner-owned runtime directory.

The observer may append requests here, but only the runtime lock owner claims
and executes them. Claimed requests are never automatically resubmitted after
a crash; an ambiguous attempt remains visible for operator reconciliation.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_ACTION_FIELDS = {
    "import_capital_baseline": {"evidence"},
    "resolve_leverage": {
        "strategy_id",
        "instrument_id",
        "client_order_id",
        "leverage",
        "original_request_id",
    },
    "start": set(),
    "stop": set(),
    "manual_entry": {"strategy_id", "instrument_id", "side", "stake_amount", "leverage"},
    "manual_add": {"strategy_id", "instrument_id", "stake_amount"},
    "manual_reduce": {"strategy_id", "instrument_id", "amount"},
    "close_position": {"strategy_id", "instrument_id"},
    "cancel_order": {"strategy_id", "instrument_id", "client_order_id", "venue_order_id"},
    "cancel_all_orders": {"strategy_id", "instrument_id"},
    "cancel_grid_orders": {"strategy_id", "instrument_id"},
    "close_all_positions": {"strategy_id", "instrument_id"},
}


class CommandConflict(ValueError):
    """An existing request id was reused for a different payload."""


def parse_command(body: object) -> dict[str, Any]:
    """Validate the complete wire contract without importing an HTTP framework."""

    if not isinstance(body, dict):
        raise ValueError("command must be a JSON object")
    request_id, action = body.get("request_id"), body.get("action")
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id):
        raise ValueError("request_id must contain 1 to 128 letters, digits, underscores or hyphens")
    if not isinstance(action, str) or action not in _ACTION_FIELDS:
        raise ValueError("unsupported command action")
    if set(body) - {"request_id", "action"} - _ACTION_FIELDS[action]:
        raise ValueError("command contains fields not supported by this action")
    command = {key: value for key, value in body.items() if value is not None}
    if action == "import_capital_baseline" and not isinstance(command.get("evidence"), dict):
        raise ValueError("capital import requires evidence")
    for key in (
        "strategy_id",
        "instrument_id",
        "client_order_id",
        "venue_order_id",
        "original_request_id",
    ):
        if key in command:
            value = command[key]
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise ValueError(f"{key} must be a nonempty string of at most 256 characters")
    for key in ("amount", "stake_amount", "leverage"):
        if key in command:
            value = command[key]
            try:
                valid = type(value) in (int, float) and math.isfinite(value) and value > 0
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError(f"{key} must be positive and finite")
            command[key] = float(value)
    if action in {"manual_entry", "manual_add", "manual_reduce", "close_position"}:
        if "instrument_id" not in command:
            raise ValueError("instrument_id is required")
    if (
        action == "resolve_leverage"
        and not {
            "strategy_id",
            "instrument_id",
            "client_order_id",
            "leverage",
            "original_request_id",
        }
        <= command.keys()
    ):
        raise ValueError("leverage resolution requires original binding identity")
    if action == "manual_entry" and command.get("side") not in ("long", "short"):
        raise ValueError("manual_entry side must be long or short")
    if action == "manual_add" and "stake_amount" not in command:
        raise ValueError("manual_add stake_amount is required")
    if action == "manual_reduce" and "amount" not in command:
        raise ValueError("manual_reduce amount is required")
    if action == "cancel_order" and not (
        command.get("client_order_id") or command.get("venue_order_id")
    ):
        raise ValueError("cancel_order requires client_order_id or venue_order_id")
    return command


def _now() -> str:
    return datetime.now(UTC).isoformat()


def validate_control_directory(directory: Path, runtime_directory: Path) -> Path:
    directory, runtime = Path(directory).resolve(), Path(runtime_directory).resolve()
    if directory == runtime or directory in runtime.parents or runtime in directory.parents:
        raise ValueError("control directory must be outside and disjoint from runtime directory")
    return directory


def read_control_status(control_directory: Path, runtime_directory: Path) -> dict[str, Any] | None:
    """Read configured control state without creating directories, files or journals."""
    directory = validate_control_directory(control_directory, runtime_directory)
    path = directory / "commands.db"
    if not path.exists():
        return None
    try:
        connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        try:
            values = dict(connection.execute("SELECT key, value FROM metadata").fetchall())
        finally:
            connection.close()
        binding = hashlib.sha256(str(Path(runtime_directory).resolve()).encode()).hexdigest()
        if values.get("runtime") != binding:
            raise ValueError("control directory is bound to another runtime")
        paused = json.loads(values["paused"])
        if type(paused) is not bool:
            raise ValueError("invalid control pause state")
        return {
            "enabled": True,
            "runtime_identity": values["runtime"],
            "paused": paused,
            "runner_updated_at": values.get("runner_updated_at"),
        }
    except (sqlite3.Error, KeyError, json.JSONDecodeError) as error:
        raise ValueError("control state is unavailable or invalid") from error


class ControlStore:
    """Small SQLite transactions shared by observer and the single runtime writer."""

    def __init__(self, directory: Path, runtime_directory: Path) -> None:
        directory, runtime = Path(directory).resolve(), Path(runtime_directory).resolve()
        if directory == runtime or directory in runtime.parents or runtime in directory.parents:
            raise ValueError(
                "control directory must be outside and disjoint from runtime directory"
            )
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "commands.db"
        binding = hashlib.sha256(str(runtime).encode()).hexdigest()
        self.runtime_identity = binding
        with self._connect() as connection:
            connection.executescript(
                "CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS commands ("
                "request_id TEXT PRIMARY KEY, payload TEXT NOT NULL, payload_hash TEXT NOT NULL, "
                "status TEXT NOT NULL, accepted_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
                "result TEXT, error TEXT);"
            )
            connection.execute("INSERT OR IGNORE INTO metadata VALUES ('runtime', ?)", (binding,))
            if (
                connection.execute("SELECT value FROM metadata WHERE key='runtime'").fetchone()[0]
                != binding
            ):
                raise ValueError("control directory is bound to another runtime")
            connection.execute("INSERT OR IGNORE INTO metadata VALUES ('paused', 'false')")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _receipt(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "request_id": row["request_id"],
            "action": json.loads(row["payload"])["action"],
            "status": row["status"],
            "accepted_at": row["accepted_at"],
            "updated_at": row["updated_at"],
            "result": json.loads(row["result"]) if row["result"] else None,
            "error": json.loads(row["error"]) if row["error"] else None,
        }

    def accept(self, command: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        command = parse_command(command)
        payload = json.dumps(command, sort_keys=True, separators=(",", ":"), allow_nan=False)
        digest, at = hashlib.sha256(payload.encode()).hexdigest(), _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM commands WHERE request_id=?", (command["request_id"],)
            ).fetchone()
            if existing:
                if existing["payload_hash"] != digest:
                    raise CommandConflict("request_id already identifies a different command")
                return self._receipt(existing), False
            connection.execute(
                "INSERT INTO commands VALUES (?, ?, ?, 'queued', ?, ?, NULL, NULL)",
                (command["request_id"], payload, digest, at, at),
            )
            row = connection.execute(
                "SELECT * FROM commands WHERE request_id=?", (command["request_id"],)
            ).fetchone()
            return self._receipt(row), True

    def get(self, request_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM commands WHERE request_id=?", (request_id,)
            ).fetchone()
            return self._receipt(row) if row else None

    def claim(self, *, lifecycle_only: bool = False) -> dict[str, Any] | None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            query = "SELECT * FROM commands WHERE status='queued'"
            if lifecycle_only:
                query += " AND json_extract(payload, '$.action') IN ('start', 'stop')"
            row = connection.execute(query + " ORDER BY rowid LIMIT 1").fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE commands SET status='executing', updated_at=? WHERE request_id=?",
                (_now(), row["request_id"]),
            )
            return dict(json.loads(row["payload"]))

    def finish(
        self,
        request_id: str,
        status: str,
        *,
        result: dict[str, Any] | None = None,
        error: dict[str, str] | None = None,
    ) -> None:
        if status not in {"executing", "completed", "rejected", "uncertain"}:
            raise ValueError("invalid command result status")
        with self._connect() as connection:
            connection.execute(
                "UPDATE commands SET status=?, updated_at=?, result=?, error=? WHERE request_id=?",
                (
                    status,
                    _now(),
                    json.dumps(result) if result is not None else None,
                    json.dumps(error) if error is not None else None,
                    request_id,
                ),
            )

    def recover_interrupted(self) -> None:
        """Called only after acquiring the runtime writer lock; never requeue."""
        with self._connect() as connection:
            connection.execute(
                "UPDATE commands SET status='uncertain', updated_at=?, error=? "
                "WHERE status='executing'",
                (
                    _now(),
                    json.dumps(
                        {
                            "code": "runner_interrupted",
                            "message": (
                                "Runner stopped during processing; "
                                "inspect canonical orders before a new request."
                            ),
                        }
                    ),
                ),
            )

    def set_paused(self, paused: bool) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE metadata SET value=? WHERE key='paused'", (json.dumps(paused),)
            )

    def heartbeat(self) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO metadata VALUES ('runner_updated_at', ?)", (_now(),)
            )

    def status(self) -> dict[str, Any]:
        with self._connect() as connection:
            values = dict(connection.execute("SELECT key, value FROM metadata").fetchall())
            return {
                "enabled": True,
                "runtime_identity": values["runtime"],
                "paused": json.loads(values["paused"]),
                "runner_updated_at": values.get("runner_updated_at"),
            }
