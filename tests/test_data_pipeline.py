from datetime import UTC, datetime, timedelta

import pytest

from ohlryn.backtest import SpecValidationError
from ohlryn.calendar import CalendarId, get_calendar
from ohlryn.data import CandleFrame, filter_candles_by_calendar, reaggregate_candles


def test_reaggregation_uses_complete_epoch_aligned_ohlcv_windows() -> None:
    source = CandleFrame(
        "BTC-USDT",
        timedelta(minutes=1),
        [
            {
                "open_time": datetime(2026, 1, 1, 0, minute, tzinfo=UTC),
                "open": 100 + minute,
                "high": 110 + minute,
                "low": 90 + minute,
                "close": 105 + minute,
                "volume": minute + 1,
            }
            for minute in range(7)
        ],
    )

    result = reaggregate_candles(source, timedelta(minutes=5))

    assert result is not None
    assert result.timeframe == timedelta(minutes=5)
    assert len(result.candles) == 1
    candle = result.candles[0]
    assert candle.open_time == datetime(2026, 1, 1, tzinfo=UTC)
    assert (candle.open, candle.high, candle.low, candle.close, candle.volume) == (
        100,
        114,
        90,
        109,
        15,
    )


def test_reaggregation_does_not_synthesize_gap_or_partial_windows() -> None:
    source = CandleFrame(
        "BTC-USDT",
        timedelta(minutes=1),
        [
            {
                "open_time": datetime(2026, 1, 1, 0, minute, tzinfo=UTC),
                "open": 100,
                "high": 110,
                "low": 90,
                "close": 105,
                "volume": 1,
            }
            for minute in (0, 1, 3, 4)
        ],
    )

    assert reaggregate_candles(source, timedelta(minutes=5)) is None
    with pytest.raises(SpecValidationError, match="integer multiple"):
        reaggregate_candles(source, timedelta(seconds=90))


def test_reaggregation_supports_epoch_aligned_candles_before_1970() -> None:
    source = CandleFrame(
        "BTC-USDT",
        timedelta(minutes=1),
        [
            {
                "open_time": datetime(1969, 12, 31, 23, minute, tzinfo=UTC),
                "open": 100,
                "high": 110,
                "low": 90,
                "close": 105,
                "volume": 1,
            }
            for minute in range(55, 60)
        ],
    )

    result = reaggregate_candles(source, timedelta(minutes=5))

    assert result is not None
    assert result.candles[0].open_time == datetime(1969, 12, 31, 23, 55, tzinfo=UTC)


def test_candle_frame_calendar_filter_preserves_domain_identity() -> None:
    source = CandleFrame(
        "BTC-USDT",
        timedelta(minutes=15),
        [
            {
                "open_time": timestamp,
                "open": 100,
                "high": 110,
                "low": 90,
                "close": 105,
                "volume": 1,
            }
            for timestamp in (
                datetime(2026, 3, 2, 14, 15, tzinfo=UTC),
                datetime(2026, 3, 2, 14, 30, tzinfo=UTC),
            )
        ],
    )

    result = filter_candles_by_calendar(source, get_calendar(CalendarId.US_RTH))

    assert result is not None
    assert result.instrument_id == source.instrument_id
    assert result.timeframe == source.timeframe
    assert result.candles == (source.candles[1],)
