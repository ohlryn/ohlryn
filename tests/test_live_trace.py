from __future__ import annotations

import asyncio
import gzip
import json
import os
import re
import threading
from datetime import date, timedelta
from pathlib import Path
from typing import cast

import pytest

from ohlryn.application.live import trace_archive, trace_logs
from ohlryn.application.live.runtime_logs import LOG_BACKUP_DAYS
from ohlryn.application.live.trace_archive import TRACE_LOG_NAME
from ohlryn.application.live.trace_logs import record_runtime_trace
from ohlryn.live.trace import ROLLED_UP, TraceRecord, TraceStage, trace_run, trace_span


async def test_parallel_work_has_independent_traces_and_task_local_parents() -> None:
    records: list[TraceRecord] = []
    first_entered = asyncio.Event()
    second_entered = asyncio.Event()
    first_finished = asyncio.Event()

    async def first() -> None:
        with trace_span(TraceStage.LIVE_RUN, root=True):
            first_entered.set()
            await second_entered.wait()
            with trace_span(TraceStage.LIVE_RUN):
                pass
        first_finished.set()

    async def second() -> None:
        await first_entered.wait()
        with trace_run(records.append):
            with trace_span(TraceStage.LIVE_RUN):
                second_entered.set()
                await first_finished.wait()
                with trace_span(TraceStage.LIVE_RUN):
                    pass

    with trace_run(records.append):
        with trace_span(TraceStage.LIVE_RUN):
            await asyncio.gather(first(), second())
            with trace_span(TraceStage.LIVE_RUN):
                pass
    with trace_span(TraceStage.LIVE_RUN):
        pass

    first_child, first_root, second_child, second_root, run_child, run_root = records
    assert first_root["run_id"] == run_root["run_id"] != second_root["run_id"]
    assert len({first_root["trace_id"], second_root["trace_id"], run_root["trace_id"]}) == 3
    assert len({record["span_id"] for record in records}) == len(records)
    for child, root in (
        (first_child, first_root),
        (second_child, second_root),
        (run_child, run_root),
    ):
        assert child["run_id"] == root["run_id"]
        assert child["trace_id"] == root["trace_id"]
        assert child["parent_span_id"] == root["span_id"]
        assert root["parent_span_id"] is None
        assert re.fullmatch(r"[0-9a-f]{32}", root["trace_id"]) and int(root["trace_id"], 16)
        assert re.fullmatch(r"[0-9a-f]{16}", root["span_id"]) and int(root["span_id"], 16)


async def test_only_allowlisted_data_reaches_the_file_and_shutdown_drains_it(
    tmp_path: Path,
) -> None:
    raw = "Authorization: synthetic-secret account=fixture-123 https://example.test?a=token"
    failure = TimeoutError(raw)
    async with record_runtime_trace(tmp_path):
        with trace_span(cast(TraceStage, raw)):
            pass
        with pytest.raises(TimeoutError) as raised, trace_span(TraceStage.LIVE_RUN):
            raise failure
        assert raised.value is failure
        with pytest.raises(asyncio.CancelledError), trace_span(TraceStage.LIVE_RUN):
            raise asyncio.CancelledError(raw)
        with trace_span(TraceStage.LIVE_RUN):
            pass

    raw_log = (tmp_path / TRACE_LOG_NAME).read_text(encoding="utf-8")
    for value in ("Authorization", "synthetic-secret", "fixture-123", "example.test", "a=token"):
        assert value not in raw_log
    failed, cancelled, ok = map(json.loads, raw_log.splitlines())
    assert set(failed) == {
        "run_id",
        "trace_id",
        "span_id",
        "parent_span_id",
        "timestamp_ns",
        "started_at_ns",
        "duration_ns",
        "stage",
        "outcome",
        "error.type",
    }
    assert failed["stage"] == "live.run"
    assert failed["outcome"] == "error"
    assert failed["error.type"] == "timeout"
    assert isinstance(failed["timestamp_ns"], int)
    assert isinstance(failed["duration_ns"], int)
    assert cancelled["outcome"] == "cancelled"
    assert ok["outcome"] == "ok"
    assert "error.type" not in cancelled and "error.type" not in ok


async def test_unwritable_trace_file_does_not_escape_or_report_raw_errors(
    tmp_path: Path, capsys
) -> None:
    path = tmp_path / TRACE_LOG_NAME
    path.mkdir()
    async with record_runtime_trace(tmp_path):
        with trace_span(TraceStage.LIVE_RUN):
            pass
    assert capsys.readouterr().err == ""

    path.rmdir()
    async with record_runtime_trace(tmp_path):
        with trace_span(TraceStage.LIVE_RUN):
            pass
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1


async def test_failed_writer_start_keeps_its_spans_out_of_the_enclosing_run(
    tmp_path: Path, monkeypatch
) -> None:
    def unavailable(_writer: threading.Thread) -> None:
        raise RuntimeError("thread unavailable")

    monkeypatch.setattr(threading.Thread, "start", unavailable)
    enclosing: list[TraceRecord] = []
    with trace_run(enclosing.append), trace_span(TraceStage.LIVE_RUN):
        async with record_runtime_trace(tmp_path):
            with trace_span(TraceStage.LIVE_RUN):
                pass
    assert len(enclosing) == 1


async def test_slow_storage_drops_excess_records_and_drains_the_bounded_queue(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(trace_logs, "_QUEUE_CAPACITY", 2)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    emit = trace_logs._TraceFileHandler.emit

    def stalled(handler, record) -> None:
        loop.call_soon_threadsafe(entered.set)
        release.wait()
        emit(handler, record)

    monkeypatch.setattr(trace_logs._TraceFileHandler, "emit", stalled)
    async with record_runtime_trace(tmp_path):
        try:
            with trace_span(TraceStage.LIVE_RUN):
                pass
            await entered.wait()
            for _ in range(4):
                with trace_span(TraceStage.LIVE_RUN):
                    pass
        finally:
            release.set()

    assert len((tmp_path / TRACE_LOG_NAME).read_text(encoding="utf-8").splitlines()) == 3


def _closed(directory: Path, day: date, sequence: int, content: bytes = b"{}\n") -> Path:
    path = directory / f"{TRACE_LOG_NAME}.{day}.{sequence:04d}"
    path.write_bytes(content)
    return path


def _archive(directory: Path) -> trace_logs.TraceLogHealth:
    health = trace_logs.TraceLogHealth()
    trace_archive.archive_closed_traces(directory, health, stopping=threading.Event())
    return health


async def test_trace_file_rotates_by_day_and_size_without_losing_records(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(trace_logs, "_ROTATE_BYTES", 1)
    path = tmp_path / TRACE_LOG_NAME
    path.write_text('{"previous":true}\n', encoding="utf-8")
    past = 1_600_000_000
    os.utime(path, (past, past))

    async with record_runtime_trace(tmp_path):
        for _ in range(3):
            with trace_span(TraceStage.LIVE_RUN):
                pass
    _archive(tmp_path)

    archives = sorted(tmp_path.glob(f"{TRACE_LOG_NAME}.*.gz"))
    assert [name.name.rsplit(".", 2)[1] for name in archives] == ["0001", "0001", "0002"]
    assert json.loads(gzip.decompress(archives[0].read_bytes())) == {"previous": True}
    lines = [gzip.decompress(name.read_bytes()) for name in archives[1:]]
    assert len([*lines, path.read_bytes()]) == 3
    assert all(json.loads(line)["outcome"] == "ok" for line in [*lines, path.read_bytes()])


def test_retention_only_touches_closed_files_this_recorder_named(tmp_path: Path) -> None:
    first = date(2026, 1, 1)
    for offset in range(LOG_BACKUP_DAYS + 2):
        _closed(tmp_path, first + timedelta(days=offset), 1)
    foreign = [
        tmp_path / name
        for name in (
            "trace.jsonl",
            "trace.jsonl.2020-01-01",
            "trace.jsonl.2020-01-01.gz",
            "trace.jsonl.notes.gz.tmp",
            "trace.jsonl.2020-01-01.gz.tmp",
            "events.jsonl",
            "bot.log.2020-01-01",
        )
    ]
    for path in foreign:
        path.write_text("kept", encoding="utf-8")
    interrupted = tmp_path / f"{TRACE_LOG_NAME}.{first}.0001.gz.tmp"
    interrupted.write_bytes(b"partial")

    assert _archive(tmp_path).archive_failures == 0

    assert all(path.read_text(encoding="utf-8") == "kept" for path in foreign)
    assert not interrupted.exists()
    archives = sorted(tmp_path.glob(f"{TRACE_LOG_NAME}.*.0001.gz"))
    assert len(archives) == LOG_BACKUP_DAYS
    assert archives[0].name == f"{TRACE_LOG_NAME}.{first + timedelta(days=2)}.0001.gz"


def test_size_limit_removes_the_oldest_unprotected_file_and_reports_the_rest(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(trace_archive, "_RETAINED_BYTES", 0)
    old, recent = (_closed(tmp_path, date(2026, 12, day), 1) for day in (1, 2))
    os.utime(old, (1_600_000_000, 1_600_000_000))

    health = _archive(tmp_path)

    (kept,) = tmp_path.glob("*.gz")
    assert kept.name == recent.name + ".gz"
    assert health.bytes_over_limit == kept.stat().st_size


def test_failed_compression_keeps_the_original(tmp_path: Path, monkeypatch) -> None:
    source = _closed(tmp_path, date(2026, 12, 1), 1, b"evidence\n")

    def refuse(_directory: Path) -> None:
        raise OSError("disk unavailable")

    with monkeypatch.context() as broken:
        broken.setattr(trace_archive, "_sync_directory", refuse)
        assert _archive(tmp_path).archive_failures == 1
    assert source.read_bytes() == b"evidence\n"

    assert _archive(tmp_path).archive_failures == 0
    assert not source.exists()
    (archive,) = tmp_path.glob("*.gz")
    assert gzip.decompress(archive.read_bytes()) == b"evidence\n"


@pytest.mark.parametrize("count", [3, 30])
def test_routine_work_becomes_one_row_per_kind_and_minute(monkeypatch, count: int) -> None:
    monkeypatch.setattr("ohlryn.live.trace.time_ns", lambda: 1_797_638_400_000_000_000)
    rows: list = []
    rollup = trace_logs.RoutineWorkRollup(rows.append)
    with trace_run(rows.append, roll_up=rollup.add):
        for work in ("price watch", "sweep"):
            for _ in range(count):
                _scheduled(work)
        assert rows == []
        rollup.flush()
    assert [(row["work"], row["count"]) for row in rows] == [
        ("price watch", count),
        ("sweep", count),
    ]
    assert all(row["max_late_ns"] == 7 and row["sum_ns"] >= row["max_ns"] for row in rows)


def _scheduled(work: str, *, late: int = 7, **attributes: str | int) -> None:
    with trace_span(TraceStage.SCHEDULED_WORK, root=True) as span:
        span["ohlryn.scheduler.work"] = work
        span["ohlryn.scheduler.late_ns"] = late
        span.update(attributes)


def test_work_with_a_consequence_keeps_its_own_record() -> None:
    rows: list = []
    rollup = trace_logs.RoutineWorkRollup(rows.append)
    with trace_run(rows.append, roll_up=rollup.add):
        _scheduled("account audit")
        _scheduled("price watch", late=1_000_000_000)
        _scheduled("price watch", **{"error.type": "strategy_exception"})
        _scheduled("price watch", **{"ohlryn.order.key": "key"})
        for failure in (ValueError(), asyncio.CancelledError()):
            with pytest.raises(type(failure)), trace_span(TraceStage.SCHEDULED_WORK) as span:
                span["ohlryn.scheduler.work"] = "price watch"
                raise failure
        with trace_span(TraceStage.SCHEDULED_WORK) as span:
            span["ohlryn.scheduler.work"] = "price watch"
            span["ohlryn.scheduler.late_ns"] = 0
            with trace_span(TraceStage.ORDER_PLANNED):
                pass
        rollup.flush()
    assert len(rows) == 8
    assert all("kind" not in row for row in rows)


async def test_a_child_that_starts_late_brings_back_its_rolled_up_parent() -> None:
    rows: list = []
    rollup = trace_logs.RoutineWorkRollup(rows.append)
    release = asyncio.Event()

    async def later() -> None:
        await release.wait()
        with trace_span(TraceStage.ORDER_PLANNED):
            pass

    with trace_run(rows.append, roll_up=rollup.add):
        with trace_span(TraceStage.SCHEDULED_WORK) as span:
            span["ohlryn.scheduler.work"] = "price watch"
            span["ohlryn.scheduler.late_ns"] = 0
            task = asyncio.create_task(later())
        assert rows == []
        release.set()
        await task
    parent, child = rows
    assert child["parent_span_id"] == parent["span_id"]
    assert parent["attributes"][ROLLED_UP] == 1
