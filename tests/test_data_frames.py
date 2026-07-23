from datetime import UTC, datetime, timedelta

import pandas as pd

from ohlryn.data import CandleFrame, to_strategy_frame


def test_strategy_frame_uses_date_column_and_matching_utc_index() -> None:
    source = CandleFrame(
        "BTC-USDT",
        timedelta(minutes=5),
        [
            {
                "open_time": datetime(2026, 1, 1, 0, minute, tzinfo=UTC),
                "open": 100,
                "high": 110,
                "low": 90,
                "close": 105,
                "volume": 12,
            }
            for minute in (0, 5)
        ],
    )

    result = to_strategy_frame(source)

    assert list(result.columns) == ["date", "open", "high", "low", "close", "volume"]
    assert isinstance(result.index, pd.DatetimeIndex)
    assert str(result.index.tz) == "UTC"
    assert result.index.is_monotonic_increasing
    assert result.index.is_unique
    assert result.index.equals(pd.DatetimeIndex(result["date"]))
