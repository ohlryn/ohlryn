from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from ohlryn.data import CandleFrame, to_strategy_frame, validate_strategy_frame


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


def test_strategy_frame_rejects_duplicate_extension_columns() -> None:
    frame = to_strategy_frame(
        CandleFrame(
            "BTC-USDT",
            timedelta(minutes=5),
            [
                {
                    "open_time": datetime(2026, 1, 1, tzinfo=UTC),
                    "open": 100,
                    "high": 110,
                    "low": 90,
                    "close": 105,
                    "volume": 12,
                }
            ],
        )
    )
    frame["signal"] = 1
    frame.insert(len(frame.columns), "signal", 2, allow_duplicates=True)

    with pytest.raises(ValueError, match="columns must be unique"):
        validate_strategy_frame(frame)


def test_strategy_frame_rejects_non_string_extension_columns() -> None:
    frame = to_strategy_frame(
        CandleFrame(
            "BTC-USDT",
            timedelta(minutes=5),
            [
                {
                    "open_time": datetime(2026, 1, 1, tzinfo=UTC),
                    "open": 100,
                    "high": 110,
                    "low": 90,
                    "close": 105,
                    "volume": 12,
                }
            ],
        )
    )
    frame[1] = 1

    with pytest.raises(ValueError, match="column names must be exact strings"):
        validate_strategy_frame(frame)


def test_strategy_frame_validation_uses_copy_on_write_snapshot() -> None:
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
    frame = to_strategy_frame(source)

    validated = validate_strategy_frame(frame)

    assert np.shares_memory(
        frame["close"].to_numpy(copy=False),
        validated["close"].to_numpy(copy=False),
    )
    validated.loc[:, "close"] = 101
    assert validated["close"].tolist() == [101, 101]
    assert frame["close"].tolist() == [105, 105]
