"""A grid level the venue acknowledged and still rests, and its row in an open-order listing."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from _execution_doubles import NOW

from ohlryn.live import (
    ExchangeOrder,
    ExchangePositionSide,
    ExecutionOrderRole,
    ExecutionStatus,
    OrderSide,
    OrderStatus,
    TimeInForce,
)
from ohlryn.live.execution import ExecutionOrderSnapshot
from ohlryn.models.trade import OrderType


def _client_id(index: int) -> str:
    return f"oh1_{index:032x}"


def resting(index: int, **changes: object) -> ExecutionOrderSnapshot:
    """A grid level acknowledged an hour ago and due now."""

    created = NOW - timedelta(hours=1)
    snapshot = ExecutionOrderSnapshot(
        client_order_id=_client_id(index),
        order_id=f"venue-{index}",
        symbol="BTC/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        amount=1.0,
        price=100.0 - index,
        reduce_only=False,
        role=ExecutionOrderRole.PRIMARY,
        strategy_id="grid",
        status=ExecutionStatus.PENDING,
        cumulative_filled_quantity=0.0,
        cumulative_filled_quote=0.0,
        average_fill_price=0.0,
        created_at=created,
        updated_at=created,
        deadline=NOW,
        cancel_requested_at=None,
        last_fill_at=None,
        event_sequence=1,
        rests=True,
        time_in_force=TimeInForce.GTC,
    )
    return replace(snapshot, **changes)


def venue_row(
    snapshot: ExecutionOrderSnapshot,
    *,
    status: OrderStatus = OrderStatus.PENDING,
    executed_quantity: float = 0.0,
    conditional_triggered: bool = False,
) -> ExchangeOrder:
    return ExchangeOrder(
        order_id=snapshot.order_id,
        client_order_id=snapshot.client_order_id,
        symbol=snapshot.symbol,
        status=status,
        type=snapshot.order_type,
        side=snapshot.side,
        position_side=ExchangePositionSide.BOTH,
        price=snapshot.price or 0.0,
        avg_price=(snapshot.price or 0.0) if executed_quantity else 0.0,
        orig_qty=snapshot.amount,
        exec_qty=executed_quantity,
        exec_quote=executed_quantity * (snapshot.price or 0.0),
        time_in_force=TimeInForce.GTC,
        updated_at=NOW,
        conditional_triggered=conditional_triggered,
    )
