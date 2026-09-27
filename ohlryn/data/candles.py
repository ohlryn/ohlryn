"""Immutable, storage-agnostic candle input contracts."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, ClassVar, cast

from ohlryn._validation import (
    SpecValidationError,
    _require_bounded_integer,
    _require_exact_utf8_string,
    _require_finite_number,
    _require_mapping,
    _require_nonempty_string,
    _validate_mapping_fields,
    require_utc_datetime,
)

CANDLE_SCHEMA_VERSION = 1
_CANDLE_FIELDS = {"open_time", "open", "high", "low", "close", "volume"}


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
        """Return a deterministic fingerprint of the normalized candle frame."""

        return hashlib.sha256(self._canonical_json_bytes()).hexdigest()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, CandleFrame):
            return NotImplemented
        return self._canonical_json_bytes() == other._canonical_json_bytes()

    def _canonical_json_bytes(self) -> bytes:
        """Spell the frame's canonical JSON directly, candle by candle.

        The bytes are exactly those of ``json.dumps`` over the payload
        ``{"schema_version", "instrument_id", "timeframe_microseconds",
        "candles": [{"open_time", "open", "high", "low", "close", "volume"}]}``
        with sorted keys, compact separators, ASCII escaping, and every
        integral number written as an integer. A frame is fingerprinted once
        per instrument per published run, over every candle the run read, so
        walking a generic nested payload for a quarter of a million candles was
        most of what publishing cost; every field here is already a validated
        ``Candle`` value, so it is spelled rather than walked.
        """

        number = _canonical_number
        stamp = _canonical_utc_timestamp
        body = ",".join(
            [
                f'{{"close":{number(candle.close)},"high":{number(candle.high)},'
                f'"low":{number(candle.low)},"open":{number(candle.open)},'
                f'"open_time":"{stamp(candle.open_time)}","volume":{number(candle.volume)}}}'
                for candle in cast(tuple[Candle, ...], self.candles)
            ]
        )
        instrument_id = json.dumps(
            _require_exact_utf8_string(self.instrument_id, "candle fingerprint string")
        )
        timeframe = _require_bounded_integer(
            _timeframe_microseconds(self.timeframe), "candle fingerprint integer"
        )
        return (
            f'{{"candles":[{body}],"instrument_id":{instrument_id},'
            f'"schema_version":{CANDLE_SCHEMA_VERSION},"timeframe_microseconds":{timeframe}}}'
        ).encode()


def _canonical_number(value: int | float) -> str:
    """One candle number as canonical JSON spells it.

    An integral float is written as the integer it equals, so ``100`` and
    ``100.0`` fingerprint alike; any other float is its shortest repr, which
    is what ``json.dumps`` writes.
    """

    if type(value) is float:
        if not math.isfinite(value):
            raise SpecValidationError("candle fingerprint values must contain only finite numbers")
        if value.is_integer():
            return int.__repr__(_require_bounded_integer(int(value), "candle fingerprint integer"))
        return float.__repr__(value)
    if type(value) is int:
        return int.__repr__(_require_bounded_integer(value, "candle fingerprint integer"))
    raise SpecValidationError("candle fingerprint values must be numbers")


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


__all__ = ["CANDLE_SCHEMA_VERSION", "Candle", "CandleFrame"]
