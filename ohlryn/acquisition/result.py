"""What an acquisition run produced, including what it failed to produce."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pandas as pd

from ohlryn.acquisition.availability import AvailabilityBoundary


@dataclass(frozen=True, slots=True)
class UnavailableSegment:
    """A requested source range that could not be retrieved or attested."""

    name: str
    reason: str
    #: The source stated the instrument itself does not exist (for example
    #: Binance's ``-1121 Invalid symbol``), so no retry or later run can fill
    #: this. A transient failure never sets it.
    unlisted: bool = False


@dataclass(frozen=True, slots=True)
class CandleAcquisitionResult:
    """The stored series, and the truth about how complete it is.

    ``unavailable_segments`` and ``remaining_gaps`` exist because "we did not
    get these candles" and "the exchange published no candles here" are
    different facts, and a downloader that returns only a frame forces the
    caller to confuse them. A quiet market and an exhausted retry budget
    produce the same rows; only this record tells them apart.

    ``leading_shortfall`` preserves the source-available prefix before the
    first candle the source actually provided. It is warning evidence rather
    than an interior gap, so callers can report it without reclassifying tuple
    positions. ``availability`` is present only when a public source field
    stated the instrument's lower bound. It is never inferred from ``frame``.

    ``source_answered_gaps`` is true only when every entry of ``remaining_gaps``
    is a span the source was individually asked for in this run and answered
    with no candles: a hole at the source that no later run can fill. A span
    never requested (past a request cap), a failed or rejected response, or a
    leading shortfall that may be a retention floor leaves it false.
    """

    path: Path
    frame: pd.DataFrame
    written: bool
    unavailable_segments: tuple[UnavailableSegment, ...] = ()
    remaining_gaps: tuple[tuple[datetime, datetime], ...] = ()
    availability: AvailabilityBoundary | None = None
    leading_shortfall: tuple[datetime, datetime] | None = None
    source_answered_gaps: bool = False

    @property
    def candle_count(self) -> int:
        return len(self.frame)

    @property
    def complete(self) -> bool:
        """Whether every requested source answered and no interior gap is left."""

        return not self.frame.empty and not self.unavailable_segments and not self.remaining_gaps


@dataclass(frozen=True, slots=True)
class SeriesAcquisitionResult:
    """A stored non-price series and the evidence about its completeness.

    An empty ``frame`` is still a successful observation when the source
    answered and published no settlements or interval observations. The
    corresponding empty file is deliberately written so a reader can tell
    that answer from a series nobody acquired at all.

    ``availability`` carries the same source boundary used to clamp requests;
    funding remains an event series and gains no inferred cadence from it.
    """

    path: Path
    frame: pd.DataFrame
    written: bool
    unavailable_segments: tuple[UnavailableSegment, ...] = ()
    remaining_gaps: tuple[tuple[datetime, datetime], ...] = ()
    availability: AvailabilityBoundary | None = None

    @property
    def row_count(self) -> int:
        return len(self.frame)

    @property
    def complete(self) -> bool:
        return not self.unavailable_segments and not self.remaining_gaps


__all__ = ["CandleAcquisitionResult", "SeriesAcquisitionResult", "UnavailableSegment"]
