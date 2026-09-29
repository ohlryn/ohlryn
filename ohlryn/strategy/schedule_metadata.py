"""Resolve strategy-owned schedule declarations without instantiating a strategy."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Any, get_args, get_origin

from .base import ParameterContract, ScheduleEffect


class ScheduleMetadataError(ValueError):
    """A strategy declares ambiguous or invalid schedule metadata."""


def resolve_parameter_contracts(strategy_cls: type[Any]) -> Mapping[str, ParameterContract]:
    """Normalize ``Annotated`` or legacy dict declarations to the same contracts.

    Hints are inspected at strategy setup, not during a candle callback. The
    strategy loader unregisters workspace modules after import, so postponed
    annotations are parsed without relying on those modules remaining importable.
    The selected class's current default decides whether an inherited hint fits.
    """

    hints: dict[str, object] = {}
    for owner in reversed(strategy_cls.__mro__):
        hints.update(owner.__dict__.get("__annotations__", {}))
    annotated: dict[str, ParameterContract] = {}
    for name, hint in hints.items():
        parts = _annotation_parts(hint)
        if parts is None:
            continue
        value_type, metadata = parts
        if len(metadata) != 1 or not isinstance(metadata[0], ScheduleEffect):
            raise ScheduleMetadataError(
                f"{strategy_cls.__name__}.{name} needs exactly one ScheduleEffect"
            )
        if value_type not in (int, float, bool):
            raise ScheduleMetadataError(
                f"{strategy_cls.__name__}.{name} must annotate int, float, or bool"
            )
        if not hasattr(strategy_cls, name):
            raise ScheduleMetadataError(
                f"{strategy_cls.__name__}.{name} needs a class-level default"
            )
        default = getattr(strategy_cls, name)
        if value_type is bool:
            valid_default = type(default) is bool
        elif value_type is int:
            valid_default = type(default) is int
        else:
            valid_default = type(default) is float
        if not valid_default:
            raise ScheduleMetadataError(
                f"{strategy_cls.__name__}.{name} default does not match its annotation"
            )
        annotated[name] = {
            "kind": "boolean" if value_type is bool else "number",
            "schedulable": True,
            "effect": metadata[0].value,
        }
    legacy = strategy_cls.parameter_contracts
    if annotated and legacy:
        raise ScheduleMetadataError(
            f"{strategy_cls.__name__} mixes Annotated and parameter_contracts declarations"
        )
    return MappingProxyType(annotated) if annotated else legacy


def _annotation_parts(hint: object) -> tuple[type | None, list[object]] | None:
    if isinstance(hint, str):
        if "Annotated" not in hint:
            if "ScheduleEffect." in hint:
                raise ScheduleMetadataError("use Annotated directly for schedule declarations")
            return None
        try:
            expression = ast.parse(hint, mode="eval").body
        except SyntaxError as exc:
            raise ScheduleMetadataError(f"invalid Annotated expression: {hint!r}") from exc
        if not isinstance(expression, ast.Subscript) or _symbol(expression.value) not in (
            "Annotated",
            "typing.Annotated",
        ):
            if "ScheduleEffect." in hint:
                raise ScheduleMetadataError("use Annotated directly for schedule declarations")
            return None
        items = (
            expression.slice.elts if isinstance(expression.slice, ast.Tuple) else [expression.slice]
        )
        if not items:
            raise ScheduleMetadataError(f"invalid Annotated expression: {hint!r}")
        value_type = {"int": int, "float": float, "bool": bool}.get(_symbol(items[0]) or "")
        values = {
            "ScheduleEffect.RUNTIME_ONLY": ScheduleEffect.RUNTIME_ONLY,
            "ScheduleEffect.RECOMPUTE_INDICATORS": ScheduleEffect.RECOMPUTE_INDICATORS,
        }
        return value_type, [values.get(_symbol(item) or "") for item in items[1:]]
    if get_origin(hint) is Annotated:
        value_type, *metadata = get_args(hint)
        return value_type, metadata
    return None


def _symbol(expression: ast.expr) -> str | None:
    if isinstance(expression, ast.Name):
        return expression.id
    if isinstance(expression, ast.Attribute):
        parent = _symbol(expression.value)
        return f"{parent}.{expression.attr}" if parent else None
    return None


def runtime_only_schedule_keys(strategy: Any) -> frozenset[str]:
    """Use resolved effects, falling back to the old runtime-only list."""

    contracts = resolve_parameter_contracts(type(strategy))
    if contracts:
        return frozenset(
            name for name, contract in contracts.items() if contract["effect"] == "runtime-only"
        )
    return frozenset(getattr(strategy, "runtime_only_param_keys", ()))


__all__ = [
    "ScheduleMetadataError",
    "resolve_parameter_contracts",
    "runtime_only_schedule_keys",
]
