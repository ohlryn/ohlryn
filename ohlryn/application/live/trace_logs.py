"""Best-effort local JSONL storage for completed live spans."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from queue import Full, Queue

from ohlryn.application.live.runtime_logs import LOG_BACKUP_DAYS, LOG_ROTATION_WHEN
from ohlryn.live.trace import TraceRecord, trace_run

TRACE_LOG_NAME = "trace.jsonl"
_QUEUE_CAPACITY = 1024
_SHUTDOWN_TIMEOUT = 1.0


class _TraceFileHandler(TimedRotatingFileHandler):
    def handleError(self, record: logging.LogRecord) -> None:
        # The stdlib fallback writes the failed emit and traceback to stderr.
        pass


@asynccontextmanager
async def record_runtime_trace(directory: Path) -> AsyncIterator[None]:
    """Write in the background while the caller owns the runtime directory."""
    records: Queue[TraceRecord | None] = Queue(_QUEUE_CAPACITY)
    stopping = threading.Event()
    abandoned = threading.Event()
    drained = asyncio.Event()
    loop = asyncio.get_running_loop()

    def submit(record: TraceRecord) -> None:
        if not stopping.is_set():
            with suppress(Full):
                records.put_nowait(record)

    def write() -> None:
        try:
            handler = _TraceFileHandler(
                directory / TRACE_LOG_NAME,
                when=LOG_ROTATION_WHEN,
                backupCount=LOG_BACKUP_DAYS,
                encoding="utf-8",
                delay=True,
            )
            try:
                while not abandoned.is_set() and (not stopping.is_set() or not records.empty()):
                    record = records.get()
                    if record is not None:
                        handler.emit(
                            logging.LogRecord("", logging.INFO, "", 0, json.dumps(record), (), None)
                        )
            finally:
                handler.close()
        except OSError:
            pass
        finally:
            stopping.set()
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(drained.set)

    writer = threading.Thread(target=write, name="ohlryn-trace-writer", daemon=True)
    try:
        writer.start()
    except RuntimeError:
        stopping.set()
        drained.set()

    try:
        with trace_run(submit):
            yield
    finally:
        stopping.set()
        with suppress(Full):
            records.put_nowait(None)  # Wake an idle writer. A full queue already has work.
        try:
            with suppress(TimeoutError):
                async with asyncio.timeout(_SHUTDOWN_TIMEOUT):
                    await drained.wait()
        finally:
            abandoned.set()
