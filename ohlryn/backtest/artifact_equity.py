"""The equity dataset as columns, and the Parquet file it is stored in.

A run marks its account once per candle, so a multi-year fifteen-minute run
carries a quarter of a million equity observations. Written as strict JSONL
that was over thirty megabytes of text the writer formatted and the reader
parsed back one object at a time -- most of what publishing and reading such a
run cost. The stream is held as arrays instead and stored as one Parquet file.
"""

from __future__ import annotations

import io
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

import numpy as np
import numpy.typing as npt

from ohlryn._validation import SpecValidationError

#: The media type the equity dataset is indexed under.
EQUITY_PARQUET_MEDIA_TYPE = "application/vnd.apache.parquet"

# The instants a canonical timestamp can spell: the record text has a
# four-digit year.
_FIRST_MICROSECOND = int(np.datetime64("0001-01-01T00:00:00.000000", "us").astype(np.int64))
_LAST_MICROSECOND = int(np.datetime64("9999-12-31T23:59:59.999999", "us").astype(np.int64))
_MICROSECONDS_PER_UNIT = {
    "D": 86_400_000_000,
    "h": 3_600_000_000,
    "m": 60_000_000,
    "s": 1_000_000,
    "ms": 1_000,
    "us": 1,
}
_OPTIONAL_MARKS = ("min_equity", "realized_equity")

# Fixed writer settings. Changing any of them changes the stored bytes, so they
# are part of the encoding rather than a knob a caller can reach.
_ROW_GROUP_SIZE = 65_536
_ZSTD_LEVEL = 3
_COLUMN_ENCODING = {
    "timestamp": "DELTA_BINARY_PACKED",
    "equity": "BYTE_STREAM_SPLIT",
    "min_equity": "BYTE_STREAM_SPLIT",
    "realized_equity": "BYTE_STREAM_SPLIT",
}
_COMPRESSION = "ZSTD"
# A generous ceiling on what one observation can take, compressed or not: four
# eight-byte values plus definition levels and page overhead fit well inside
# it. It bounds the file read and the decompressed size the footer declares.
_BYTES_PER_ROW_BOUND = 48
_FIXED_BYTES_BOUND = 1 << 20


@dataclass(frozen=True, slots=True, eq=False)
class ArtifactEquityColumns:
    """A run's equity stream as parallel columns, held to the record contract.

    - ``timestamps`` are UTC instants as ``datetime64`` (D through ns), whole
      microseconds, strictly increasing, within years 1 through 9999. They are
      stored as microseconds.
    - ``equity`` is the close mark: ``float64``, finite, non-negative.
    - ``min_equity`` is the worst mark inside each observation and
      ``realized_equity`` the account with every open mark removed. Each is a
      ``float64`` column covering every observation, or ``None`` when the
      producer does not track it -- never zero.
    - ``min_equity`` is finite and at most ``equity``; ``realized_equity`` is
      finite and carries no sign constraint.

    The contract is checked here once for the whole column, so a stream that
    exists at all is valid. Numbers are taken as ``float64`` and nothing else;
    a producer converts its own values, so this never picks a rounding for it.
    Construction copies and freezes every column.
    """

    timestamps: npt.NDArray[np.datetime64]
    equity: npt.NDArray[np.float64]
    min_equity: npt.NDArray[np.float64] | None = None
    realized_equity: npt.NDArray[np.float64] | None = None
    _records: tuple[Mapping[str, Any], ...] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        timestamps = _timestamp_column(self.timestamps)
        size = timestamps.size
        equity = _float_column(self.equity, "equity", size)
        if (equity < 0).any():
            raise SpecValidationError("equity column equity must be non-negative")
        object.__setattr__(self, "timestamps", timestamps)
        object.__setattr__(self, "equity", equity)
        for name in _OPTIONAL_MARKS:
            column = getattr(self, name)
            if column is not None:
                object.__setattr__(self, name, _float_column(column, name, size))
        if self.min_equity is not None and (self.min_equity > equity).any():
            raise SpecValidationError("equity column min_equity must not exceed equity")

    @property
    def records(self) -> tuple[Mapping[str, Any], ...]:
        """The observations as equity record mappings, laid out on first access.

        For a caller comparing streams row by row; publishing and reporting
        never ask for it.
        """

        if self._records is None:
            object.__setattr__(self, "_records", self._layout_records())
        assert self._records is not None
        return self._records

    def __len__(self) -> int:
        return int(self.timestamps.size)

    def __reduce__(self) -> tuple[type[ArtifactEquityColumns], tuple[object, ...]]:
        # Rebuilt through the constructor so a copy that crossed a process
        # boundary is validated and frozen again.
        return (
            type(self),
            (self.timestamps, self.equity, self.min_equity, self.realized_equity),
        )

    def _layout_records(self) -> tuple[Mapping[str, Any], ...]:
        stamps = [f"{text}Z" for text in np.datetime_as_string(self.timestamps, unit="us")]
        columns = [("equity", self.equity.tolist())] + [
            (name, column.tolist())
            for name in _OPTIONAL_MARKS
            if (column := getattr(self, name)) is not None
        ]
        return tuple(
            MappingProxyType(
                {"timestamp": stamp, **{name: values[index] for name, values in columns}}
            )
            for index, stamp in enumerate(stamps)
        )


def _timestamp_column(value: object) -> npt.NDArray[np.datetime64]:
    if not isinstance(value, np.ndarray) or value.ndim != 1:
        raise SpecValidationError("equity column timestamps must be a one-dimensional array")
    if not np.issubdtype(value.dtype, np.datetime64):
        raise SpecValidationError("equity column timestamps must be datetime64")
    unit, count = np.datetime_data(value.dtype)
    if count != 1 or (unit not in _MICROSECONDS_PER_UNIT and unit != "ns"):
        raise SpecValidationError(
            "equity column timestamps must be datetime64 in D, h, m, s, ms, us or ns"
        )
    if value.size == 0:
        raise SpecValidationError("equity column must hold at least one observation")
    if np.isnat(value).any():
        raise SpecValidationError("equity column timestamps must not contain NaT")
    # Converted by integer arithmetic in the column's own unit, never by a
    # datetime64 cast: a cast that overflows wraps silently, and a wrapped
    # instant can pass every later check.
    raw = value.view(np.int64)
    if unit == "ns":
        # Nanosecond instants all fall inside the canonical years; only their
        # precision can be finer than a timestamp spells.
        if (raw % 1_000).any():
            raise SpecValidationError("equity column timestamps must be whole microseconds")
        micros = raw // 1_000
    else:
        factor = _MICROSECONDS_PER_UNIT[unit]
        if (raw < -(-_FIRST_MICROSECOND // factor)).any() or (
            raw > _LAST_MICROSECOND // factor
        ).any():
            raise SpecValidationError(
                "equity column timestamps must fall within years 1 through 9999"
            )
        micros = raw * factor
    if micros.size > 1 and not (micros[1:] > micros[:-1]).all():
        raise SpecValidationError("equity column timestamps must be strictly increasing")
    column = micros.view("datetime64[us]")
    column.setflags(write=False)
    return column


def utc_microsecond_column(values: Sequence[Any]) -> npt.NDArray[np.datetime64]:
    """Lay producer timestamps out as UTC microseconds, the way a record spelled them.

    A naive value is read as UTC, an aware one is converted, and anything
    finer than a microsecond is floored -- the instant a canonical timestamp
    text would have named. Shared by every producer so they cannot disagree.
    """

    import pandas as pd

    stamps = pd.to_datetime(list(values), utc=True).tz_localize(None).to_numpy()
    if np.datetime_data(stamps.dtype)[0] == "ns":
        return (stamps.view(np.int64) // 1_000).view("datetime64[us]")
    return stamps


def _float_column(value: object, name: str, size: int) -> npt.NDArray[np.float64]:
    if not isinstance(value, np.ndarray) or value.dtype != np.float64:
        raise SpecValidationError(f"equity column {name} must be a float64 array")
    if value.ndim != 1 or value.size != size:
        raise SpecValidationError(f"equity column {name} must have one value per timestamp")
    if not np.isfinite(value).all():
        raise SpecValidationError(f"equity column {name} must be finite")
    column = value.copy()
    column.setflags(write=False)
    return column


def _arrow_schema() -> Any:
    import pyarrow as pa

    return pa.schema(
        [
            pa.field("timestamp", pa.timestamp("us", tz="UTC"), nullable=False),
            pa.field("equity", pa.float64(), nullable=False),
            pa.field("min_equity", pa.float64(), nullable=True),
            pa.field("realized_equity", pa.float64(), nullable=True),
        ]
    )


def encode_equity_parquet(columns: ArtifactEquityColumns) -> bytes:
    """Encode the columns as the equity Parquet file.

    All four columns are always written; a mark the producer does not track is
    a column of nulls. The same columns encode to the same bytes under one
    pyarrow version; the footer names that version, and another may differ.
    """

    import pyarrow as pa
    import pyarrow.parquet as pq

    size = len(columns)

    def optional(column: npt.NDArray[np.float64] | None) -> Any:
        return pa.nulls(size, type=pa.float64()) if column is None else pa.array(column)

    table = pa.table(
        [
            pa.array(columns.timestamps, type=pa.timestamp("us", tz="UTC")),
            pa.array(columns.equity),
            optional(columns.min_equity),
            optional(columns.realized_equity),
        ],
        schema=_arrow_schema(),
    )
    sink = io.BytesIO()
    pq.write_table(
        table,
        sink,
        row_group_size=_ROW_GROUP_SIZE,
        compression=_COMPRESSION.lower(),
        compression_level=_ZSTD_LEVEL,
        use_dictionary=False,
        column_encoding=_COLUMN_ENCODING,
        write_statistics=False,
    )
    return sink.getvalue()


def equity_parquet_byte_bound(row_count: int) -> int:
    """The most bytes a valid equity file of ``row_count`` rows may take."""

    return _FIXED_BYTES_BOUND + _BYTES_PER_ROW_BOUND * row_count


def decode_equity_parquet(payload: bytes, *, row_count: int) -> ArtifactEquityColumns:
    """Decode an equity Parquet file, refusing a file this writer would not lay out.

    The caller has already matched ``payload`` against the SHA-256 its manifest
    records. Checked here, before anything is decoded: the file's size and the
    decompressed size its footer declares, both bounded by ``row_count``; the
    row count, the row-group layout the writer uses, the exact schema and the
    compression. Then, after decoding: that an optional mark is present on
    every row or none, and every observation against the record contract, by
    constructing the columns.

    What this guards against is a damaged or mismatched file -- a truncated
    write, a file from another artifact, a producer that did not follow the
    layout. It does not make a hostile artifact safe to open: whoever writes
    the directory also writes the manifest, so the SHA-256 binds the file to
    the manifest, not to a trustworthy producer, and the bounds are computed
    from counts that producer declares. Artifacts are read from stores their
    readers trust, as the JSONL datasets beside this file always were.
    """

    import pyarrow as pa
    import pyarrow.parquet as pq

    bound = equity_parquet_byte_bound(row_count)
    if len(payload) > bound:
        raise SpecValidationError("run artifact equity file exceeds its size bound")
    try:
        parquet = pq.ParquetFile(pa.BufferReader(payload))
        metadata = parquet.metadata
        if metadata.num_rows != row_count:
            raise SpecValidationError("run artifact equity row_count mismatch")
        if not parquet.schema_arrow.equals(_arrow_schema(), check_metadata=False):
            raise SpecValidationError("run artifact equity schema is not canonical")
        # The writer's row groups: full ones, then the remainder.
        groups = -(-row_count // _ROW_GROUP_SIZE)
        if metadata.num_row_groups != groups or any(
            metadata.row_group(group).num_rows
            != min(_ROW_GROUP_SIZE, row_count - group * _ROW_GROUP_SIZE)
            for group in range(groups)
        ):
            raise SpecValidationError("run artifact equity row groups are not canonical")
        declared = 0
        for group in range(metadata.num_row_groups):
            row_group = metadata.row_group(group)
            for position in range(row_group.num_columns):
                chunk = row_group.column(position)
                if chunk.compression != _COMPRESSION:
                    raise SpecValidationError("run artifact equity compression is unsupported")
                declared += chunk.total_uncompressed_size
        if declared > bound:
            raise SpecValidationError("run artifact equity exceeds its decompressed size bound")
        table = parquet.read()
    except SpecValidationError:
        raise
    except (pa.ArrowException, OSError, ValueError) as exc:
        raise SpecValidationError("run artifact equity is not a readable Parquet file") from exc
    if table.num_rows != row_count:
        raise SpecValidationError("run artifact equity row_count mismatch")

    def column(name: str) -> Any:
        return table.column(name).combine_chunks()

    def optional(name: str) -> npt.NDArray[np.float64] | None:
        values = column(name)
        if values.null_count == len(values):
            return None
        if values.null_count:
            raise SpecValidationError(
                f"run artifact equity {name} must be recorded on every row or none"
            )
        return np.asarray(values.to_numpy(zero_copy_only=False), dtype=np.float64)

    return ArtifactEquityColumns(
        timestamps=column("timestamp").to_numpy(zero_copy_only=False).astype("datetime64[us]"),
        equity=np.asarray(column("equity").to_numpy(zero_copy_only=False), dtype=np.float64),
        min_equity=optional("min_equity"),
        realized_equity=optional("realized_equity"),
    )


__all__ = [
    "EQUITY_PARQUET_MEDIA_TYPE",
    "ArtifactEquityColumns",
    "utc_microsecond_column",
]
