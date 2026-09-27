from pathlib import Path

import pandas as pd
import pytest

from ohlryn._validation import SpecValidationError
from ohlryn.data import (
    DataFrameCandleSource,
    LocalJsonCandleSource,
    load_local_tabular_candle_frame,
    to_strategy_frame,
)


def test_local_json_and_tabular_sources_produce_the_same_candle_frame() -> None:
    path = Path(__file__).parents[1] / "examples" / "sample-run" / "candles.json"
    expected = LocalJsonCandleSource(path).load_candles()
    table = to_strategy_frame(expected).iloc[::-1].reset_index(drop=True)

    result = DataFrameCandleSource(
        expected.instrument_id,
        expected.timeframe,
        table,
    ).load_candles()

    assert result == expected
    assert isinstance(table, pd.DataFrame)


def test_a_candle_document_reads_the_same_with_or_without_the_old_version_field(
    tmp_path: Path,
) -> None:
    import json

    path = Path(__file__).parents[1] / "examples" / "sample-run" / "candles.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["schema_version"] == 1
    expected = LocalJsonCandleSource(path).load_candles()

    for variant, version in (("without", None), ("renumbered", 2)):
        if version is None:
            document.pop("schema_version", None)
        else:
            document["schema_version"] = version
        target = tmp_path / f"{variant}.json"
        target.write_text(json.dumps(document), encoding="utf-8")
        assert LocalJsonCandleSource(target).load_candles() == expected

    document["format_version"] = 1
    refused = tmp_path / "unknown.json"
    refused.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(SpecValidationError, match="keys must be exactly"):
        LocalJsonCandleSource(refused).load_candles()


def test_the_same_candles_fingerprint_identically_across_every_storage_format(
    tmp_path: Path,
) -> None:
    path = Path(__file__).parents[1] / "examples" / "sample-run" / "candles.json"
    expected = LocalJsonCandleSource(path).load_candles()
    table = to_strategy_frame(expected).reset_index(drop=True)
    feather_path = tmp_path / "candles.feather"
    parquet_path = tmp_path / "candles.parquet"
    table.to_feather(feather_path)
    table.to_parquet(parquet_path)

    frames = {
        "feather": load_local_tabular_candle_frame(
            feather_path,
            storage_format="feather",
            instrument_id=expected.instrument_id,
            timeframe=expected.timeframe,
        ),
        "parquet": load_local_tabular_candle_frame(
            parquet_path,
            storage_format="parquet",
            instrument_id=expected.instrument_id,
            timeframe=expected.timeframe,
        ),
    }

    for storage_format, frame in frames.items():
        assert frame.fingerprint() == expected.fingerprint(), storage_format


def test_tabular_loader_rejects_a_table_without_the_declared_time_column(
    tmp_path: Path,
) -> None:
    path = Path(__file__).parents[1] / "examples" / "sample-run" / "candles.json"
    expected = LocalJsonCandleSource(path).load_candles()
    table = to_strategy_frame(expected).reset_index(drop=True).drop(columns=["date"])
    feather_path = tmp_path / "candles.feather"
    table.to_feather(feather_path)

    with pytest.raises(SpecValidationError, match="requires column: date"):
        load_local_tabular_candle_frame(
            feather_path,
            storage_format="feather",
            instrument_id=expected.instrument_id,
            timeframe=expected.timeframe,
        )


def test_tabular_loader_rejects_a_partitioned_directory(tmp_path: Path) -> None:
    path = Path(__file__).parents[1] / "examples" / "sample-run" / "candles.json"
    expected = LocalJsonCandleSource(path).load_candles()
    table = to_strategy_frame(expected).reset_index(drop=True)
    dataset = tmp_path / "candles.parquet"
    dataset.mkdir()
    table.iloc[:2].to_parquet(dataset / "part-0.parquet")
    table.iloc[2:].to_parquet(dataset / "part-1.parquet")

    with pytest.raises(SpecValidationError, match="not a regular file"):
        load_local_tabular_candle_frame(
            dataset,
            storage_format="parquet",
            instrument_id=expected.instrument_id,
            timeframe=expected.timeframe,
        )


def test_tabular_loader_reports_an_unreadable_path_as_a_candle_data_error(
    tmp_path: Path,
) -> None:
    unreadable = tmp_path / "candles.parquet"
    unreadable.write_text("not a parquet file", encoding="utf-8")

    with pytest.raises(SpecValidationError, match="cannot read explicit data_path"):
        load_local_tabular_candle_frame(
            unreadable,
            storage_format="parquet",
            instrument_id="TOY-USDT",
            timeframe=pd.Timedelta(hours=1).to_pytimedelta(),
        )


def test_tabular_source_does_not_materialize_one_series_per_row(monkeypatch) -> None:
    path = Path(__file__).parents[1] / "examples" / "sample-run" / "candles.json"
    expected = LocalJsonCandleSource(path).load_candles()
    table = to_strategy_frame(expected)

    def fail_iterrows(_frame):
        raise AssertionError("tabular candle ingestion must not use iterrows")

    monkeypatch.setattr(pd.DataFrame, "iterrows", fail_iterrows)

    result = DataFrameCandleSource(
        expected.instrument_id,
        expected.timeframe,
        table,
    ).load_candles()

    assert result == expected
