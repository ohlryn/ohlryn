from datetime import UTC, datetime, timedelta

from ohlryn.data import CandleFrame, InMemoryCandleReader


def _frame() -> CandleFrame:
    return CandleFrame(
        instrument_id="BTC-USDT",
        timeframe=timedelta(hours=1),
        candles=[
            {
                "open_time": datetime(2026, 1, 1, hour, tzinfo=UTC),
                "open": 100 + hour,
                "high": 110 + hour,
                "low": 90 + hour,
                "close": 105 + hour,
                "volume": 10 + hour,
            }
            for hour in range(3)
        ],
    )


def test_reader_exposes_only_interval_complete_candles() -> None:
    reader = InMemoryCandleReader([_frame()])

    assert (
        reader.read_candles(
            "BTC-USDT",
            timedelta(hours=1),
            as_of=datetime(2026, 1, 1, 0, 59, 59, tzinfo=UTC),
        )
        is None
    )

    visible = reader.read_candles(
        "BTC-USDT",
        timedelta(hours=1),
        as_of=datetime(2026, 1, 1, 1, tzinfo=UTC),
    )

    assert visible is not None
    assert [visible.open_time_at(index) for index in range(len(visible))] == [
        datetime(2026, 1, 1, tzinfo=UTC)
    ]
