"""Transport-neutral candle query use case."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from ohlryn._validation import require_utc_datetime
from ohlryn.data import CandleFrame, CandleReader


@dataclass(frozen=True, slots=True)
class CandleQuery:
    instrument_id: str
    timeframe: timedelta
    as_of: datetime
    limit: int | None = None

    def __post_init__(self) -> None:
        if type(self.instrument_id) is not str or not self.instrument_id.strip():
            raise ValueError("candle query instrument_id must be a non-empty string")
        if not isinstance(self.timeframe, timedelta) or self.timeframe <= timedelta(0):
            raise ValueError("candle query timeframe must be a positive timedelta")
        object.__setattr__(
            self,
            "as_of",
            require_utc_datetime(self.as_of, "candle query as_of"),
        )
        if self.limit is not None and (
            type(self.limit) is not int or self.limit <= 0
        ):
            raise ValueError("candle query limit must be a positive integer")


@dataclass(frozen=True, slots=True)
class CandleQueryResult:
    candles: CandleFrame | None


class CandleQueryService:
    """Serve a candle query without choosing an HTTP or WebSocket DTO."""

    def __init__(self, reader: CandleReader) -> None:
        self._reader = reader

    def execute(self, query: CandleQuery) -> CandleQueryResult:
        if type(query) is not CandleQuery:
            raise TypeError("candle query service requires exact CandleQuery")
        return CandleQueryResult(
            self._reader.read_candles(
                query.instrument_id,
                query.timeframe,
                as_of=query.as_of,
                limit=query.limit,
            )
        )


__all__ = ["CandleQuery", "CandleQueryResult", "CandleQueryService"]
