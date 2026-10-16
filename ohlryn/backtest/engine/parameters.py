"""Validate and normalize parameters against strategy-owned declarations.

A configured value arrives from a document format whose object keys are always
text. A strategy that declares a mapping keyed by integer -- weekday or hour
weights, for instance -- would then never match its own lookups, and the miss
is silent: the mapping answers its default and the run reports no error while
sizing every position as if the weights were absent.

The declared default states the intended key type, so it decides the
normalization. Only the strategy class carries that intent, which is why this
happens where the strategy is instantiated rather than where the document is
read.
"""

from collections.abc import Mapping
from typing import Any

from ohlryn.strategy.schedule_metadata import ScheduleMetadataError, resolve_parameter_contracts


class StrategyParameterError(ValueError):
    """A configured parameter contradicts its strategy's public contract."""


def validate_strategy_parameters(
    strategy_cls: type[Any],
    params: Mapping[str, Any],
    *,
    label: str,
    scheduled: bool = False,
) -> None:
    """Apply the parameter and optional scheduling contract shared by both modes."""

    try:
        contracts = resolve_parameter_contracts(strategy_cls)
    except ScheduleMetadataError as exc:
        raise StrategyParameterError(str(exc)) from exc
    for key in sorted(params):
        if key.startswith("_"):
            raise StrategyParameterError(f"{label} cannot set the private attribute {key}")
        if key == "param_schedule":
            raise StrategyParameterError(
                f"{label} sets param_schedule; state a schedule as parameter_schedule, "
                f"which is the field this runtime reads"
            )
        if not hasattr(strategy_cls, key):
            raise StrategyParameterError(
                f"{label} sets {key}, which {strategy_cls.__name__} does not declare"
            )
        if key == "capital_basis":
            from ohlryn.strategy.portfolio import PortfolioTargetError, _include_unrealized

            try:
                _include_unrealized(params[key])
            except PortfolioTargetError as exc:
                raise StrategyParameterError(f"{label}: {exc}") from exc
        default = getattr(strategy_cls, key)
        if callable(default):
            raise StrategyParameterError(f"{label} cannot replace the callable {key}")
        expected = _declared_parameter_type(default, params[key])
        if expected is not None:
            raise StrategyParameterError(f"{label} sets {key} to a value that is not {expected}")

    if not scheduled:
        return
    if not contracts:
        return
    for key in sorted(params):
        contract = contracts.get(key)
        if contract is None:
            raise StrategyParameterError(
                f"{label} schedules {key}, which {strategy_cls.__name__} does not "
                f"declare a scheduling contract for"
            )
        if not contract["schedulable"]:
            raise StrategyParameterError(
                f"{label} schedules {key}, which {strategy_cls.__name__} declares "
                f"is not schedulable"
            )
        expected = "a boolean" if contract["kind"] == "boolean" else "a number"
        if _contract_kind_of(params[key]) != contract["kind"]:
            raise StrategyParameterError(
                f"{label} sets {key} to a value that is not {expected}, "
                f"which is the kind {strategy_cls.__name__} declares for it"
            )


def _declared_parameter_type(default: Any, value: Any) -> str | None:
    if default is None:
        return None
    if isinstance(default, bool):
        return None if isinstance(value, bool) else "a boolean"
    if isinstance(default, int):
        fits = isinstance(value, int) and not isinstance(value, bool)
        return None if fits else "an integer"
    if isinstance(default, float):
        fits = isinstance(value, (int, float)) and not isinstance(value, bool)
        return None if fits else "a number"
    if isinstance(default, str):
        return None if isinstance(value, str) else "a string"
    if isinstance(default, Mapping):
        return None if isinstance(value, Mapping) else "an object"
    if isinstance(default, (list, tuple)):
        return None if isinstance(value, (list, tuple)) else "an array"
    return None


def _contract_kind_of(value: Any) -> str | None:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    return None


def auto_convert_strategy_params(strategy_instance: Any, params: dict) -> dict:
    """Convert configured values to the shape the strategy declares.

    A mapping default keyed by integers makes digit-like text keys arrive as
    integers. An empty mapping default counts as integer-keyed, because its
    intent is stated by the strategy rather than by its contents, and an empty
    default is the ordinary case for an optional weighting. The inner check
    leaves any non-digit key alone, so a mapping keyed by instrument id is
    untouched.

    Args:
        strategy_instance: the strategy the parameters are destined for.
        params: the configured values.

    Returns:
        The values to assign.
    """
    converted_params = {}

    for key, value in params.items():
        if hasattr(strategy_instance, key):
            existing_value = getattr(strategy_instance, key)

            if (
                isinstance(existing_value, dict)
                and isinstance(value, dict)
                and (not existing_value or all(isinstance(k, int) for k in existing_value.keys()))
            ):
                converted_params[key] = {
                    int(k) if isinstance(k, str) and k.isdigit() else k: v for k, v in value.items()
                }
            else:
                converted_params[key] = value
        else:
            converted_params[key] = value
    return converted_params


__all__ = [
    "StrategyParameterError",
    "auto_convert_strategy_params",
    "validate_strategy_parameters",
]
