"""Immutable, storage-agnostic candle input contracts."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, cast

import numpy as np
import numpy.typing as npt

from ohlryn._validation import (
    SpecValidationError,
    _require_exact_utf8_string,
    _require_finite_number,
    _require_mapping,
    _require_nonempty_string,
    _validate_mapping_fields,
    require_utc_datetime,
)

CANDLE_SCHEMA_VERSION = 1
_CANDLE_FIELDS = {"open_time", "open", "high", "low", "close", "volume"}
# The fingerprint's domain: what the digest is of, so it cannot be mistaken for any
# other SHA-256 the run records. Bumping it is how a change of preimage is announced.
CANDLE_FINGERPRINT_DOMAIN = b"ohlryn.candle-frame.columns.v1\0"
_PRICE_COLUMNS = ("open", "high", "low", "close", "volume")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Candle:
    """One UTC OHLCV observation over a caller-supplied half-open interval."""

    open_time: datetime
    open: int | float
    high: int | float
    low: int | float
    close: int | float
    volume: int | float

    def __post_init__(self) -> None:
        open_time = require_utc_datetime(self.open_time, "candle open_time")
        object.__setattr__(self, "open_time", open_time)

        for field_name in ("open", "high", "low", "close", "volume"):
            _require_finite_number(getattr(self, field_name), f"candle {field_name}")
        if self.volume < 0:
            raise SpecValidationError("candle volume must not be negative")
        if (
            self.high < self.low
            or self.low > min(self.open, self.close)
            or self.high < max(self.open, self.close)
        ):
            raise SpecValidationError("candle OHLC values must form a valid price envelope")

    def interval(self, timeframe: timedelta) -> tuple[datetime, datetime]:
        """Return this candle's half-open ``[open_time, close_time)`` interval."""

        _require_positive_timeframe(timeframe)
        return self.open_time, _interval_end(self.open_time, timeframe)


@dataclass(frozen=True, eq=False)
class CandleFrame:
    """Ordered candles for one instrument and one fixed positive timeframe."""

    __hash__: ClassVar[None] = None  # type: ignore[assignment]

    instrument_id: str
    timeframe: timedelta
    candles: list[Candle | Mapping[str, Any]] | tuple[Candle | Mapping[str, Any], ...]

    def __post_init__(self) -> None:
        _require_nonempty_string(self.instrument_id, "candle frame instrument_id")
        _require_positive_timeframe(self.timeframe)
        if not isinstance(self.candles, (list, tuple)):
            raise SpecValidationError("candle frame candles must be an array")
        candles = tuple(_coerce_candle(row) for row in self.candles)
        if not candles:
            raise SpecValidationError("candle frame must contain at least one candle")
        interval_ends = tuple(_interval_end(candle.open_time, self.timeframe) for candle in candles)
        for current, current_end, following in zip(
            candles,
            interval_ends,
            candles[1:],
            strict=False,
        ):
            if current.open_time >= following.open_time:
                raise SpecValidationError(
                    "candle frame open_time values must be strictly ascending and unique"
                )
            if current_end > following.open_time:
                raise SpecValidationError("candle frame intervals must not overlap")
        object.__setattr__(self, "candles", candles)

    def _slice(self, start: int, stop: int) -> CandleFrame:
        """Return a contiguous slice of this frame without revalidating it.

        Strict ascent, interval non-overlap, and endpoint representability
        are all properties of neighbouring candles that ``__post_init__``
        established across the whole frame, so every contiguous slice keeps
        them; instrument, timeframe, and the candles themselves are already
        validated and immutable. Only emptiness is slice-dependent, so it is
        the one thing rechecked here — for this and any future caller.
        """

        candles = self.candles[start:stop]
        if not candles:
            raise SpecValidationError("candle frame must contain at least one candle")
        sliced = object.__new__(CandleFrame)
        object.__setattr__(sliced, "instrument_id", self.instrument_id)
        object.__setattr__(sliced, "timeframe", self.timeframe)
        object.__setattr__(sliced, "candles", candles)
        return sliced

    def fingerprint(self) -> str:
        """Return a deterministic fingerprint of the normalized candle frame.

        The same digest `candle_columns_fingerprint` gives for the frame's columns:
        a frame and the table it was read from attest alike.
        """

        candles = cast(tuple[Candle, ...], self.candles)
        open_times = np.fromiter(
            ((candle.open_time - _EPOCH) // timedelta(microseconds=1) for candle in candles),
            dtype=np.int64,
            count=len(candles),
        )
        columns = {
            name: np.fromiter(
                (_fingerprint_float(getattr(candle, name)) for candle in candles),
                dtype=np.float64,
                count=len(candles),
            )
            for name in _PRICE_COLUMNS
        }
        return _columns_digest(self.instrument_id, self.timeframe, open_times, columns)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, CandleFrame):
            return NotImplemented
        # Candle values compare exactly (an integer equals the float it is), and this
        # admits every value a candle does, including integers a column cannot hold.
        return (
            self.instrument_id == other.instrument_id
            and self.timeframe == other.timeframe
            and self.candles == other.candles
        )


def candle_columns_fingerprint(
    instrument_id: str,
    timeframe: timedelta,
    open_times: npt.NDArray[np.datetime64],
    columns: Mapping[str, npt.ArrayLike],
) -> str:
    """Fingerprint a candle frame stated as columns, holding it to the candle contract.

    The frame is what a `CandleFrame` of the same rows would be -- open times UTC,
    strictly ascending and non-overlapping; every price finite; volume non-negative;
    open and close inside `[low, high]` -- and each of those is checked once over
    the whole column instead of once per candle, so a run of a quarter of a million
    candles is attested without building an object for each.

    `open_times` are UTC instants as ``datetime64`` (whole microseconds);
    `columns` names ``open``, ``high``, ``low``, ``close`` and ``volume``.
    """

    _require_nonempty_string(instrument_id, "candle frame instrument_id")
    _require_positive_timeframe(timeframe)
    times = np.asarray(open_times)
    if times.ndim != 1 or not np.issubdtype(times.dtype, np.datetime64):
        raise SpecValidationError("candle open times must be a one-dimensional datetime64 column")
    if times.size == 0:
        raise SpecValidationError("candle frame must contain at least one candle")
    if np.isnat(times).any():
        raise SpecValidationError("candle open_time values must be UTC instants")
    # Microseconds hold every instant a candle can (years 1 through 9999); a finer unit
    # would truncate on the way there, so a remainder is refused rather than dropped.
    micro_times = times.astype("datetime64[us]")
    if (micro_times.astype(times.dtype) != times).any():
        raise SpecValidationError("candle open_time values must be whole microseconds")
    micros = micro_times.astype(np.int64)
    step = _timeframe_microseconds(timeframe)
    if (np.diff(micros) < step).any():
        raise SpecValidationError(
            "candle frame open_time values must be strictly ascending and must not overlap"
        )
    prices: dict[str, npt.NDArray[np.float64]] = {}
    for name in _PRICE_COLUMNS:
        column = np.asarray(columns[name], dtype=np.float64)
        if column.shape != micros.shape:
            raise SpecValidationError(f"candle {name} must have one value per open time")
        if not np.isfinite(column).all():
            raise SpecValidationError(f"candle {name} must be finite")
        prices[name] = column
    if (prices["volume"] < 0).any():
        raise SpecValidationError("candle volume must not be negative")
    low, high = prices["low"], prices["high"]
    body_low = np.minimum(prices["open"], prices["close"])
    body_high = np.maximum(prices["open"], prices["close"])
    if (high < low).any() or (low > body_low).any() or (high < body_high).any():
        raise SpecValidationError("candle OHLC values must form a valid price envelope")
    return _columns_digest(instrument_id, timeframe, micros, prices)


def _columns_digest(
    instrument_id: str,
    timeframe: timedelta,
    open_micros: npt.NDArray[np.int64],
    columns: Mapping[str, npt.NDArray[np.float64]],
) -> str:
    """SHA-256 over the domain, the frame's identity and each column's little-endian bytes.

    Zero is written as positive zero, so a sign an integral quantity cannot carry
    does not split two otherwise equal frames.
    """

    identity = _require_exact_utf8_string(instrument_id, "candle fingerprint string").encode()
    digest = hashlib.sha256(CANDLE_FINGERPRINT_DOMAIN)
    digest.update(len(identity).to_bytes(8, "little") + identity)
    digest.update(_timeframe_microseconds(timeframe).to_bytes(8, "little", signed=False))
    digest.update(len(open_micros).to_bytes(8, "little"))
    digest.update(np.ascontiguousarray(open_micros, dtype="<i8").tobytes())
    for name in _PRICE_COLUMNS:
        column = np.ascontiguousarray(columns[name], dtype="<f8") + 0.0
        digest.update(column.tobytes())
    return digest.hexdigest()


def _fingerprint_float(value: int | float) -> float:
    """A candle number as the column holds it; an integer must be exactly representable."""

    try:
        number = float(value)
    except OverflowError as exc:
        raise SpecValidationError(
            "candle fingerprint integers must be exactly representable as float64"
        ) from exc
    if type(value) is int and int(number) != value:
        raise SpecValidationError(
            "candle fingerprint integers must be exactly representable as float64"
        )
    return number


def _coerce_candle(value: object) -> Candle:
    if isinstance(value, Candle):
        return value
    mapping = _require_mapping(value, "candle frame candle")
    _validate_mapping_fields(mapping, "candle frame candle", required=_CANDLE_FIELDS)
    return Candle(
        open_time=mapping["open_time"],
        open=mapping["open"],
        high=mapping["high"],
        low=mapping["low"],
        close=mapping["close"],
        volume=mapping["volume"],
    )


def _require_positive_timeframe(value: object) -> timedelta:
    if not isinstance(value, timedelta) or value <= timedelta(0):
        raise SpecValidationError("candle frame timeframe must be a positive timedelta")
    return value


def _timeframe_microseconds(value: timedelta) -> int:
    return value.days * 86_400_000_000 + value.seconds * 1_000_000 + value.microseconds


def _interval_end(open_time: datetime, timeframe: timedelta) -> datetime:
    try:
        return open_time + timeframe
    except (OverflowError, ValueError) as exc:
        raise SpecValidationError("candle interval endpoint must be representable") from exc


def _canonical_utc_timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


__all__ = [
    "CANDLE_FINGERPRINT_DOMAIN",
    "CANDLE_SCHEMA_VERSION",
    "Candle",
    "CandleFrame",
    "candle_columns_fingerprint",
]
