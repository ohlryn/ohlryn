"""Lossless compression and bounded retention of closed trace files."""

from __future__ import annotations

import gzip
import hashlib
import os
import re
import threading
import time
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import BinaryIO, Protocol

from ohlryn.application.live.runtime_logs import LOG_BACKUP_DAYS

TRACE_LOG_NAME = "trace.jsonl"
_RETAINED_BYTES = 512 * 1024 * 1024
_PROTECTED_SECONDS = 48 * 60 * 60
_CHUNK_BYTES = 256 * 1024
_TEMPORARY_SUFFIX = ".gz.tmp"
_CLOSED_NAME = re.compile(re.escape(TRACE_LOG_NAME) + r"\.(\d{4}-\d{2}-\d{2})\.(\d{4,})(\.gz)?")
_TEMPORARY_NAME = re.compile(
    re.escape(TRACE_LOG_NAME) + r"\.\d{4}-\d{2}-\d{2}\.\d{4,}" + re.escape(_TEMPORARY_SUFFIX)
)


class _ArchiveHealth(Protocol):
    archive_failures: int
    bytes_over_limit: int


class _Interrupted(Exception):
    pass


@dataclass(frozen=True, slots=True)
class _ClosedTrace:
    path: Path
    day: date
    sequence: int
    compressed: bool


def _closed_traces(directory: Path) -> list[_ClosedTrace]:
    found = []
    for path in directory.glob(f"{TRACE_LOG_NAME}.*"):
        named = _CLOSED_NAME.fullmatch(path.name)
        if named is None or not path.is_file() or path.is_symlink():
            continue
        try:
            day = date.fromisoformat(named[1])
        except ValueError:
            continue
        found.append(_ClosedTrace(path, day, int(named[2]), named[3] is not None))
    return sorted(found, key=lambda trace: (trace.day, trace.sequence))


def next_closed_trace(directory: Path, day: date) -> Path:
    latest = max(
        (trace.sequence for trace in _closed_traces(directory) if trace.day == day), default=0
    )
    return directory / f"{TRACE_LOG_NAME}.{day}.{latest + 1:04d}"


def archive_closed_traces(
    directory: Path, health: _ArchiveHealth, *, stopping: threading.Event
) -> None:
    try:
        for leftover in directory.glob(f"{TRACE_LOG_NAME}.*{_TEMPORARY_SUFFIX}"):
            if _TEMPORARY_NAME.fullmatch(leftover.name):
                leftover.unlink(missing_ok=True)
        for trace in _closed_traces(directory):
            if not trace.compressed:
                try:
                    _compress(trace.path, stopping)
                except OSError:
                    health.archive_failures += 1
        _retain(directory, health)
    except _Interrupted:
        return
    except OSError:
        health.archive_failures += 1


def _chunks(source: BinaryIO, stopping: threading.Event) -> Iterator[bytes]:
    while chunk := source.read(_CHUNK_BYTES):
        if stopping.is_set():
            raise _Interrupted
        yield chunk


def _compress(path: Path, stopping: threading.Event) -> None:
    archive = path.with_name(path.name + ".gz")
    temporary = path.with_name(path.name + _TEMPORARY_SUFFIX)
    try:
        original = hashlib.sha256()
        status = path.stat()
        with path.open("rb") as source, temporary.open("wb") as target:
            os.fchmod(target.fileno(), status.st_mode & 0o777)
            with gzip.GzipFile(filename="", fileobj=target, mode="wb", compresslevel=1) as packed:
                for chunk in _chunks(source, stopping):
                    original.update(chunk)
                    packed.write(chunk)
            target.flush()
            os.fsync(target.fileno())
        restored = hashlib.sha256()
        with gzip.open(temporary, "rb") as packed_source:
            for chunk in _chunks(packed_source, stopping):  # type: ignore[arg-type]
                restored.update(chunk)
        if restored.digest() != original.digest():
            raise OSError("the compressed trace does not match its source")
        os.utime(temporary, ns=(status.st_atime_ns, status.st_mtime_ns))
        temporary.replace(archive)
        _sync_directory(path.parent)
        path.unlink()
    except EOFError as damaged:
        raise OSError("the compressed trace is incomplete") from damaged
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)


def _sync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _retain(directory: Path, health: _ArchiveHealth) -> None:
    traces = _closed_traces(directory)
    retained_days = set(sorted({trace.day for trace in traces})[-LOG_BACKUP_DAYS:])
    kept = []
    for trace in traces:
        if trace.day in retained_days:
            kept.append((trace, trace.path.stat()))
        else:
            trace.path.unlink(missing_ok=True)
    total = sum(status.st_size for _, status in kept)
    protected_since = time.time() - _PROTECTED_SECONDS
    for trace, status in kept:
        if total <= _RETAINED_BYTES:
            break
        if status.st_mtime < protected_since:
            trace.path.unlink(missing_ok=True)
            total -= status.st_size
    health.bytes_over_limit = max(0, total - _RETAINED_BYTES)
