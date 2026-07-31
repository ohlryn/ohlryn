"""Shared internal validation primitives for public domain values."""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

MAX_INTEGER_DIGITS = 512
MAX_NESTING_DEPTH = 64
MAX_STABLE_KEY_BYTES = 4096
_MAX_INTEGER_ABS = 10**MAX_INTEGER_DIGITS - 1


class SpecValidationError(ValueError):
    """Raised when a backtest domain value is structurally invalid."""


def _require_nesting_depth(container_depth: int) -> None:
    if container_depth > MAX_NESTING_DEPTH:
        raise SpecValidationError(f"container nesting exceeds maximum depth {MAX_NESTING_DEPTH}")


def _require_nonempty_string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SpecValidationError(f"{label} must be a non-empty string")
    return value


def _require_exact_utf8_string(
    value: object,
    label: str,
    *,
    nonempty: bool = False,
    trimmed: bool = False,
    control_free: bool = False,
    max_bytes: int | None = None,
) -> str:
    if type(value) is not str:
        raise SpecValidationError(f"{label} must be an exact string")
    if nonempty and not value:
        raise SpecValidationError(f"{label} must be a non-empty exact string")
    if trimmed and value != value.strip():
        raise SpecValidationError(f"{label} must not contain surrounding whitespace")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise SpecValidationError(f"{label} must be UTF-8 encodable") from exc
    if control_free and any(unicodedata.category(character) == "Cc" for character in value):
        raise SpecValidationError(f"{label} must not contain Unicode control characters")
    if max_bytes is not None and len(encoded) > max_bytes:
        raise SpecValidationError(f"{label} UTF-8 encoding must not exceed {max_bytes} bytes")
    return value


def _require_stable_key(value: object, label: str) -> str:
    try:
        return _require_exact_utf8_string(
            value,
            label,
            nonempty=True,
            trimmed=True,
            control_free=True,
            max_bytes=MAX_STABLE_KEY_BYTES,
        )
    except SpecValidationError as exc:
        if (
            type(value) is not str
            or not value
            or (isinstance(value, str) and value != value.strip())
        ):
            raise SpecValidationError(
                f"{label} must be a non-empty exact string without surrounding whitespace"
            ) from exc
        raise


def _require_finite_number(value: object, label: str) -> int | float:
    if type(value) is int:
        return _require_bounded_integer(value, label)
    if type(value) is float and math.isfinite(value):
        return value
    raise SpecValidationError(f"{label} must be a finite number")


def _require_bounded_integer(value: int, label: str) -> int:
    if abs(value) > _MAX_INTEGER_ABS:
        raise SpecValidationError(f"{label} must not exceed {MAX_INTEGER_DIGITS} decimal digits")
    return value


def _require_bool(value: object, label: str) -> bool:
    if type(value) is not bool:
        raise SpecValidationError(f"{label} must be a boolean")
    return value


def _require_mapping(value: object, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise SpecValidationError(f"{label} must be an object")
    if any(not isinstance(key, str) for key in value):
        raise SpecValidationError(f"{label} object keys must be strings")
    return value


def _require_sequence(value: object, label: str) -> Sequence[Any]:
    if not isinstance(value, (list, tuple)):
        raise SpecValidationError(f"{label} must be an array")
    return value


def _validate_mapping_fields(
    mapping: Mapping[str, Any],
    label: str,
    *,
    required: set[str],
    optional: set[str] | None = None,
) -> None:
    optional = optional or set()
    unknown = sorted(set(mapping) - required - optional)
    if unknown:
        raise SpecValidationError(f"{label} has unknown field: {unknown[0]}")
    missing = sorted(required - set(mapping))
    if missing:
        raise SpecValidationError(f"{label} requires {missing[0]}")


def require_positive_timeframe(value: object, label: str) -> timedelta:
    """Require an exact positive ``timedelta``, the shape every timeframe takes."""

    if type(value) is not timedelta or value <= timedelta(0):
        raise SpecValidationError(f"{label} must be a positive timedelta")
    return value


def require_utc_datetime(value: object, label: str) -> datetime:
    """Validate zero UTC offset once and detach an immutable base datetime."""

    if not isinstance(value, datetime):
        raise SpecValidationError(f"{label} must be an aware UTC datetime")
    try:
        if value.tzinfo is None:
            raise SpecValidationError(f"{label} must be an aware UTC datetime")
        if value.utcoffset() != timedelta(0):
            raise SpecValidationError(f"{label} must be an aware UTC datetime")
        return datetime(
            value.year,
            value.month,
            value.day,
            value.hour,
            value.minute,
            value.second,
            value.microsecond,
            tzinfo=UTC,
            fold=value.fold,
        )
    except SpecValidationError:
        raise
    except Exception as exc:
        raise SpecValidationError(f"{label} must be an aware UTC datetime") from exc
