"""Point-in-time candle reader contracts."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Protocol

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
        self._frames = {
            (frame.instrument_id, frame.timeframe): frame
            for frame in frames
        }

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
        candles = tuple(
            candle
            for candle in frame.candles
            if candle.open_time + frame.timeframe <= cutoff
        )
        if limit is not None:
            candles = candles[-limit:]
        if not candles:
            return None
        return CandleFrame(frame.instrument_id, frame.timeframe, candles)


__all__ = ["CandleReader", "InMemoryCandleReader"]
