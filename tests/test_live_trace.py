from __future__ import annotations

import asyncio
import json
import os
import re
import threading
from datetime import date, timedelta
from pathlib import Path
from typing import cast

import pytest

from ohlryn.application.live import trace_logs
from ohlryn.application.live.runtime_logs import LOG_BACKUP_DAYS
from ohlryn.application.live.trace_logs import TRACE_LOG_NAME, record_runtime_trace
from ohlryn.live.trace import TraceRecord, TraceStage, trace_run, trace_span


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


async def test_trace_file_rotates_and_reuses_runtime_backup_retention(tmp_path: Path) -> None:
    path = tmp_path / TRACE_LOG_NAME
    path.write_text('{"previous":true}\n', encoding="utf-8")
    past = 1_600_000_000
    os.utime(path, (past, past))
    for day in range(LOG_BACKUP_DAYS):
        suffix = date(2000, 1, 1) + timedelta(days=day)
        (tmp_path / f"{TRACE_LOG_NAME}.{suffix}").write_text("", encoding="utf-8")

    async with record_runtime_trace(tmp_path):
        with trace_span(TraceStage.LIVE_RUN):
            pass

    assert json.loads(path.read_text(encoding="utf-8"))["outcome"] == "ok"
    backups = sorted(tmp_path.glob(f"{TRACE_LOG_NAME}.*"))
    assert len(backups) == LOG_BACKUP_DAYS
    assert not (tmp_path / f"{TRACE_LOG_NAME}.2000-01-01").exists()
    assert json.loads(backups[-1].read_text(encoding="utf-8")) == {"previous": True}
