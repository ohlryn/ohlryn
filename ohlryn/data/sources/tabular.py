"""Tabular storage adapter into the canonical CandleFrame contract."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pandas as pd

from ohlryn._validation import SpecValidationError
from ohlryn.data.candles import Candle, CandleFrame, candle_columns_fingerprint
from ohlryn.data.series import MarketSeriesFrame

_OHLCV = ("open", "high", "low", "close", "volume")
_TABULAR_READERS = {
    "feather": pd.read_feather,
    "parquet": pd.read_parquet,
}


@dataclass(frozen=True, slots=True)
class DataFrameCandleSource:
    """Normalize one explicit pandas table without guessing its time column."""

    instrument_id: str
    timeframe: timedelta
    frame: pd.DataFrame
    open_time_column: str = "date"

    def fingerprint(self) -> str:
        """The fingerprint `load_candles().fingerprint()` gives, without building a candle each.

        The table is normalized exactly as `load_candles` normalizes it -- UTC open
        times, a stable sort, unique instants -- and held to the same candle contract,
        column by column.
        """

        values = self._normalized()
        open_times = values[self.open_time_column].dt.tz_convert(None).to_numpy()
        return candle_columns_fingerprint(
            self.instrument_id,
            self.timeframe,
            open_times,
            {name: values[name].to_numpy() for name in _OHLCV},
        )

    def load_candles(self, *, last: int | None = None) -> CandleFrame:
        """The table as a candle frame, or only its newest ``last`` rows.

        The whole table is normalized either way -- UTC open times, a stable
        sort, unique instants -- so ``last`` picks the same rows a slice of the
        full frame would. Only the rows kept become candles and are held to the
        candle contract; a caller that asks for the tail is not told about a
        malformed row before it.
        """

        values = self._normalized()
        if last is not None:
            values = values.iloc[-last:]
        candles = tuple(
            Candle(
                open_time=pd.Timestamp(open_time).to_pydatetime(),
                open=open_value,
                high=high,
                low=low,
                close=close,
                volume=volume,
            )
            for open_time, open_value, high, low, close, volume in values.itertuples(
                index=False,
                name=None,
            )
        )
        return CandleFrame(self.instrument_id, self.timeframe, candles)

    def _normalized(self) -> pd.DataFrame:
        if not isinstance(self.frame, pd.DataFrame):
            raise ValueError("tabular candle source requires a pandas DataFrame")
        required = (self.open_time_column, *_OHLCV)
        missing = [name for name in required if name not in self.frame.columns]
        if missing:
            raise ValueError(f"tabular candle source requires column: {missing[0]}")
        values = self.frame.loc[:, required].copy(deep=True)
        try:
            timestamps = pd.to_datetime(values[self.open_time_column])
        except (TypeError, ValueError) as exc:
            raise ValueError("tabular candle timestamps must be timezone-aware UTC") from exc
        if timestamps.dt.tz is None:
            raise ValueError("tabular candle timestamps must be timezone-aware UTC")
        timestamps = timestamps.dt.tz_convert("UTC")
        values[self.open_time_column] = timestamps
        values = values.sort_values(self.open_time_column, kind="stable")
        if values[self.open_time_column].duplicated().any():
            raise ValueError("tabular candle timestamps must be unique")
        return values


def load_local_tabular_candle_frame(
    path: Path,
    *,
    storage_format: str,
    instrument_id: str,
    timeframe: timedelta,
    last: int | None = None,
) -> CandleFrame:
    """Load one explicit local tabular candle file into the canonical frame.

    A tabular file stores rows only, so unlike the self-describing v1 JSON
    document its instrument and timeframe are supplied by the caller that
    declared the file. ``last`` keeps only the newest rows, as
    `DataFrameCandleSource.load_candles` does.
    """

    frame = _read_local_tabular_file(path, storage_format=storage_format)
    try:
        return DataFrameCandleSource(instrument_id, timeframe, frame).load_candles(last=last)
    except SpecValidationError:
        # Frame-level rejections already carry the canonical message; only the
        # adapter's own plain ValueErrors need lifting.
        raise
    except ValueError as exc:
        raise SpecValidationError(str(exc)) from exc


def load_local_tabular_market_series(
    path: Path,
    *,
    storage_format: str,
    instrument_id: str,
    kind: str,
    timeframe: timedelta,
) -> MarketSeriesFrame:
    """Load one explicit local tabular market-series file.

    Like its candle sibling, a tabular file stores rows only, so the instrument,
    series kind, and timeframe are the caller's declaration rather than the
    file's.
    """

    frame = _read_local_tabular_file(path, storage_format=storage_format)
    try:
        return MarketSeriesFrame(instrument_id, kind, timeframe, frame)
    except SpecValidationError as exc:
        raise SpecValidationError(f"cannot read {kind} series {path}: {exc}") from exc


def _read_local_tabular_file(path: Path, *, storage_format: str) -> pd.DataFrame:
    reader = _TABULAR_READERS.get(storage_format)
    if reader is None:
        raise SpecValidationError(f"unsupported local candle storage format: {storage_format}")
    # A parquet reader accepts a partitioned directory; this source stays one
    # explicit file, like its JSON sibling.
    if not path.is_file():
        raise SpecValidationError(f"cannot read explicit data_path {path}: not a regular file")
    try:
        return reader(path)
    except (OSError, ValueError, ImportError) as exc:
        raise SpecValidationError(f"cannot read explicit data_path {path}: {exc}") from exc


__all__ = [
    "DataFrameCandleSource",
    "load_local_tabular_candle_frame",
    "load_local_tabular_market_series",
]
