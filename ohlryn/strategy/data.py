"""Strategy-scoped composition over shared market-data readers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

import pandas as pd

from ohlryn._validation import require_utc_datetime
from ohlryn.data.frames import (
    empty_strategy_frame,
    to_strategy_frame,
    validate_strategy_frame,
)
from ohlryn.data.readers import CandleReader
from ohlryn.data.timeframes import parse_timeframe


class StrategyDataView:
    """Raw candle reads plus isolated strategy-owned analyzed state."""

    def __init__(
        self,
        reader: CandleReader,
        *,
        clock: Callable[[], datetime],
    ) -> None:
        self._reader = reader
        self._clock = clock
        self._analyzed: dict[tuple[str, str], pd.DataFrame] = {}
        self._pending_raw: dict[tuple[str, str], pd.DataFrame] = {}

    def load_ohlcv_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        duration = parse_timeframe(timeframe)
        candles = self._reader.read_candles(
            pair,
            duration,
            as_of=require_utc_datetime(
                self._clock(),
                "strategy data clock",
            ),
        )
        result = (
            empty_strategy_frame()
            if candles is None
            else to_strategy_frame(candles)
        )
        self._pending_raw[(pair, timeframe)] = result.copy(deep=True)
        return result

    def publish_analyzed(self, pair: str, timeframe: str, frame: pd.DataFrame) -> None:
        parse_timeframe(timeframe)
        validated = validate_strategy_frame(frame)
        key = (pair, timeframe)
        raw = self._pending_raw.get(key)
        if raw is None:
            self.load_ohlcv_data(pair, timeframe)
            raw = self._pending_raw[key]
        canonical = ("date", "open", "high", "low", "close", "volume")
        if len(validated) != len(raw) or not validated.index.equals(raw.index):
            raise ValueError("analyzed strategy view must preserve the raw candle rows")
        for name in canonical:
            if not validated[name].equals(raw[name]):
                raise ValueError(
                    f"analyzed strategy view must preserve raw candle field {name}"
                )
        self._analyzed[key] = validated

    def get_analyzed_dataframe(
        self,
        pair: str,
        timeframe: str,
        current_time: datetime | None = None,
    ) -> pd.DataFrame:
        duration = parse_timeframe(timeframe)
        frame = self._analyzed.get((pair, timeframe))
        if frame is None:
            return empty_strategy_frame()
        cutoff = require_utc_datetime(
            self._clock() if current_time is None else current_time,
            "strategy data current_time",
        )
        result = frame.loc[frame["date"] + duration <= pd.Timestamp(cutoff)]
        return result.copy(deep=True)

    def get_latest_bar(
        self,
        pair: str,
        timeframe: str,
        current_time: datetime,
    ) -> Mapping[str, Any] | None:
        frame = self.get_analyzed_dataframe(pair, timeframe, current_time)
        return None if frame.empty else frame.iloc[-1].to_dict()


__all__ = ["StrategyDataView"]
