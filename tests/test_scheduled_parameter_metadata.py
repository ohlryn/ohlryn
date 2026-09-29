"""Strategy-owned schedule metadata resolves through one public contract."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import pytest

from ohlryn.backtest.engine.parameters import StrategyParameterError, validate_strategy_parameters
from ohlryn.strategy import (
    IStrategy,
    ScheduleEffect,
    ScheduleMetadataError,
    StrategyLoader,
    WorkspaceStrategySource,
    resolve_parameter_contracts,
)


def test_annotated_parameters_resolve_to_the_existing_contract_shape() -> None:
    class AnnotatedStrategy(IStrategy):
        fast: Annotated[int, ScheduleEffect.RECOMPUTE_INDICATORS] = 10
        risk: Annotated[float, ScheduleEffect.RUNTIME_ONLY] = 0.01
        enabled: Annotated[bool, ScheduleEffect.RUNTIME_ONLY] = True
        plain = 1

    assert resolve_parameter_contracts(AnnotatedStrategy) == {
        "fast": {"kind": "number", "schedulable": True, "effect": "recompute-indicators"},
        "risk": {"kind": "number", "schedulable": True, "effect": "runtime-only"},
        "enabled": {"kind": "boolean", "schedulable": True, "effect": "runtime-only"},
    }
    validate_strategy_parameters(
        AnnotatedStrategy, {"fast": 11, "risk": 0.02}, label="test", scheduled=True
    )
    with pytest.raises(StrategyParameterError, match="does not declare a scheduling contract"):
        validate_strategy_parameters(AnnotatedStrategy, {"plain": 2}, label="test", scheduled=True)


def test_inherited_annotation_uses_the_selected_subclass_default() -> None:
    class Parent(IStrategy):
        fast: Annotated[int, ScheduleEffect.RECOMPUTE_INDICATORS] = 10

    class Child(Parent):
        fast = 12

    assert Child.fast == 12
    assert resolve_parameter_contracts(Child)["fast"]["effect"] == "recompute-indicators"
    validate_strategy_parameters(Child, {"fast": 13}, label="test", scheduled=True)

    class InvalidChild(Parent):
        fast = True

    with pytest.raises(ScheduleMetadataError, match="default does not match"):
        resolve_parameter_contracts(InvalidChild)


def test_float_annotation_requires_a_float_default_before_validation() -> None:
    class Invalid(IStrategy):
        risk: Annotated[float, ScheduleEffect.RUNTIME_ONLY] = 1

    with pytest.raises(StrategyParameterError, match="default does not match"):
        validate_strategy_parameters(Invalid, {"risk": 1.5}, label="test", scheduled=True)


def test_postponed_annotated_alias_fails_instead_of_being_ignored() -> None:
    invalid = type(
        "Invalid",
        (IStrategy,),
        {"__annotations__": {"risk": "Sched[float, ScheduleEffect.RUNTIME_ONLY]"}, "risk": 0.1},
    )

    with pytest.raises(ScheduleMetadataError, match="use Annotated directly"):
        resolve_parameter_contracts(invalid)


def test_legacy_contract_still_resolves_without_annotations() -> None:
    class Legacy(IStrategy):
        fast = 10
        parameter_contracts = {
            "fast": {"kind": "number", "schedulable": True, "effect": "runtime-only"}
        }

    assert resolve_parameter_contracts(Legacy) is Legacy.parameter_contracts


def test_starter_annotations_resolve_after_workspace_module_is_unloaded() -> None:
    workspace = Path(__file__).parents[1] / "ohlryn/templates/deploy_starter"
    strategy = (
        StrategyLoader(IStrategy)
        .load(WorkspaceStrategySource(workspace))
        .select("CrossoverStrategy")
    )

    contracts = resolve_parameter_contracts(strategy)

    assert contracts["fast"]["effect"] == "recompute-indicators"
    assert contracts["stake_amount"]["effect"] == "runtime-only"


@pytest.mark.parametrize(
    ("declaration", "message"),
    [
        ({"fast": Annotated[str, ScheduleEffect.RUNTIME_ONLY]}, "int, float, or bool"),
        ({"fast": Annotated[int, "runtime-only"]}, "exactly one ScheduleEffect"),
        (
            {
                "fast": Annotated[
                    int, ScheduleEffect.RUNTIME_ONLY, ScheduleEffect.RECOMPUTE_INDICATORS
                ]
            },
            "exactly one ScheduleEffect",
        ),
    ],
)
def test_invalid_annotation_is_rejected_even_without_a_schedule(
    declaration: dict, message: str
) -> None:
    invalid = type("Invalid", (IStrategy,), {"__annotations__": declaration, "fast": 10})

    with pytest.raises(StrategyParameterError, match=message):
        validate_strategy_parameters(invalid, {}, label="test")


def test_mixed_legacy_and_annotated_declarations_are_rejected() -> None:
    class Mixed(IStrategy):
        fast: Annotated[int, ScheduleEffect.RECOMPUTE_INDICATORS] = 10
        parameter_contracts = {
            "fast": {"kind": "number", "schedulable": True, "effect": "runtime-only"}
        }

    with pytest.raises(ScheduleMetadataError, match="mixes Annotated and parameter_contracts"):
        resolve_parameter_contracts(Mixed)
