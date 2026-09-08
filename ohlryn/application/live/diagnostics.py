"""Privacy-safe, bounded diagnostics projected from a runtime event log."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ohlryn.application.live.observation import (
    Availability,
    AvailabilityReason,
    ObservationValue,
)
from ohlryn.application.live.persistence import EVENT_LOG_FILE

_DEFAULT_LIMIT = 200
_MAX_LIMIT = 1_000


@dataclass(frozen=True, slots=True)
class DiagnosticEvent:
    event_id: str
    kind: str
    severity: str
    instrument_id: str
    occurred_at: datetime
    status: str | None
    strategy_id: str | None
    side: str | None
    order_type: str | None
    role: str | None
    logical_risk: str | None
    tag: str | None
    client_order_id: str | None
    venue_order_id: str | None
    fill_quantity: float
    fill_price: float


@dataclass(frozen=True, slots=True)
class LiveDiagnostics:
    total_events: int
    events: tuple[DiagnosticEvent, ...]
    next_cursor: str | None


class LiveDiagnosticsReader:
    """Read only the declared public fields from one append-only event log."""

    def __init__(self, runtime: Path) -> None:
        self._path = Path(runtime) / EVENT_LOG_FILE

    async def read(
        self,
        *,
        limit: int = _DEFAULT_LIMIT,
        cursor: str | None = None,
        severity: str | None = None,
    ) -> ObservationValue[LiveDiagnostics]:
        if type(limit) is not int or not 1 <= limit <= _MAX_LIMIT:
            raise ValueError(f"limit must be between 1 and {_MAX_LIMIT}")
        if severity not in (None, "info", "warning", "critical"):
            raise ValueError("severity must be info, warning, or critical")
        try:
            offset = 0 if cursor is None else int(cursor)
        except ValueError:
            raise ValueError("diagnostics cursor must be a non-negative integer") from None
        if offset < 0 or (cursor is not None and str(offset) != cursor):
            raise ValueError("diagnostics cursor must be a non-negative integer")
        try:
            value = await asyncio.to_thread(_read, self._path, limit, offset, severity)
        except FileNotFoundError:
            return ObservationValue(
                Availability.UNAVAILABLE,
                None,
                AvailabilityReason.ARTIFACT_NOT_RECORDED,
            )
        except (OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError):
            return ObservationValue(
                Availability.UNKNOWN,
                None,
                AvailabilityReason.ARTIFACT_CORRUPT,
            )
        return ObservationValue(Availability.AVAILABLE, value)


def _read(path: Path, limit: int, offset: int, severity: str | None) -> LiveDiagnostics:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if text and not text.endswith("\n"):
        lines = lines[:-1]
    events: list[DiagnosticEvent] = []
    for line in lines:
        if not line.strip():
            continue
        document = json.loads(line)
        if not isinstance(document, Mapping):
            raise ValueError("event line must be a JSON object")
        event = _event(document)
        if severity is None or event.severity == severity:
            events.append(event)
    newest = list(reversed(events))
    page = newest[offset : offset + limit]
    next_offset = offset + len(page)
    return LiveDiagnostics(
        total_events=len(events),
        events=tuple(page),
        next_cursor=str(next_offset) if next_offset < len(events) else None,
    )


def _event(document: Mapping[str, Any]) -> DiagnosticEvent:
    return DiagnosticEvent(
        event_id=_required_text(document, "event_id"),
        kind=_required_text(document, "kind"),
        severity=_required_text(document, "severity"),
        instrument_id=_required_text(document, "symbol"),
        occurred_at=_instant(document.get("occurred_at")),
        status=_optional_text(document.get("status")),
        strategy_id=_optional_text(document.get("strategy_id")),
        side=_optional_text(document.get("side")),
        order_type=_optional_text(document.get("order_type")),
        role=_optional_text(document.get("role")),
        logical_risk=_optional_text(document.get("logical_risk")),
        tag=_optional_text(document.get("tag")),
        client_order_id=_optional_text(document.get("client_order_id")),
        venue_order_id=_optional_text(document.get("order_id")),
        fill_quantity=_number(document.get("fill_quantity", 0.0)),
        fill_price=_number(document.get("fill_price", 0.0)),
    )


def _required_text(document: Mapping[str, Any], key: str) -> str:
    value = document.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"event {key} must be non-empty text")
    return value


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("optional event field must be text")
    return value


def _instant(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("event occurred_at must be text")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("event numeric field must be a number")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("event numeric field must be finite")
    return parsed


__all__ = ["DiagnosticEvent", "LiveDiagnostics", "LiveDiagnosticsReader"]
