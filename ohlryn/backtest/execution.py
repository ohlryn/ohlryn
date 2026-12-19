"""Deterministic execution-stage ordering contracts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import cast

from ohlryn.backtest._validation import SpecValidationError, _require_finite_number
from ohlryn.backtest.spec import (
    EventOrderPolicy,
    ExecutionPolicySpec,
)
from ohlryn.models.trade import OrderSpec, OrderType, PositionSide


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


@dataclass(frozen=True, slots=True)
class ResolvedOrder:
    """How one order a strategy asked for reaches the market, in both modes.

    Both modes read the same object and each takes the part it can answer.

    A **level** is shared: a backtest asks whether the candle reached it and a
    venue answers by resting an order there. That is one question about one
    number, so a strategy that bids under the market means the same thing in
    research as in production.

    **Patience, retries and a fallback to market** are live's alone. They are
    measured in seconds inside a candle, and a candle-resolution engine has no
    clock inside one -- it does not model queue position, partial fills or
    latency either. Refusing to express them for that reason was refusing a
    strategy the right to say something reasonable, so the backtest simply does
    not read them.

    The one field a backtest must not ignore is ``then_market``. "Take the
    market if this does not fill" describes an order that *always* fills, so
    asking a candle whether it reached the level would answer a question the
    strategy did not ask. Such an order is a market order at candle resolution,
    which is what :attr:`candle_level` says.
    """

    #: Where the order rests, or ``None`` to go to the market now.
    limit_price: float | None
    #: How long one attempt rests before it is withdrawn.
    patience: timedelta
    #: How many times the limit is placed in all, the first attempt included.
    attempts: int
    #: Whether the market is taken once those attempts are used up.
    then_market: bool

    @property
    def candle_level(self) -> float | None:
        """The level a candle is asked about, or ``None`` if it fills at market."""

        return None if self.then_market else self.limit_price


def resolve_order_spec(spec: OrderSpec, *, label: str) -> ResolvedOrder:
    """Read one strategy order spec, refusing only what it cannot mean.

    Refused at the point of use rather than at preflight, because what a
    callback will answer is not knowable before it answers.
    """

    if not isinstance(spec, OrderSpec):
        raise SpecValidationError(f"{label} must answer with an OrderSpec")
    if spec.order_type is OrderType.MARKET:
        return ResolvedOrder(limit_price=None, patience=timedelta(0), attempts=1, then_market=True)
    if spec.order_type is not OrderType.LIMIT:
        raise SpecValidationError(
            f"{label} asked for {spec.order_type.value}; a strategy may choose between a "
            "market order and a limit order, and a venue's other kinds are the engine's"
        )
    if not _positive_finite(spec.price):
        raise SpecValidationError(f"{label} asked for a limit order without a price")
    if not isinstance(spec.max_retries, int) or spec.max_retries < 0:
        raise SpecValidationError(f"{label} asked for a negative number of retries")
    if not _positive_finite(spec.time_in_force_seconds):
        raise SpecValidationError(f"{label} asked for a limit order with no time to live")
    return ResolvedOrder(
        limit_price=float(spec.price),
        patience=timedelta(seconds=float(spec.time_in_force_seconds)),
        attempts=1 + spec.max_retries,
        then_market=bool(spec.fallback_to_market),
    )


def resolve_limit_order_fill_price(
    *,
    buying: bool,
    limit_price: int | float,
    open_price: int | float,
    low_price: int | float,
    high_price: int | float,
) -> int | float | None:
    """Return where a limit resting for the whole candle filled, or ``None``.

    A limit is defined by the direction it sits, not by whose position it
    belongs to: a buy rests below the market and a sell rests above, whether
    the buy opens a long or closes a short. The candle rule is the ladder's --
    reached fills at the level, gapped through fills at the open with price
    improvement -- so this is that resolver under the name that says which
    input decides.
    """

    return resolve_grid_entry_fill_price(
        side=PositionSide.LONG if buying else PositionSide.SHORT,
        level_price=limit_price,
        open_price=open_price,
        low_price=low_price,
        high_price=high_price,
    )


def _positive_finite(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and type(value) is not bool
        and value > 0
        and (value == value)
        and value not in (float("inf"), float("-inf"))
    )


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


def resolve_take_profit_order(order_type: OrderType, *, at_venue: bool) -> OrderType:
    """Translate a target into the order that will actually be sent."""
    if order_type is OrderType.LIMIT:
        if not at_venue:
            raise SpecValidationError(
                "LIMIT take profit requires effective live.take_profit='venue'"
            )
        return OrderType.LIMIT
    if order_type is not OrderType.MARKET:
        raise SpecValidationError("take profit order_type must be MARKET or LIMIT")
    return OrderType.TAKE_PROFIT_MARKET if at_venue else OrderType.MARKET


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
    "ResolvedOrder",
    "resolve_execution_stage_order",
    "resolve_grid_entry_fill_price",
    "resolve_limit_order_fill_price",
    "resolve_long_entry_target_fill_price",
    "resolve_order_spec",
    "resolve_short_entry_target_fill_price",
    "resolve_stop_loss_fill_price",
    "resolve_take_profit_fill_price",
]
