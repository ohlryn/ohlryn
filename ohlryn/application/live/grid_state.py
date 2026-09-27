"""Durable Grid attempt fields shared by the driver and startup recovery."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ohlryn.live import ExecutionOrderRole, OrderIntent, OrderSide, StrategyRisk, TimeInForce
from ohlryn.models.trade import OrderType


def grid_attempt_record(intent: OrderIntent) -> dict[str, Any]:
    """Keep enough of the pre-submit intent to adopt an observed venue order."""

    if (
        intent.order_type is not OrderType.LIMIT
        or intent.role is not ExecutionOrderRole.PRIMARY
        or not intent.rests
        or intent.reduce_only
        or intent.logical_risk is not StrategyRisk.INCREASE
        or intent.price is None
        or intent.tag is None
    ):
        raise ValueError("only a primary resting Grid entry can be prepared")
    return {
        "client_order_id": intent.client_order_id,
        "side": intent.side.value,
        "amount": intent.amount,
        "price": intent.price,
        "tag": intent.tag,
        "time_in_force": None if intent.time_in_force is None else intent.time_in_force.value,
        "sizing_leverage": intent.sizing_leverage,
    }


def prepared_grid_intent(value: Mapping[str, Any], *, strategy_id: str, symbol: str) -> OrderIntent:
    """Reject incomplete or malformed saved attempts before venue adoption."""

    raw_time_in_force = value.get("time_in_force")
    return OrderIntent(
        client_order_id=value["client_order_id"],
        symbol=symbol,
        side=OrderSide(value["side"]),
        order_type=OrderType.LIMIT,
        amount=value["amount"],
        price=value["price"],
        role=ExecutionOrderRole.PRIMARY,
        rests=True,
        logical_risk=StrategyRisk.INCREASE,
        strategy_id=strategy_id,
        tag=value["tag"],
        time_in_force=(None if raw_time_in_force is None else TimeInForce(raw_time_in_force)),
        sizing_leverage=value.get("sizing_leverage"),
    )
