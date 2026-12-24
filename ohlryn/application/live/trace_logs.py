"""Best-effort local JSONL storage for completed live spans."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime
from logging.handlers import BaseRotatingHandler
from pathlib import Path
from queue import Full, Queue
from typing import Literal, TypedDict

from ohlryn.application.live.trace_archive import (
    TRACE_LOG_NAME,
    archive_closed_traces,
    next_closed_trace,
)
from ohlryn.live.trace import TraceRecord, TraceStage, trace_run

_QUEUE_CAPACITY = 1024
_SHUTDOWN_TIMEOUT = 1.0
_ROTATE_BYTES = 16 * 1024 * 1024
_NANOSECONDS_PER_SECOND = 1_000_000_000
_NANOSECONDS_PER_MINUTE = 60 * _NANOSECONDS_PER_SECOND
_ROLLED_UP_WORK = frozenset({"price watch", "manual levels", "sweep"})
_ROUTINE_ATTRIBUTES = frozenset(
    {"ohlryn.scheduler.priority", "ohlryn.scheduler.work", "ohlryn.scheduler.late_ns"}
)


class TraceRollup(TypedDict):
    kind: Literal["rollup"]
    version: Literal[1]
    run_id: str
    minute_utc: str
    work: str
    count: int
    sum_ns: int
    max_ns: int
    max_late_ns: int


@dataclass(slots=True)
class TraceLogHealth:
    written: int = 0
    dropped: int = 0
    write_failures: int = 0
    rotation_failing: bool = False
    archive_failures: int = 0
    bytes_over_limit: int = 0

    @property
    def lost(self) -> int:
        return self.dropped + self.write_failures


class RoutineWorkRollup:
    def __init__(self, submit: Callable[[TraceRollup], None]) -> None:
        self._submit = submit
        self._minute: int | None = None
        self._rows: dict[tuple[str, str], TraceRollup] = {}

    def add(self, record: TraceRecord) -> bool:
        self.close_minutes_before(record["timestamp_ns"])
        attributes = record.get("attributes", {})
        work = attributes.get("ohlryn.scheduler.work")
        late = attributes.get("ohlryn.scheduler.late_ns")
        if (
            record["stage"] is not TraceStage.SCHEDULED_WORK
            or record["outcome"] != "ok"
            or not isinstance(work, str)
            or work not in _ROLLED_UP_WORK
            or not isinstance(late, int)
            or not attributes.keys() <= _ROUTINE_ATTRIBUTES
            or max(late, record["duration_ns"]) >= _NANOSECONDS_PER_SECOND
        ):
            return False
        minute = record["timestamp_ns"] // _NANOSECONDS_PER_MINUTE
        self._minute = minute
        row = self._rows.setdefault(
            (record["run_id"], work),
            {
                "kind": "rollup",
                "version": 1,
                "run_id": record["run_id"],
                "minute_utc": f"{datetime.fromtimestamp(minute * 60, tz=UTC):%Y-%m-%dT%H:%MZ}",
                "work": work,
                "count": 0,
                "sum_ns": 0,
                "max_ns": 0,
                "max_late_ns": 0,
            },
        )
        row["count"] += 1
        row["sum_ns"] += record["duration_ns"]
        row["max_ns"] = max(row["max_ns"], record["duration_ns"])
        row["max_late_ns"] = max(row["max_late_ns"], late)
        return True

    def close_minutes_before(self, timestamp_ns: int) -> None:
        if self._minute is not None and timestamp_ns // _NANOSECONDS_PER_MINUTE != self._minute:
            self.flush()

    def flush(self) -> None:
        rows, self._rows, self._minute = tuple(self._rows.values()), {}, None
        for row in rows:
            self._submit(row)


class _TraceFileHandler(BaseRotatingHandler):
    def __init__(
        self,
        path: Path,
        health: TraceLogHealth,
        *,
        on_closed: Callable[[], None],
        rotate_bytes: int,
    ) -> None:
        super().__init__(path, "a", encoding="utf-8", delay=True)
        self._path = path
        self._health = health
        self._on_closed = on_closed
        self._rotate_bytes = rotate_bytes
        self._failed = False
        self._day: date | None = None
        with suppress(FileNotFoundError):
            status = path.stat()
            if status.st_size:
                self._day = date.fromtimestamp(status.st_mtime)

    def write(self, line: str) -> None:
        self._failed = False
        self.emit(logging.LogRecord("", logging.INFO, "", 0, line, (), None))
        if self._failed:
            self._health.write_failures += 1
        else:
            self._health.written += 1

    def handleError(self, record: logging.LogRecord) -> None:
        self._failed = True

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        today = date.fromtimestamp(record.created)
        if self._day is None:
            self._day = today
            return False
        if self._day != today:
            return True
        return self.stream is not None and self.stream.tell() >= self._rotate_bytes

    def doRollover(self) -> None:
        if self.stream is not None:
            self.stream.close()
            self.stream = None  # type: ignore[assignment]
        assert self._day is not None
        try:
            self._path.rename(next_closed_trace(self._path.parent, self._day))
        except OSError:
            self._health.rotation_failing = True
        else:
            self._health.rotation_failing = False
            self._day = date.today()
            self._on_closed()
        self.stream = self._open()


@asynccontextmanager
async def record_runtime_trace(directory: Path) -> AsyncIterator[TraceLogHealth]:
    """Write in the background while the caller owns the runtime directory."""
    records: Queue[TraceRecord | TraceRollup | None] = Queue(_QUEUE_CAPACITY)
    health = TraceLogHealth()
    stopping = threading.Event()
    abandoned = threading.Event()
    closed = threading.Event()
    writer_done = asyncio.Event()
    archiver_done = asyncio.Event()
    loop = asyncio.get_running_loop()

    def enqueue(record: TraceRecord | TraceRollup) -> None:
        if stopping.is_set():
            health.dropped += 1
            return
        try:
            records.put_nowait(record)
        except Full:
            health.dropped += 1

    rollup = RoutineWorkRollup(enqueue)

    def submit(record: TraceRecord) -> None:
        rollup.close_minutes_before(record["timestamp_ns"])
        enqueue(record)

    def finished(event: asyncio.Event) -> None:
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(event.set)

    def write() -> None:
        try:
            handler = _TraceFileHandler(
                directory / TRACE_LOG_NAME,
                health,
                on_closed=closed.set,
                rotate_bytes=_ROTATE_BYTES,
            )
            try:
                while not abandoned.is_set() and (not stopping.is_set() or not records.empty()):
                    record = records.get()
                    if record is not None:
                        handler.write(json.dumps(record))
            finally:
                handler.close()
        except OSError:
            health.write_failures += 1
        finally:
            stopping.set()
            closed.set()
            finished(writer_done)

    def archive() -> None:
        try:
            while not stopping.is_set():
                closed.clear()
                archive_closed_traces(directory, health, stopping=stopping)
                if not stopping.is_set():
                    closed.wait()
        finally:
            finished(archiver_done)

    try:
        threading.Thread(target=write, name="ohlryn-trace-writer", daemon=True).start()
    except RuntimeError:
        stopping.set()
        writer_done.set()
    try:
        threading.Thread(target=archive, name="ohlryn-trace-archiver", daemon=True).start()
    except RuntimeError:
        health.archive_failures += 1
        archiver_done.set()

    try:
        with trace_run(submit, roll_up=rollup.add):
            yield health
    finally:
        rollup.flush()
        stopping.set()
        closed.set()
        with suppress(Full):
            records.put_nowait(None)
        try:
            with suppress(TimeoutError):
                async with asyncio.timeout(_SHUTDOWN_TIMEOUT):
                    await writer_done.wait()
                    await archiver_done.wait()
        finally:
            abandoned.set()
