"""Durable operational permission to increase live account exposure.

This is intentionally not ``RiskManager``.  Economic risk policy decides what
is worth entering in an otherwise healthy market.  Safety-control is a
persisted operational latch that can only narrow the order capability already
granted by the live order gate.

The latch lives in the runtime's own ledger, beside the orders it withholds:
this module writes one row of ``control_state`` in ``trades.db``, on a
connection of its own, under the schema ``trade_store`` owns.
What stays a file is the lock, and deliberately: an admission is held open
across the venue submit it authorised, so that a halt cannot report success
while an already-admitted order is still in flight. A SQLite write transaction
held for that long would block the same run from recording the fill it is
waiting for -- the latch would stall the trading it exists to stop. The lock is
zero bytes and never grows, which is the whole of what it costs.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import unicodedata
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from ohlryn.application.live.errors import SafetyControlError, SafetyTransitionError
from ohlryn.application.live.trade_store import CONTROL_SCHEMA

SAFETY_LOCK_FILE = "safety.lock"
#: The ``control_state`` row the latch is stored under, beside the operator
#: pause flag that already moved into the same table.
SAFETY_STATE_KEY = "safety"
#: How long a transition waits for the ledger's write lock. See `_connect`.
_TRANSITION_TIMEOUT_SECONDS = 30.0
SAFETY_SCHEMA_VERSION = 1
UNINITIALIZED_INCIDENT_ID = "uninitialized"

_STATE_FIELDS = frozenset(
    {
        "schema_version",
        "revision",
        "state",
        "incident_id",
        "occurred_at",
        "trigger",
        "source",
        "reason",
    }
)


class SafetyStateName(StrEnum):
    RUNNING = "running"
    ENTRY_HALTED = "entry-halted"


class SafetyArtifactStatus(StrEnum):
    AVAILABLE = "available"
    MISSING = "missing"
    CORRUPT = "corrupt"
    UNSUPPORTED = "unsupported"
    UNREADABLE = "unreadable"


@dataclass(frozen=True, slots=True)
class SafetyStatus:
    """Public-safe effective state, including fail-closed artifact failures."""

    artifact_status: SafetyArtifactStatus
    schema_version: int | None
    revision: int | None
    state: SafetyStateName
    incident_id: str | None
    occurred_at: datetime | None
    trigger: str | None
    source: str | None
    reason: str | None

    @property
    def exposure_allowed(self) -> bool:
        return (
            self.artifact_status is SafetyArtifactStatus.AVAILABLE
            and self.state is SafetyStateName.RUNNING
        )


class _UnsupportedState(ValueError):
    pass


class LedgerSafetyRepository:
    """One safety latch in the runtime ledger, transitioned under a process lock."""

    __slots__ = ("_runtime", "_database", "_lock_path")

    def __init__(self, runtime: Path) -> None:
        self._runtime = Path(runtime)
        self._database = self._runtime / "trades.db"
        self._lock_path = self._runtime / SAFETY_LOCK_FILE

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    async def status(self) -> SafetyStatus:
        """Read without repairing, and without opening the ledger for writing."""

        return await asyncio.to_thread(self._read_status)

    async def halt(
        self,
        *,
        trigger: str,
        source: str,
        reason: str,
        occurred_at: datetime | None = None,
    ) -> SafetyStatus:
        """Persist a new incident even when another incident is already latched."""

        trigger = _public_text(trigger, "safety trigger")
        source = _public_text(source, "safety source")
        reason = _public_text(reason, "safety reason")
        moment = _utc(occurred_at or datetime.now(UTC))
        return await asyncio.to_thread(self._halt, trigger, source, reason, moment)

    async def rearm(self, incident_id: str) -> SafetyStatus:
        """Initialize a pristine runtime, naming its explicit synthetic incident."""

        if type(incident_id) is not str or not incident_id.strip():
            raise SafetyTransitionError("re-arm requires a non-empty current incident id")
        return await asyncio.to_thread(self._rearm, incident_id)

    @asynccontextmanager
    async def exposure_admission(self) -> AsyncIterator[SafetyStatus]:
        """Linearize an exposure attempt against halt/re-arm transitions.

        The caller keeps this admission open through the venue submit.  A halt
        that loses the lock therefore cannot report success until that already
        admitted submit has returned and become eligible for convergence.
        """

        descriptor = self._open_lock_descriptor()
        try:
            fcntl = _fcntl()
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.01)
            yield self._read_status()
        finally:
            os.close(descriptor)

    def _rearm(self, incident_id: str) -> SafetyStatus:
        with self._locked():
            current = self._read_status()
            expected: str | None
            if current.artifact_status is SafetyArtifactStatus.MISSING:
                expected = UNINITIALIZED_INCIDENT_ID
                revision = 1
            elif (
                current.artifact_status is SafetyArtifactStatus.AVAILABLE
                and current.state is SafetyStateName.ENTRY_HALTED
            ):
                expected = current.incident_id
                revision = (current.revision or 0) + 1
            else:
                raise SafetyTransitionError(
                    "safety re-arm cannot replace a running, corrupt, unreadable, or "
                    "unsupported safety state"
                )
            if expected is None:  # decoded entry-halted documents always carry one
                raise SafetyControlError("entry-halted safety state has no current incident id")
            if incident_id != expected:
                raise SafetyTransitionError(
                    f"stale safety incident id {incident_id!r}; current incident is {expected!r}"
                )
            state = SafetyStatus(
                artifact_status=SafetyArtifactStatus.AVAILABLE,
                schema_version=SAFETY_SCHEMA_VERSION,
                revision=revision,
                state=SafetyStateName.RUNNING,
                incident_id=None,
                occurred_at=None,
                trigger=None,
                source=None,
                reason=None,
            )
            self._write(state)
            return state

    def _halt(
        self,
        trigger: str,
        source: str,
        reason: str,
        occurred_at: datetime,
    ) -> SafetyStatus:
        with self._locked():
            current = self._read_status()
            if current.artifact_status not in {
                SafetyArtifactStatus.MISSING,
                SafetyArtifactStatus.AVAILABLE,
            }:
                raise SafetyControlError(
                    "refusing to overwrite a corrupt, unreadable, or unsupported safety state"
                )
            state = SafetyStatus(
                artifact_status=SafetyArtifactStatus.AVAILABLE,
                schema_version=SAFETY_SCHEMA_VERSION,
                revision=(current.revision or 0) + 1,
                state=SafetyStateName.ENTRY_HALTED,
                incident_id=uuid4().hex,
                occurred_at=occurred_at,
                trigger=trigger,
                source=source,
                reason=reason,
            )
            self._write(state)
            return state

    def _read_status(self) -> SafetyStatus:
        # Read-only, so a runtime nobody has armed is reported as uninitialized
        # rather than quietly gaining a ledger. A missing file, a missing table
        # and a missing row are one answer: nothing has said this run may
        # increase exposure.
        if not self._database.exists():
            return _missing_status()
        try:
            connection = sqlite3.connect(f"{self._database.resolve().as_uri()}?mode=ro", uri=True)
        except sqlite3.Error:
            return _failed_status(SafetyArtifactStatus.UNREADABLE, "safety state is unreadable")
        try:
            if (
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='control_state'"
                ).fetchone()
                is None
            ):
                return _missing_status()
            row = connection.execute(
                "SELECT value FROM control_state WHERE key=?", (SAFETY_STATE_KEY,)
            ).fetchone()
            if row is None:
                return _missing_status()
            return _decode_state(json.loads(row[0]))
        except _UnsupportedState:
            return _failed_status(
                SafetyArtifactStatus.UNSUPPORTED, "safety state version is unsupported"
            )
        except (json.JSONDecodeError, OverflowError, TypeError, ValueError):
            return _failed_status(SafetyArtifactStatus.CORRUPT, "safety state is corrupt")
        except sqlite3.Error:
            return _failed_status(SafetyArtifactStatus.UNREADABLE, "safety state is unreadable")
        finally:
            connection.close()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        descriptor = self._open_lock_descriptor()
        try:
            fcntl = _fcntl()
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def _open_lock_descriptor(self) -> int:
        self._runtime.mkdir(parents=True, exist_ok=True)
        return os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)

    def _write(self, state: SafetyStatus) -> None:
        """One committed row, under the lock the caller is already holding.

        The transaction is only as long as the write. What linearizes it
        against an exposure attempt is the lock outside it, not this.

        Only this row is replaced. The operator pause flag lives in the same
        table and is left where it is.
        """

        payload = json.dumps(_encode_state(state), sort_keys=True)
        self._runtime.mkdir(parents=True, exist_ok=True)
        connection = self._connect()
        try:
            # WAL for the same reason the inbox wants it: the run writes fills
            # through its own connection to this file while an operator command
            # arrives on another.
            connection.execute("PRAGMA journal_mode = WAL")
            # The schema only when it is actually absent. Running the DDL on
            # every transition takes the write lock for longer than the row
            # does, and this write contends with a live run's fills.
            if (
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='control_state'"
                ).fetchone()
                is None
            ):
                connection.executescript(CONTROL_SCHEMA)
            connection.execute(
                "INSERT OR REPLACE INTO control_state VALUES (?,?)",
                (SAFETY_STATE_KEY, payload),
            )
            connection.commit()
        finally:
            connection.close()

    def _connect(self) -> sqlite3.Connection:
        # Longer than the operator inbox waits, deliberately. A transition is
        # rare -- an incident, or an operator arming the runtime -- and it is
        # the write this file least wants to drop: a halt that cannot reach the
        # ledger takes the run down fail-closed, but the next start-up reads a
        # latch that never recorded the incident. Waiting out a slow tick is
        # cheaper than losing the incident.
        #
        # An exposure attempt waits with it. `_write` runs under the same lock
        # `exposure_admission` takes, so a halt that spends this long blocks
        # order submission for that long too. During a halt that is the latch
        # doing its job. The visible cost is that the tick which awaited it
        # overruns its period and is skipped, with the usual warning -- an
        # observation that degrades, not a guarantee that weakens.
        return sqlite3.connect(self._database, timeout=_TRANSITION_TIMEOUT_SECONDS)


def _missing_status() -> SafetyStatus:
    return SafetyStatus(
        artifact_status=SafetyArtifactStatus.MISSING,
        schema_version=None,
        revision=0,
        state=SafetyStateName.ENTRY_HALTED,
        incident_id=UNINITIALIZED_INCIDENT_ID,
        occurred_at=None,
        trigger="initialization-required",
        source="safety-control",
        reason="safety state is not initialized",
    )


def _failed_status(status: SafetyArtifactStatus, reason: str) -> SafetyStatus:
    return SafetyStatus(
        artifact_status=status,
        schema_version=None,
        revision=None,
        state=SafetyStateName.ENTRY_HALTED,
        incident_id=None,
        occurred_at=None,
        trigger="artifact-failure",
        source="safety-control",
        reason=reason,
    )


def _decode_state(raw: object) -> SafetyStatus:
    if not isinstance(raw, dict):
        raise ValueError("safety state must be an object")
    version = raw.get("schema_version")
    if type(version) is not int:
        raise ValueError("safety schema version must be an integer")
    if version != SAFETY_SCHEMA_VERSION:
        raise _UnsupportedState
    if set(raw) != _STATE_FIELDS:
        raise ValueError("safety state fields do not match the schema")
    revision = raw["revision"]
    if type(revision) is not int or revision < 1:
        raise ValueError("safety revision must be a positive integer")
    state = SafetyStateName(raw["state"])
    incident_id = raw["incident_id"]
    occurred_at = raw["occurred_at"]
    trigger = raw["trigger"]
    source = raw["source"]
    reason = raw["reason"]
    if state is SafetyStateName.RUNNING:
        if any(value is not None for value in (incident_id, occurred_at, trigger, source, reason)):
            raise ValueError("running safety state cannot carry an incident")
        parsed_at = None
    else:
        incident_id = _public_text(incident_id, "safety incident id")
        trigger = _public_text(trigger, "safety trigger")
        source = _public_text(source, "safety source")
        reason = _public_text(reason, "safety reason")
        if type(occurred_at) is not str:
            raise ValueError("safety incident occurrence time must be a string")
        parsed_at = _utc(datetime.fromisoformat(occurred_at))
    return SafetyStatus(
        artifact_status=SafetyArtifactStatus.AVAILABLE,
        schema_version=version,
        revision=revision,
        state=state,
        incident_id=incident_id,
        occurred_at=parsed_at,
        trigger=trigger,
        source=source,
        reason=reason,
    )


def _encode_state(state: SafetyStatus) -> dict[str, object]:
    return {
        "schema_version": state.schema_version,
        "revision": state.revision,
        "state": state.state.value,
        "incident_id": state.incident_id,
        "occurred_at": None if state.occurred_at is None else state.occurred_at.isoformat(),
        "trigger": state.trigger,
        "source": state.source,
        "reason": state.reason,
    }


def _fcntl():
    try:
        import fcntl
    except ImportError as exc:  # pragma: no cover - supported live hosts are POSIX
        raise SafetyControlError(
            "process-safe safety-control locking is unavailable on this platform"
        ) from exc
    return fcntl


def _public_text(value: object, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    if len(value) > 500:
        raise ValueError(f"{label} must be at most 500 characters")
    if any(unicodedata.category(character).startswith("C") for character in value):
        raise ValueError(f"{label} must not contain control characters")
    return value.strip()


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("safety incident occurrence time must be timezone-aware")
    return value.astimezone(UTC)


__all__ = [
    "SAFETY_LOCK_FILE",
    "SAFETY_SCHEMA_VERSION",
    "SAFETY_STATE_KEY",
    "UNINITIALIZED_INCIDENT_ID",
    "LedgerSafetyRepository",
    "SafetyArtifactStatus",
    "SafetyStateName",
    "SafetyStatus",
]
