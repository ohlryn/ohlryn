"""The equity stream as columns, and the Parquet file a published run stores it in.

Pinned here: the record contract is enforced on the way in and again on the
way out, a published run reads back bit for bit, a report over the stored
stream equals a report over the same observations stated as records, and a
file that is not exactly what the writer produced is refused before it is
trusted.
"""

from __future__ import annotations

import hashlib
import json
import pickle
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

_START = np.datetime64("2026-09-27T00:00:00", "us")
_HOUR = np.timedelta64(3_600_000_000, "us")


def _stamps(count: int) -> np.ndarray:
    return _START + _HOUR * np.arange(count)


def _columns(**overrides):
    from ohlryn.backtest import ArtifactEquityColumns

    arguments = {
        "timestamps": _stamps(3),
        "equity": np.array([10_000.0, 9_950.125, 10_011.0]),
        "min_equity": np.array([10_000.0, -12.5, 10_011.0]),
        "realized_equity": np.array([10_000.0, 10_000.0, 10_011.0]),
    }
    arguments.update(overrides)
    return ArtifactEquityColumns(**arguments)


def _artifact(equity=None, run_id: str = "equity-run"):
    from ohlryn.backtest import (
        AccountSpec,
        ArtifactDataset,
        BacktestSpec,
        CostComponentSpec,
        CostModelSpec,
        ExecutionPolicySpec,
        FundingCostSpec,
        InstrumentSpec,
        LiquidationPolicySpec,
        MarginSpec,
        MarkPolicySpec,
        RunArtifact,
        RunManifest,
        StrategyConfig,
        TradingCalendarSpec,
    )

    disabled = CostComponentSpec(False, "none", 0)
    spec = BacktestSpec(
        schema_version=1,
        strategies=(StrategyConfig({"id": "alpha"}),),
        account=AccountSpec(
            settlement_currency="USDT",
            initial_cash=10_000,
            margin=MarginSpec("cash", 1, False),
        ),
        instruments=(InstrumentSpec("BTC-USDT", "BTC", "USDT", "perpetual", 1),),
        cost_model=CostModelSpec(disabled, disabled, FundingCostSpec(False)),
        calendar=TradingCalendarSpec("crypto-24x7", "always_open", "1", "UTC"),
        execution_policy=ExecutionPolicySpec("candle_event_order_v1"),
        mark_policy=MarkPolicySpec("position_worst"),
        liquidation_policy=LiquidationPolicySpec(0),
        data={"timeframe": "1h"},
        workspace={"strategy_root": "strategies"},
    )
    return RunArtifact(
        RunManifest(
            run_id=run_id,
            created_at=datetime(2026, 9, 27, tzinfo=UTC),
            spec=spec,
            strategy_fingerprints={"alpha": "a" * 64},
            data_fingerprints={"BTC-USDT": "b" * 64},
        ),
        trades=ArtifactDataset.present([]),
        equity=_columns() if equity is None else equity,
    )


def _decode(artifact_path: Path):
    from ohlryn.backtest.artifact_equity import decode_equity_parquet

    manifest = json.loads((artifact_path / "manifest.json").read_bytes())
    return decode_equity_parquet(
        (artifact_path / "data" / "equity.parquet").read_bytes(),
        row_count=manifest["datasets"]["equity"]["row_count"],
    )


def _assert_bit_equal(actual, expected) -> None:
    assert actual.timestamps.dtype == np.dtype("datetime64[us]")
    assert np.array_equal(actual.timestamps, expected.timestamps)
    for name in ("equity", "min_equity", "realized_equity"):
        left, right = getattr(actual, name), getattr(expected, name)
        if right is None:
            assert left is None, name
        else:
            # Bit equality, not closeness: storing a mark must not move it by
            # a single ulp, and must keep -0.0 apart from 0.0.
            assert left.view(np.uint64).tolist() == right.view(np.uint64).tolist(), name


def _published(tmp_path: Path, columns=None) -> Path:
    from ohlryn.backtest import LocalRunArtifactStore

    return LocalRunArtifactStore(tmp_path).write(_artifact(columns))


# --- the columns themselves -------------------------------------------------


def test_columns_are_frozen_copies() -> None:
    equity = np.array([1.0, 2.0])
    columns = _columns(timestamps=_stamps(2), equity=equity, min_equity=None, realized_equity=None)
    equity[0] = 99.0

    assert columns.equity.tolist() == [1.0, 2.0]
    with pytest.raises(ValueError):
        columns.equity[0] = 5.0
    with pytest.raises(ValueError):
        columns.timestamps[0] = _START


def test_columns_lay_themselves_out_as_equity_records() -> None:
    columns = _columns(min_equity=None)

    assert [dict(record) for record in columns.records] == [
        {
            "timestamp": "2026-09-27T00:00:00.000000Z",
            "equity": 10_000.0,
            "realized_equity": 10_000.0,
        },
        {
            "timestamp": "2026-09-27T01:00:00.000000Z",
            "equity": 9_950.125,
            "realized_equity": 10_000.0,
        },
        {
            "timestamp": "2026-09-27T02:00:00.000000Z",
            "equity": 10_011.0,
            "realized_equity": 10_011.0,
        },
    ]
    assert columns.records is columns.records


def test_columns_survive_pickling_as_validated_frozen_copies() -> None:
    columns = _columns()

    copied = pickle.loads(pickle.dumps(columns))

    _assert_bit_equal(copied, columns)
    assert not copied.equity.flags.writeable


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"timestamps": _stamps(3).tolist()}, "one-dimensional array"),
        ({"timestamps": np.arange(3)}, "datetime64"),
        ({"timestamps": np.array([1, 2, 3], dtype="datetime64[ps]")}, "datetime64 in"),
        (
            {
                "timestamps": np.array([], dtype="datetime64[us]"),
                "equity": np.array([]),
                "min_equity": None,
                "realized_equity": None,
            },
            "at least one observation",
        ),
        (
            {"timestamps": np.array(["NaT", "2026-01-01", "2026-01-02"], "datetime64[us]")},
            "NaT",
        ),
        (
            {"timestamps": _stamps(3).astype("datetime64[ns]") + np.timedelta64(1, "ns")},
            "whole microseconds",
        ),
        (
            {"timestamps": np.array(["10000-01-01", "10000-01-02", "10000-01-03"], "M8[D]")},
            "years 1 through 9999",
        ),
        (
            {"timestamps": np.array(["-0001-01-01", "2000-01-02", "2000-01-03"], "M8[D]")},
            "years 1 through 9999",
        ),
        ({"timestamps": _stamps(3)[::-1].copy()}, "strictly increasing"),
        ({"timestamps": np.repeat(_stamps(1), 3)}, "strictly increasing"),
        ({"equity": np.array([1, 2, 3])}, "float64 array"),
        ({"equity": np.array([1.0, 2.0, 3.0], dtype=np.float32)}, "float64 array"),
        ({"equity": np.array([1.0, 2.0])}, "one value per timestamp"),
        ({"equity": np.array([1.0, np.nan, 2.0])}, "finite"),
        ({"equity": np.array([1.0, -0.5, 2.0])}, "non-negative"),
        ({"min_equity": np.array([10_000.0, 9_950.5, 10_011.0])}, "must not exceed"),
        ({"min_equity": np.array([10_000.0, -np.inf, 10_011.0])}, "finite"),
        ({"realized_equity": np.array([1.0, np.nan, 2.0])}, "finite"),
        ({"realized_equity": [1.0, 2.0, 3.0]}, "float64 array"),
    ],
)
def test_columns_hold_the_equity_record_contract(overrides, message: str) -> None:
    from ohlryn.backtest import SpecValidationError

    with pytest.raises(SpecValidationError, match=message):
        _columns(**overrides)


def test_a_terminal_zero_close_and_a_breached_worst_mark_are_admitted() -> None:
    # The engine floors a wiped-out account at zero, and the worst price inside
    # a candle can put it below zero before the liquidation that resolves it.
    columns = _columns(
        equity=np.array([10_000.0, 5.0, 0.0]),
        min_equity=np.array([10_000.0, -250.5, 0.0]),
        realized_equity=np.array([10_000.0, -1.0, -3.0]),
    )

    assert columns.equity[-1] == 0.0


@pytest.mark.parametrize("unit", ["D", "h", "m", "s", "ms", "us", "ns"])
def test_every_admitted_unit_lands_on_the_same_microseconds(unit: str) -> None:
    stamps = np.array(["2026-09-27", "2026-09-28"], dtype=f"datetime64[{unit}]")

    columns = _columns(
        timestamps=stamps, equity=np.array([1.0, 2.0]), min_equity=None, realized_equity=None
    )

    assert columns.timestamps.tolist() == stamps.astype("datetime64[us]").tolist()


def test_the_canonical_year_bounds_are_inclusive() -> None:
    stamps = np.array(
        ["0001-01-01T00:00:00.000000", "9999-12-31T23:59:59.999999"], dtype="datetime64[us]"
    )

    columns = _columns(
        timestamps=stamps, equity=np.array([1.0, 2.0]), min_equity=None, realized_equity=None
    )

    assert [record["timestamp"] for record in columns.records] == [
        "0001-01-01T00:00:00.000000Z",
        "9999-12-31T23:59:59.999999Z",
    ]


# --- the stored file ---------------------------------------------------------


def test_a_published_run_indexes_its_equity_file(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader

    published = _published(tmp_path)
    manifest = json.loads((published / "manifest.json").read_bytes())
    model = ArtifactReader().read(published)

    assert sorted(path.name for path in (published / "data").iterdir()) == [
        "equity.parquet",
        "trades.jsonl",
    ]
    assert manifest["datasets"]["equity"] == {
        "availability": "present",
        "path": "data/equity.parquet",
        "media_type": "application/vnd.apache.parquet",
        "record_schema_version": 1,
        "sha256": hashlib.sha256((published / "data" / "equity.parquet").read_bytes()).hexdigest(),
        "row_count": 3,
        "ordering_key": "timestamp",
    }
    assert model.source.artifact_content_fingerprint == manifest["artifact_content_fingerprint"]


def test_serialization_is_deterministic() -> None:
    assert dict(_artifact().serialized_files()) == dict(_artifact().serialized_files())


def test_the_parquet_file_uses_the_fixed_encoding() -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    count = 70_000
    columns = _columns(
        timestamps=_stamps(count),
        equity=np.linspace(1.0, 2.0, count),
        min_equity=np.linspace(0.5, 1.5, count),
        realized_equity=None,
    )
    payload = _artifact(columns).serialized_files()["data/equity.parquet"]
    metadata = pq.ParquetFile(pa.BufferReader(payload)).metadata
    first = metadata.row_group(0)
    encodings = {
        first.column(index).path_in_schema: (
            first.column(index).compression,
            set(first.column(index).encodings),
        )
        for index in range(4)
    }

    assert metadata.num_row_groups == 2
    assert first.num_rows == 65_536
    assert encodings["timestamp"] == ("ZSTD", {"RLE", "DELTA_BINARY_PACKED"})
    assert encodings["equity"] == ("ZSTD", {"RLE", "BYTE_STREAM_SPLIT"})
    assert encodings["min_equity"] == ("ZSTD", {"RLE", "BYTE_STREAM_SPLIT"})


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"min_equity": None, "realized_equity": None},
        {"min_equity": None},
        {"equity": np.array([0.0, -0.0, 5e-324]), "min_equity": np.array([-1e308, -0.0, 0.0])},
    ],
)
def test_a_published_run_reads_back_bit_for_bit(tmp_path: Path, overrides) -> None:
    columns = _columns(**overrides)

    _assert_bit_equal(_decode(_published(tmp_path, columns)), columns)


def test_a_large_run_reads_back_bit_for_bit(tmp_path: Path) -> None:
    count = 200_000
    rng = np.random.default_rng(7)
    equity = np.abs(10_000 + np.cumsum(rng.normal(0, 5, count)))
    columns = _columns(
        timestamps=_stamps(count),
        equity=equity,
        min_equity=equity - np.abs(rng.normal(0, 3, count)),
        realized_equity=equity.round(2),
    )

    _assert_bit_equal(_decode(_published(tmp_path, columns)), columns)


def test_reports_over_the_stored_stream_equal_reports_over_its_records(tmp_path: Path) -> None:
    """Storing the stream as columns changes no number any report computes."""

    from ohlryn.backtest import REPORT_DEFINITIONS, ArtifactReader
    from ohlryn.backtest.reporting import build_report_model

    count = 2_000
    rng = np.random.default_rng(11)
    equity = np.abs(10_000 + np.cumsum(rng.normal(0, 20, count)))
    columns = _columns(
        timestamps=_stamps(count),
        equity=equity,
        min_equity=equity - np.abs(rng.normal(0, 10, count)),
        realized_equity=equity - rng.normal(0, 5, count),
    )
    stored = ArtifactReader().read(_published(tmp_path, columns))
    # The same model with the stream stated as records, read as points.
    as_points = build_report_model(
        stored.source, trades=[], equity=[dict(record) for record in columns.records]
    ).equity
    stated = replace(stored, equity=as_points)

    for definition_id in REPORT_DEFINITIONS.definition_ids():
        assert (
            REPORT_DEFINITIONS.build(definition_id, stored).metrics
            == REPORT_DEFINITIONS.build(definition_id, stated).metrics
        ), definition_id


# --- refusing what the writer did not write ---------------------------------


def _rewrite_manifest(path: Path, edit) -> None:
    from ohlryn.backtest.artifacts import (
        _compute_artifact_content_fingerprint,
        _strict_json_bytes,
    )

    manifest = json.loads((path / "manifest.json").read_bytes())
    edit(manifest)
    manifest["artifact_content_fingerprint"] = _compute_artifact_content_fingerprint(manifest)
    (path / "manifest.json").write_bytes(_strict_json_bytes(manifest))


def _replace_equity(path: Path, payload: bytes) -> None:
    (path / "data" / "equity.parquet").write_bytes(payload)
    _rewrite_manifest(
        path,
        lambda manifest: manifest["datasets"]["equity"].update(
            sha256=hashlib.sha256(payload).hexdigest()
        ),
    )


def _parquet(columns: list, schema=None, compression: str = "zstd") -> bytes:
    import io

    import pyarrow as pa
    import pyarrow.parquet as pq

    from ohlryn.backtest.artifact_equity import _arrow_schema

    sink = io.BytesIO()
    pq.write_table(
        pa.table(columns, schema=schema or _arrow_schema()), sink, compression=compression
    )
    return sink.getvalue()


def _table_columns(equity, min_equity=None, realized_equity=None) -> list:
    import pyarrow as pa

    def optional(values):
        return pa.nulls(3, pa.float64()) if values is None else pa.array(values, pa.float64())

    return [
        pa.array(_stamps(3), type=pa.timestamp("us", tz="UTC")),
        pa.array(equity, pa.float64()),
        optional(min_equity),
        optional(realized_equity),
    ]


def test_a_tampered_equity_file_is_refused_by_its_digest(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    path = _published(tmp_path)
    payload = bytearray((path / "data" / "equity.parquet").read_bytes())
    payload[len(payload) // 2] ^= 0xFF
    (path / "data" / "equity.parquet").write_bytes(bytes(payload))

    with pytest.raises(SpecValidationError, match="equity SHA-256 mismatch"):
        ArtifactReader().read(path)


def test_an_equity_file_that_is_not_parquet_is_refused(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    path = _published(tmp_path)
    _replace_equity(path, b"not parquet at all")

    with pytest.raises(SpecValidationError, match="not a readable Parquet file"):
        ArtifactReader().read(path)


def test_a_file_with_another_schema_is_refused(tmp_path: Path) -> None:
    import pyarrow as pa

    from ohlryn.backtest import ArtifactReader, SpecValidationError
    from ohlryn.backtest.artifact_equity import _arrow_schema

    path = _published(tmp_path)
    extra = _table_columns([1.0, 2.0, 3.0]) + [pa.array([1.0, 2.0, 3.0])]
    schema = pa.schema([*_arrow_schema(), pa.field("max_equity", pa.float64())])
    _replace_equity(path, _parquet(extra, schema))

    with pytest.raises(SpecValidationError, match="schema is not canonical"):
        ArtifactReader().read(path)


def test_a_file_with_another_compression_is_refused(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    path = _published(tmp_path)
    _replace_equity(path, _parquet(_table_columns([1.0, 2.0, 3.0]), compression="snappy"))

    with pytest.raises(SpecValidationError, match="compression is unsupported"):
        ArtifactReader().read(path)


def test_row_groups_the_writer_would_not_lay_out_are_refused(tmp_path: Path) -> None:
    import io

    import pyarrow as pa
    import pyarrow.parquet as pq

    from ohlryn.backtest import ArtifactReader, SpecValidationError
    from ohlryn.backtest.artifact_equity import _arrow_schema

    path = _published(tmp_path)
    sink = io.BytesIO()
    pq.write_table(
        pa.table(_table_columns([3.0, 2.0, 1.0]), schema=_arrow_schema()),
        sink,
        compression="zstd",
        row_group_size=1,
    )
    _replace_equity(path, sink.getvalue())

    with pytest.raises(SpecValidationError, match="row groups are not canonical"):
        ArtifactReader().read(path)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        # Naive values are UTC, as a record's text always was.
        ([datetime(2026, 1, 1)], ["2026-01-01T00:00:00.000000"]),
        (
            [datetime(2026, 1, 1, 9, tzinfo=timezone(timedelta(hours=9)))],
            ["2026-01-01T00:00:00.000000"],
        ),
        # Finer than a microsecond is floored, before and after the epoch.
        (["2026-01-01T00:00:00.000001999"], ["2026-01-01T00:00:00.000001"]),
        (["1969-12-31T23:59:59.999999999"], ["1969-12-31T23:59:59.999999"]),
    ],
)
def test_producer_timestamps_land_on_the_microsecond_a_record_would_spell(values, expected) -> None:
    from ohlryn.backtest.artifact_equity import utc_microsecond_column

    column = utc_microsecond_column(values)

    assert column.dtype == np.dtype("datetime64[us]")
    assert np.datetime_as_string(column, unit="us").tolist() == expected


def test_a_mark_recorded_on_some_rows_only_is_refused(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    path = _published(tmp_path)
    _replace_equity(path, _parquet(_table_columns([3.0, 2.0, 1.0], min_equity=[1.0, None, 1.0])))

    with pytest.raises(SpecValidationError, match="every row or none"):
        ArtifactReader().read(path)


def test_a_file_breaking_the_record_contract_is_refused_after_decoding(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    path = _published(tmp_path)
    _replace_equity(path, _parquet(_table_columns([1.0, float("nan"), 3.0])))

    with pytest.raises(SpecValidationError, match="equity must be finite"):
        ArtifactReader().read(path)


def test_a_row_count_the_file_does_not_hold_is_refused(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    path = _published(tmp_path)
    _rewrite_manifest(path, lambda manifest: manifest["datasets"]["equity"].update(row_count=4))

    with pytest.raises(SpecValidationError, match="row_count mismatch"):
        ArtifactReader().read(path)


def test_a_file_larger_than_its_row_count_allows_is_refused_unread(
    tmp_path: Path, monkeypatch
) -> None:
    import ohlryn.backtest.reporting as reporting
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    path = _published(tmp_path)
    monkeypatch.setattr(reporting, "equity_parquet_byte_bound", lambda rows: 16)

    read = reporting._read_regular_file

    def unread(file_path):
        if file_path.name == "equity.parquet":
            raise AssertionError("the file was read before its size was bounded")
        return read(file_path)

    monkeypatch.setattr(reporting, "_read_regular_file", unread)

    with pytest.raises(SpecValidationError, match="exceeds its size bound"):
        ArtifactReader().read(path)


def test_a_footer_declaring_more_than_the_bound_is_refused_before_decoding(
    monkeypatch,
) -> None:
    import ohlryn.backtest.artifact_equity as artifact_equity
    from ohlryn.backtest import SpecValidationError

    # A constant stream compresses far below its decompressed size.
    count = 70_000
    columns = _columns(
        timestamps=_stamps(count),
        equity=np.full(count, 1.0),
        min_equity=None,
        realized_equity=None,
    )
    payload = _artifact(columns).serialized_files()["data/equity.parquet"]
    # Admit the file itself, then refuse what it declares it decompresses to.
    monkeypatch.setattr(artifact_equity, "_FIXED_BYTES_BOUND", len(payload))
    monkeypatch.setattr(artifact_equity, "_BYTES_PER_ROW_BOUND", 0)

    with pytest.raises(SpecValidationError, match="decompressed size bound"):
        artifact_equity.decode_equity_parquet(payload, row_count=count)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("path", "data/equity.jsonl", "layout does not match content index"),
        ("media_type", "application/x-ndjson", "media_type is unsupported"),
        ("record_schema_version", 2, "unsupported run artifact equity record_schema_version"),
        ("record_schema_version", True, "must be an exact integer"),
        ("ordering_key", "equity", "ordering_key mismatch"),
        ("row_count", 0, "positive integer"),
        ("row_count", 10**10, "positive integer"),
        ("row_count", 3.0, "positive integer"),
    ],
)
def test_the_equity_descriptor_must_be_what_the_writer_states(
    tmp_path: Path, field: str, value, message: str
) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    path = _published(tmp_path)
    _rewrite_manifest(path, lambda manifest: manifest["datasets"]["equity"].update({field: value}))
    if field == "path":
        (path / "data" / "equity.parquet").rename(path / "data" / "equity.jsonl")

    with pytest.raises(SpecValidationError, match=message):
        ArtifactReader().read(path)


def test_an_extra_file_beside_the_equity_file_is_refused(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    path = _published(tmp_path)
    (path / "data" / "equity.jsonl").write_bytes(b"")

    with pytest.raises(SpecValidationError, match="layout does not match content index"):
        ArtifactReader().read(path)


def test_a_symlinked_equity_file_is_refused(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    path = _published(tmp_path / "a")
    target = tmp_path / "elsewhere.parquet"
    (path / "data" / "equity.parquet").rename(target)
    (path / "data" / "equity.parquet").symlink_to(target)

    with pytest.raises(SpecValidationError, match="regular"):
        ArtifactReader().read(path)


def test_a_failed_write_leaves_nothing_behind(tmp_path: Path, monkeypatch) -> None:
    import ohlryn.backtest.artifacts as artifacts
    from ohlryn.backtest import LocalRunArtifactStore

    real = artifacts._write_bytes

    def fail_on_manifest(directory_fd, filename, data):
        if filename == "manifest.json":
            raise OSError("disk full")
        real(directory_fd, filename, data)

    monkeypatch.setattr(artifacts, "_write_bytes", fail_on_manifest)

    with pytest.raises(OSError, match="disk full"):
        LocalRunArtifactStore(tmp_path).write(_artifact())

    # Staging fails before a reservation is taken; nothing is left at all.
    assert list(tmp_path.iterdir()) == []


# --- building a report model from columns -----------------------------------


def test_build_report_model_takes_report_columns_as_they_are() -> None:
    from ohlryn.backtest import EquityColumns, ReportSourceIdentity
    from ohlryn.backtest.reporting import build_report_model

    columns = EquityColumns.from_artifact(_columns())

    model = build_report_model(
        ReportSourceIdentity.unpublished("run", reporting_currency="USDT"),
        trades=[],
        equity=columns,
    )

    assert model.equity is columns


def test_build_report_model_refuses_empty_report_columns() -> None:
    from ohlryn.backtest import EquityColumns, ReportSourceIdentity, SpecValidationError
    from ohlryn.backtest.reporting import build_report_model

    empty = EquityColumns(
        timestamps=np.array([], dtype="datetime64[us]"), equity=np.array([], dtype=np.float64)
    )

    with pytest.raises(SpecValidationError, match="must not be empty"):
        build_report_model(
            ReportSourceIdentity.unpublished("run", reporting_currency="USDT"),
            trades=[],
            equity=empty,
        )


def test_a_run_artifact_refuses_equity_stated_as_records() -> None:
    from ohlryn.backtest import ArtifactDataset, SpecValidationError

    with pytest.raises(SpecValidationError, match="exact ArtifactEquityColumns"):
        replace(
            _artifact(),
            equity=ArtifactDataset.present(
                [{"timestamp": "2026-09-27T00:00:00.000000Z", "equity": 1.0}]
            ),
        )
