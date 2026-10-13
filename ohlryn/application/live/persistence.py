"""Durable state for a run that brings no database with it.

``LiveExecutionCoordinator`` states two requirements and no medium. Saving one
checkpoint has to be atomic *from the repository's perspective*, and an event
stays in the checkpoint's pending list until its sink call succeeds, so delivery
is at-least-once and a crash may redeliver an ``event_id`` but can never require
the coordinator to invent a fill.

A checkpoint is one aggregate replaced whole, which is exactly what a file plus
``os.replace`` gives: after any crash the path holds the previous state or the
new one and nothing in between. A database would buy partial updates, queries
and concurrent writers -- none of which this contract asks for -- in exchange
for a schema to migrate. So the portable default is a file, and a consumer that
wants its own store supplies one through the config's ``plugins.repository``.

The event log is append-only JSONL for the same reason: the delivery contract is
at-least-once, so the honest artifact is a record of what was delivered, and a
duplicate line after a crash is the contract working rather than a defect.
"""

from __future__ import annotations

import asyncio
import json
import os
import types
import typing
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import MISSING, fields, is_dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, get_args, get_origin
from uuid import uuid4

from ohlryn.application.live.errors import LiveRuntimeLockError
from ohlryn.live import ExecutionCheckpoint, ExecutionEvent, ExecutionOrderSnapshot

CHECKPOINT_FILE = "checkpoint.json"
EVENT_LOG_FILE = "events.jsonl"
LOCK_FILE = "live.lock"

#: Checkpoints saved before the format version was dropped still carry one. It
#: never changed, so it is read past: refusing it would stop the bot from
#: starting on the first run after an upgrade.
_IGNORED_CHECKPOINT_FIELDS = ("version",)

#: Fields the contract has dropped that a checkpoint written by an earlier
#: engine still carries. Read and discarded, so a run stopped on that engine
#: starts again on this one; any other unknown field is still refused. They
#: held an entry scale from a live risk service, which the engine no longer
#: has. Nothing is written in their place, and an earlier engine reads their
#: absence as the defaults it had for them.
_RETIRED_FIELDS: dict[type, frozenset[str]] = {
    ExecutionOrderSnapshot: frozenset({"risk_scale", "risk_scale_eligible"}),
    ExecutionEvent: frozenset({"risk_scale", "risk_scale_eligible"}),
}


class FileExecutionRepository:
    """One checkpoint in one file, replaced atomically on every save."""

    __slots__ = ("_path",)

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    async def load_checkpoint(self) -> ExecutionCheckpoint | None:
        """The last saved checkpoint, or ``None`` before the first save."""

        text = await asyncio.to_thread(self._read)
        if text is None:
            return None
        document = json.loads(text)
        if not isinstance(document, dict):
            raise ValueError("live execution checkpoint must be a JSON object")
        for name in _IGNORED_CHECKPOINT_FIELDS:
            document.pop(name, None)
        return _decode(ExecutionCheckpoint, document)

    async def save_checkpoint(self, checkpoint: ExecutionCheckpoint) -> None:
        """Write the whole aggregate beside the checkpoint, then replace it.

        The temporary file is flushed and fsynced before the replace, so a crash
        cannot leave the new name pointing at bytes the filesystem has not
        committed. The directory entry is synced afterwards for the same reason.
        """

        payload = json.dumps(_encode(checkpoint), sort_keys=True)
        # Off the loop: this fsyncs twice, and a live process that stalls its
        # event loop on a slow disk stops reading the venue while it does.
        await asyncio.to_thread(self._write, payload)

    def _read(self) -> str | None:
        try:
            return self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    def _write(self, payload: str) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Unique per call rather than per process: this repository is public,
        # and a consumer that saves from two tasks must not have one save's
        # temporary file replaced under the other.
        temporary = self._path.with_name(f"{self._path.name}.{uuid4().hex}.tmp")
        try:
            with open(temporary, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            self._replace(temporary)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        _sync_directory(self._path.parent)

    def _replace(self, temporary: Path) -> None:
        """The atomic step, named so a test can prove it is the only one."""

        os.replace(temporary, self._path)


class JsonlEventSink:
    """Append-only delivery record, one JSON object per line.

    Delivery is at-least-once, so this log may repeat an ``event_id`` after a
    crash between the sink call and the checkpoint that retired the event. A
    reader that must act once per event keys on ``event_id`` rather than on the
    line count.
    """

    __slots__ = ("_path",)

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    async def emit(self, event: ExecutionEvent) -> None:
        line = json.dumps(_encode(event), sort_keys=True)
        await asyncio.to_thread(self._append, line)

    def _append(self, line: str) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())


def checkpoint_records_orders(path: Path) -> bool:
    """Whether the checkpoint at ``path`` holds an order a run placed.

    Read without decoding the aggregate, because the question is asked of a
    directory before a run adopts it. A file that cannot be read or parsed
    answers yes: something wrote it, and an unreadable checkpoint is not an
    empty one.
    """

    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return isinstance(document, dict) and bool(document.get("orders"))


class RuntimeDirectory:
    """Exclusive ownership of one runtime directory, for one process at a time.

    Two live processes sharing durable state would each believe they own the
    order book, and no storage medium can fix that: the second process would
    resubmit orders the first already has. The lock is held by an open file
    descriptor, so a process that dies without unwinding still releases it.
    """

    __slots__ = ("_directory",)

    def __init__(self, directory: Path) -> None:
        self._directory = Path(directory)

    @property
    def directory(self) -> Path:
        return self._directory

    @property
    def checkpoint_path(self) -> Path:
        return self._directory / CHECKPOINT_FILE

    @property
    def event_log_path(self) -> Path:
        return self._directory / EVENT_LOG_FILE

    @contextmanager
    def acquired(self) -> Iterator[RuntimeDirectory]:
        self._directory.mkdir(parents=True, exist_ok=True)
        lock_path = self._directory / LOCK_FILE
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            _lock_exclusive(descriptor, lock_path)
        except BaseException:
            os.close(descriptor)
            raise
        try:
            os.truncate(descriptor, 0)
            os.write(descriptor, f"{os.getpid()}\n".encode())
            yield self
        finally:
            os.close(descriptor)


def _lock_exclusive(descriptor: int, lock_path: Path) -> None:
    try:
        import fcntl
    except ImportError:  # pragma: no cover - POSIX is what the guide documents
        return
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        raise LiveRuntimeLockError(
            f"another process already owns this runtime directory: {lock_path.parent}"
        ) from exc


def _sync_directory(directory: Path) -> None:
    """Commit the renamed entry itself, not only the bytes it points at."""

    try:
        descriptor = os.open(directory, os.O_RDONLY)
    except OSError:  # pragma: no cover - a directory we just wrote into
        return
    try:
        os.fsync(descriptor)
    except OSError:  # pragma: no cover - not every filesystem supports it
        pass
    finally:
        os.close(descriptor)


# ---- codec ---------------------------------------------------------------
#
# The checkpoint is a published contract of frozen dataclasses, so it is read
# and written by walking that declaration rather than by a hand-listed field
# map: a field added to the contract is then carried automatically, and a field
# the stored document does not have is a loud refusal rather than a default
# quietly invented at load time.


def _encode(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        # A field marked `omit_when_none` is left out while unset, so an engine
        # that predates it -- which refuses unknown fields -- still reads the
        # checkpoint as long as nothing has used the field.
        return {
            field.name: _encode(getattr(value, field.name))
            for field in fields(value)
            if not (field.metadata.get("omit_when_none") and getattr(value, field.name) is None)
        }
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_encode(item) for item in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise TypeError(f"a live checkpoint cannot store {type(value).__name__}")


def _decode(target: Any, value: Any) -> Any:
    origin = get_origin(target)
    if origin in (types.UnionType, typing.Union):
        options = [option for option in get_args(target) if option is not type(None)]
        if value is None:
            return None
        return _decode(options[0], value)
    if origin in (tuple, list):
        (item_type, *_rest) = get_args(target)
        return tuple(_decode(item_type, item) for item in value)
    if isinstance(target, type) and is_dataclass(target):
        hints = typing.get_type_hints(target)
        declared = {field.name: field for field in fields(target)}
        names = set(declared)
        unknown = sorted(set(value) - names - _RETIRED_FIELDS.get(target, frozenset()))
        if unknown:
            raise ValueError(f"stored {target.__name__} has an unknown field: {unknown[0]}")
        missing = sorted(
            name
            for name in names - set(value)
            if declared[name].default is MISSING and declared[name].default_factory is MISSING
        )
        if missing:
            raise ValueError(f"stored {target.__name__} is missing {missing[0]}")
        return target(
            **{name: _decode(hints[name], value[name]) for name in names if name in value}
        )
    if isinstance(target, type) and issubclass(target, Enum):
        return target(value)
    if target is datetime:
        return datetime.fromisoformat(value)
    return value


__all__ = [
    "CHECKPOINT_FILE",
    "EVENT_LOG_FILE",
    "LOCK_FILE",
    "FileExecutionRepository",
    "JsonlEventSink",
    "RuntimeDirectory",
    "checkpoint_records_orders",
]
