from pathlib import Path

import pandas as pd

from ohlryn.data import DataFrameCandleSource, LocalJsonCandleSource, to_strategy_frame


def test_local_json_and_tabular_sources_produce_the_same_candle_frame() -> None:
    path = Path(__file__).parents[1] / "examples" / "event-driven-toy" / "candles.json"
    expected = LocalJsonCandleSource(path).load_candles()
    table = to_strategy_frame(expected).iloc[::-1].reset_index(drop=True)

    result = DataFrameCandleSource(
        expected.instrument_id,
        expected.timeframe,
        table,
    ).load_candles()

    assert result == expected
    assert isinstance(table, pd.DataFrame)


def test_tabular_source_does_not_materialize_one_series_per_row(monkeypatch) -> None:
    path = Path(__file__).parents[1] / "examples" / "event-driven-toy" / "candles.json"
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
