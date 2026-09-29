"""Research schedules retain the provenance and incremental semantics in Vector."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from ohlryn.wfa.research_schedule import (
    check_schedule,
    detect_update_mode,
    results_to_schedule,
    write_schedule_json,
)


def _window(number: int, start: str, end: str, value: float) -> dict:
    return {
        "window": number,
        "test": f"{start}~{end}",
        "best_params": {"threshold": value},
    }


def test_no_alive_gap_and_tail_keep_the_last_selected_parameters() -> None:
    windows = [
        _window(1, "2026-01-11", "2026-01-21", 0.5),
        _window(3, "2026-01-31", "2026-02-04", 1.5),
    ]

    schedule = results_to_schedule(
        windows,
        data_start="2026-01-01",
        test_days=10,
        derived_params={"enable": {"source": "threshold", "condition": "lt", "value": 1.0}},
        coverage_end=datetime(2026, 2, 20, tzinfo=UTC),
    )

    assert [entry["source"] for entry in schedule] == [
        "prefix",
        "wfa",
        "bridge",
        "wfa",
        "carry_forward",
    ]
    assert schedule[0]["params"] == {}
    assert schedule[2]["params"] == {"threshold": 0.5, "enable": True}
    assert schedule[2]["start"] == "2026-01-21T00:00:00+00:00"
    assert schedule[2]["end"] == "2026-01-31T00:00:00+00:00"
    assert schedule[-1]["end"] == "2026-02-20T00:00:00+00:00"


def test_tail_carry_forward_does_not_hide_schedule_expiry(tmp_path: Path) -> None:
    path = tmp_path / "example.schedule.json"
    schedule = results_to_schedule(
        [_window(1, "2026-01-11", "2026-01-21", 0.5)],
        data_start="2026-01-01",
        test_days=10,
        coverage_end=datetime(2026, 3, 1, tzinfo=UTC),
    )
    write_schedule_json(schedule, path)
    assert json.loads(path.read_text()) == schedule
    assert (
        check_schedule(path, expected_n_entries=2, now=datetime(2026, 2, 1, tzinfo=UTC))
        == "expired"
    )


def test_incremental_mode_reuses_results_when_schedule_expired(tmp_path: Path) -> None:
    results = tmp_path / "results.json"
    schedule = tmp_path / "example.schedule.json"
    windows = [_window(1, "2026-01-11", "2026-01-21", 0.5)]
    results.write_text(json.dumps({"config_hash": "abc", "windows": windows}))
    write_schedule_json(
        results_to_schedule(windows, data_start="2026-01-01", test_days=10), schedule
    )

    assert (
        detect_update_mode(
            results,
            schedule,
            config_hash="abc",
            expected_n_entries=2,
            now=datetime(2026, 2, 1, tzinfo=UTC),
            force=False,
        )
        == "incremental"
    )
    assert (
        detect_update_mode(
            results,
            schedule,
            config_hash="changed",
            expected_n_entries=2,
            now=datetime(2026, 2, 1, tzinfo=UTC),
            force=False,
        )
        == "full"
    )
