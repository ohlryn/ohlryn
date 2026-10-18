import random
from collections import defaultdict
from datetime import UTC, datetime, timedelta

import numpy as np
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
    assert len(result) == 1
    assert result.open_time_at(0) == datetime(2026, 1, 1, tzinfo=UTC)
    assert [
        float(getattr(result, name)[0]) for name in ("open", "high", "low", "close", "volume")
    ] == [100, 114, 90, 109, 15]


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
    assert result.open_time_at(0) == datetime(1969, 12, 31, 23, 55, tzinfo=UTC)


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
    assert result == source._slice(1, 2)


def _bits(values: list[float]) -> list[int]:
    return np.array(values, dtype=np.float64).view(np.uint64).tolist()


@pytest.mark.parametrize("seed", range(4))
def test_reaggregated_windows_are_the_ones_a_candle_by_candle_fold_gives(seed: int) -> None:
    # Volumes spanning many magnitudes are where the order and kind of addition
    # show; Python's float ``sum`` is the fold windows were always added with.
    rng = random.Random(seed)
    rows = []
    open_time = datetime(1969, 12, 31, 20, tzinfo=UTC)
    for _ in range(3000):
        if rng.random() < 0.02:
            open_time += timedelta(minutes=rng.randint(1, 7))
        low = rng.uniform(1, 1e5)
        high = low * rng.uniform(1, 1.1)
        volume = (
            rng.choice([0.0, -0.0, 1e-9, 1e17, 3.0]) * rng.random()
            if rng.random() < 0.2
            else (10 ** rng.uniform(-6, 12))
        )
        rows.append(
            {
                "open_time": open_time,
                "open": rng.uniform(low, high),
                "high": high,
                "low": low,
                "close": rng.uniform(low, high),
                "volume": abs(volume),
            }
        )
        open_time += timedelta(minutes=1)
    source = CandleFrame("BTC-USDT", timedelta(minutes=1), rows)
    target = timedelta(minutes=rng.choice([5, 15, 60]))

    buckets: dict[int, list[dict[str, object]]] = defaultdict(list)
    span = target // timedelta(microseconds=1)
    for row in rows:
        elapsed = (row["open_time"] - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(  # type: ignore[operator]
            microseconds=1
        )
        buckets[elapsed // span].append(row)
    expected = [
        candles
        for _, candles in sorted(buckets.items())
        if len(candles) == target // source.timeframe
        and all(
            candle["open_time"] == candles[0]["open_time"] + index * source.timeframe  # type: ignore[operator]
            for index, candle in enumerate(candles)
        )
        and (candles[0]["open_time"] - datetime(1970, 1, 1, tzinfo=UTC)) % target == timedelta(0)  # type: ignore[operator]
    ]

    result = reaggregate_candles(source, target)

    assert result is not None and len(result) == len(expected) > 0
    assert _bits(result.open.tolist()) == _bits([c[0]["open"] for c in expected])
    assert _bits(result.close.tolist()) == _bits([c[-1]["close"] for c in expected])
    assert _bits(result.high.tolist()) == _bits([max(r["high"] for r in c) for c in expected])
    assert _bits(result.low.tolist()) == _bits([min(r["low"] for r in c) for c in expected])
    assert _bits(result.volume.tolist()) == _bits([sum(r["volume"] for r in c) for c in expected])


def test_a_window_of_negative_zero_volumes_sums_to_positive_zero() -> None:
    source = CandleFrame(
        "BTC-USDT",
        timedelta(minutes=1),
        [
            {
                "open_time": datetime(2026, 1, 1, 0, minute, tzinfo=UTC),
                "open": 1.0,
                "high": 1.0,
                "low": 1.0,
                "close": 1.0,
                "volume": -0.0,
            }
            for minute in range(5)
        ],
    )

    result = reaggregate_candles(source, timedelta(minutes=5))

    assert result is not None
    assert _bits(result.volume.tolist()) == _bits([sum([-0.0] * 5)]) == _bits([0.0])


def _half_hours(start: str, end: str, *, drop: tuple[str, ...] = ()):
    import pandas as pd

    dates = pd.date_range(start, end, freq="30min", tz="UTC")
    frame = pd.DataFrame(
        {
            "date": dates,
            "open": np.arange(len(dates), dtype=float),
            "high": np.arange(len(dates)) + 0.5,
            "low": np.arange(len(dates)) - 0.5,
            "close": np.arange(len(dates)) + 0.25,
            "volume": 0.1,
        }
    )
    return frame[~frame["date"].isin(pd.DatetimeIndex(drop))].reset_index(drop=True)


def test_session_candles_follow_holidays_early_closes_and_daylight_saving() -> None:
    import pandas as pd

    from ohlryn.data.pipeline import session_candles

    # Thanksgiving week 2025: closed on the 27th, closing at 13:00 on the 28th.
    built, missing = session_candles(
        _half_hours("2025-11-24", "2025-12-02 23:30"),
        timedelta(minutes=30),
        get_calendar(CalendarId.NYSE_RTH),
    )
    assert missing == []
    assert list(built["date"]) == [
        pd.Timestamp(f"2025-11-{day}T14:30Z") for day in (24, 25, 26, 28)
    ] + [pd.Timestamp("2025-12-01T14:30Z"), pd.Timestamp("2025-12-02T14:30Z")]
    friday = built.iloc[3]
    # Seven half hours from 09:30 to 13:00 New York time.
    assert (friday["open"], friday["close"]) == (221.0, 227.25)
    assert (friday["low"], friday["high"]) == (220.5, 227.5)
    assert friday["volume"] == sum([0.1] * 7)
    # The session after the clocks change opens an hour earlier in UTC.
    built, _ = session_candles(
        _half_hours("2025-03-07", "2025-03-11"),
        timedelta(minutes=30),
        get_calendar(CalendarId.NYSE_RTH),
    )
    assert list(built["date"]) == [
        pd.Timestamp("2025-03-07T14:30Z"),
        pd.Timestamp("2025-03-10T13:30Z"),
    ]


def test_a_session_missing_a_source_candle_has_no_candle_and_is_reported() -> None:
    from datetime import date

    from ohlryn.data.pipeline import session_candles

    built, missing = session_candles(
        # The run's data begins and ends mid-session: neither edge is missing.
        _half_hours("2025-11-24T16:00", "2025-11-26T18:00", drop=("2025-11-25T15:00Z",)),
        timedelta(minutes=30),
        get_calendar(CalendarId.NYSE_RTH),
    )
    assert built.empty
    assert missing == [date(2025, 11, 25)]
