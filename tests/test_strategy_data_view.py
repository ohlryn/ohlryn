import gc
import weakref
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from _market_series import open_interest_series

from ohlryn._validation import SpecValidationError
from ohlryn.backtest.engine.data import HistoricalDataSource, StrategyDataProxy
from ohlryn.backtest.engine.market import MarketType
from ohlryn.data import (
    CandleFrame,
    InMemoryCandleReader,
    InMemoryMarketSeriesReader,
    MarketSeriesFrame,
    empty_strategy_frame,
    to_strategy_frame,
)
from ohlryn.strategy import StrategyDataView


def _frame(count: int = 2) -> CandleFrame:
    return CandleFrame(
        "BTC-USDT",
        timedelta(hours=1),
        [
            {
                "open_time": datetime(2026, 1, 1, hour, tzinfo=UTC),
                "open": 100 + hour,
                "high": 110 + hour,
                "low": 90 + hour,
                "close": 105 + hour,
                "volume": 10 + hour,
            }
            for hour in range(count)
        ],
    )


def test_strategy_view_uses_composed_clock_for_raw_point_in_time_reads() -> None:
    view = StrategyDataView(
        InMemoryCandleReader([_frame()]),
        clock=lambda: datetime(2026, 1, 1, 1, tzinfo=UTC),
    )

    visible = view.load_ohlcv_data("BTC-USDT", "1h")

    assert visible["date"].tolist() == [datetime(2026, 1, 1, tzinfo=UTC)]


def test_strategy_view_reuses_raw_read_cutoff_when_publishing_analyzed() -> None:
    current = [datetime(2026, 1, 1, 1, tzinfo=UTC)]
    view = StrategyDataView(
        InMemoryCandleReader([_frame()]),
        clock=lambda: current[0],
    )
    analyzed = view.load_ohlcv_data("BTC-USDT", "1h")
    analyzed["signal"] = [1]
    current[0] = datetime(2026, 1, 1, 2, tzinfo=UTC)

    view.publish_analyzed("BTC-USDT", "1h", analyzed)
    analyzed["entry"] = [True]
    view.publish_analyzed("BTC-USDT", "1h", analyzed)

    visible = view.get_analyzed_dataframe(
        "BTC-USDT",
        "1h",
        datetime(2026, 1, 1, 1, tzinfo=UTC),
    )
    assert visible["signal"].tolist() == [1]
    assert visible["entry"].tolist() == [True]


def test_strategy_view_isolates_the_retained_raw_candles_from_caller_writes() -> None:
    source = _frame()
    view = StrategyDataView(
        InMemoryCandleReader([source]),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    raw = view.load_ohlcv_data("BTC-USDT", "1h")

    # A valid envelope, so only the comparison against the retained candles
    # can reject it.
    raw.loc[:, "close"] = 100.0

    with pytest.raises(ValueError, match="raw candle"):
        view.publish_analyzed("BTC-USDT", "1h", raw)


def test_strategy_view_can_publish_canonical_raw_without_reader_roundtrip() -> None:
    class UnusedReader:
        def read_candles(self, *args, **kwargs):
            raise AssertionError("canonical raw frame must not use CandleReader")

    view = StrategyDataView(
        UnusedReader(),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    original = to_strategy_frame(_frame())

    raw = view.publish_raw("BTC-USDT", "1h", original)
    pd.testing.assert_frame_equal(raw, original)
    assert np.shares_memory(
        raw["close"].to_numpy(copy=False),
        original["close"].to_numpy(copy=False),
    )
    original.loc[:, "close"] = 101
    raw["signal"] = [1, 2]
    view.publish_analyzed("BTC-USDT", "1h", raw)

    visible = view.get_analyzed_dataframe(
        "BTC-USDT",
        "1h",
        datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    assert visible["close"].tolist() == [105, 106]
    assert visible["signal"].tolist() == [1, 2]


def test_strategy_view_applies_reader_cutoff_to_canonical_raw_frame() -> None:
    cutoff = datetime(2026, 1, 1, 1, 30, tzinfo=UTC)
    expected = StrategyDataView(
        InMemoryCandleReader([_frame()]),
        clock=lambda: cutoff,
    ).load_ohlcv_data("BTC-USDT", "1h")
    direct = StrategyDataView(
        InMemoryCandleReader(),
        clock=lambda: cutoff,
    ).publish_raw("BTC-USDT", "1h", to_strategy_frame(_frame()))

    pd.testing.assert_frame_equal(direct, expected)


def test_strategy_view_normalizes_all_future_raw_rows_to_canonical_empty() -> None:
    cutoff = datetime(2026, 1, 1, 0, 30, tzinfo=UTC)
    expected = StrategyDataView(
        InMemoryCandleReader([_frame()]),
        clock=lambda: cutoff,
    ).load_ohlcv_data("BTC-USDT", "1h")
    direct = StrategyDataView(
        InMemoryCandleReader(),
        clock=lambda: cutoff,
    ).publish_raw("BTC-USDT", "1h", to_strategy_frame(_frame()))

    pd.testing.assert_frame_equal(direct, expected)


def test_strategy_view_accepts_max_cutoff_for_nanosecond_raw_index() -> None:
    raw = to_strategy_frame(_frame())
    dates = raw.index.as_unit("ns")
    raw["date"] = dates
    raw.index = dates
    view = StrategyDataView(
        InMemoryCandleReader(),
        clock=lambda: datetime.max.replace(tzinfo=UTC),
    )

    published = view.publish_raw("BTC-USDT", "1h", raw)

    pd.testing.assert_frame_equal(published, raw)


def test_strategy_view_matches_cutoff_precision_to_raw_index_resolution() -> None:
    raw = to_strategy_frame(_frame())
    dates = raw.index.as_unit("s")
    raw["date"] = dates
    raw.index = dates
    view = StrategyDataView(
        InMemoryCandleReader(),
        clock=lambda: datetime(2026, 1, 1, 1, 30, 0, 123456, tzinfo=UTC),
    )

    published = view.publish_raw("BTC-USDT", "1h", raw)

    assert published["date"].tolist() == [datetime(2026, 1, 1, tzinfo=UTC)]


def test_strategy_view_saturates_analyzed_reads_outside_nanosecond_index() -> None:
    raw = to_strategy_frame(_frame())
    dates = raw.index.as_unit("ns")
    raw["date"] = dates
    raw.index = dates
    view = StrategyDataView(
        InMemoryCandleReader(),
        clock=lambda: datetime.max.replace(tzinfo=UTC),
    )
    analyzed = view.publish_raw("BTC-USDT", "1h", raw)
    analyzed["signal"] = [1, 2]
    view.publish_analyzed("BTC-USDT", "1h", analyzed)

    visible = view.get_analyzed_dataframe(
        "BTC-USDT",
        "1h",
        datetime.max.replace(tzinfo=UTC),
    )
    latest = view.get_latest_bar(
        "BTC-USDT",
        "1h",
        datetime.max.replace(tzinfo=UTC),
    )
    hidden = view.get_analyzed_dataframe(
        "BTC-USDT",
        "1h",
        datetime.min.replace(tzinfo=UTC),
    )
    missing = view.get_latest_bar(
        "BTC-USDT",
        "1h",
        datetime.min.replace(tzinfo=UTC),
    )

    assert visible["signal"].tolist() == [1, 2]
    assert latest is not None
    assert latest["signal"] == 2
    assert hidden.empty
    assert missing is None


def test_strategy_view_can_publish_canonical_empty_raw_frame() -> None:
    view = StrategyDataView(
        InMemoryCandleReader(),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    empty = empty_strategy_frame()

    raw = view.publish_raw("BTC-USDT", "1h", empty)

    pd.testing.assert_frame_equal(raw, empty)


def test_strategy_view_rejects_overlapping_canonical_raw_intervals() -> None:
    view = StrategyDataView(
        InMemoryCandleReader(),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    raw = to_strategy_frame(_frame())
    dates = pd.to_datetime(
        ["2026-01-01 00:00:00", "2026-01-01 00:30:00"],
        utc=True,
    )
    raw["date"] = dates
    raw.index = pd.DatetimeIndex(dates)

    with pytest.raises(ValueError, match="intervals must not overlap"):
        view.publish_raw("BTC-USDT", "1h", raw)


def test_strategy_view_rejects_unrepresentable_canonical_raw_interval_end() -> None:
    view = StrategyDataView(
        InMemoryCandleReader(),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    raw = to_strategy_frame(_frame()).iloc[:1].copy()
    dates = pd.DatetimeIndex([datetime(9999, 12, 31, 23, 30, tzinfo=UTC)])
    raw["date"] = dates
    raw.index = dates

    with pytest.raises(ValueError, match="interval endpoint must be representable"):
        view.publish_raw("BTC-USDT", "1h", raw)


def test_strategy_view_cuts_analyzed_rows_by_interval_end_and_isolates_pandas_writes() -> None:
    source = _frame()
    view = StrategyDataView(
        InMemoryCandleReader([source]),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    analyzed = to_strategy_frame(source)
    analyzed["signal"] = [1, 2]
    view.publish_analyzed("BTC-USDT", "1h", analyzed)
    analyzed.loc[:, "signal"] = 99

    visible = view.get_analyzed_dataframe(
        "BTC-USDT",
        "1h",
        datetime(2026, 1, 1, 1, tzinfo=UTC),
    )
    visible.loc[:, "signal"] = -1

    assert visible["signal"].tolist() == [-1]
    assert view.get_analyzed_dataframe("BTC-USDT", "1h")["signal"].tolist() == [1, 2]
    latest = view.get_latest_bar(
        "BTC-USDT",
        "1h",
        datetime(2026, 1, 1, 1, tzinfo=UTC),
    )
    assert isinstance(latest, Mapping)
    assert not isinstance(latest, dict)
    assert latest
    assert latest["date"] == datetime(2026, 1, 1, tzinfo=UTC)
    assert latest.get("signal") == 1
    with pytest.raises(TypeError):
        latest["signal"] = 99  # type: ignore[index]


def test_strategy_view_latest_bar_does_not_retain_replaced_analyzed_frame() -> None:
    source = _frame()
    view = StrategyDataView(
        InMemoryCandleReader([source]),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    analyzed = to_strategy_frame(source)
    analyzed["signal"] = [1, 2]
    view.publish_analyzed("BTC-USDT", "1h", analyzed)

    latest = view.get_latest_bar(
        "BTC-USDT",
        "1h",
        datetime(2026, 1, 1, 1, tzinfo=UTC),
    )
    stored = view._analyzed[("BTC-USDT", "1h")].frame  # type: ignore[attr-defined]
    stored_reference = weakref.ref(stored)
    del stored
    view.publish_analyzed("BTC-USDT", "1h", analyzed)
    gc.collect()

    assert latest is not None
    assert latest["signal"] == 1
    assert stored_reference() is None


def test_strategy_view_reads_share_buffers_until_copy_on_write() -> None:
    source = _frame()
    view = StrategyDataView(
        InMemoryCandleReader([source]),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    analyzed = to_strategy_frame(source)
    analyzed["signal"] = [1, 2]
    view.publish_analyzed("BTC-USDT", "1h", analyzed)

    first = view.get_analyzed_dataframe("BTC-USDT", "1h")
    second = view.get_analyzed_dataframe("BTC-USDT", "1h")

    assert np.shares_memory(
        first["signal"].to_numpy(copy=False),
        second["signal"].to_numpy(copy=False),
    )
    first.loc[:, "signal"] = -1
    assert first["signal"].tolist() == [-1, -1]
    assert second["signal"].tolist() == [1, 2]
    assert view.get_analyzed_dataframe("BTC-USDT", "1h")["signal"].tolist() == [1, 2]


def test_strategy_data_proxies_isolate_in_place_signals_over_one_raw_source() -> None:
    source = HistoricalDataSource(
        start_date=datetime(2026, 1, 1, tzinfo=UTC),
        end_date=datetime(2026, 1, 1, 2, tzinfo=UTC),
        data_dir="/nonexistent",
        market_type=MarketType.CRYPTO,
        exchange="example-venue",
        pair_session_map={"BTC-USDT": "always_open"},
    )
    source.dataframes[("BTC-USDT", "1h")] = to_strategy_frame(_frame())
    first = StrategyDataProxy(source)
    second = StrategyDataProxy(source)

    first_analyzed = first.load_ohlcv_data("BTC-USDT", "1h")
    second_analyzed = second.load_ohlcv_data("BTC-USDT", "1h")
    first_analyzed["enter_long"] = [1, 0]
    second_analyzed["enter_long"] = [0, 1]
    first.dataframes[("BTC-USDT", "1h")] = first_analyzed
    second.dataframes[("BTC-USDT", "1h")] = second_analyzed

    assert "enter_long" not in source.dataframes[("BTC-USDT", "1h")]
    assert "enter_long" not in first.load_ohlcv_data("BTC-USDT", "1h")
    assert "enter_long" not in second.load_ohlcv_data("BTC-USDT", "1h")
    assert first.get_analyzed_dataframe("BTC-USDT", "1h")["enter_long"].tolist() == [1, 0]
    assert second.get_analyzed_dataframe("BTC-USDT", "1h")["enter_long"].tolist() == [0, 1]


def test_strategy_data_proxy_does_not_expose_current_candle_open() -> None:
    source = HistoricalDataSource(
        start_date=datetime(2026, 1, 1, tzinfo=UTC),
        end_date=datetime(2026, 1, 1, 2, tzinfo=UTC),
        data_dir="/nonexistent",
        market_type=MarketType.CRYPTO,
        exchange="example-venue",
        pair_session_map={"BTC-USDT": "always_open"},
    )
    proxy = StrategyDataProxy(source)

    assert not hasattr(source, "get_current_candle_open")
    assert not hasattr(proxy, "get_current_candle_open")


def test_strategy_view_rejects_non_exact_timeframe_for_existing_snapshot() -> None:
    class StringSubclass(str):
        pass

    source = _frame()
    view = StrategyDataView(
        InMemoryCandleReader([source]),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    view.publish_analyzed("BTC-USDT", "1h", to_strategy_frame(source))

    with pytest.raises(ValueError, match="timeframe must be a string"):
        view.get_analyzed_dataframe("BTC-USDT", StringSubclass("1h"))


@pytest.mark.parametrize(
    ("method_name", "use_explicit_cutoff"),
    [
        ("get_analyzed_dataframe", False),
        ("get_analyzed_dataframe", True),
        ("get_latest_bar", True),
    ],
)
def test_strategy_view_validates_cutoff_before_missing_snapshot(
    method_name: str,
    use_explicit_cutoff: bool,
) -> None:
    view = StrategyDataView(
        InMemoryCandleReader(),
        clock=lambda: datetime(2026, 1, 1),
    )

    method = getattr(view, method_name)
    arguments = (datetime(2026, 1, 1),) if use_explicit_cutoff else ()
    with pytest.raises(ValueError, match="aware UTC"):
        method("MISSING", "1h", *arguments)


def test_strategy_view_rejects_invalid_canonical_ohlcv_on_publish() -> None:
    source = _frame()
    view = StrategyDataView(
        InMemoryCandleReader([source]),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    analyzed = to_strategy_frame(source)
    analyzed.loc[analyzed.index[-1], "high"] = 1

    with pytest.raises(ValueError, match="OHLC"):
        view.publish_analyzed("BTC-USDT", "1h", analyzed)


def test_strategy_view_rejects_analyzed_frames_that_drop_a_raw_candle_row() -> None:
    source = _frame()
    view = StrategyDataView(
        InMemoryCandleReader([source]),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    view.load_ohlcv_data("BTC-USDT", "1h")
    analyzed = to_strategy_frame(source).iloc[:-1]

    with pytest.raises(ValueError, match="raw candle rows"):
        view.publish_analyzed("BTC-USDT", "1h", analyzed)


def test_strategy_view_rejects_analyzed_frames_that_append_a_candle_row() -> None:
    source = _frame()
    view = StrategyDataView(
        InMemoryCandleReader([source]),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    view.load_ohlcv_data("BTC-USDT", "1h")
    analyzed = to_strategy_frame(_frame(3))

    with pytest.raises(ValueError, match="raw candle rows"):
        view.publish_analyzed("BTC-USDT", "1h", analyzed)


def test_strategy_view_rejects_analyzed_frames_reindexed_off_the_raw_candles() -> None:
    source = _frame()
    view = StrategyDataView(
        InMemoryCandleReader([source]),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    view.load_ohlcv_data("BTC-USDT", "1h")
    analyzed = to_strategy_frame(source)
    shifted = analyzed.index + timedelta(days=1)
    analyzed.index = shifted
    analyzed["date"] = shifted

    with pytest.raises(ValueError, match="raw candle rows"):
        view.publish_analyzed("BTC-USDT", "1h", analyzed)


def test_strategy_view_rejects_analyzed_frames_with_unusable_column_names() -> None:
    source = _frame()
    view = StrategyDataView(
        InMemoryCandleReader([source]),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    view.load_ohlcv_data("BTC-USDT", "1h")
    analyzed = to_strategy_frame(source)
    analyzed[7] = [1, 2]

    with pytest.raises(ValueError, match="exact strings"):
        view.publish_analyzed("BTC-USDT", "1h", analyzed)


def test_strategy_view_rejects_analyzed_frames_with_duplicate_columns() -> None:
    source = _frame()
    view = StrategyDataView(
        InMemoryCandleReader([source]),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    view.load_ohlcv_data("BTC-USDT", "1h")
    analyzed = to_strategy_frame(source)
    duplicated = pd.concat([analyzed, analyzed["close"]], axis=1)

    with pytest.raises(ValueError, match="unique"):
        view.publish_analyzed("BTC-USDT", "1h", duplicated)


def test_strategy_view_never_holds_a_raw_candle_column_it_cannot_trust() -> None:
    # An integer wider than int64 once made a valid candle whose projected
    # column landed in object dtype, which the callback shape does not accept.
    # A frame now holds float64 columns and refuses an integer no float64
    # holds, so no such raw reaches the view to be laundered into it.
    with pytest.raises(SpecValidationError, match="exactly representable"):
        CandleFrame(
            "BTC-USDT",
            timedelta(hours=1),
            [
                {
                    "open_time": datetime(2026, 1, 1, hour, tzinfo=UTC),
                    "open": 10**30,
                    "high": 10**30,
                    "low": 10**30,
                    "close": 10**30,
                    "volume": 10,
                }
                for hour in range(2)
            ],
        )


def test_strategy_view_rejects_a_reader_that_breaks_its_declared_return_type() -> None:
    class LyingReader:
        def read_candles(self, *args, **kwargs):
            return "not a candle frame"

    view = StrategyDataView(
        LyingReader(),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )

    with pytest.raises(ValueError, match="must return a CandleFrame"):
        view.load_ohlcv_data("BTC-USDT", "1h")


def test_in_memory_reader_rejects_frames_it_would_have_to_trust() -> None:
    class FrameLike:
        instrument_id = "BTC-USDT"
        timeframe = timedelta(hours=1)
        candles = [{"open_time": datetime(2026, 1, 1, tzinfo=UTC)}]

    with pytest.raises(ValueError, match="must be CandleFrame"):
        InMemoryCandleReader([FrameLike()])


def test_strategy_view_reports_an_unusable_publish_argument_before_reader_work() -> None:
    class UnusedReader:
        def read_candles(self, *args, **kwargs):
            raise AssertionError("an unusable frame must be reported first")

    view = StrategyDataView(
        UnusedReader(),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )

    with pytest.raises(ValueError, match="must be a pandas DataFrame"):
        view.publish_analyzed("BTC-USDT", "1h", "nope")  # type: ignore[arg-type]


def test_strategy_view_rejects_valid_but_changed_raw_candle_values() -> None:
    source = _frame()
    view = StrategyDataView(
        InMemoryCandleReader([source]),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    analyzed = to_strategy_frame(source)
    analyzed.loc[analyzed.index[-1], "close"] = 107.0

    with pytest.raises(ValueError, match="raw candle"):
        view.publish_analyzed("BTC-USDT", "1h", analyzed)


class _AnalyzedSubclass(pd.DataFrame):
    """A frame the trusted path declines, so it is judged after validation."""

    @property
    def _constructor(self):
        return _AnalyzedSubclass


@pytest.mark.parametrize("frame_type", [pd.DataFrame, _AnalyzedSubclass])
def test_strategy_view_judges_raw_candles_alike_on_either_publish_path(frame_type) -> None:
    source = _frame()
    view = StrategyDataView(
        InMemoryCandleReader([source]),
        clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC),
    )
    loaded = view.load_ohlcv_data("BTC-USDT", "1h")

    preserved = frame_type(loaded.copy())
    preserved["signal"] = [1, 2]
    view.publish_analyzed("BTC-USDT", "1h", preserved)
    published = view.get_analyzed_dataframe("BTC-USDT", "1h")
    assert published["signal"].tolist() == [1, 2]
    assert published.index.equals(loaded.index)

    changed = frame_type(loaded.copy())
    changed.loc[changed.index[-1], "close"] = 107.0
    with pytest.raises(ValueError, match="must preserve raw candle field close$"):
        view.publish_analyzed("BTC-USDT", "1h", changed)

    dropped = frame_type(loaded.iloc[:-1].copy())
    with pytest.raises(ValueError, match="must preserve the raw candle rows$"):
        view.publish_analyzed("BTC-USDT", "1h", dropped)


def _open_interest(count: int = 3) -> MarketSeriesFrame:
    return open_interest_series(count=count)


def test_strategy_view_bounds_open_interest_by_the_series_timeframe_not_the_candles() -> None:
    view = StrategyDataView(
        InMemoryCandleReader([_frame()]),
        clock=lambda: datetime(2026, 1, 1, 8, tzinfo=UTC),
        series_reader=InMemoryMarketSeriesReader([_open_interest()]),
    )

    visible = view.load_oi_data("BTC-USDT", "4h")

    # The view's candles are hourly, but a 4h open-interest row is knowable only
    # once its own 4h interval has ended.
    assert visible["date"].tolist() == [
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 1, 4, tzinfo=UTC),
    ]


def test_strategy_view_without_a_series_reader_has_no_open_interest_capability() -> None:
    view = StrategyDataView(
        InMemoryCandleReader([_frame()]),
        clock=lambda: datetime(2026, 1, 1, 8, tzinfo=UTC),
    )

    with pytest.raises(ValueError, match="open-interest"):
        view.load_oi_data("BTC-USDT", "4h")


def test_strategy_view_reports_a_declared_series_it_cannot_find() -> None:
    view = StrategyDataView(
        InMemoryCandleReader([_frame()]),
        clock=lambda: datetime(2026, 1, 1, 8, tzinfo=UTC),
        series_reader=InMemoryMarketSeriesReader([_open_interest()]),
    )

    # Silently returning an empty frame would let a strategy's entry filter go
    # dark while the run still reports success.
    with pytest.raises(ValueError, match="no open_interest series"):
        view.load_oi_data("ETH-USDT", "4h")


def test_strategy_view_serves_taker_volume_under_the_same_rule() -> None:
    series = MarketSeriesFrame(
        "BTC-USDT",
        "taker_volume",
        timedelta(hours=1),
        pd.DataFrame(
            {
                "date": [
                    datetime(2026, 1, 1, 0, tzinfo=UTC),
                    datetime(2026, 1, 1, 1, tzinfo=UTC),
                ],
                "taker_buy_volume": [10.0, 20.0],
            }
        ),
    )
    view = StrategyDataView(
        InMemoryCandleReader([_frame()]),
        clock=lambda: datetime(2026, 1, 1, 1, tzinfo=UTC),
        series_reader=InMemoryMarketSeriesReader([series]),
    )

    visible = view.load_taker_volume_data("BTC-USDT", "1h")

    assert visible["taker_buy_volume"].tolist() == [10.0]


def _latest_bar_view(count: int = 4) -> tuple[StrategyDataView, pd.DataFrame]:
    source = _frame(count)
    view = StrategyDataView(
        InMemoryCandleReader([source]),
        clock=lambda: datetime(2026, 1, 1, count, tzinfo=UTC),
    )
    analyzed = to_strategy_frame(source)
    analyzed["signal"] = list(range(count))
    view.publish_analyzed("BTC-USDT", "1h", analyzed)
    return view, analyzed


def test_latest_bar_repeats_the_same_answer_for_the_same_snapshot_and_cutoff() -> None:
    view, _analyzed = _latest_bar_view()
    at = datetime(2026, 1, 1, 2, tzinfo=UTC)

    first = view.get_latest_bar("BTC-USDT", "1h", at)
    again = view.get_latest_bar("BTC-USDT", "1h", datetime(2026, 1, 1, 2, tzinfo=UTC))

    assert first is not None
    assert first["signal"] == 1
    assert again is first


def test_latest_bar_never_answers_a_later_or_earlier_cutoff_from_memory() -> None:
    """Moving the clock either way must read the snapshot again, never a remembered row."""

    view, _analyzed = _latest_bar_view()

    def signal(hour: int) -> object:
        row = view.get_latest_bar("BTC-USDT", "1h", datetime(2026, 1, 1, hour, tzinfo=UTC))
        return None if row is None else row["signal"]

    assert [signal(hour) for hour in (2, 3, 3, 1, 0, 4, 2)] == [1, 2, 2, 0, None, 3, 1]


def test_latest_bar_reads_a_republished_snapshot_at_a_remembered_cutoff() -> None:
    view, analyzed = _latest_bar_view()
    at = datetime(2026, 1, 1, 3, tzinfo=UTC)
    before = view.get_latest_bar("BTC-USDT", "1h", at)

    changed = analyzed.copy()
    changed["signal"] = [10, 11, 12, 13]
    view.publish_analyzed("BTC-USDT", "1h", changed)
    after = view.get_latest_bar("BTC-USDT", "1h", at)

    assert before is not None and before["signal"] == 2
    assert after is not None and after["signal"] == 12


def test_latest_bar_validates_the_cutoff_even_when_it_would_be_remembered() -> None:
    view, _analyzed = _latest_bar_view()
    view.get_latest_bar("BTC-USDT", "1h", datetime(2026, 1, 1, 2, tzinfo=UTC))

    with pytest.raises(Exception, match="current_time"):
        view.get_latest_bar("BTC-USDT", "1h", datetime(2026, 1, 1, 2))


def test_latest_bar_remembers_nothing_for_a_series_never_published() -> None:
    view, _analyzed = _latest_bar_view()

    assert view.get_latest_bar("ETH-USDT", "1h", datetime(2026, 1, 1, 2, tzinfo=UTC)) is None
    assert ("ETH-USDT", "1h") not in view._latest_bars  # type: ignore[attr-defined]


_UNITS = ("s", "ms", "us", "ns")


def _reference_visible_stop(index: pd.DatetimeIndex, duration: timedelta, cutoff: datetime) -> int:
    """The pandas formulation the integer read must reproduce exactly."""

    from ohlryn.strategy.data import _complete_prefix_stop

    return _complete_prefix_stop(index, pd.Timestamp(cutoff) - duration)


def _snapshot(opens: list[datetime], unit: str, duration: timedelta):
    from ohlryn.strategy.data import _AnalyzedSnapshot

    index = pd.DatetimeIndex(opens).as_unit(unit)
    frame = pd.DataFrame({"signal": range(len(index))}, index=index)
    return _AnalyzedSnapshot(frame, duration), index


@pytest.mark.parametrize("unit", _UNITS)
@pytest.mark.parametrize(
    "opens",
    [
        # Sub-unit offsets: a coarse index truncates what finer cutoffs can see.
        [datetime(2026, 1, 1, 0, 0, 0, micro, tzinfo=UTC) for micro in (0, 400_000, 999_999)],
        # Before the epoch, where truncation and flooring differ.
        [datetime(1969, 12, 31, 23, 59, 59, micro, tzinfo=UTC) for micro in (0, 500_000, 999_000)],
        [datetime(1970, 1, 1, tzinfo=UTC) + timedelta(hours=hour) for hour in (-2, -1, 0, 1)],
    ],
)
@pytest.mark.parametrize("duration", [timedelta(hours=1), timedelta(microseconds=1), timedelta(0)])
def test_visible_stop_matches_the_pandas_cutoff_at_every_boundary(unit, opens, duration) -> None:
    from ohlryn.strategy.data import _visible_stop

    snapshot, index = _snapshot(opens, unit, duration)
    cutoffs = {datetime.min.replace(tzinfo=UTC), datetime.max.replace(tzinfo=UTC)}
    for open_time in opens:
        for close in (open_time + duration, open_time):
            for step in (-1_000_001, -1_000, -1, 0, 1, 999, 1_000, 1_000_000):
                cutoffs.add(close + timedelta(microseconds=step))

    for cutoff in sorted(cutoffs):
        expected = _reference_visible_stop(index, duration, cutoff)
        assert _visible_stop(snapshot, cutoff) == expected, cutoff


@pytest.mark.parametrize("unit", ("s", "ms", "us"))
def test_visible_stop_matches_the_pandas_cutoff_across_the_datetime_range(unit) -> None:
    from ohlryn.strategy.data import _visible_stop

    opens = [datetime(year, 1, 1, tzinfo=UTC) for year in (1, 2, 1600, 1970, 2262, 2263, 9999)]
    duration = timedelta(days=1)
    snapshot, index = _snapshot(opens, unit, duration)

    for open_time in opens:
        for step in (-1, 0, 1):
            cutoff = open_time + duration + timedelta(microseconds=step)
            expected = _reference_visible_stop(index, duration, cutoff)
            assert _visible_stop(snapshot, cutoff) == expected
    assert _visible_stop(snapshot, datetime.max.replace(tzinfo=UTC)) == len(opens)
    assert _visible_stop(snapshot, datetime.min.replace(tzinfo=UTC)) == 0


@pytest.mark.parametrize("unit", _UNITS)
def test_visible_stop_of_an_empty_snapshot_is_zero(unit) -> None:
    from ohlryn.strategy.data import _visible_stop

    snapshot, _index = _snapshot([], unit, timedelta(hours=1))

    assert _visible_stop(snapshot, datetime(2026, 1, 1, tzinfo=UTC)) == 0


def test_republishing_a_different_resolution_reads_the_new_open_times() -> None:
    """Derived open times belong to one snapshot; a republish never reads the old ones."""

    raw = to_strategy_frame(_frame(3))
    view = StrategyDataView(InMemoryCandleReader(), clock=lambda: datetime.max.replace(tzinfo=UTC))
    at = datetime(2026, 1, 1, 2, tzinfo=UTC)
    view.publish_analyzed("BTC-USDT", "1h", view.publish_raw("BTC-USDT", "1h", raw))
    before = view.get_analyzed_dataframe("BTC-USDT", "1h", at)

    shifted = raw.copy()
    dates = (raw.index + pd.Timedelta(minutes=30)).as_unit("s")
    shifted["date"] = dates
    shifted.index = dates
    view.publish_analyzed("BTC-USDT", "1h", view.publish_raw("BTC-USDT", "1h", shifted))
    after = view.get_analyzed_dataframe("BTC-USDT", "1h", at)

    assert len(before) == 2
    assert len(after) == 1
    assert after.index.unit == "s"


@pytest.mark.parametrize(
    "method", ["load_ohlcv_data", "latest_open_time", "get_analyzed_dataframe", "has_analyzed"]
)
def test_configured_strategy_view_refuses_undeclared_candle_reads_before_reader(method):
    class ForbiddenReader:
        def read_candles(self, *args, **kwargs):
            raise AssertionError("undeclared requests must not reach shared storage")

    view = StrategyDataView(
        ForbiddenReader(), clock=lambda: datetime(2026, 1, 1, tzinfo=UTC), timeframes=("15m", "1h")
    )
    with pytest.raises(ValueError, match="undeclared candle timeframe '4h'"):
        getattr(view, method)("BTC-USDT", "4h")


def test_two_strategy_views_do_not_share_timeframe_authority():
    reader = InMemoryCandleReader([_frame()])
    primary = StrategyDataView(
        reader, clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC), timeframes=("15m",)
    )
    informative = StrategyDataView(
        reader, clock=lambda: datetime(2026, 1, 1, 2, tzinfo=UTC), timeframes=("15m", "1h")
    )
    assert len(informative.load_ohlcv_data("BTC-USDT", "1h")) == 2
    with pytest.raises(ValueError, match="undeclared"):
        primary.load_ohlcv_data("BTC-USDT", "1h")
