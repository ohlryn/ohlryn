import pickle
from datetime import UTC, datetime, timedelta, timezone, tzinfo

import numpy as np
import pytest

from ohlryn.backtest import SpecValidationError


class _RaisingOffsetTimezone(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        raise RuntimeError("broken offset")

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None


class _StatefulOffsetTimezone(tzinfo):
    def __init__(self) -> None:
        self.calls = 0

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        self.calls += 1
        if self.calls > 1:
            raise RuntimeError("offset changed during normalization")
        return timedelta(0)

    def dst(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)


class _ChangingOffsetTimezone(tzinfo):
    def __init__(self) -> None:
        self.calls = 0

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        self.calls += 1
        if self.calls == 1:
            return timedelta(0)
        return timedelta(hours=1)

    def dst(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)


class _StableZeroOffsetTimezone(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)

    def dst(self, dt: datetime | None) -> timedelta | None:
        return timedelta(0)


class _RaisingAstimezone(datetime):
    def astimezone(self, tz: tzinfo | None = None) -> datetime:
        raise RuntimeError("broken astimezone")


class _RewritingAstimezone(datetime):
    def astimezone(self, tz: tzinfo | None = None) -> datetime:
        return datetime(2000, 1, 1, tzinfo=UTC)


class _RaisingTzinfoProperty(datetime):
    @property
    def tzinfo(self) -> tzinfo | None:
        raise RuntimeError("broken tzinfo property")


def _candle(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "open_time": datetime(2026, 1, 1, tzinfo=UTC),
        "open": 100,
        "high": 110,
        "low": 90,
        "close": 105,
        "volume": 12,
    }
    payload.update(overrides)
    return payload


def _frame(**overrides: object):
    from ohlryn.backtest.candles import CandleFrame

    return CandleFrame("BTC-USDT", timedelta(minutes=5), [_candle(**overrides)])


def test_candle_frame_normalizes_zero_offset_utc_and_is_read_only() -> None:
    frame = _frame(open_time=datetime(2026, 1, 1, tzinfo=timezone(timedelta(0))))

    assert frame.open_time_at(0) == datetime(2026, 1, 1, tzinfo=UTC)
    assert frame.open_time_at(0).tzinfo is UTC
    with pytest.raises(AttributeError):
        frame.close = np.array([99.0])  # type: ignore[misc]
    with pytest.raises(ValueError, match="read-only"):
        frame.close[0] = 99.0


@pytest.mark.parametrize(
    "timestamp",
    [
        datetime(2026, 1, 1),
        datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=9))),
    ],
)
def test_candle_rejects_naive_and_non_utc_timestamps(timestamp: datetime) -> None:
    with pytest.raises(SpecValidationError, match="open_time.*UTC"):
        _frame(open_time=timestamp)


@pytest.mark.parametrize(
    "timestamp",
    [datetime(2026, 1, 1, tzinfo=_RaisingOffsetTimezone())],
)
def test_candle_normalizes_custom_timezone_failures(timestamp: datetime) -> None:
    with pytest.raises(SpecValidationError, match="open_time.*UTC"):
        _frame(open_time=timestamp)


def test_candle_normalizes_raising_tzinfo_property() -> None:
    timestamp = _RaisingTzinfoProperty(2026, 1, 1, tzinfo=UTC)

    with pytest.raises(SpecValidationError, match="open_time.*UTC"):
        _frame(open_time=timestamp)


@pytest.mark.parametrize(
    "timestamp",
    [
        _RaisingAstimezone(2026, 1, 1, 2, 3, 4, 5, tzinfo=UTC, fold=1),
        _RewritingAstimezone(2026, 1, 1, 2, 3, 4, 5, tzinfo=UTC, fold=1),
        datetime(2026, 1, 1, 2, 3, 4, 5, tzinfo=_StableZeroOffsetTimezone(), fold=1),
    ],
)
def test_candle_reads_original_fields_without_trusting_astimezone(
    timestamp: datetime,
) -> None:
    frame = _frame(open_time=timestamp)

    assert type(frame.open_time_at(0)) is datetime
    assert frame.open_time_at(0) == datetime(2026, 1, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert frame.open_time_at(0).tzinfo is UTC


@pytest.mark.parametrize("timezone_type", [_StatefulOffsetTimezone, _ChangingOffsetTimezone])
def test_candle_checks_custom_zero_offset_exactly_once(
    timezone_type: type[tzinfo],
) -> None:
    custom_timezone = timezone_type()
    timestamp = datetime(2026, 1, 1, 2, 3, 4, 5, tzinfo=custom_timezone)

    frame = _frame(open_time=timestamp)

    assert custom_timezone.calls == 1  # type: ignore[attr-defined]
    assert frame.open_time_at(0) == datetime(2026, 1, 1, 2, 3, 4, 5, tzinfo=UTC)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("open", True, "open must be a finite number"),
        ("high", float("inf"), "high must be a finite number"),
        ("low", float("nan"), "low must be a finite number"),
        ("close", "105", "close must be a finite number"),
        ("close", np.float64(105.0), "close must be a finite number"),
        ("volume", -1, "volume must not be negative"),
    ],
)
def test_candle_rejects_invalid_numeric_values(field: str, value: object, message: str) -> None:
    with pytest.raises(SpecValidationError, match=message):
        _frame(**{field: value})


@pytest.mark.parametrize(
    "overrides",
    [
        {"high": 89},
        {"low": 101},
        {"high": 104},
        {"low": 106},
    ],
)
def test_candle_rejects_invalid_ohlc_envelopes(overrides: dict[str, object]) -> None:
    with pytest.raises(SpecValidationError, match="OHLC"):
        _frame(**overrides)


@pytest.mark.parametrize("value", [2**53 + 1, 10**400])
def test_an_integer_a_column_cannot_hold_is_refused_when_the_frame_is_built(value: int) -> None:
    with pytest.raises(SpecValidationError, match="high integers must be exactly representable"):
        _frame(open=1, high=value, low=1, close=1)


def test_candle_frame_holds_columns_detached_from_its_rows() -> None:
    from ohlryn.backtest.candles import CandleFrame

    first = _candle()
    second = _candle(open_time=datetime(2026, 1, 1, 0, 5, tzinfo=UTC), close=106)
    frame = CandleFrame("BTC-USDT", timedelta(minutes=5), [first, second])
    first["close"] = 1

    assert frame.open_time.dtype == np.dtype("datetime64[us]")
    for name in ("open", "high", "low", "close", "volume"):
        assert getattr(frame, name).dtype == np.float64
        assert not getattr(frame, name).flags.writeable
    assert not frame.open_time.flags.writeable
    assert frame.close.tolist() == [105.0, 106.0]
    assert frame.open_time_at(1) == datetime(2026, 1, 1, 0, 5, tzinfo=UTC)
    assert frame.open_time_at(-1) == frame.open_time_at(1)
    with pytest.raises(AttributeError):
        frame.instrument_id = "ETH-USDT"  # type: ignore[misc]


def test_candle_frame_columns_do_not_follow_the_arrays_they_were_built_from() -> None:
    from ohlryn.backtest.candles import CandleFrame

    times = np.array(["2026-01-01T00:00", "2026-01-01T00:05"], dtype="datetime64[us]")
    close = np.array([105.0, 106.0])
    columns = {"open": [100.0, 100.0], "high": [110.0, 110.0], "low": [90.0, 90.0]}
    frame = CandleFrame.from_columns(
        "BTC-USDT", timedelta(minutes=5), times, {**columns, "close": close, "volume": [1, 2]}
    )
    close[0] = 1.0
    times[0] = np.datetime64("2025-01-01T00:00")

    assert frame.close.tolist() == [105.0, 106.0]
    assert frame.open_time_at(0) == datetime(2026, 1, 1, tzinfo=UTC)
    assert frame.volume.dtype == np.float64


def test_a_pickled_frame_comes_back_equal_and_read_only() -> None:
    frame = _frame()

    restored = pickle.loads(pickle.dumps(frame))

    assert restored == frame
    assert restored.fingerprint() == frame.fingerprint()
    assert not restored.close.flags.writeable
    assert not restored.open_time.flags.writeable


_T0 = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        # The earliest faulty row decides, whichever check finds it.
        (
            [_candle(volume=-1), _candle(open_time=_T0 + timedelta(minutes=5), open=float("nan"))],
            "volume must not be negative",
        ),
        (
            [_candle(high=104), _candle(open_time=_T0 + timedelta(minutes=5), volume=-1)],
            "OHLC",
        ),
        # Within a row, the check a row runs first.
        ([_candle(close=float("inf"), volume=-1)], "close must be a finite number"),
        ([_candle(low=float("nan"), high=float("nan"))], "high must be a finite number"),
        ([_candle(volume=-1, high=104)], "volume must not be negative"),
        # Values are checked before the frame's order.
        (
            [_candle(open_time=_T0 + timedelta(minutes=5)), _candle(high=104)],
            "OHLC",
        ),
    ],
)
def test_columns_are_refused_with_the_error_their_rows_raise(
    rows: list[dict[str, object]], message: str
) -> None:
    from ohlryn.backtest.candles import CandleFrame

    with pytest.raises(SpecValidationError, match=message) as from_rows:
        CandleFrame("BTC-USDT", timedelta(minutes=5), rows)
    times = np.array(
        [np.datetime64(row["open_time"].replace(tzinfo=None), "us") for row in rows]  # type: ignore[union-attr]
    )
    columns = {
        name: [float(row[name]) for row in rows]  # type: ignore[arg-type]
        for name in ("open", "high", "low", "close", "volume")
    }
    with pytest.raises(SpecValidationError) as from_columns:
        CandleFrame.from_columns("BTC-USDT", timedelta(minutes=5), times, columns)

    assert str(from_columns.value) == str(from_rows.value)


@pytest.mark.parametrize(
    ("column", "message"),
    [
        ([True], "open must be a finite number"),
        (["100"], "open must be a finite number"),
        ([None], "open must be a finite number"),
        ([[100.0]], "open must have one value per open time"),
        ([100.0, 100.0], "open must have one value per open time"),
    ],
)
def test_a_column_that_is_not_numbers_is_refused_not_coerced(column: object, message: str) -> None:
    from ohlryn.backtest.candles import CandleFrame

    columns = {"open": column, "high": [110.0], "low": [90.0], "close": [105.0], "volume": [1.0]}
    with pytest.raises(SpecValidationError, match=message):
        CandleFrame.from_columns(
            "BTC-USDT",
            timedelta(minutes=5),
            np.array(["2026-01-01T00:00"], dtype="datetime64[us]"),
            columns,
        )


def test_candle_frame_accepts_exactly_touching_intervals_and_tuple_input() -> None:
    from ohlryn.backtest.candles import CandleFrame

    frame = CandleFrame(
        "BTC-USDT",
        timedelta(minutes=5),
        (
            _candle(),
            _candle(open_time=datetime(2026, 1, 1, 0, 5, tzinfo=UTC)),
        ),
    )

    assert len(frame) == 2


def test_candle_frame_rejects_one_microsecond_overlap() -> None:
    from ohlryn.backtest.candles import CandleFrame

    with pytest.raises(SpecValidationError, match="must not overlap"):
        CandleFrame(
            "BTC-USDT",
            timedelta(minutes=5),
            [
                _candle(),
                _candle(open_time=datetime(2026, 1, 1, 0, 4, 59, 999999, tzinfo=UTC)),
            ],
        )


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([], "at least one candle"),
        (
            [_candle(), _candle(open_time=datetime(2026, 1, 1, tzinfo=UTC))],
            "strictly ascending and unique",
        ),
        (
            [
                _candle(open_time=datetime(2026, 1, 1, 0, 5, tzinfo=UTC)),
                _candle(open_time=datetime(2026, 1, 1, tzinfo=UTC)),
            ],
            "strictly ascending and unique",
        ),
    ],
)
def test_candle_frame_rejects_empty_duplicate_and_out_of_order_rows(
    rows: list[dict[str, object]], message: str
) -> None:
    from ohlryn.backtest.candles import CandleFrame

    with pytest.raises(SpecValidationError, match=message):
        CandleFrame("BTC-USDT", timedelta(minutes=5), rows)


def test_candle_frame_preserves_gaps_without_filling_or_sorting() -> None:
    from ohlryn.backtest.candles import CandleFrame

    frame = CandleFrame(
        "BTC-USDT",
        timedelta(minutes=5),
        [
            _candle(),
            _candle(open_time=datetime(2026, 1, 1, 0, 15, tzinfo=UTC)),
        ],
    )

    assert [frame.open_time_at(index).minute for index in range(len(frame))] == [0, 15]


@pytest.mark.parametrize(
    ("open_time", "timeframe"),
    [
        (datetime.max.replace(tzinfo=UTC), timedelta(microseconds=1)),
        (datetime(2026, 1, 1, tzinfo=UTC), timedelta.max),
    ],
)
def test_candle_frame_fails_fast_on_unrepresentable_interval_endpoints(
    open_time: datetime, timeframe: timedelta
) -> None:
    from ohlryn.backtest.candles import CandleFrame

    with pytest.raises(SpecValidationError, match="interval endpoint.*representable"):
        CandleFrame("BTC-USDT", timeframe, [_candle(open_time=open_time)])


@pytest.mark.parametrize(
    ("instrument_id", "timeframe", "message"),
    [
        ("", timedelta(minutes=5), "instrument_id must be a non-empty string"),
        ("BTC-USDT", timedelta(0), "timeframe must be a positive timedelta"),
        ("BTC-USDT", timedelta(minutes=-5), "timeframe must be a positive timedelta"),
        ("BTC-USDT", 300, "timeframe must be a positive timedelta"),
    ],
)
def test_candle_frame_rejects_invalid_identity_or_timeframe(
    instrument_id: str, timeframe: object, message: str
) -> None:
    from ohlryn.backtest.candles import CandleFrame

    with pytest.raises(SpecValidationError, match=message):
        CandleFrame(instrument_id, timeframe, [_candle()])  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "row",
    [
        {key: value for key, value in _candle().items() if key != "volume"},
        {**_candle(), "trade_count": 3},
    ],
)
def test_candle_frame_rejects_incomplete_or_extended_mapping_rows(
    row: dict[str, object],
) -> None:
    from ohlryn.backtest.candles import CandleFrame

    with pytest.raises(SpecValidationError, match="candle.*(requires|unknown field)"):
        CandleFrame("BTC-USDT", timedelta(minutes=5), [row])


def test_candle_frame_fingerprint_is_deterministic_and_numeric_canonical() -> None:
    from ohlryn.backtest.candles import CandleFrame

    integer_frame = CandleFrame("BTC-USDT", timedelta(minutes=5), [_candle()])
    float_frame = CandleFrame(
        "BTC-USDT",
        timedelta(minutes=5),
        [_candle(open=100.0, high=110.0, low=90.0, close=105.0, volume=12.0)],
    )

    assert integer_frame == float_frame
    assert integer_frame.fingerprint() == float_frame.fingerprint()
    assert (
        integer_frame.fingerprint()
        == "6f3b64cd3d96b4b01e2ff45f204c5de552258ba87b500f272915526db3aac07a"
    )


def test_backtest_package_reexports_candle_contracts() -> None:
    from ohlryn import backtest
    from ohlryn.backtest import candles

    assert backtest.CandleFrame is candles.CandleFrame
    assert not hasattr(backtest, "Candle")
    assert not hasattr(candles, "Candle")


def test_a_frame_holds_numbers_not_an_object_per_candle() -> None:
    # Six numbers are 48 bytes a candle. An object per candle -- even one
    # sharing the row's floats -- cost several times that, and a live run
    # retains thousands of candles for hundreds of instruments.
    import gc
    import tracemalloc

    from ohlryn.backtest.candles import CandleFrame

    count = 20_000
    rows = [
        _candle(open_time=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=5 * index))
        for index in range(count)
    ]
    gc.collect()
    tracemalloc.start()
    try:
        before, _ = tracemalloc.get_traced_memory()
        frame = CandleFrame("BTC-USDT", timedelta(minutes=5), rows)
        gc.collect()
        held, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(frame) == count
    assert (held - before) / count < 64
