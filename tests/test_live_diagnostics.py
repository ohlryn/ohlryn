from __future__ import annotations

import json
from pathlib import Path

import pytest

from ohlryn.application.live.diagnostics import LiveDiagnosticsReader
from ohlryn.application.live.observation import Availability, AvailabilityReason


@pytest.mark.asyncio
async def test_missing_event_log_is_explicitly_unavailable(tmp_path: Path) -> None:
    result = await LiveDiagnosticsReader(tmp_path).read()

    assert result.availability is Availability.UNAVAILABLE
    assert result.reason is AvailabilityReason.ARTIFACT_NOT_RECORDED
    assert result.value is None


@pytest.mark.asyncio
async def test_diagnostics_are_bounded_structured_and_newest_first(tmp_path: Path) -> None:
    events = [
        {
            "event_id": f"event-{number}",
            "kind": "fill_applied",
            "severity": "info",
            "client_order_id": f"client-{number}",
            "order_id": f"venue-{number}",
            "symbol": "BTC/USDT:USDT",
            "occurred_at": f"2026-08-01T00:00:0{number}+00:00",
            "status": "filled",
            "strategy_id": "momentum",
            "side": "buy",
            "order_type": "limit",
            "role": "primary",
            "logical_risk": "increase",
            "tag": "entry",
            "fill_quantity": 0.25,
            "fill_price": 60_000.0,
            "raw": {"api_key": "must-not-leak"},
        }
        for number in range(3)
    ]
    (tmp_path / "events.jsonl").write_text(
        "\n".join(json.dumps(event) for event in events) + "\n",
        encoding="utf-8",
    )

    result = await LiveDiagnosticsReader(tmp_path).read(limit=2)

    assert result.availability is Availability.AVAILABLE
    assert result.reason is None
    assert result.value is not None
    assert result.value.total_events == 3
    assert [event.event_id for event in result.value.events] == ["event-2", "event-1"]
    assert result.value.next_cursor == "2"
    assert result.value.events[0].fill_price == 60_000.0
    assert not hasattr(result.value.events[0], "raw")


@pytest.mark.asyncio
async def test_corrupt_completed_event_line_is_not_reported_as_an_empty_log(
    tmp_path: Path,
) -> None:
    (tmp_path / "events.jsonl").write_text("{not-json}\n", encoding="utf-8")

    result = await LiveDiagnosticsReader(tmp_path).read()

    assert result.availability is Availability.UNKNOWN
    assert result.reason is AvailabilityReason.ARTIFACT_CORRUPT
    assert result.value is None


@pytest.mark.asyncio
async def test_incomplete_trailing_write_does_not_hide_completed_events(tmp_path: Path) -> None:
    complete = {
        "event_id": "event-1",
        "kind": "order_accepted",
        "severity": "info",
        "client_order_id": "client-1",
        "order_id": "venue-1",
        "symbol": "BTC/USDT:USDT",
        "occurred_at": "2026-08-01T00:00:00+00:00",
        "status": "open",
    }
    (tmp_path / "events.jsonl").write_text(
        json.dumps(complete) + "\n" + '{"event_id":', encoding="utf-8"
    )

    result = await LiveDiagnosticsReader(tmp_path).read()

    assert result.availability is Availability.AVAILABLE
    assert result.value is not None
    assert result.value.total_events == 1


@pytest.mark.asyncio
async def test_diagnostics_cursor_and_level_filter_are_server_owned(tmp_path: Path) -> None:
    rows = [
        {
            "event_id": f"event-{index}",
            "kind": "recovery_required",
            "severity": severity,
            "client_order_id": None,
            "order_id": None,
            "symbol": "BTC/USDT:USDT",
            "occurred_at": f"2026-08-01T00:00:0{index}+00:00",
            "status": None,
        }
        for index, severity in enumerate(("info", "warning", "warning"))
    ]
    (tmp_path / "events.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n",
        encoding="utf-8",
    )

    first = await LiveDiagnosticsReader(tmp_path).read(limit=1, severity="warning")
    second = await LiveDiagnosticsReader(tmp_path).read(
        limit=1, severity="warning", cursor=first.value.next_cursor if first.value else None
    )

    assert first.value is not None and second.value is not None
    assert [event.event_id for event in first.value.events] == ["event-2"]
    assert first.value.next_cursor == "1"
    assert [event.event_id for event in second.value.events] == ["event-1"]
    assert second.value.next_cursor is None
