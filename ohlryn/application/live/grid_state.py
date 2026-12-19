"""Durable Grid attempt fields shared by the driver and startup recovery."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ohlryn.live import (
    ExecutionEventKind,
    ExecutionOrderRole,
    ExecutionStatus,
    OrderIntent,
    OrderSide,
    StrategyRisk,
    TimeInForce,
)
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


def retired_grid_cancellations(
    path: Path, ids: set[str], *, strategy_id: str, symbol: str
) -> set[str]:
    """Prove zero-fill cancellations imported by older ladder replacements.

    A repeated price could pull an unrelated retired ID into the ladder without
    its intent. Only the run's terminal event can attest to that cancellation
    after checkpoint expiry. Conflicting evidence invalidates the whole ID.
    """
    canceled: set[str] = set()
    venue_ids: dict[str, str] = {}
    disputed: set[str] = set()
    try:
        with path.open("rb") as events:
            for line in events:
                event = json.loads(line)
                if not isinstance(event, dict):
                    return set()
                identity = event.get("client_order_id")
                if identity not in ids:
                    continue
                order_id = event.get("order_id")
                if order_id and venue_ids.setdefault(identity, order_id) != order_id:
                    disputed.add(identity)
                kind = event.get("kind")
                status = event.get("status")
                filled = event.get("cumulative_filled_quantity")
                if (
                    event.get("strategy_id") != strategy_id
                    or event.get("symbol") != symbol
                    or event.get("role") != ExecutionOrderRole.PRIMARY
                    or event.get("order_type") != OrderType.LIMIT
                    or isinstance(filled, bool)
                    or filled != 0
                    or event.get("fill_quantity") != 0
                    or kind == ExecutionEventKind.FILL_APPLIED
                    or status in (ExecutionStatus.PARTIALLY_FILLED, ExecutionStatus.FILLED)
                ):
                    disputed.add(identity)
                elif kind == ExecutionEventKind.TERMINAL_CONFIRMED:
                    if status == ExecutionStatus.CANCELED and order_id:
                        canceled.add(identity)
                    else:
                        disputed.add(identity)
                elif identity in canceled:
                    disputed.add(identity)
    except (OSError, ValueError, TypeError):
        return set()
    return canceled - disputed
