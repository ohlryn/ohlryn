"""Deterministic execution-stage ordering contracts."""

from __future__ import annotations

from enum import StrEnum
from typing import cast

from ohlryn.backtest._validation import SpecValidationError, _require_finite_number
from ohlryn.backtest.spec import (
    EventOrderPolicy,
    ExecutionPolicySpec,
)
from ohlryn.models.trade import PositionSide


class ExecutionStage(StrEnum):
    """Public stages ordered by the selected execution policy."""

    FUNDING = "funding"
    LIQUIDATION = "liquidation"
    STOP_LOSS = "stop_loss"
    ENTRY = "entry"
    POSITION_ADJUSTMENT = "position_adjustment"
    EXIT = "exit"
    GRID = "grid"
    RANKING_ENTRY = "ranking_entry"
    TAKE_PROFIT = "take_profit"


CANDLE_EVENT_ORDER_V1_STAGE_ORDER = tuple(ExecutionStage)
_CANDLE_EVENT_ORDER_V1_RANK = {
    stage: rank for rank, stage in enumerate(CANDLE_EVENT_ORDER_V1_STAGE_ORDER)
}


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
    if policy.event_order is EventOrderPolicy.CANDLE_EVENT_ORDER_V1:
        return tuple(sorted(resolved, key=_CANDLE_EVENT_ORDER_V1_RANK.__getitem__))
    raise SpecValidationError("execution_policy event_order must be candle_event_order_v1")


def _coerce_execution_stage(value: object) -> ExecutionStage:
    try:
        return ExecutionStage(cast(str, value))
    except Exception as exc:
        raise SpecValidationError("unknown execution stage") from exc


def resolve_stop_loss_fill_price(
    *,
    side: PositionSide,
    trigger_price: int | float,
    open_price: int | float,
    low_price: int | float,
    high_price: int | float,
) -> int | float | None:
    """Return the side-mirrored stop-loss fill price, or None if untriggered.

    A breach fills at the stop price; when the candle opens beyond the stop
    (gap through, or a profit stop above the open) the fill is the open.
    """

    trigger_price, open_price, low_price, high_price = _require_trigger_inputs(
        "stop loss",
        side,
        trigger_price,
        open_price,
        low_price,
        high_price,
    )
    if side is PositionSide.LONG:
        if low_price > trigger_price:
            return None
        return open_price if trigger_price > open_price else trigger_price
    if high_price < trigger_price:
        return None
    return open_price if trigger_price < open_price else trigger_price


def resolve_take_profit_fill_price(
    *,
    side: PositionSide,
    trigger_price: int | float,
    open_price: int | float,
    low_price: int | float,
    high_price: int | float,
) -> int | float | None:
    """Return the side-mirrored take-profit fill price, or None if unreached.

    A reach fills at the target price; when the candle opens beyond the target
    (gap up) the fill is the open.
    """

    trigger_price, open_price, low_price, high_price = _require_trigger_inputs(
        "take profit",
        side,
        trigger_price,
        open_price,
        low_price,
        high_price,
    )
    if side is PositionSide.LONG:
        if high_price < trigger_price:
            return None
        return open_price if open_price > trigger_price else trigger_price
    if low_price > trigger_price:
        return None
    return open_price if open_price < trigger_price else trigger_price


def resolve_grid_entry_fill_price(
    *,
    side: PositionSide,
    level_price: int | float,
    open_price: int | float,
    low_price: int | float,
    high_price: int | float,
) -> int | float | None:
    """Return the side-mirrored grid-level fill price, or None if untouched.

    A level trades when the candle reaches it against the position's entry
    side (the low for a long buy ladder, the high for a short sell ladder)
    and fills at the level price; a gap through the level fills at the open
    with price improvement, as a resting limit would. This deliberately diverges from
    the historical simulator, which skipped a gapped-through level for that
    candle; the gap rule here matches the stop/target resolvers above.
    """

    level_price, open_price, low_price, high_price = _require_trigger_inputs(
        "grid entry",
        side,
        level_price,
        open_price,
        low_price,
        high_price,
    )
    if side is PositionSide.LONG:
        if low_price > level_price:
            return None
        return open_price if open_price < level_price else level_price
    if high_price < level_price:
        return None
    return open_price if open_price > level_price else level_price


def resolve_long_entry_target_fill_price(
    *,
    trigger_price: int | float,
    open_price: int | float,
    low_price: int | float,
    high_price: int | float,
) -> int | float | None:
    """Return the fill for the canonical long entry target, or ``None``.

    An opening price at or above the trigger is a gap-through market fill at the
    open. Otherwise the candle must reach the trigger and fills there.
    """

    trigger_price, open_price, low_price, high_price = _require_trigger_inputs(
        "long entry target",
        PositionSide.LONG,
        trigger_price,
        open_price,
        low_price,
        high_price,
    )
    if high_price < trigger_price:
        return None
    return open_price if open_price >= trigger_price else trigger_price


def resolve_short_entry_target_fill_price(
    *,
    trigger_price: int | float,
    open_price: int | float,
    low_price: int | float,
    high_price: int | float,
) -> int | float | None:
    """Return the fill for the canonical short entry target, or ``None``."""

    trigger_price, open_price, low_price, high_price = _require_trigger_inputs(
        "short entry target",
        PositionSide.SHORT,
        trigger_price,
        open_price,
        low_price,
        high_price,
    )
    if low_price > trigger_price:
        return None
    return open_price if open_price <= trigger_price else trigger_price


def _require_trigger_inputs(
    label: str,
    side: PositionSide,
    trigger_price: object,
    open_price: object,
    low_price: object,
    high_price: object,
) -> tuple[int | float, int | float, int | float, int | float]:
    if type(side) is not PositionSide:
        raise SpecValidationError(f"{label} side must be exact PositionSide")
    values = []
    for name, value in (
        ("trigger price", trigger_price),
        ("open_price", open_price),
        ("low_price", low_price),
        ("high_price", high_price),
    ):
        number = _require_finite_number(value, f"{label} {name}")
        if number <= 0:
            raise SpecValidationError(f"{label} {name} must be greater than zero")
        values.append(number)
    trigger, open_value, low_value, high_value = values
    if not low_value <= open_value <= high_value:
        raise SpecValidationError(f"{label} candle prices must form a valid low/open/high envelope")
    return trigger, open_value, low_value, high_value


__all__ = [
    "CANDLE_EVENT_ORDER_V1_STAGE_ORDER",
    "ExecutionStage",
    "resolve_execution_stage_order",
    "resolve_grid_entry_fill_price",
    "resolve_long_entry_target_fill_price",
    "resolve_short_entry_target_fill_price",
    "resolve_stop_loss_fill_price",
    "resolve_take_profit_fill_price",
]
