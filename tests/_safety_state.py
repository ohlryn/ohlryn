"""Reading and writing the safety latch where it now lives: the runtime ledger.

Tests used to shape this by writing `safety.json`. The latch is a row in
`control_state` beside the operator pause flag, so a test that wants a run to
start already armed -- or already corrupt -- writes that row instead.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from ohlryn.application.live.safety import SAFETY_STATE_KEY
from ohlryn.application.live.trade_store import CONTROL_SCHEMA

RUNNING_STATE: dict[str, Any] = {
    "schema_version": 1,
    "revision": 1,
    "state": "running",
    "incident_id": None,
    "occurred_at": None,
    "trigger": None,
    "source": None,
    "reason": None,
}


def write_safety_state(runtime: Path, state: Any) -> None:
    """Store the latch, taking a document to encode or raw text to store as-is."""

    runtime.mkdir(parents=True, exist_ok=True)
    value = state if isinstance(state, str) else json.dumps(state)
    connection = sqlite3.connect(runtime / "trades.db")
    try:
        connection.executescript(CONTROL_SCHEMA)
        connection.execute(
            "INSERT OR REPLACE INTO control_state VALUES (?,?)", (SAFETY_STATE_KEY, value)
        )
        connection.commit()
    finally:
        connection.close()


def write_running_safety(runtime: Path) -> None:
    """Arm the runtime so the order path is not held closed by the latch."""

    write_safety_state(runtime, RUNNING_STATE)


def raw_safety_state(runtime: Path) -> str | None:
    """Whatever bytes the latch holds, or `None` where nothing has written one."""

    database = runtime / "trades.db"
    if not database.exists():
        return None
    connection = sqlite3.connect(database)
    try:
        if (
            connection.execute("SELECT 1 FROM sqlite_master WHERE name='control_state'").fetchone()
            is None
        ):
            return None
        row = connection.execute(
            "SELECT value FROM control_state WHERE key=?", (SAFETY_STATE_KEY,)
        ).fetchone()
    finally:
        connection.close()
    return None if row is None else str(row[0])


def safety_state(runtime: Path) -> dict[str, Any]:
    """The decoded latch, for a test asserting the transition that was recorded."""

    value = raw_safety_state(runtime)
    assert value is not None, "no safety state has been recorded for this runtime"
    return dict(json.loads(value))


__all__ = [
    "RUNNING_STATE",
    "raw_safety_state",
    "safety_state",
    "write_running_safety",
    "write_safety_state",
]
