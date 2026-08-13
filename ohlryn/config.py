"""JSONC parsing and composition facade for backtest specifications."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from typing import Any, cast

from ohlryn.backtest._validation import _require_mapping, _require_sequence
from ohlryn.backtest.spec import (
    MAX_INTEGER_DIGITS,
    MAX_NESTING_DEPTH,
    SCHEMA_VERSION,
    AccountSpec,
    BacktestSpec,
    CalendarKind,
    CostComponentSpec,
    CostModelSpec,
    EventOrderPolicy,
    ExecutionPolicySpec,
    FundingCostSpec,
    FxConversionSpec,
    FxRateSpec,
    InstrumentSpec,
    LiquidationPolicySpec,
    MarginPolicy,
    MarginSpec,
    MarkPolicy,
    MarkPolicySpec,
    SpecValidationError,
    StrategyConfig,
    TradingCalendarSpec,
    _validate_container_nesting,
    _validate_schema_version,
)

__all__ = [
    "MAX_INTEGER_DIGITS",
    "MAX_NESTING_DEPTH",
    "SCHEMA_VERSION",
    "AccountSpec",
    "BacktestSpec",
    "CalendarKind",
    "CostComponentSpec",
    "CostModelSpec",
    "EventOrderPolicy",
    "ExecutionPolicySpec",
    "FxConversionSpec",
    "FxRateSpec",
    "FundingCostSpec",
    "InstrumentSpec",
    "LiquidationPolicySpec",
    "MarkPolicy",
    "MarkPolicySpec",
    "MarginPolicy",
    "MarginSpec",
    "SpecValidationError",
    "StrategyConfig",
    "TradingCalendarSpec",
    "compose_backtest_spec",
    "load_backtest_spec",
    "parse_jsonc",
]

_PROFILE_FIELDS = frozenset(
    {
        "account",
        "instruments",
        "cost_model",
        "calendar",
        "execution_policy",
        "mark_policy",
        "liquidation_policy",
        "data",
        "workspace",
    }
)
_REQUIRED_PROFILE_FIELDS = frozenset(
    {
        "account",
        "instruments",
        "cost_model",
        "calendar",
        "execution_policy",
        "mark_policy",
        "liquidation_policy",
    }
)
_OPAQUE_PROFILE_FIELDS = _PROFILE_FIELDS - _REQUIRED_PROFILE_FIELDS
_COMPLETE_FIELDS = frozenset({"schema_version", "strategies", *_PROFILE_FIELDS})
_PROFILE_TOP_LEVEL_FIELDS = frozenset({"schema_version", *_PROFILE_FIELDS})
_STRATEGY_TOP_LEVEL_FIELDS = frozenset({"schema_version", "strategy"})


def parse_jsonc(text: str) -> object:
    """Parse JSONC text while preserving JSON's quoted-key requirement."""

    text = _require_text(text, "JSONC text")
    try:
        parsed = json.loads(
            _strip_trailing_commas(_strip_jsonc_comments(text)),
            parse_constant=_reject_non_finite_json_number,
            parse_float=_parse_finite_json_float,
            parse_int=_parse_bounded_json_integer,
            object_pairs_hook=_build_unique_json_object,
        )
    except json.JSONDecodeError as exc:
        raise SpecValidationError(f"invalid JSONC: {exc.msg}") from exc
    except RecursionError as exc:
        raise SpecValidationError(
            f"invalid JSONC: nesting exceeds maximum depth {MAX_NESTING_DEPTH}"
        ) from exc
    _validate_container_nesting(parsed)
    return parsed


def load_backtest_spec(text: str) -> BacktestSpec:
    """Load a complete backtest spec from one JSONC document."""

    config = _require_object(parse_jsonc(text), "complete config")
    _validate_top_level_fields(config, _COMPLETE_FIELDS)
    _validate_schema_version(config.get("schema_version"))
    if "strategies" not in config:
        raise SpecValidationError("complete config requires strategies")
    strategies = config["strategies"]
    if not isinstance(strategies, list):
        raise SpecValidationError("strategies must be an array")

    return BacktestSpec(
        schema_version=SCHEMA_VERSION,
        strategies=tuple(
            _load_strategy_payload(strategy, "strategies item") for strategy in strategies
        ),
        **cast(Any, _profile_payload(config)),
    )


def compose_backtest_spec(profile_text: str, strategy_texts: Sequence[str]) -> BacktestSpec:
    """Resolve a profile document and repeated strategy documents into one spec."""

    if isinstance(strategy_texts, str):
        raise SpecValidationError(
            "strategy_texts must be a sequence of strategy documents, not a single string"
        )
    strategy_values = _require_sequence(strategy_texts, "strategy_texts")

    profile = _require_object(parse_jsonc(profile_text), "profile config")
    _validate_top_level_fields(profile, _PROFILE_TOP_LEVEL_FIELDS)
    _validate_schema_version(profile.get("schema_version"))

    strategies = []
    for index, strategy_text_value in enumerate(strategy_values):
        strategy_text = _require_text(strategy_text_value, f"strategy config {index} text")
        strategy_config = _require_object(parse_jsonc(strategy_text), f"strategy config {index}")
        _validate_top_level_fields(strategy_config, _STRATEGY_TOP_LEVEL_FIELDS)
        _validate_schema_version(strategy_config.get("schema_version"))
        if "strategy" not in strategy_config:
            raise SpecValidationError("strategy config requires strategy")
        strategies.append(
            _load_strategy_payload(strategy_config["strategy"], f"strategy config {index}")
        )

    return BacktestSpec(
        schema_version=SCHEMA_VERSION,
        strategies=tuple(strategies),
        **cast(Any, _profile_payload(profile)),
    )


def _strip_jsonc_comments(text: str) -> str:
    output: list[str] = []
    index = 0
    in_string = False
    escaped = False

    while index < len(text):
        char = text[index]
        next_char = text[index + 1] if index + 1 < len(text) else ""

        if in_string:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue

        if char == '"':
            in_string = True
            output.append(char)
            index += 1
            continue

        if char == "/" and next_char == "/":
            index += 2
            while index < len(text) and text[index] not in "\r\n":
                index += 1
            continue

        if char == "/" and next_char == "*":
            output.append(" ")
            index += 2
            while index + 1 < len(text) and not (text[index] == "*" and text[index + 1] == "/"):
                index += 1
            if index + 1 >= len(text):
                raise SpecValidationError("unterminated block comment")
            index += 2
            continue

        output.append(char)
        index += 1

    return "".join(output)


def _strip_trailing_commas(text: str) -> str:
    output: list[str] = []
    index = 0
    in_string = False
    escaped = False

    while index < len(text):
        char = text[index]

        if in_string:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue

        if char == '"':
            in_string = True
            output.append(char)
            index += 1
            continue

        if char == ",":
            lookahead = index + 1
            while lookahead < len(text) and text[lookahead].isspace():
                lookahead += 1
            if lookahead < len(text) and text[lookahead] in "]}":
                index += 1
                continue

        output.append(char)
        index += 1

    return "".join(output)


def _reject_non_finite_json_number(value: str) -> None:
    raise SpecValidationError(f"invalid JSONC: non-finite number {value} is not allowed")


def _parse_bounded_json_integer(value: str) -> int:
    digits = value[1:] if value.startswith("-") else value
    if len(digits) > MAX_INTEGER_DIGITS:
        raise SpecValidationError(
            f"invalid JSONC: integers are limited to {MAX_INTEGER_DIGITS} decimal digits"
        )
    return int(value)


def _parse_finite_json_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise SpecValidationError("invalid JSONC: floating-point number must be finite")
    return parsed


def _build_unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SpecValidationError(f"invalid JSONC: duplicate object key: {key}")
        result[key] = value
    return result


def _validate_top_level_fields(config: Mapping[str, object], allowed: frozenset[str]) -> None:
    unknown = sorted(set(config) - allowed)
    if unknown:
        raise SpecValidationError(f"unknown top-level field: {unknown[0]}")


def _profile_payload(config: Mapping[str, object]) -> dict[str, object]:
    for name in sorted(_REQUIRED_PROFILE_FIELDS):
        if name not in config:
            raise SpecValidationError(f"profile requires {name}")
    payload = {name: config[name] for name in _REQUIRED_PROFILE_FIELDS}
    payload["calendar"] = _resolve_calendar_declaration(payload["calendar"])
    payload.update(
        {
            name: _require_mapping(config.get(name, {}), name)
            for name in sorted(_OPAQUE_PROFILE_FIELDS)
        }
    )
    return payload


def _resolve_calendar_declaration(value: object) -> str:
    if type(value) is not str:
        raise SpecValidationError("calendar must be declared as an id string")
    return value


def _load_strategy_payload(value: object, label: str) -> StrategyConfig:
    return StrategyConfig(_require_mapping(value, label))


def _require_object(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise SpecValidationError(f"{label} must be an object")
    return value


def _require_text(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise SpecValidationError(f"{label} must be a string")
    return value
