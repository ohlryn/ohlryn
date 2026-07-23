"""Canonical text timeframe parsing."""

from __future__ import annotations

import re
from datetime import timedelta

from ohlryn._validation import SpecValidationError

_TIMEFRAME = re.compile(r"([1-9][0-9]*)([mhd])\Z")
_MAX_TIMEFRAME = timedelta(days=7)


def parse_timeframe(value: object) -> timedelta:
    """Parse a bounded positive minute/hour/day timeframe."""

    if type(value) is not str:
        raise SpecValidationError("timeframe must be a string such as 1m, 1h, or 1d")
    match = _TIMEFRAME.fullmatch(value)
    if match is None:
        raise SpecValidationError("timeframe must use a positive integer plus m, h, or d")
    digits = match.group(1)
    if len(digits) > 7:
        raise SpecValidationError("timeframe must not exceed 7d")
    count = int(digits)
    unit = match.group(2)
    try:
        timeframe = timedelta(**{{"m": "minutes", "h": "hours", "d": "days"}[unit]: count})
    except OverflowError as exc:
        raise SpecValidationError("timeframe must not exceed 7d") from exc
    if timeframe > _MAX_TIMEFRAME:
        raise SpecValidationError("timeframe must not exceed 7d")
    return timeframe


__all__ = ["parse_timeframe"]
