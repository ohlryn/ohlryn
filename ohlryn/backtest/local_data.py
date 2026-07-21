"""Strict local JSON adapter into the canonical CandleFrame contract."""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta
from pathlib import Path

from ohlryn.backtest._validation import MAX_INTEGER_DIGITS, SpecValidationError
from ohlryn.backtest.candles import CandleFrame

_FIELDS = {"schema_version", "instrument_id", "timeframe", "candles"}
_TIMEFRAME = re.compile(r"([1-9][0-9]*)([mhd])\Z")
_MAX_TIMEFRAME = timedelta(days=7)


def load_local_candle_frame(path: Path) -> tuple[CandleFrame, str]:
    """Load one exact v1 OHLCV JSON document without inference or reaggregation."""

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise SpecValidationError(f"cannot read explicit data_path {path}: {exc}") from exc
    try:
        payload = json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
            parse_int=_bounded_int,
        )
    except json.JSONDecodeError as exc:
        raise SpecValidationError(f"invalid local candle JSON: {exc.msg}") from exc
    except RecursionError as exc:
        raise SpecValidationError("invalid local candle JSON: nesting is too deep") from exc
    if not isinstance(payload, dict) or set(payload) != _FIELDS:
        raise SpecValidationError(
            "local candle JSON keys must be exactly schema_version, instrument_id, "
            "timeframe, candles"
        )
    if type(payload["schema_version"]) is not int or payload["schema_version"] != 1:
        raise SpecValidationError("local candle JSON schema_version must be integer 1")
    timeframe_text = payload["timeframe"]
    timeframe = parse_timeframe(timeframe_text)
    rows = payload["candles"]
    if not isinstance(rows, list):
        raise SpecValidationError("local candle JSON candles must be an array")
    normalized = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or set(row) != {
            "open_time",
            "open",
            "high",
            "low",
            "close",
            "volume",
        }:
            raise SpecValidationError(f"local candle JSON row {index} has an invalid shape")
        open_time = row["open_time"]
        if type(open_time) is not str or not open_time.endswith("Z"):
            raise SpecValidationError(f"local candle JSON row {index} open_time must be UTC Z text")
        try:
            parsed_time = datetime.fromisoformat(open_time[:-1] + "+00:00")
        except ValueError as exc:
            raise SpecValidationError(
                f"local candle JSON row {index} open_time is invalid"
            ) from exc
        normalized.append({**row, "open_time": parsed_time})
    return CandleFrame(payload["instrument_id"], timeframe, normalized), timeframe_text


def parse_timeframe(value: object) -> timedelta:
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


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise SpecValidationError(f"local candle JSON contains duplicate key: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise SpecValidationError(f"local candle JSON contains non-finite number: {value}")


def _finite_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise SpecValidationError(f"local candle JSON contains non-finite number: {value}")
    return result


def _bounded_int(value: str) -> int:
    if len(value.removeprefix("-")) > MAX_INTEGER_DIGITS:
        raise SpecValidationError(
            f"local candle JSON integer must not exceed {MAX_INTEGER_DIGITS} decimal digits"
        )
    return int(value)


__all__ = ["load_local_candle_frame", "parse_timeframe"]
