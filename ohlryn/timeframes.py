"""Canonical text timeframe parsing."""

from __future__ import annotations

import re
from datetime import timedelta

from ohlryn._validation import SpecValidationError, require_positive_timeframe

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


def format_timeframe(timeframe: timedelta) -> str:
    """Render a duration as the canonical text ``parse_timeframe`` accepts.

    The coarsest unit that divides the duration evenly wins, so this is the
    canonical spelling of a duration rather than a recovery of whatever text
    produced it: ``60m`` and ``1h`` are one duration and both render as ``1h``.
    """

    require_positive_timeframe(timeframe, "timeframe")
    if timeframe > _MAX_TIMEFRAME or timeframe % timedelta(minutes=1):
        raise SpecValidationError("timeframe must be whole minutes and must not exceed 7d")
    for unit, duration in (("d", timedelta(days=1)), ("h", timedelta(hours=1))):
        if timeframe % duration == timedelta(0):
            return f"{timeframe // duration}{unit}"
    return f"{timeframe // timedelta(minutes=1)}m"


__all__ = ["format_timeframe", "parse_timeframe"]
