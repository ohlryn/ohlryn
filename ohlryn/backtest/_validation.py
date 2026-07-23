"""Compatibility exports for shared domain validation primitives."""

from ohlryn._validation import (
    MAX_INTEGER_DIGITS,
    MAX_NESTING_DEPTH,
    MAX_STABLE_KEY_BYTES,
    SpecValidationError,
    _require_bool,
    _require_bounded_integer,
    _require_exact_utf8_string,
    _require_finite_number,
    _require_mapping,
    _require_nesting_depth,
    _require_nonempty_string,
    _require_sequence,
    _require_stable_key,
    _validate_mapping_fields,
    require_utc_datetime,
)

__all__ = [
    "MAX_INTEGER_DIGITS",
    "MAX_NESTING_DEPTH",
    "MAX_STABLE_KEY_BYTES",
    "SpecValidationError",
    "_require_bool",
    "_require_bounded_integer",
    "_require_exact_utf8_string",
    "_require_finite_number",
    "_require_mapping",
    "_require_nesting_depth",
    "_require_nonempty_string",
    "_require_sequence",
    "_require_stable_key",
    "_validate_mapping_fields",
    "require_utc_datetime",
]
