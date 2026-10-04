"""The opt-in memory report: what it says, and that it cannot hurt a run.

Nothing here waits on a clock. The reporting loop takes its waiting as an
argument, so a test drives it with a counter; the snapshots are real
:mod:`tracemalloc` ones, because the ordering of a traceback and the shape of a
comparison are exactly what a fake would paper over.
"""

from __future__ import annotations

import logging
import tracemalloc
from collections.abc import Iterator
from pathlib import Path

import pytest

from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.memory_diagnostics import (
    DEFAULT_FRAMES,
    DEFAULT_INTERVAL_SECONDS,
    MemoryDiagnostics,
    MemoryDiagnosticsSettings,
    ProcessMemory,
    parse_settings,
)

_VARIABLE = "OHLRYN_MEMORY_DIAGNOSTICS"
_LOGGER = "ohlryn.live.memory"


@pytest.fixture
def tracing() -> Iterator[None]:
    tracemalloc.start(10)
    try:
        yield
    finally:
        tracemalloc.stop()


def _fixed_memory() -> ProcessMemory:
    return ProcessMemory(rss_bytes=300 * 1024 * 1024, peak_rss_bytes=620 * 1024 * 1024)


def _diagnostics(**overrides) -> MemoryDiagnostics:
    return MemoryDiagnostics(
        MemoryDiagnosticsSettings(frames=10), read_memory=_fixed_memory, **overrides
    )


def _holds_two_mebibytes(sink: list[bytearray]) -> None:
    sink.append(bytearray(2 * 1024 * 1024))  # the allocation site


def _caller_of_the_allocation(sink: list[bytearray]) -> None:
    _holds_two_mebibytes(sink)  # its caller


def _marked_line(marker: str) -> int:
    for number, line in enumerate(Path(__file__).read_text().splitlines(), start=1):
        if line.rstrip().endswith(f"# {marker}"):
            return number
    raise AssertionError(marker)


def _stops_after(intervals: int):
    remaining = intervals

    def wait(_seconds: float) -> bool:
        nonlocal remaining
        if remaining == 0:
            return True
        remaining -= 1
        return False

    return wait


@pytest.mark.parametrize("value", [None, "", "   ", "0", "off", "False", " no "])
def test_an_unset_empty_or_off_value_is_no_diagnostics(value: str | None) -> None:
    assert parse_settings(value, variable=_VARIABLE) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1", MemoryDiagnosticsSettings(DEFAULT_FRAMES, DEFAULT_INTERVAL_SECONDS)),
        ("on", MemoryDiagnosticsSettings(DEFAULT_FRAMES, DEFAULT_INTERVAL_SECONDS)),
        ("frames=25", MemoryDiagnosticsSettings(25, DEFAULT_INTERVAL_SECONDS)),
        ("interval=300", MemoryDiagnosticsSettings(DEFAULT_FRAMES, 300.0)),
        (" Frames=5 , interval=60 ", MemoryDiagnosticsSettings(5, 60.0)),
        ("1,interval=120", MemoryDiagnosticsSettings(DEFAULT_FRAMES, 120.0)),
    ],
)
def test_a_value_turns_it_on_with_the_defaults_it_does_not_change(
    value: str, expected: MemoryDiagnosticsSettings
) -> None:
    assert parse_settings(value, variable=_VARIABLE) == expected


@pytest.mark.parametrize(
    "value", ["intervall=300", "frames=0", "frames=1000", "frames=x", "interval=5", "maybe"]
)
def test_a_value_it_does_not_understand_is_refused_by_name(value: str) -> None:
    with pytest.raises(LiveConfigError, match=_VARIABLE):
        parse_settings(value, variable=_VARIABLE)


def test_from_environment_starts_tracing_with_the_frames_asked_for_and_not_when_off() -> None:
    assert not tracemalloc.is_tracing()
    assert MemoryDiagnostics.from_environment("", variable=_VARIABLE) is None
    assert not tracemalloc.is_tracing()

    diagnostics = MemoryDiagnostics.from_environment("frames=7", variable=_VARIABLE)
    try:
        assert diagnostics is not None
        assert tracemalloc.is_tracing()
        assert tracemalloc.get_traceback_limit() == 7
    finally:
        assert diagnostics is not None
        diagnostics.stop()
    assert not tracemalloc.is_tracing()


@pytest.mark.usefixtures("tracing")
def test_it_reports_at_ready_and_on_each_interval_and_then_what_grew(
    caplog: pytest.LogCaptureFixture,
) -> None:
    held: list[bytearray] = []
    diagnostics = _diagnostics()
    waits = _stops_after(2)

    def wait(seconds: float) -> bool:
        # Growth between snapshots, put where the wait would have been.
        _caller_of_the_allocation(held)
        return waits(seconds)

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        diagnostics.run(wait)

    headers = [r.getMessage() for r in caplog.records if "memory snapshot #" in r.getMessage()]
    assert [h.split(":")[0] for h in headers] == [
        "memory snapshot #1 (ready)",
        "memory snapshot #2 (interval)",
        "memory snapshot #3 (interval)",
    ]
    assert "rss=300.0 MiB hwm=620.0 MiB" in headers[0]
    assert "holding the GIL" in headers[0]

    text = caplog.text
    # The first snapshot has nothing to be compared with; the later ones do.
    assert text.count("growth since the previous snapshot") == 2
    assert text.count("growth since ready") == 1
    growth = [r.getMessage() for r in caplog.records if "+2.00 MiB" in r.getMessage()]
    assert growth, text
    assert "test_live_memory_diagnostics.py:" in growth[0]


@pytest.mark.usefixtures("tracing")
def test_the_largest_holders_carry_a_call_path_that_ends_at_the_allocation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    held: list[bytearray] = []
    _caller_of_the_allocation(held)
    diagnostics = _diagnostics()

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        diagnostics.capture("ready")

    lines = [r.getMessage() for r in caplog.records]
    rank_one = next(i for i, line in enumerate(lines) if " 1. " in line)
    # The headline is the allocation site; the path reads caller to callee.
    assert "2.0 MiB in" in lines[rank_one]
    runner = next(i for i, line in enumerate(lines) if " 2. " in line)
    path = [line.rsplit(" ", 1)[1] for line in lines[rank_one + 1 : runner]]
    site = lines[rank_one].rsplit(" ", 1)[1]
    assert site.endswith(f"test_live_memory_diagnostics.py:{_marked_line('the allocation site')}")
    assert path[-1] == site
    assert path[-2].endswith(f"test_live_memory_diagnostics.py:{_marked_line('its caller')}")


@pytest.mark.usefixtures("tracing")
def test_a_failing_snapshot_is_a_warning_and_the_loop_goes_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls = 0
    real = tracemalloc.take_snapshot

    def flaky() -> tracemalloc.Snapshot:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")
        return real()

    diagnostics = _diagnostics(take_snapshot=flaky)
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        diagnostics.run(_stops_after(1))

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "failed" in warnings[0].getMessage()
    assert calls == 2
    assert "memory snapshot #1 (interval)" in caplog.text


@pytest.mark.usefixtures("tracing")
def test_a_failing_process_reading_cannot_escape_either(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken() -> ProcessMemory:
        raise OSError("no /proc")

    diagnostics = MemoryDiagnostics(MemoryDiagnosticsSettings(), read_memory=broken)
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        diagnostics.capture("ready")

    assert [r.levelno for r in caplog.records] == [logging.WARNING]


@pytest.mark.usefixtures("tracing")
def test_the_thread_reports_once_and_stops_when_asked(caplog: pytest.LogCaptureFixture) -> None:
    diagnostics = MemoryDiagnostics(MemoryDiagnosticsSettings(interval_seconds=3600.0))
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        diagnostics.start_snapshots()
        diagnostics.start_snapshots()
        diagnostics.stop()

    assert caplog.text.count("(ready)") == 1
    assert "(interval)" not in caplog.text
