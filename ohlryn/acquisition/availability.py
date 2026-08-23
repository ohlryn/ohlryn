"""Venue-neutral evidence for when an instrument became acquirable."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ohlryn.acquisition.errors import AcquisitionError


@dataclass(frozen=True, slots=True)
class AvailabilityBoundary:
    """A source-published lower bound for an instrument's market data.

    ``available_from`` is not inferred from the first candle returned. The
    ``evidence`` label names the public source field that stated the bound so a
    result can remain auditable without exposing a venue-specific payload to
    the common acquisition pipeline.
    """

    available_from: datetime
    evidence: str

    def __post_init__(self) -> None:
        moment = self.available_from
        normalized = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
        if not self.evidence:
            raise AcquisitionError("availability evidence must name its public source")
        object.__setattr__(self, "available_from", normalized)

    @classmethod
    def from_milliseconds(cls, value: Any, *, evidence: str) -> AvailabilityBoundary:
        """Read an exchange-published Unix millisecond timestamp strictly."""

        if isinstance(value, bool):
            raise AcquisitionError(f"{evidence} is not a Unix millisecond timestamp")
        try:
            milliseconds = int(value)
        except (TypeError, ValueError) as exc:
            raise AcquisitionError(f"{evidence} is not a Unix millisecond timestamp") from exc
        if milliseconds <= 0 or str(milliseconds) != str(value):
            raise AcquisitionError(f"{evidence} is not a positive whole millisecond timestamp")
        try:
            available_from = datetime.fromtimestamp(milliseconds / 1000, tz=UTC)
        except (OverflowError, OSError, ValueError) as exc:
            raise AcquisitionError(f"{evidence} is outside the supported timestamp range") from exc
        return cls(available_from=available_from, evidence=evidence)

    def clamp(self, requested_start: datetime) -> datetime:
        """Return the first instant a source request can truthfully ask for."""

        normalized = (
            requested_start.replace(tzinfo=UTC)
            if requested_start.tzinfo is None
            else requested_start.astimezone(UTC)
        )
        return max(normalized, self.available_from)


__all__ = ["AvailabilityBoundary"]
