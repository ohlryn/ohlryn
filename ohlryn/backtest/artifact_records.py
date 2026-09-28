"""The record datasets -- trades, orders, costs, liquidations -- as Parquet files.

These datasets used to be strict JSONL: one sorted-key JSON object per line.
On a run with a few thousand trades that was megabytes of repeated key names
and decimal text. Each dataset is now one Parquet file, one column per record
key, compressed like the equity file beside it.

Records are schema-free JSON objects, so the columns are laid out from the
records themselves and every record must come back exactly as it went in: the
same keys, the same values, ``1`` still an ``int`` and ``1.0`` still a
``float``, ``null`` still distinct from a missing key.

- A key every record carries whose non-null values all share one plain type
  -- ``bool``, ``int`` inside int64, ``float`` or ``str`` -- is a column of
  that type, and a Parquet null is a JSON ``null``. A key that is ``null`` in
  every record is a null column.
- Any other key -- missing from some record, of mixed types (``1`` beside
  ``1.5``), an out-of-range integer, or a nested object or array -- is a text
  column of each value's canonical JSON, marked in the field metadata. Here a
  Parquet null is a missing key and the text ``null`` a JSON ``null``.

Columns are sorted by key, which is also the key order a record is rebuilt
in. A dataset with no records still names its ordering key as an empty text
column, so the file carries a schema.
"""

from __future__ import annotations

import io
import json
from collections.abc import Mapping, Sequence
from typing import Any

from ohlryn._validation import SpecValidationError

# Fixed writer settings, as for the equity file: changing any of them changes
# the stored bytes.
_ROW_GROUP_SIZE = 65_536
_ZSTD_LEVEL = 3
_COMPRESSION = "ZSTD"
_ENCODING_KEY = b"ohlryn.encoding"
_JSON_ENCODING = b"json"
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1


def encode_records_parquet(records: Sequence[Mapping[str, Any]], *, ordering_key: str) -> bytes:
    """Encode validated dataset records as that dataset's Parquet file.

    The records have already been held to the artifact record contract. The
    same records encode to the same bytes under one pyarrow version.
    """

    import pyarrow as pa
    import pyarrow.parquet as pq

    keys = sorted({key for record in records for key in record} or {ordering_key})
    fields = []
    arrays = []
    for key in keys:
        field, array = _column(pa, key, records)
        fields.append(field)
        arrays.append(array)
    table = pa.table(arrays, schema=pa.schema(fields))
    sink = io.BytesIO()
    pq.write_table(
        table,
        sink,
        row_group_size=_ROW_GROUP_SIZE,
        compression=_COMPRESSION.lower(),
        compression_level=_ZSTD_LEVEL,
        write_statistics=False,
    )
    return sink.getvalue()


def _column(pa: Any, key: str, records: Sequence[Mapping[str, Any]]) -> tuple[Any, Any]:
    missing = object()
    values = [record.get(key, missing) for record in records]
    if not any(value is missing for value in values):
        kinds = {type(value) for value in values if value is not None}
        if not kinds:
            return pa.field(key, pa.null()), pa.nulls(len(values))
        if len(kinds) == 1:
            (kind,) = kinds
            arrow_type = {
                bool: pa.bool_(),
                int: pa.int64(),
                float: pa.float64(),
                str: pa.string(),
            }.get(kind)
            if kind is int and not all(
                _INT64_MIN <= value <= _INT64_MAX for value in values if value is not None
            ):
                arrow_type = None
            if arrow_type is not None:
                return pa.field(key, arrow_type), pa.array(values, type=arrow_type)
    return (
        pa.field(key, pa.string(), metadata={_ENCODING_KEY: _JSON_ENCODING}),
        pa.array(
            [None if value is missing else _canonical_json(value) for value in values],
            type=pa.string(),
        ),
    )


def _canonical_json(value: object) -> str:
    return json.dumps(
        _thaw(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _thaw(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(item) for item in value]
    return value


def decode_records_parquet(payload: bytes, *, row_count: int, label: str) -> list[dict[str, Any]]:
    """Decode a record dataset file back into the records that were encoded.

    The caller has already matched ``payload`` against the SHA-256 its manifest
    records, and holds the returned records to the record contract afterwards.
    Checked here: the row count, the compression, sorted unique column names
    and that every column is one this writer lays out. As with the equity
    file, this guards against a damaged or mismatched file, not a hostile one.
    """

    import pyarrow as pa
    import pyarrow.parquet as pq

    try:
        parquet = pq.ParquetFile(pa.BufferReader(payload))
        metadata = parquet.metadata
        if metadata.num_rows != row_count:
            raise SpecValidationError(f"{label} row_count mismatch")
        for group in range(metadata.num_row_groups):
            row_group = metadata.row_group(group)
            for position in range(row_group.num_columns):
                if row_group.column(position).compression != _COMPRESSION:
                    raise SpecValidationError(f"{label} compression is unsupported")
        schema = parquet.schema_arrow
        table = parquet.read()
    except SpecValidationError:
        raise
    except (pa.ArrowException, OSError, ValueError) as exc:
        raise SpecValidationError(f"{label} is not a readable Parquet file") from exc
    if table.num_rows != row_count:
        raise SpecValidationError(f"{label} row_count mismatch")
    names = schema.names
    if names != sorted(set(names)):
        raise SpecValidationError(f"{label} columns must be unique and sorted")
    plain = (pa.null(), pa.bool_(), pa.int64(), pa.float64(), pa.string())
    records: list[dict[str, Any]] = [{} for _ in range(row_count)]
    for field in schema:
        metadata = field.metadata or {}
        encoded_as_json = metadata == {_ENCODING_KEY: _JSON_ENCODING}
        if (metadata and not encoded_as_json) or (encoded_as_json and field.type != pa.string()):
            raise SpecValidationError(f"{label} column {field.name} encoding is unsupported")
        if not any(field.type == arrow_type for arrow_type in plain):
            raise SpecValidationError(f"{label} column {field.name} type is unsupported")
        values = table.column(field.name).to_pylist()
        if encoded_as_json:
            for record, text in zip(records, values, strict=True):
                if text is not None:
                    record[field.name] = _strict_json_loads(text, f"{label} {field.name}")
        else:
            for record, value in zip(records, values, strict=True):
                record[field.name] = value
    return records


def _strict_json_loads(text: str, label: str) -> object:
    def reject_constant(value: str) -> None:
        raise SpecValidationError(f"{label} contains non-finite number: {value}")

    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise SpecValidationError(f"{label} contains duplicate JSON key: {key}")
            result[key] = value
        return result

    try:
        return json.loads(text, object_pairs_hook=unique_object, parse_constant=reject_constant)
    except SpecValidationError:
        raise
    except (json.JSONDecodeError, ValueError) as exc:
        raise SpecValidationError(f"{label} must be strict JSON") from exc


__all__ = ["decode_records_parquet", "encode_records_parquet"]
