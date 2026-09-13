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
    _coerce_instrument,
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

#: ``instruments`` is deliberately absent: an instrument is stated once, by
#: whichever strategy trades it, rather than in a run-wide registry a strategy
#: then references by id -- the same duplication removed here that
#: ``_agreed_calendar`` already refuses for the calendar.
_PROFILE_FIELDS = frozenset(
    {
        "account",
        "cost_model",
        "execution_policy",
        "mark_policy",
        "liquidation_policy",
        "data",
        "workspace",
    }
)
#: What a run cannot be resolved without. ``execution_policy`` is not among
#: them: it has one legal event order, so demanding it made an author type a
#: word they could not choose. Stated or not, the resolved spec records it.
_REQUIRED_PROFILE_FIELDS = frozenset(
    {
        "account",
        "cost_model",
        "mark_policy",
        "liquidation_policy",
    }
)
_OPAQUE_PROFILE_FIELDS = _PROFILE_FIELDS - _REQUIRED_PROFILE_FIELDS
#: What one bot document may state beside the fields a backtest reads. A live
#: process needs a venue to reach and a runtime to live in, and neither means
#: anything to a simulation -- but both belong in the same document, because a
#: strategy stated twice is a strategy that can be stated differently.
_LIVE_ONLY_FIELDS = frozenset({"venue", "runtime"})
#: ``calendar`` is recognised here and refused in :func:`_agreed_calendar`, so a
#: document written against the older contract is told where the field moved
#: instead of being handed an anonymous unknown-field refusal.
_COMPLETE_FIELDS = frozenset(
    {"schema_version", "strategies", "calendar", *_PROFILE_FIELDS, *_LIVE_ONLY_FIELDS}
)
_PROFILE_TOP_LEVEL_FIELDS = frozenset({"schema_version", "calendar", *_PROFILE_FIELDS})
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

    resolved_strategies, instruments = _resolve_strategy_instruments(strategies)
    payload = _profile_payload(config)
    payload["instruments"] = instruments
    payload["calendar"] = _agreed_calendar(resolved_strategies, config)
    return BacktestSpec(
        schema_version=SCHEMA_VERSION,
        strategies=tuple(
            _load_strategy_payload(strategy, "strategies item") for strategy in resolved_strategies
        ),
        **cast(Any, payload),
    )


def _agreed_calendar(strategies: Sequence[Any], config: Mapping[str, Any]) -> str:
    """Which sessions this run trades in, taken from the strategies that trade.

    Stated once, on the strategy, because that is where the choice is made -- a
    document that also carried a run-wide calendar would be two places to write
    one thing, and the two would eventually differ.

    Two strategies may hold different calendars only while they hold different
    instruments. Session validity is a property of the market: whether BTC has a
    candle at 03:00 is not something two strategies can disagree about, and a
    document that says both is refused rather than resolved in favour of
    whichever was read last.
    """

    if "calendar" in config:
        raise SpecValidationError(
            "calendar is stated by each strategy, not by the run; a run-wide calendar and a "
            "strategy's own would be two places to write one thing"
        )
    by_pair: dict[str, str] = {}
    declared: set[str] = set()
    for index, entry in enumerate(strategies):
        if not isinstance(entry, Mapping):
            continue
        calendar = entry.get("calendar", "always_open")
        if not isinstance(calendar, str) or not calendar.strip():
            raise SpecValidationError(f"strategies[{index}] calendar must be a non-empty string")
        declared.add(calendar)
        for pair in entry.get("instrument_ids", ()) or ():
            held = by_pair.setdefault(str(pair), calendar)
            if held != calendar:
                raise SpecValidationError(
                    f"instrument {pair} is traded on both the {held!r} and {calendar!r} "
                    "calendars; when a market has a candle is the market's answer, not a "
                    "strategy's, so two strategies sharing an instrument share its sessions"
                )
    if len(declared) > 1:
        # One run, one session timeline. Splitting it per pair is a real feature
        # and a bigger one than this: the engine walks one timeline, and two
        # calendars over it would need the loop to hold two.
        raise SpecValidationError(
            f"this run states the calendars {sorted(declared)}; one run walks one session "
            "timeline, so its strategies trade the same one"
        )
    return declared.pop() if declared else "always_open"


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

    raw_strategies = []
    for index, strategy_text_value in enumerate(strategy_values):
        strategy_text = _require_text(strategy_text_value, f"strategy config {index} text")
        strategy_config = _require_object(parse_jsonc(strategy_text), f"strategy config {index}")
        _validate_top_level_fields(strategy_config, _STRATEGY_TOP_LEVEL_FIELDS)
        _validate_schema_version(strategy_config.get("schema_version"))
        if "strategy" not in strategy_config:
            raise SpecValidationError("strategy config requires strategy")
        raw_strategies.append(
            _require_mapping(strategy_config["strategy"], f"strategy config {index}")
        )

    resolved_strategies, instruments = _resolve_strategy_instruments(raw_strategies)
    strategies = tuple(
        _load_strategy_payload(strategy, f"strategy config {index}")
        for index, strategy in enumerate(resolved_strategies)
    )

    payload = _profile_payload(profile)
    payload["instruments"] = instruments
    payload["calendar"] = _agreed_calendar(resolved_strategies, profile)
    return BacktestSpec(
        schema_version=SCHEMA_VERSION,
        strategies=strategies,
        **cast(Any, payload),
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
    payload.update(
        {
            name: _require_mapping(config.get(name, {}), name)
            for name in sorted(_OPAQUE_PROFILE_FIELDS)
        }
    )
    return payload


def _resolve_strategy_instruments(
    strategies: Sequence[Any],
) -> tuple[list[Any], list[InstrumentSpec]]:
    """Fold each strategy's own ``instruments`` into one deduplicated registry.

    An instrument is declared where it is traded, not in a run-wide section a
    strategy references by id. Two strategies may declare the same id -- that is
    sharing, not duplication -- but only when every declaration resolves to the
    same metadata; a mismatch is a document contradicting itself, refused before
    either declaration is trusted.

    ``instrument_ids`` is no longer an authoring key: it was a reference into the
    registry this function replaces, so a document that still writes it is
    refused with the field to move rather than left to fail confusingly once the
    registry it pointed at no longer exists.
    """

    registry: dict[str, InstrumentSpec] = {}
    resolved: list[Any] = []
    for index, strategy in enumerate(strategies):
        if not isinstance(strategy, Mapping):
            resolved.append(strategy)
            continue
        if "instrument_ids" in strategy:
            raise SpecValidationError(
                f"strategies[{index}] instrument_ids is no longer supported; declare this "
                "strategy's instruments directly under its own instruments field"
            )
        if "instruments" not in strategy:
            resolved.append(strategy)
            continue
        declared = _require_sequence(strategy["instruments"], f"strategies[{index}] instruments")
        ids: list[str] = []
        seen: set[str] = set()
        for item in declared:
            instrument = _coerce_instrument(item, f"strategies[{index}] instruments item")
            if instrument.id in seen:
                raise SpecValidationError(f"duplicate instrument id: {instrument.id}")
            seen.add(instrument.id)
            existing = registry.get(instrument.id)
            if existing is not None and existing != instrument:
                raise SpecValidationError(
                    f"strategies[{index}] instrument {instrument.id!r} conflicts with "
                    "an earlier strategy's declaration of the same id"
                )
            registry[instrument.id] = instrument
            ids.append(instrument.id)
        strategy = dict(strategy)
        del strategy["instruments"]
        strategy["instrument_ids"] = ids
        resolved.append(strategy)
    return resolved, list(registry.values())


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
