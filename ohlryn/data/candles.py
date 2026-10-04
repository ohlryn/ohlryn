"""Immutable, storage-agnostic candle input contracts."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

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

_CANDLE_FIELDS = {"open_time", "open", "high", "low", "close", "volume"}
# The fingerprint's domain: what the digest is of, so it cannot be mistaken for any
# other SHA-256 the run records. Bumping it is how a change of preimage is announced.
CANDLE_FINGERPRINT_DOMAIN = b"ohlryn.candle-frame.columns.v1\0"
_PRICE_COLUMNS = ("open", "high", "low", "close", "volume")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)
# The instants a UTC datetime can name, as microseconds from the epoch.
_MIN_MICROS = (datetime.min.replace(tzinfo=UTC) - _EPOCH) // _MICROSECOND
_MAX_MICROS = (datetime.max.replace(tzinfo=UTC) - _EPOCH) // _MICROSECOND
_EXACT_INTEGER_LIMIT = 2**53
# Columns are written once, at construction, through the base setter.
_set = object.__setattr__


class CandleFrame:
    """Ordered candles for one instrument and one fixed positive timeframe.

    The candles are held as columns rather than one object each: ``open_time``
    as UTC instants in whole microseconds (``datetime64[us]``, naive by numpy's
    convention) and ``open``, ``high``, ``low``, ``close`` and ``volume`` as
    float64. Every column is read-only and they are always the same length,
    which is at least one.

    A frame is built from mapping rows -- each with exactly ``open_time``,
    ``open``, ``high``, ``low``, ``close`` and ``volume`` -- or, through
    `from_columns`, from columns already laid out. Either way it is held to the
    same contract: open times UTC, strictly ascending and non-overlapping; every
    price finite; volume non-negative; open and close inside ``[low, high]``.
    An integer is held as the float64 it equals, so one a float64 cannot hold
    exactly is refused rather than rounded.
    """

    __slots__ = (
        "instrument_id",
        "timeframe",
        "open_time",
        "open",
        "high",
        "low",
        "close",
        "volume",
    )
    __hash__: ClassVar[None] = None  # type: ignore[assignment]

    instrument_id: str
    timeframe: timedelta
    open_time: npt.NDArray[np.datetime64]
    open: npt.NDArray[np.float64]
    high: npt.NDArray[np.float64]
    low: npt.NDArray[np.float64]
    close: npt.NDArray[np.float64]
    volume: npt.NDArray[np.float64]

    def __init__(
        self,
        instrument_id: str,
        timeframe: timedelta,
        candles: Sequence[Mapping[str, Any]],
    ) -> None:
        _require_nonempty_string(instrument_id, "candle frame instrument_id")
        _require_positive_timeframe(timeframe)
        if not isinstance(candles, (list, tuple)):
            raise SpecValidationError("candle frame candles must be an array")
        open_micros, prices = _row_columns(candles)
        _require_frame_order(open_micros, timeframe)
        _assemble(self, instrument_id, timeframe, open_micros, prices)

    @classmethod
    def from_columns(
        cls,
        instrument_id: str,
        timeframe: timedelta,
        open_times: npt.ArrayLike,
        columns: Mapping[str, npt.ArrayLike],
    ) -> CandleFrame:
        """Build a frame from columns, holding them to the candle contract.

        `open_times` are UTC instants as ``datetime64`` in whole microseconds;
        `columns` names ``open``, ``high``, ``low``, ``close`` and ``volume``,
        each a numeric column with one value per open time. Each rule is checked
        once over the whole column, and a frame breaking several is refused with
        the error the same rows would raise: the earliest row's first fault.
        """

        _require_nonempty_string(instrument_id, "candle frame instrument_id")
        _require_positive_timeframe(timeframe)
        open_micros = _open_time_micros(open_times)
        prices = {name: _price_column(columns[name], name) for name in _PRICE_COLUMNS}
        for name, column in prices.items():
            if column.shape != open_micros.shape:
                raise SpecValidationError(f"candle {name} must have one value per open time")
        fault = _first_price_fault(prices)
        if fault is not None:
            raise SpecValidationError(fault)
        _require_frame_order(open_micros, timeframe)
        frame = object.__new__(cls)
        _assemble(frame, instrument_id, timeframe, open_micros, prices)
        return frame

    def __len__(self) -> int:
        return int(self.open_time.size)

    def open_time_at(self, index: int) -> datetime:
        """The open time of the candle at `index` (negative counts from the end)."""

        micros = int(self.open_time.view(np.int64)[index])
        return _EPOCH + timedelta(microseconds=micros)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"cannot assign to field {name!r}")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"cannot delete field {name!r}")

    def __reduce__(self) -> tuple[Any, tuple[object, ...]]:
        # Rebuilt from its columns so the copy crossing a process boundary is
        # read-only again: an array's write flag is not pickled.
        return (
            _restore,
            (
                self.instrument_id,
                self.timeframe,
                self.open_time,
                {name: getattr(self, name) for name in _PRICE_COLUMNS},
            ),
        )

    def __repr__(self) -> str:
        return (
            f"CandleFrame(instrument_id={self.instrument_id!r}, timeframe={self.timeframe!r}, "
            f"candles={len(self)}, first={self.open_time[0]}, last={self.open_time[-1]})"
        )

    def _slice(self, start: int, stop: int) -> CandleFrame:
        """Return a contiguous slice of this frame without revalidating it.

        Strict ascent, interval non-overlap, and endpoint representability
        are all properties of neighbouring candles that construction
        established across the whole frame, so every contiguous slice keeps
        them; instrument, timeframe, and the values themselves are already
        validated and read-only. Only emptiness is slice-dependent, so it is
        the one thing rechecked here -- for this and any future caller.
        """

        if not 0 <= start < stop <= len(self):
            start, stop, _ = slice(start, stop).indices(len(self))
        if stop <= start:
            raise SpecValidationError("candle frame must contain at least one candle")
        sliced = object.__new__(CandleFrame)
        _set(sliced, "instrument_id", self.instrument_id)
        _set(sliced, "timeframe", self.timeframe)
        # Views of read-only columns are read-only themselves.
        _set(sliced, "open_time", self.open_time[start:stop])
        for name in _PRICE_COLUMNS:
            _set(sliced, name, getattr(self, name)[start:stop])
        return sliced

    def fingerprint(self) -> str:
        """Return a deterministic fingerprint of the normalized candle frame.

        The same digest `candle_columns_fingerprint` gives for the frame's columns:
        a frame and the table it was read from attest alike.
        """

        return _columns_digest(
            self.instrument_id,
            self.timeframe,
            self.open_time.view(np.int64),
            {name: getattr(self, name) for name in _PRICE_COLUMNS},
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, CandleFrame):
            return NotImplemented
        # Values compare as numbers: either zero equals the other, as an integer
        # equals the float it is.
        return (
            self.instrument_id == other.instrument_id
            and self.timeframe == other.timeframe
            and np.array_equal(self.open_time, other.open_time)
            and all(
                np.array_equal(getattr(self, name), getattr(other, name)) for name in _PRICE_COLUMNS
            )
        )


def candle_columns_fingerprint(
    instrument_id: str,
    timeframe: timedelta,
    open_times: npt.NDArray[np.datetime64],
    columns: Mapping[str, npt.ArrayLike],
) -> str:
    """Fingerprint a candle frame stated as columns, holding it to the candle contract.

    The digest `CandleFrame.from_columns` would give the same columns, and refused
    for the same reasons, so a table is attested without a frame being kept.
    """

    return CandleFrame.from_columns(instrument_id, timeframe, open_times, columns).fingerprint()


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


def _row_columns(
    rows: Sequence[object],
) -> tuple[npt.NDArray[np.int64], dict[str, npt.NDArray[np.float64]]]:
    """Read mapping rows into columns, refusing a row the way it always has been.

    Each row is checked in full before the next is read, in the order a row's
    fields have always been checked, so the error a frame is refused with is
    its first row's first fault whichever way the frame arrived.
    """

    open_micros: list[int] = []
    prices: dict[str, list[float]] = {name: [] for name in _PRICE_COLUMNS}
    for row in rows:
        mapping = _require_mapping(row, "candle frame candle")
        _validate_mapping_fields(mapping, "candle frame candle", required=_CANDLE_FIELDS)
        open_time = require_utc_datetime(mapping["open_time"], "candle open_time")
        open_, high, low, close, volume = (
            _require_finite_number(mapping[name], f"candle {name}") for name in _PRICE_COLUMNS
        )
        if volume < 0:
            raise SpecValidationError("candle volume must not be negative")
        if high < low or low > min(open_, close) or high < max(open_, close):
            raise SpecValidationError("candle OHLC values must form a valid price envelope")
        open_micros.append((open_time - _EPOCH) // _MICROSECOND)
        for name, value in zip(_PRICE_COLUMNS, (open_, high, low, close, volume), strict=True):
            prices[name].append(_exact_float(value, name))
    if not open_micros:
        raise SpecValidationError("candle frame must contain at least one candle")
    return (
        np.array(open_micros, dtype=np.int64),
        {name: np.array(values, dtype=np.float64) for name, values in prices.items()},
    )


def _exact_float(value: int | float, name: str) -> float:
    """A candle number as its column holds it; an integer must be exactly representable."""

    if type(value) is int:
        try:
            number = float(value)
        except OverflowError:
            number = math.inf
        if not math.isfinite(number) or int(number) != value:
            raise SpecValidationError(
                f"candle {name} integers must be exactly representable as float64"
            )
        return number
    return value


def _open_time_micros(value: npt.ArrayLike) -> npt.NDArray[np.int64]:
    times = np.asarray(value)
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
    micros = micro_times.view(np.int64)
    if micros.min() < _MIN_MICROS or micros.max() > _MAX_MICROS:
        raise SpecValidationError("candle open_time values must be UTC instants")
    return micros


def _price_column(value: npt.ArrayLike, name: str) -> npt.NDArray[np.float64]:
    """One price column as float64, refused where a row of it would be.

    Only a real or integer column is a column of numbers: booleans, strings and
    objects are what a candle row refuses as not a finite number, so a column of
    them is refused the same way rather than coerced.
    """

    column = np.asarray(value)
    if column.ndim != 1:
        raise SpecValidationError(f"candle {name} must have one value per open time")
    if column.dtype.kind == "f":
        return column.astype(np.float64, copy=False)
    if column.dtype.kind in "iu":
        numbers = column.astype(np.float64)
        # Every integer within 2**53 of zero is a float64; past it, only some are.
        # Judged on the integers: one past the limit can round down onto it.
        wide = column > _EXACT_INTEGER_LIMIT
        if column.dtype.kind == "i":
            wide |= column < -_EXACT_INTEGER_LIMIT
        if any(int(numbers[index]) != int(column[index]) for index in np.flatnonzero(wide)):
            raise SpecValidationError(
                f"candle {name} integers must be exactly representable as float64"
            )
        return numbers
    raise SpecValidationError(f"candle {name} must be a finite number")


def _first_price_fault(prices: Mapping[str, npt.NDArray[np.float64]]) -> str | None:
    """The error the earliest faulty row raises, checked a column at a time.

    A row's checks run in a fixed order -- each field finite, then volume, then
    the envelope -- and a frame stops at its first faulty row. Each check here
    finds its first faulty row over the whole column; the earliest row wins and,
    on a tie, the check a row runs first.
    """

    open_, high, low, close, volume = (prices[name] for name in _PRICE_COLUMNS)
    checks = [
        *(
            (~np.isfinite(prices[name]), f"candle {name} must be a finite number")
            for name in _PRICE_COLUMNS
        ),
        (volume < 0, "candle volume must not be negative"),
        (
            (high < low) | (low > np.minimum(open_, close)) | (high < np.maximum(open_, close)),
            "candle OHLC values must form a valid price envelope",
        ),
    ]
    first: tuple[int, str] | None = None
    for faults, message in checks:
        if faults.any():
            row = int(faults.argmax())
            if first is None or row < first[0]:
                first = (row, message)
    return None if first is None else first[1]


def _require_frame_order(open_micros: npt.NDArray[np.int64], timeframe: timedelta) -> None:
    """Hold open times to the frame: each interval ends, ascending without overlap."""

    step = _timeframe_microseconds(timeframe)
    if int(open_micros.max()) > _MAX_MICROS - step:
        raise SpecValidationError("candle interval endpoint must be representable")
    gaps = np.diff(open_micros)
    faults = gaps < step
    if faults.any():
        if gaps[int(faults.argmax())] <= 0:
            raise SpecValidationError(
                "candle frame open_time values must be strictly ascending and unique"
            )
        raise SpecValidationError("candle frame intervals must not overlap")


def _assemble(
    frame: CandleFrame,
    instrument_id: str,
    timeframe: timedelta,
    open_micros: npt.NDArray[np.int64],
    prices: Mapping[str, npt.NDArray[np.float64]],
) -> None:
    """Lay validated columns into `frame` as fresh read-only arrays it alone holds."""

    _set(frame, "instrument_id", instrument_id)
    _set(frame, "timeframe", timeframe)
    _set(frame, "open_time", _frozen(open_micros.astype(np.int64).view("datetime64[us]")))
    for name in _PRICE_COLUMNS:
        _set(frame, name, _frozen(np.array(prices[name], dtype=np.float64)))


def _frozen(column: npt.NDArray[Any]) -> npt.NDArray[Any]:
    column = np.ascontiguousarray(column)
    column.flags.writeable = False
    return column


def _restore(
    instrument_id: str,
    timeframe: timedelta,
    open_time: npt.NDArray[np.datetime64],
    prices: Mapping[str, npt.NDArray[np.float64]],
) -> CandleFrame:
    frame = object.__new__(CandleFrame)
    _assemble(frame, instrument_id, timeframe, open_time.view(np.int64), prices)
    return frame


def _require_positive_timeframe(value: object) -> timedelta:
    if not isinstance(value, timedelta) or value <= timedelta(0):
        raise SpecValidationError("candle frame timeframe must be a positive timedelta")
    return value


def _timeframe_microseconds(value: timedelta) -> int:
    return value.days * 86_400_000_000 + value.seconds * 1_000_000 + value.microseconds


__all__ = [
    "CANDLE_FINGERPRINT_DOMAIN",
    "CandleFrame",
    "candle_columns_fingerprint",
]
