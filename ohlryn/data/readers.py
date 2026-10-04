"""Point-in-time candle reader contracts."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Protocol

import numpy as np

from ohlryn._validation import require_utc_datetime
from ohlryn.data.candles import CandleFrame


class CandleReader(Protocol):
    """Read validated candles without exposing source or cache lifecycle."""

    def read_candles(
        self,
        instrument_id: str,
        timeframe: timedelta,
        *,
        as_of: datetime,
        limit: int | None = None,
    ) -> CandleFrame | None: ...


class InMemoryCandleReader:
    """Deterministic reader useful for bounded runs and contract tests."""

    def __init__(self, frames: Iterable[CandleFrame] = ()) -> None:
        # Reads slice these frames without revalidating them, so only frames
        # that carried their own validation may be stored.
        self._frames: dict[tuple[str, timedelta], CandleFrame] = {}
        for frame in frames:
            if not isinstance(frame, CandleFrame):
                raise ValueError("candle reader frames must be CandleFrame instances")
            self._frames[(frame.instrument_id, frame.timeframe)] = frame

    def read_candles(
        self,
        instrument_id: str,
        timeframe: timedelta,
        *,
        as_of: datetime,
        limit: int | None = None,
    ) -> CandleFrame | None:
        cutoff = require_utc_datetime(as_of, "candle read as_of")
        if limit is not None and (type(limit) is not int or limit <= 0):
            raise ValueError("candle read limit must be a positive integer")
        frame = self._frames.get((instrument_id, timeframe))
        if frame is None:
            return None
        # Candle open times ascend strictly, so the readable candles are the
        # prefix whose interval ends at or before the cutoff.
        try:
            latest_open = cutoff - frame.timeframe
        except (OverflowError, ValueError):
            # A cutoff so early that subtracting the timeframe underflows
            # leaves no candle whose interval has ended.
            return None
        stop = int(
            np.searchsorted(
                frame.open_time,
                np.datetime64(latest_open.replace(tzinfo=None), "us"),
                side="right",
            )
        )
        start = 0 if limit is None else max(0, stop - limit)
        if stop <= start:
            return None
        return frame._slice(start, stop)


__all__ = ["CandleReader", "InMemoryCandleReader"]
