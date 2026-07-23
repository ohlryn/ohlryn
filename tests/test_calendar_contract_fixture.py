"""Machine-readable calendar migration contract."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

from ohlryn.backtest.candle_adapter import filter_calendar_overlaps
from ohlryn.calendar import get_calendar, is_order_eligible, next_open

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "trading-calendar-v1.json").read_text(encoding="utf-8")
)


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def test_fixture_locks_profile_identity_and_runtime_behavior() -> None:
    assert FIXTURE["schema_version"] == 1

    for expected in FIXTURE["profiles"]:
        calendar = get_calendar(expected["id"])
        assert calendar.id.value == expected["id"]
        assert calendar.kind.value == expected["kind"]
        assert calendar.version == expected["version"]
        assert calendar.timezone.key == expected["timezone"]

    for case in FIXTURE["eligibility"]:
        assert (
            is_order_eligible(
                get_calendar(case["calendar_id"]),
                _instant(case["at"]),
            )
            is case["eligible"]
        )

    for case in FIXTURE["next_open"]:
        assert next_open(
            get_calendar(case["calendar_id"]),
            _instant(case["at"]),
        ) == _instant(case["expected"])

    for case in FIXTURE["overlap"]:
        frame = pd.DataFrame({"open_time": pd.to_datetime([case["open_time"]], utc=True)})
        result = filter_calendar_overlaps(
            frame,
            get_calendar(case["calendar_id"]),
            timedelta(microseconds=case["timeframe_microseconds"]),
        )
        assert (not result.empty) is case["kept"]
