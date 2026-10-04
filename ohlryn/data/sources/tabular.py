"""Tabular storage adapter into the canonical CandleFrame contract."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.ipc

from ohlryn._validation import SpecValidationError
from ohlryn.calendar import TradingCalendar
from ohlryn.data.candles import CandleFrame, candle_columns_fingerprint
from ohlryn.data.pipeline import filter_calendar_overlaps
from ohlryn.data.series import MarketSeriesFrame

logger = logging.getLogger(__name__)

_OHLCV = ("open", "high", "low", "close", "volume")
_TABULAR_READERS = {
    "feather": pd.read_feather,
    "parquet": pd.read_parquet,
}


class NoCandlesOpen(SpecValidationError):
    """A calendar left a table with no bar to load.

    A candle frame holds at least one candle, so a table whose every bar falls
    outside the calendar cannot be answered with an empty one. It is its own
    error so a caller that can do without the table -- a head-start store --
    can tell it from a table that is malformed.
    """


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

    def load_candles(
        self,
        *,
        last: int | None = None,
        calendar: TradingCalendar | None = None,
    ) -> CandleFrame:
        """The table as a candle frame, or only its newest ``last`` rows.

        The whole table is normalized either way -- UTC open times, a stable
        sort, unique instants -- so ``last`` picks the same rows a slice of the
        full frame would. Only the rows kept become candles and are held to the
        candle contract; a caller that asks for the tail is not told about a
        malformed row before it.

        ``calendar`` drops the bars no open instant overlaps, before ``last``
        counts. A table that holds every interval around the clock would
        otherwise spend part of its newest ``last`` rows on bars the backtest
        never sees, and hand back fewer than it was asked for.
        """

        values = self._normalized()
        if calendar is not None:
            values = filter_calendar_overlaps(
                values, calendar, self.timeframe, open_time_column=self.open_time_column
            )
            if values.empty:
                raise NoCandlesOpen("no candle in the table overlaps an open instant")
        if last is not None:
            values = values.iloc[-last:]
        return self._candles(values)

    def _candles(self, values: pd.DataFrame) -> CandleFrame:
        """The already normalized rows as a candle frame, held to the candle contract."""

        # Open times finer than a microsecond are cut to the microsecond they
        # fall in, as a datetime would hold them.
        open_times = values[self.open_time_column].dt.tz_convert(None).to_numpy()
        open_times = open_times.astype("datetime64[us]")
        if all(_is_number_column(values[name]) for name in _OHLCV):
            return CandleFrame.from_columns(
                self.instrument_id,
                self.timeframe,
                open_times,
                {name: values[name].to_numpy() for name in _OHLCV},
            )
        # A column of anything else holds values one at a time -- objects,
        # nullable numbers -- and is read a row at a time, refused where a row is.
        rows = [
            dict(zip(_OHLCV, row, strict=True))
            for row in values.loc[:, list(_OHLCV)].itertuples(index=False, name=None)
        ]
        for row, open_time in zip(rows, open_times.tolist(), strict=True):
            row["open_time"] = open_time.replace(tzinfo=UTC)
        return CandleFrame(self.instrument_id, self.timeframe, rows)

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
        return self._ordered(values)

    def _ordered(self, values: pd.DataFrame) -> pd.DataFrame:
        values = values.sort_values(self.open_time_column, kind="stable")
        if values[self.open_time_column].duplicated().any():
            raise ValueError("tabular candle timestamps must be unique")
        return values


def _is_number_column(column: pd.Series) -> bool:
    """Whether a column holds plain machine numbers, which a row reads as ints or floats."""

    dtype = column.dtype
    return isinstance(dtype, np.dtype) and (
        dtype.kind in "iu" or (dtype.kind == "f" and dtype.itemsize <= 8)
    )


def load_local_tabular_candle_frame(
    path: Path,
    *,
    storage_format: str,
    instrument_id: str,
    timeframe: timedelta,
    last: int | None = None,
    calendar: TradingCalendar | None = None,
) -> CandleFrame:
    """Load one explicit local tabular candle file into the canonical frame.

    A tabular file stores rows only, so unlike the self-describing v1 JSON
    document its instrument and timeframe are supplied by the caller that
    declared the file. ``last`` keeps only the newest rows, as
    `DataFrameCandleSource.load_candles` does, after ``calendar`` has dropped
    the bars it never opens for.
    """

    frame = _read_local_tabular_file(path, storage_format=storage_format)
    try:
        return DataFrameCandleSource(instrument_id, timeframe, frame).load_candles(
            last=last, calendar=calendar
        )
    except SpecValidationError:
        # Frame-level rejections already carry the canonical message; only the
        # adapter's own plain ValueErrors need lifting.
        raise
    except ValueError as exc:
        raise SpecValidationError(str(exc)) from exc


class _Unbatchable(Exception):
    """A feather file the batch reader cannot answer exactly; read it whole instead."""


class _FeatherBatches:
    """One feather file read a record batch at a time, memory mapped.

    A feather file is an Arrow IPC file: a list of record batches, each
    compressed on its own. Reading one decompresses only that batch, so a reader
    that wants the end of a file never holds the rest of it. The batch count and
    the per-batch reads are the seam a test observes to see which batches a call
    opened.
    """

    def __init__(self, path: Path, *, open_time_column: str) -> None:
        self._source = pa.memory_map(str(path), "r")
        try:
            self._reader = pa.ipc.open_file(self._source)
            index = self._reader.schema.get_field_index(open_time_column)
            if index < 0:
                raise _Unbatchable(open_time_column)
            # Bounds need only the open times, a fraction of what a batch holds.
            self._time_reader = pa.ipc.open_file(
                self._source, options=pa.ipc.IpcReadOptions(included_fields=[index])
            )
        except BaseException:
            self._source.close()
            raise

    def __enter__(self) -> _FeatherBatches:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._source.close()

    @property
    def num_batches(self) -> int:
        count: int = self._reader.num_record_batches
        return count

    def read(self, index: int) -> pd.DataFrame:
        frame: pd.DataFrame = self._reader.get_batch(index).to_pandas()
        return frame

    def open_time_bounds(self, index: int) -> tuple[np.datetime64, np.datetime64]:
        """The earliest and latest open time of one batch, to the microsecond."""

        column = self._time_reader.get_batch(index).column(0).to_pandas()
        try:
            timestamps = pd.to_datetime(column)
            if timestamps.dt.tz is None or timestamps.isna().any() or timestamps.empty:
                raise _Unbatchable("open times")
        except (TypeError, ValueError) as exc:
            raise _Unbatchable("open times") from exc
        values = timestamps.dt.tz_convert(None).to_numpy().astype("datetime64[us]")
        return values.min(), values.max()


def release_arrow_memory() -> None:
    """Hand the Arrow pool's free memory back to the operating system.

    Reading a compressed file decompresses into Arrow's pool, and the pool keeps
    what it freed for the next read -- which a process that reads a few files at
    start-up never makes. Failing to hand it back costs memory, not correctness.
    """

    try:
        pa.default_memory_pool().release_unused()
    except Exception:  # noqa: BLE001 - a pool that cannot release is only a larger process
        logger.debug("arrow memory pool release_unused failed", exc_info=True)


def _check_regular_file(path: Path) -> None:
    if not path.is_file():
        raise SpecValidationError(f"cannot read explicit data_path {path}: not a regular file")


def load_local_feather_candle_tail(
    path: Path,
    *,
    instrument_id: str,
    timeframe: timedelta,
    last: int,
    calendar: TradingCalendar | None = None,
) -> CandleFrame:
    """The newest ``last`` candles of a feather file, reading only the batches they need.

    Gives what `load_local_tabular_candle_frame` gives for the same arguments,
    but opens record batches from the end of the file and stops once ``last``
    bars the ``calendar`` opens for are in hand, so the older batches are never
    decompressed. Each batch read is normalized and calendar-filtered on its
    own, and the pieces are ordered together.

    The older batches are not read, so a disorder or a duplicate wholly inside
    them is not reported. What is checked is that they are older: when the
    newest bars were not all that was in the file, every unread batch must end
    strictly before the bars kept, judged from its open-time column alone. A
    file that fails that check, one that is not an Arrow IPC file, and one whose
    open times the batch reader cannot read, are read whole instead, as before.
    """

    if last <= 0:
        raise ValueError("tail length must be positive")
    _check_regular_file(path)
    try:
        try:
            with _FeatherBatches(path, open_time_column="date") as batches:
                frame = _tail_of_batches(
                    batches,
                    instrument_id=instrument_id,
                    timeframe=timeframe,
                    last=last,
                    calendar=calendar,
                )
        except (pa.ArrowInvalid, _Unbatchable):
            frame = None
        except (OSError, pa.ArrowException) as exc:
            raise SpecValidationError(f"cannot read explicit data_path {path}: {exc}") from exc
    finally:
        release_arrow_memory()
    if frame is not None:
        return frame
    return load_local_tabular_candle_frame(
        path,
        storage_format="feather",
        instrument_id=instrument_id,
        timeframe=timeframe,
        last=last,
        calendar=calendar,
    )


def _tail_of_batches(
    batches: _FeatherBatches,
    *,
    instrument_id: str,
    timeframe: timedelta,
    last: int,
    calendar: TradingCalendar | None,
) -> CandleFrame | None:
    column = "date"
    try:
        pieces: list[pd.DataFrame] = []
        kept = 0
        first_read = batches.num_batches
        for index in range(batches.num_batches - 1, -1, -1):
            piece = DataFrameCandleSource(
                instrument_id, timeframe, batches.read(index)
            )._normalized()
            if calendar is not None:
                piece = filter_calendar_overlaps(
                    piece, calendar, timeframe, open_time_column=column
                )
            pieces.append(piece)
            kept += len(piece)
            first_read = index
            if kept >= last:
                break
        source = DataFrameCandleSource(instrument_id, timeframe, pd.DataFrame())
        values = source._ordered(pd.concat(pieces[::-1])) if len(pieces) > 1 else pieces[0]
        if calendar is not None and values.empty:
            raise NoCandlesOpen("no candle in the table overlaps an open instant")
        values = values.iloc[-last:]
        if first_read > 0:
            # What was not read must all be older than what was kept. Only the
            # open-time column of each unread batch is decoded to know.
            older_end = max(batches.open_time_bounds(index)[1] for index in range(first_read))
            kept_start = values[column].iloc[0].tz_convert(None).to_datetime64()
            if not older_end < kept_start.astype("datetime64[us]"):
                return None
        return source._candles(values)
    except (SpecValidationError, pa.ArrowInvalid, _Unbatchable):
        raise
    except ValueError as exc:
        raise SpecValidationError(str(exc)) from exc


def load_local_feather_candle_window(
    path: Path,
    *,
    instrument_id: str,
    timeframe: timedelta,
    start: datetime,
    end: datetime,
) -> CandleFrame | None:
    """The candles of a feather file opening in ``[start, end)``, or ``None`` for none.

    Reads only the record batches whose open times reach into the window, found
    from each batch's open-time column alone. Like the tail reader, what is
    outside those batches is not validated; a file that is not an Arrow IPC file
    is read whole.
    """

    _check_regular_file(path)
    window = (
        np.datetime64(start.astimezone(UTC).replace(tzinfo=None), "us"),
        np.datetime64(end.astimezone(UTC).replace(tzinfo=None), "us"),
    )
    try:
        try:
            with _FeatherBatches(path, open_time_column="date") as batches:
                return _window_of_batches(
                    batches, instrument_id=instrument_id, timeframe=timeframe, window=window
                )
        except (pa.ArrowInvalid, _Unbatchable):
            pass
        except (OSError, pa.ArrowException) as exc:
            raise SpecValidationError(f"cannot read explicit data_path {path}: {exc}") from exc
    finally:
        release_arrow_memory()
    whole = load_local_tabular_candle_frame(
        path, storage_format="feather", instrument_id=instrument_id, timeframe=timeframe
    )
    lo = int(np.searchsorted(whole.open_time, window[0], side="left"))
    hi = int(np.searchsorted(whole.open_time, window[1], side="left"))
    if hi <= lo:
        return None
    return CandleFrame.from_columns(
        instrument_id,
        timeframe,
        whole.open_time[lo:hi],
        {name: getattr(whole, name)[lo:hi] for name in _OHLCV},
    )


def _window_of_batches(
    batches: _FeatherBatches,
    *,
    instrument_id: str,
    timeframe: timedelta,
    window: tuple[np.datetime64, np.datetime64],
) -> CandleFrame | None:
    start, end = window
    pieces: list[pd.DataFrame] = []
    for index in range(batches.num_batches):
        earliest, latest = batches.open_time_bounds(index)
        if latest < start or earliest >= end:
            continue
        pieces.append(
            DataFrameCandleSource(instrument_id, timeframe, batches.read(index))._normalized()
        )
    if not pieces:
        return None
    source = DataFrameCandleSource(instrument_id, timeframe, pd.DataFrame())
    try:
        values = source._ordered(pd.concat(pieces)) if len(pieces) > 1 else pieces[0]
        open_times = values["date"].dt.tz_convert(None).to_numpy().astype("datetime64[us]")
        values = values.loc[(open_times >= start) & (open_times < end)]
        if values.empty:
            return None
        return source._candles(values)
    except (SpecValidationError, pa.ArrowInvalid, _Unbatchable):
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
    "NoCandlesOpen",
    "load_local_feather_candle_tail",
    "load_local_feather_candle_window",
    "load_local_tabular_candle_frame",
    "load_local_tabular_market_series",
    "release_arrow_memory",
]
