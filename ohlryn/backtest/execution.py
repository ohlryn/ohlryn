"""Deterministic execution-stage ordering contracts."""

from __future__ import annotations

from enum import StrEnum

from ohlryn.backtest._validation import SpecValidationError
from ohlryn.backtest.spec import (
    EventOrderPolicy,
    ExecutionPolicySpec,
)


class ExecutionStage(StrEnum):
    """Public stages ordered by the selected execution policy."""

    ENTRY = "entry"
    POSITION_ADJUSTMENT = "position_adjustment"
    STOP_LOSS = "stop_loss"
    TAKE_PROFIT = "take_profit"
    EXIT = "exit"
    GRID = "grid"
    RANKING_ENTRY = "ranking_entry"
    FUNDING = "funding"
    LIQUIDATION = "liquidation"


OHLC_PRIORITY_V1_STAGE_ORDER = tuple(ExecutionStage)
_OHLC_PRIORITY_V1_RANK = {stage: rank for rank, stage in enumerate(OHLC_PRIORITY_V1_STAGE_ORDER)}


def resolve_execution_stage_order(
    stages: list[ExecutionStage | str] | tuple[ExecutionStage | str, ...],
    policy: ExecutionPolicySpec,
) -> tuple[ExecutionStage, ...]:
    """Resolve stage identifiers with stable ordering and duplicate preservation."""

    if not isinstance(policy, ExecutionPolicySpec):
        raise SpecValidationError("execution stage resolver policy must be ExecutionPolicySpec")
    if not isinstance(stages, (list, tuple)):
        raise SpecValidationError("execution stages must be an array")

    resolved = tuple(_coerce_execution_stage(stage) for stage in stages)
    if policy.event_order is EventOrderPolicy.OHLC_PRIORITY_V1:
        return tuple(sorted(resolved, key=_OHLC_PRIORITY_V1_RANK.__getitem__))
    raise SpecValidationError("execution_policy event_order must be ohlc_priority_v1")


def _coerce_execution_stage(value: object) -> ExecutionStage:
    try:
        return ExecutionStage(value)
    except Exception as exc:
        raise SpecValidationError("unknown execution stage") from exc


__all__ = [
    "OHLC_PRIORITY_V1_STAGE_ORDER",
    "ExecutionStage",
    "resolve_execution_stage_order",
]
