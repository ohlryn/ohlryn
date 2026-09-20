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
    "load_backtest_spec",
    "parse_jsonc",
]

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
#: A run-level historical snapshot, declared once for the whole document rather
#: than per strategy. A fixed strategy still states its own ``instruments`` --
#: this field exists for the strategy that cannot: one declaring
#: ``instrument_universe`` resolves its selector over the backtest's declared
#: registry (``assembly._resolve_historical_universe``), and a document whose
#: only strategy is dynamic would otherwise have no registry to resolve against.
#: Optional, because a document made entirely of fixed strategies already
#: builds its registry from them.
_TOP_LEVEL_INSTRUMENT_FIELDS = frozenset({"instruments"})
#: ``calendar`` is recognised here and refused in :func:`_agreed_calendar`, so a
#: document written against the older contract is told where the field moved
#: instead of being handed an anonymous unknown-field refusal.
_COMPLETE_FIELDS = frozenset(
    {
        "schema_version",
        "strategies",
        "calendar",
        *_PROFILE_FIELDS,
        *_LIVE_ONLY_FIELDS,
        *_TOP_LEVEL_INSTRUMENT_FIELDS,
    }
)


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

    resolved_strategies, instruments = _resolve_strategy_instruments(
        strategies, config.get("instruments")
    )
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

    A calendar says when this strategy acts, not when the market has candles.
    Those are different questions, and one strategy working a market's regular
    hours while another works what is left of the same instrument's day is a
    statement about the two strategies rather than a disagreement about the
    market. Each reads only the candles its own calendar keeps.
    """

    if "calendar" in config:
        raise SpecValidationError(
            "calendar is stated by each strategy, not by the run; a run-wide calendar and a "
            "strategy's own would be two places to write one thing"
        )
    declared: set[str] = set()
    for index, entry in enumerate(strategies):
        if not isinstance(entry, Mapping):
            continue
        calendar = entry.get("calendar", "always_open")
        if not isinstance(calendar, str) or not calendar.strip():
            raise SpecValidationError(f"strategies[{index}] calendar must be a non-empty string")
        declared.add(calendar)
    # Strategies on different instruments may state different sessions. The run
    # walks one timeline -- the union of the instants that actually have data --
    # and an instrument without a candle at one of them is skipped for that step,
    # so holding a second timeline was never what this needed. Two strategies
    # sharing an instrument still may not disagree; that is refused above.
    #
    # What is returned is the fallback for a strategy that states no calendar of
    # its own, and that default is already always-open, so a mixed run answers
    # the same thing an unstated strategy would get on its own.
    return declared.pop() if len(declared) == 1 else "always_open"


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
    declared_instruments: object,
) -> tuple[list[Any], list[InstrumentSpec]]:
    """Fold the document's own ``instruments`` and each strategy's into one registry.

    An instrument traded by a fixed strategy is declared where it is traded, not
    in a run-wide section that strategy references by id. Two strategies may
    declare the same id -- that is sharing, not duplication -- but only when
    every declaration resolves to the same metadata; a mismatch is a document
    contradicting itself, refused before either declaration is trusted.

    The document-level ``instruments`` seeds the same registry for the opposite
    reason: a strategy declaring ``instrument_universe`` states no instrument of
    its own, so a document whose strategies are all dynamic would otherwise
    build an empty registry to resolve those selectors against. It is seeded
    first and checked against the same conflict rule, so a fixed strategy and
    the document cannot declare the same id differently either.

    ``instrument_ids`` is no longer an authoring key: it was a reference into the
    registry this function replaces, so a document that still writes it is
    refused with the field to move rather than left to fail confusingly once the
    registry it pointed at no longer exists.
    """

    registry: dict[str, InstrumentSpec] = {}
    if declared_instruments is not None:
        declared_seen: set[str] = set()
        for item in _require_sequence(declared_instruments, "instruments"):
            instrument = _coerce_instrument(item, "instruments item")
            if instrument.id in declared_seen:
                raise SpecValidationError(f"duplicate instrument id: {instrument.id}")
            declared_seen.add(instrument.id)
            registry[instrument.id] = instrument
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
