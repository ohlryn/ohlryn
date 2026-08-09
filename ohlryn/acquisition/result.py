"""What an acquisition run produced, including what it failed to produce."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pandas as pd


@dataclass(frozen=True, slots=True)
class UnavailableSegment:
    """A source file that was reachable in principle and was not retrieved."""

    name: str
    reason: str


@dataclass(frozen=True, slots=True)
class CandleAcquisitionResult:
    """The stored series, and the truth about how complete it is.

    ``unavailable_segments`` and ``remaining_gaps`` exist because "we did not
    get these candles" and "the exchange published no candles here" are
    different facts, and a downloader that returns only a frame forces the
    caller to confuse them. A quiet market and an exhausted retry budget
    produce the same rows; only this record tells them apart.
    """

    path: Path
    frame: pd.DataFrame
    written: bool
    unavailable_segments: tuple[UnavailableSegment, ...] = ()
    remaining_gaps: tuple[tuple[datetime, datetime], ...] = ()

    @property
    def candle_count(self) -> int:
        return len(self.frame)

    @property
    def complete(self) -> bool:
        """Whether every requested source answered and no interior gap is left."""

        return not self.unavailable_segments and not self.remaining_gaps


__all__ = ["CandleAcquisitionResult", "UnavailableSegment"]
