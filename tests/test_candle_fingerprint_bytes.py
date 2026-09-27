"""The candle fingerprint's canonical bytes, held against the generic builder.

`CandleFrame._canonical_json_bytes` spells the frame directly instead of
building a nested payload and walking it. The walk it replaced is kept here,
verbatim, as the oracle: the fingerprint is recorded in every published
artifact, so the specialized spelling has to produce the same bytes -- and so
the same SHA-256 -- for every frame the contract admits, and refuse what the
generic walk refused.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest

from ohlryn._validation import (
    SpecValidationError,
    _require_bounded_integer,
    _require_exact_utf8_string,
    _require_nesting_depth,
)
from ohlryn.data.candles import (
    CANDLE_SCHEMA_VERSION,
    Candle,
    CandleFrame,
    _canonical_utc_timestamp,
    _timeframe_microseconds,
)

# --- the generic builder, as it stood before the specialized spelling --------


def _oracle_bytes(frame: CandleFrame) -> bytes:
    payload = {
        "schema_version": CANDLE_SCHEMA_VERSION,
        "instrument_id": frame.instrument_id,
        "timeframe_microseconds": _timeframe_microseconds(frame.timeframe),
        "candles": [
            {
                "open_time": _canonical_utc_timestamp(candle.open_time),
                "open": candle.open,
                "high": candle.high,
                "low": candle.low,
                "close": candle.close,
                "volume": candle.volume,
            }
            for candle in cast(tuple[Candle, ...], frame.candles)
        ],
    }
    return json.dumps(
        _oracle_canonicalize(payload),
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()


def _oracle_canonicalize(value: object, parent_depth: int = 0) -> object:
    if isinstance(value, Mapping):
        container_depth = parent_depth + 1
        _require_nesting_depth(container_depth)
        return {
            _require_exact_utf8_string(key, "candle fingerprint object key"): _oracle_canonicalize(
                item, container_depth
            )
            for key, item in value.items()
        }
    if isinstance(value, tuple | list):
        container_depth = parent_depth + 1
        _require_nesting_depth(container_depth)
        return [_oracle_canonicalize(item, container_depth) for item in value]
    if type(value) is int:
        return _require_bounded_integer(value, "candle fingerprint integer")
    if type(value) is float:
        if not math.isfinite(value):
            raise SpecValidationError("candle fingerprint values must contain only finite numbers")
        if value.is_integer():
            return _require_bounded_integer(int(value), "candle fingerprint integer")
    if type(value) is str:
        return _require_exact_utf8_string(value, "candle fingerprint string")
    return value


# --- frames ------------------------------------------------------------------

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
    10**100,
    -(10**511),
    2**53 + 1,
    float(2**63),
]


def _envelope(rng: random.Random, values: list[int | float]) -> dict[str, int | float]:
    picked = [rng.choice(values) for _ in range(2)]
    # Python compares ints and floats exactly; converting a 512-digit int to
    # float to order it would overflow.
    low = min(picked)
    high = max(picked)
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
        *(rng.randrange(-(10**20), 10**20) for _ in range(4)),
    ]
    return CandleFrame(
        instrument_id,
        timeframe,
        [
            Candle(open_time=start + timeframe * index, **_envelope(rng, values))
            for index in range(count)
        ],
    )


@pytest.mark.parametrize(
    "instrument_id",
    [
        "BTC/USDT:USDT",
        "비트코인-KRW",
        'quote"back\\slash',
        "tab\tnewline\ncontrol\x01del\x7f",
        "emoji-🚀",
    ],
)
@pytest.mark.parametrize("seed", range(4))
def test_the_specialized_bytes_are_the_generic_bytes(instrument_id: str, seed: int) -> None:
    frame = _frame(random.Random(seed), instrument_id, 300)

    expected = _oracle_bytes(frame)

    assert frame._canonical_json_bytes() == expected
    assert frame.fingerprint() == hashlib.sha256(expected).hexdigest()


def test_the_extreme_instants_spell_the_same() -> None:
    first = CandleFrame(
        "X",
        timedelta(microseconds=1),
        [Candle(datetime(1, 1, 1, tzinfo=UTC), 1, 1, 1, 1, 1)],
    )
    last = CandleFrame(
        "X",
        timedelta(microseconds=1),
        [Candle(datetime(9999, 12, 31, 23, 59, 59, 999_998, tzinfo=UTC), 1, 1, 1, 1, 1)],
    )

    for frame in (first, last):
        assert frame._canonical_json_bytes() == _oracle_bytes(frame)


def test_a_slice_spells_the_same_as_a_frame_of_its_candles() -> None:
    frame = _frame(random.Random(9), "BTC", 50)
    sliced = frame._slice(10, 20)

    assert sliced._canonical_json_bytes() == _oracle_bytes(sliced)


def test_the_published_pin_still_holds() -> None:
    # The digest `test_candles` pins, restated against the specialized path.
    frame = CandleFrame(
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

    assert frame._canonical_json_bytes() == _oracle_bytes(frame)


def test_an_instrument_id_the_generic_walk_refused_is_still_refused() -> None:
    frame = CandleFrame(
        "ok", timedelta(minutes=1), [Candle(datetime(2026, 1, 1, tzinfo=UTC), 1, 1, 1, 1, 1)]
    )
    object.__setattr__(frame, "instrument_id", "bad-\ud800")

    with pytest.raises(SpecValidationError):
        _oracle_bytes(frame)
    with pytest.raises(SpecValidationError):
        frame._canonical_json_bytes()
