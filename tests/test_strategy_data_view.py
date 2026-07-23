from datetime import UTC, datetime, timedelta

import pytest

from ohlryn.data import CandleFrame, InMemoryCandleReader, to_strategy_frame
from ohlryn.strategy import StrategyDataView


def _frame() -> CandleFrame:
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
            for hour in range(2)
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


def test_strategy_view_cuts_analyzed_rows_by_interval_end_and_copies() -> None:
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
    assert latest is not None
    assert latest["date"] == datetime(2026, 1, 1, tzinfo=UTC)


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
