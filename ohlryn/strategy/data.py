"""Strategy-scoped composition over shared market-data readers."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import pandas as pd

from ohlryn._validation import require_utc_datetime
from ohlryn.data.frames import (
    STRATEGY_CANDLE_COLUMNS,
    empty_strategy_frame,
    to_strategy_frame,
    validate_strategy_frame,
)
from ohlryn.data.readers import CandleReader
from ohlryn.data.timeframes import parse_timeframe


@dataclass(frozen=True, slots=True)
class _AnalyzedSnapshot:
    frame: pd.DataFrame
    duration: timedelta
    column_names: tuple[str, ...]
    column_arrays: tuple[Any, ...]

    @classmethod
    def from_frame(
        cls,
        frame: pd.DataFrame,
        duration: timedelta,
    ) -> _AnalyzedSnapshot:
        names = tuple(frame.columns)
        return cls(
            frame=frame,
            duration=duration,
            column_names=names,
            column_arrays=tuple(frame[name].array for name in names),
        )


class _AnalyzedRow(Mapping[str, Any]):
    """Self-contained immutable mapping snapshot of one analyzed row."""

    __slots__ = ("_values",)

    def __init__(self, snapshot: _AnalyzedSnapshot, position: int) -> None:
        self._values = dict(
            zip(
                snapshot.column_names,
                (column[position] for column in snapshot.column_arrays),
                strict=True,
            )
        )

    def __getitem__(self, key: str) -> Any:
        return self._values[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)


def _complete_prefix_stop(
    index: pd.DatetimeIndex,
    latest_complete_open: pd.Timestamp,
) -> int:
    if index.empty:
        return 0
    try:
        index_cutoff = latest_complete_open.as_unit(index.unit, round_ok=True)
    except pd.errors.OutOfBoundsDatetime:
        return 0 if latest_complete_open < index[0] else len(index)
    return int(index.searchsorted(index_cutoff, side="right"))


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
        self._analyzed: dict[tuple[str, str], _AnalyzedSnapshot] = {}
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

    def publish_raw(
        self,
        pair: str,
        timeframe: str,
        frame: pd.DataFrame,
    ) -> pd.DataFrame:
        """Publish an already canonical raw strategy frame without candle objectification."""

        duration = parse_timeframe(timeframe)
        validated = validate_strategy_frame(frame)
        if len(validated.index):
            try:
                validated.index[-1].to_pydatetime(warn=False) + duration
            except (OverflowError, ValueError) as exc:
                raise ValueError(
                    "raw strategy frame interval endpoint must be representable"
                ) from exc
        if len(validated.index) > 1:
            intervals = validated.index[1:] - validated.index[:-1]
            if (intervals < pd.Timedelta(duration)).any():
                raise ValueError("raw strategy frame intervals must not overlap")
        cutoff = pd.Timestamp(
            require_utc_datetime(
                self._clock(),
                "strategy data clock",
            )
        )
        latest_complete_open = cutoff - pd.Timedelta(duration)
        stop = _complete_prefix_stop(validated.index, latest_complete_open)
        canonical = (
            validated.iloc[:stop]
            .loc[:, STRATEGY_CANDLE_COLUMNS]
            .copy(deep=False)
            if stop
            else empty_strategy_frame()
        )
        self._pending_raw[(pair, timeframe)] = canonical
        return canonical.copy(deep=False)

    def publish_analyzed(self, pair: str, timeframe: str, frame: pd.DataFrame) -> None:
        duration = parse_timeframe(timeframe)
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
        self._analyzed[key] = _AnalyzedSnapshot.from_frame(validated, duration)

    def get_analyzed_dataframe(
        self,
        pair: str,
        timeframe: str,
        current_time: datetime | None = None,
    ) -> pd.DataFrame:
        visible = self._visible_analyzed(pair, timeframe, current_time)
        if visible is None:
            return empty_strategy_frame()
        snapshot, stop = visible
        return snapshot.frame.iloc[:stop]

    def _visible_analyzed(
        self,
        pair: str,
        timeframe: str,
        current_time: datetime | None,
    ) -> tuple[_AnalyzedSnapshot, int] | None:
        if type(timeframe) is not str:
            parse_timeframe(timeframe)
        analyzed = self._analyzed.get((pair, timeframe))
        if analyzed is None:
            parse_timeframe(timeframe)
        cutoff = require_utc_datetime(
            self._clock() if current_time is None else current_time,
            "strategy data current_time",
        )
        if analyzed is None:
            return None
        visible_through = pd.Timestamp(cutoff) - analyzed.duration
        stop = _complete_prefix_stop(analyzed.frame.index, visible_through)
        return analyzed, stop

    def get_latest_bar(
        self,
        pair: str,
        timeframe: str,
        current_time: datetime,
    ) -> Mapping[str, Any] | None:
        visible = self._visible_analyzed(pair, timeframe, current_time)
        if visible is None:
            return None
        snapshot, stop = visible
        return None if stop == 0 else _AnalyzedRow(snapshot, stop - 1)


__all__ = ["StrategyDataView"]
