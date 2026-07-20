from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone, tzinfo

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


def test_candle_normalizes_zero_offset_utc_and_uses_half_open_interval() -> None:
    from ohlryn.backtest.candles import Candle

    candle = Candle(**_candle(open_time=datetime(2026, 1, 1, tzinfo=timezone(timedelta(0)))))

    assert candle.open_time.tzinfo is UTC
    assert candle.interval(timedelta(minutes=5)) == (
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 1, 0, 5, tzinfo=UTC),
    )
    with pytest.raises(FrozenInstanceError):
        candle.close = 99  # type: ignore[misc]


@pytest.mark.parametrize(
    "timestamp",
    [
        datetime(2026, 1, 1),
        datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=9))),
    ],
)
def test_candle_rejects_naive_and_non_utc_timestamps(timestamp: datetime) -> None:
    from ohlryn.backtest.candles import Candle

    with pytest.raises(SpecValidationError, match="open_time.*UTC"):
        Candle(**_candle(open_time=timestamp))


@pytest.mark.parametrize(
    "timestamp",
    [datetime(2026, 1, 1, tzinfo=_RaisingOffsetTimezone())],
)
def test_candle_normalizes_custom_timezone_failures(timestamp: datetime) -> None:
    from ohlryn.backtest.candles import Candle

    with pytest.raises(SpecValidationError, match="open_time.*UTC"):
        Candle(**_candle(open_time=timestamp))


def test_candle_normalizes_raising_tzinfo_property() -> None:
    from ohlryn.backtest.candles import Candle

    timestamp = _RaisingTzinfoProperty(2026, 1, 1, tzinfo=UTC)

    with pytest.raises(SpecValidationError, match="open_time.*UTC"):
        Candle(**_candle(open_time=timestamp))


@pytest.mark.parametrize(
    "timestamp",
    [
        _RaisingAstimezone(2026, 1, 1, 2, 3, 4, 5, tzinfo=UTC, fold=1),
        _RewritingAstimezone(2026, 1, 1, 2, 3, 4, 5, tzinfo=UTC, fold=1),
        datetime(2026, 1, 1, 2, 3, 4, 5, tzinfo=_StableZeroOffsetTimezone(), fold=1),
    ],
)
def test_candle_detaches_original_fields_without_trusting_astimezone(
    timestamp: datetime,
) -> None:
    from ohlryn.backtest.candles import Candle

    candle = Candle(**_candle(open_time=timestamp))

    assert type(candle.open_time) is datetime
    assert candle.open_time == datetime(2026, 1, 1, 2, 3, 4, 5, tzinfo=UTC, fold=1)
    assert candle.open_time.tzinfo is UTC
    assert candle.open_time.fold == 1


@pytest.mark.parametrize("timezone_type", [_StatefulOffsetTimezone, _ChangingOffsetTimezone])
def test_candle_checks_custom_zero_offset_exactly_once(
    timezone_type: type[tzinfo],
) -> None:
    from ohlryn.backtest.candles import Candle

    custom_timezone = timezone_type()
    timestamp = datetime(2026, 1, 1, 2, 3, 4, 5, tzinfo=custom_timezone)

    candle = Candle(**_candle(open_time=timestamp))

    assert custom_timezone.calls == 1  # type: ignore[attr-defined]
    assert candle.open_time == datetime(2026, 1, 1, 2, 3, 4, 5, tzinfo=UTC)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("open", True, "open must be a finite number"),
        ("high", float("inf"), "high must be a finite number"),
        ("low", float("nan"), "low must be a finite number"),
        ("close", "105", "close must be a finite number"),
        ("volume", -1, "volume must not be negative"),
    ],
)
def test_candle_rejects_invalid_numeric_values(field: str, value: object, message: str) -> None:
    from ohlryn.backtest.candles import Candle

    with pytest.raises(SpecValidationError, match=message):
        Candle(**_candle(**{field: value}))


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
    from ohlryn.backtest.candles import Candle

    with pytest.raises(SpecValidationError, match="OHLC"):
        Candle(**_candle(**overrides))


def test_candle_interval_requires_a_positive_timedelta() -> None:
    from ohlryn.backtest.candles import Candle

    candle = Candle(**_candle())

    for invalid in (timedelta(0), timedelta(minutes=-1), 300):
        with pytest.raises(SpecValidationError, match="timeframe.*positive timedelta"):
            candle.interval(invalid)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("open_time", "timeframe"),
    [
        (datetime.max.replace(tzinfo=UTC), timedelta(microseconds=1)),
        (datetime(2026, 1, 1, tzinfo=UTC), timedelta.max),
    ],
)
def test_candle_interval_normalizes_unrepresentable_endpoints(
    open_time: datetime, timeframe: timedelta
) -> None:
    from ohlryn.backtest.candles import Candle

    candle = Candle(**_candle(open_time=open_time))

    with pytest.raises(SpecValidationError, match="interval endpoint.*representable"):
        candle.interval(timeframe)


def test_candle_frame_coerces_and_detaches_mapping_rows() -> None:
    from ohlryn.backtest.candles import Candle, CandleFrame

    first = _candle()
    second = _candle(open_time=datetime(2026, 1, 1, 0, 5, tzinfo=UTC), close=106)
    frame = CandleFrame("BTC-USDT", timedelta(minutes=5), [first, second])
    first["close"] = 1

    assert isinstance(frame.candles, tuple)
    assert all(isinstance(candle, Candle) for candle in frame.candles)
    assert frame.candles[0].close == 105
    assert frame.candles[1].open_time == datetime(2026, 1, 1, 0, 5, tzinfo=UTC)
    with pytest.raises(FrozenInstanceError):
        frame.instrument_id = "ETH-USDT"  # type: ignore[misc]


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

    assert len(frame.candles) == 2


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

    assert [candle.open_time.minute for candle in frame.candles] == [0, 15]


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
        == "4ac6546c5fd7438422c35258b680bed6d09942bac0714eca5aa8cd4541430073"
    )


def test_backtest_package_reexports_candle_contracts() -> None:
    from ohlryn import backtest
    from ohlryn.backtest import candles

    assert backtest.CANDLE_SCHEMA_VERSION is candles.CANDLE_SCHEMA_VERSION
    assert backtest.Candle is candles.Candle
    assert backtest.CandleFrame is candles.CandleFrame
