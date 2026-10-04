"""The candle fingerprint's preimage, held against an independent spelling.

A frame is attested by the SHA-256 of its columns: a domain, the instrument and
timeframe, the candle count, the open times as little-endian microseconds, then
open, high, low, close and volume as little-endian float64 (zero written as
positive zero). The run hashes whole columns; the oracle below packs the same
bytes one candle at a time, so the two agreeing is what says the digest is the
one the contract describes -- and a table fingerprinted by columns attests the
same frame its candles would.
"""

from __future__ import annotations

import hashlib
import random
import struct
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from ohlryn._validation import SpecValidationError
from ohlryn.data.candles import (
    CANDLE_FINGERPRINT_DOMAIN,
    CandleFrame,
    _timeframe_microseconds,
    candle_columns_fingerprint,
)
from ohlryn.data.sources.tabular import DataFrameCandleSource

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _row(open_time, open_=1, high=1, low=1, close=1, volume=1):
    return {
        "open_time": open_time,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    }


def _oracle(frame: CandleFrame) -> str:
    count = len(frame)
    identity = frame.instrument_id.encode()
    preimage = bytearray(CANDLE_FINGERPRINT_DOMAIN)
    preimage += struct.pack("<Q", len(identity)) + identity
    preimage += struct.pack("<Q", _timeframe_microseconds(frame.timeframe))
    preimage += struct.pack("<Q", count)
    for index in range(count):
        elapsed = frame.open_time_at(index) - _EPOCH
        preimage += struct.pack("<q", elapsed // timedelta(microseconds=1))
    for name in ("open", "high", "low", "close", "volume"):
        for index in range(count):
            preimage += struct.pack("<d", float(getattr(frame, name)[index]) + 0.0)
    return hashlib.sha256(bytes(preimage)).hexdigest()


_AWKWARD_NUMBERS = [
    0,
    -0.0,
    0.0,
    1,
    -1,
    0.1,
    1e-7,
    5e-324,
    2.2250738585072014e-308,
    1e16,
    1e22,
    1.5e300,
    1.7976931348623157e308,
    123456789.123456789,
    2**53,
    float(2**63),
]


def _envelope(rng: random.Random, values: list[int | float]) -> dict[str, int | float]:
    picked = [rng.choice(values) for _ in range(2)]
    low, high = min(picked), max(picked)
    return {
        "open": rng.choice(picked),
        "close": rng.choice(picked),
        "low": low,
        "high": high,
        "volume": abs(rng.choice(values)) if rng.random() < 0.9 else 0,
    }


def _frame(rng: random.Random, instrument_id: str, count: int) -> CandleFrame:
    timeframe = rng.choice(
        [timedelta(minutes=1), timedelta(hours=4), timedelta(days=7, microseconds=3)]
    )
    start = datetime(2019, 9, 8, 18, 0, 0, rng.randrange(1_000_000), tzinfo=UTC)
    values: list[int | float] = [
        *_AWKWARD_NUMBERS,
        *(rng.uniform(-1e6, 1e6) for _ in range(8)),
        *(rng.randrange(-(2**53), 2**53) for _ in range(4)),
    ]
    return CandleFrame(
        instrument_id,
        timeframe,
        [
            {"open_time": start + timeframe * index, **_envelope(rng, values)}
            for index in range(count)
        ],
    )


def _table(frame: CandleFrame) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.DatetimeIndex([frame.open_time_at(index) for index in range(len(frame))]),
            **{
                name: getattr(frame, name).tolist()
                for name in ("open", "high", "low", "close", "volume")
            },
        }
    )


@pytest.mark.parametrize(
    "instrument_id",
    ["BTC/USDT:USDT", "비트코인-KRW", 'quote"back\\slash', "tab\tnewline\ncontrol", "emoji-🚀"],
)
@pytest.mark.parametrize("seed", range(4))
def test_the_fingerprint_is_the_columns_the_contract_describes(
    instrument_id: str, seed: int
) -> None:
    frame = _frame(random.Random(seed), instrument_id, 300)

    assert frame.fingerprint() == _oracle(frame)


@pytest.mark.parametrize("seed", range(4))
def test_a_table_fingerprinted_by_columns_attests_the_frame_its_candles_would(seed: int) -> None:
    frame = _frame(random.Random(seed), "BTC/USDT:USDT", 200)
    source = DataFrameCandleSource(frame.instrument_id, frame.timeframe, _table(frame))

    assert source.fingerprint() == source.load_candles().fingerprint() == frame.fingerprint()


def test_a_shuffled_table_is_sorted_before_it_is_attested() -> None:
    frame = _frame(random.Random(5), "BTC", 50)
    table = _table(frame).sample(frac=1.0, random_state=3)

    assert DataFrameCandleSource("BTC", frame.timeframe, table).fingerprint() == frame.fingerprint()


def test_the_extreme_instants_and_a_slice_attest_as_frames_of_their_candles() -> None:
    first = CandleFrame("X", timedelta(microseconds=1), [_row(datetime(1, 1, 1, tzinfo=UTC))])
    last = CandleFrame(
        "X",
        timedelta(microseconds=1),
        [_row(datetime(9999, 12, 31, 23, 59, 59, 999_998, tzinfo=UTC))],
    )
    frame = _frame(random.Random(9), "BTC", 50)
    sliced = frame._slice(10, 20)

    for item in (first, last, sliced):
        assert item.fingerprint() == _oracle(item)
    # Columns in microseconds hold year 1 and year 9999; nanoseconds would not.
    for item in (first, last):
        moment = item.open_time_at(0).replace(tzinfo=None)
        times = np.array([moment], dtype="datetime64[us]")
        columns = {name: [1.0] for name in ("open", "high", "low", "close", "volume")}
        assert candle_columns_fingerprint("X", item.timeframe, times, columns) == _oracle(item)
    rows = [
        {"open_time": frame.open_time_at(index)}
        | {
            name: float(getattr(frame, name)[index])
            for name in ("open", "high", "low", "close", "volume")
        }
        for index in range(10, 20)
    ]
    assert sliced.fingerprint() == CandleFrame("BTC", frame.timeframe, rows).fingerprint()


def test_every_value_and_the_identity_decide_the_digest() -> None:
    base = _frame(random.Random(11), "BTC", 20)
    table = _table(base)
    reference = DataFrameCandleSource("BTC", base.timeframe, table).fingerprint()
    for name in ("open", "high", "low", "close", "volume"):
        changed = table.copy()
        changed.loc[7, name] = np.nextafter(changed.loc[7, name], np.inf)
        changed.loc[7, "high"] = max(changed.loc[7, ["open", "high", "close"]])
        changed.loc[7, "low"] = min(changed.loc[7, ["open", "low", "close"]])
        assert DataFrameCandleSource("BTC", base.timeframe, changed).fingerprint() != reference, (
            name
        )
    later = table.copy()
    later.loc[19, "date"] = later.loc[19, "date"] + timedelta(microseconds=1)
    assert DataFrameCandleSource("BTC", base.timeframe, later).fingerprint() != reference
    assert DataFrameCandleSource("ETH", base.timeframe, table).fingerprint() != reference
    assert DataFrameCandleSource("BTC", base.timeframe / 2, table).fingerprint() != reference


def test_an_integer_and_the_float_it_equals_and_either_zero_attest_alike() -> None:
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    integers = CandleFrame("A", timedelta(minutes=5), [_row(moment, 100, 110, 90, 105, 0)])
    floats = CandleFrame("A", timedelta(minutes=5), [_row(moment, 100.0, 110.0, 90.0, 105.0, -0.0)])

    assert integers == floats
    assert integers.fingerprint() == floats.fingerprint()


def test_an_integer_a_column_cannot_hold_is_refused_not_rounded() -> None:
    moment = datetime(2026, 1, 1, tzinfo=UTC)

    for value in (2**53 + 1, 10**400):
        with pytest.raises(SpecValidationError, match="exactly representable"):
            CandleFrame("A", timedelta(minutes=5), [_row(moment, 1, value, 1, 1, 1)])
    # An integer column refuses one the same way, rather than rounding it.
    for value in (2**53 + 1, 2**63 - 1):
        with pytest.raises(SpecValidationError, match="exactly representable"):
            candle_columns_fingerprint(
                "A",
                timedelta(minutes=5),
                np.array([moment.replace(tzinfo=None)], dtype="datetime64[us]"),
                {"open": [1], "high": np.array([value]), "low": [1], "close": [1], "volume": [1]},
            )
    # A wide integer that a float64 does hold exactly is held.
    assert (
        candle_columns_fingerprint(
            "A",
            timedelta(minutes=5),
            np.array([moment.replace(tzinfo=None)], dtype="datetime64[us]"),
            {"open": [1], "high": np.array([2**60]), "low": [1], "close": [1], "volume": [1]},
        )
        == CandleFrame("A", timedelta(minutes=5), [_row(moment, 1, 2**60, 1, 1, 1)]).fingerprint()
    )


_TIMES = np.array(
    ["2026-01-01T00:00", "2026-01-01T00:05", "2026-01-01T00:10"], dtype="datetime64[us]"
)
_GOOD = {
    "open": [1.0, 2.0, 3.0],
    "high": [2.0, 3.0, 4.0],
    "low": [0.5, 1.5, 2.5],
    "close": [1.5, 2.5, 3.5],
    "volume": [1.0, 0.0, 2.0],
}


@pytest.mark.parametrize(
    "change,message",
    [
        ({"open": [1.0, np.nan, 3.0]}, "finite"),
        ({"volume": [1.0, -1.0, 2.0]}, "negative"),
        ({"high": [2.0, 1.0, 4.0]}, "envelope"),
        ({"low": [0.5, 2.6, 2.5]}, "envelope"),
    ],
)
def test_columns_are_held_to_the_candle_contract(change, message) -> None:
    with pytest.raises(SpecValidationError, match=message):
        candle_columns_fingerprint("A", timedelta(minutes=5), _TIMES, {**_GOOD, **change})


@pytest.mark.parametrize(
    "times,message",
    [
        (_TIMES[[0, 2, 1]], "ascending"),
        (_TIMES[[0, 0, 1]], "ascending"),
        (
            np.array(
                ["2026-01-01T00:00", "2026-01-01T00:04", "2026-01-01T00:10"], dtype="datetime64[us]"
            ),
            "overlap",
        ),
        (_TIMES.astype("datetime64[ns]") + np.timedelta64(1, "ns"), "microseconds"),
        (_TIMES[:0], "at least one"),
    ],
)
def test_open_times_are_held_to_the_frame_contract(times, message) -> None:
    columns = {name: values[: len(times)] for name, values in _GOOD.items()}
    with pytest.raises(SpecValidationError, match=message):
        candle_columns_fingerprint("A", timedelta(minutes=5), times, columns)


def test_an_instrument_id_that_is_not_utf8_is_refused() -> None:
    with pytest.raises(SpecValidationError):
        candle_columns_fingerprint("bad-\ud800", timedelta(minutes=5), _TIMES, _GOOD)
