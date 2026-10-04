"""An order the venue never acknowledged, restored from a checkpoint.

The shape a live account kept for days: a market close registered, refused by
the connector before it was sent, and left `SUBMITTING`. Shared by the
coordinator tests that close such an order and the runner tests that audit the
account it waits on.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

from _execution_doubles import (
    NOW,
    MemoryEventSink,
    MemoryRepository,
    MutableClock,
    RecordingExchange,
)

from ohlryn.live import (
    ExchangePosition,
    ExchangePositionDirection,
    ExchangePositionSide,
    ExecutionCheckpoint,
    ExecutionOrderRole,
    ExecutionOrderSnapshot,
    ExecutionPolicy,
    ExecutionStatus,
    LiveExecutionCoordinator,
    OrderSide,
    PositionExpectation,
    PositionReconciliationKind,
    StrategyRisk,
)
from ohlryn.models.trade import OrderType

#: What a live checkpoint held from 2026-10-02 14:34 UTC: a local stop
#: close registered, refused by the connector before sending, and never closed.
STUCK_CLOSE_ID = "oh1_b4197efbc4d04933a9dd2c71fcddc5b4"


def stuck_close(**changes: object) -> ExecutionOrderSnapshot:
    created = NOW - timedelta(days=1)
    snapshot = ExecutionOrderSnapshot(
        client_order_id=STUCK_CLOSE_ID,
        order_id=None,
        symbol="BTC/USDT:USDT",
        side=OrderSide.SELL,
        order_type=OrderType.MARKET,
        amount=0.0009999999999999992,
        price=None,
        reduce_only=False,
        role=ExecutionOrderRole.PRIMARY,
        strategy_id="redacted_5ce9663a95ea5cec",
        status=ExecutionStatus.SUBMITTING,
        cumulative_filled_quantity=0.0,
        cumulative_filled_quote=0.0,
        average_fill_price=0.0,
        created_at=created,
        updated_at=created,
        deadline=created + timedelta(seconds=10),
        cancel_requested_at=None,
        last_fill_at=None,
        event_sequence=1,
        logical_risk=StrategyRisk.DECREASE,
        tag="stop_loss",
    )
    return replace(snapshot, **changes)


async def restored(
    snapshot: ExecutionOrderSnapshot,
    exchange: RecordingExchange,
    clock: MutableClock,
    sink: MemoryEventSink | None = None,
) -> LiveExecutionCoordinator:
    repository = MemoryRepository()
    repository.checkpoint = ExecutionCheckpoint(
        revision=7,
        saved_at=snapshot.updated_at,
        orders=(snapshot,),
        unmatched_updates=(),
        pending_events=(),
        position_event_sequence=0,
    )
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=sink or MemoryEventSink(),
        clock=clock,
    )
    await coordinator.recover([])
    return coordinator


async def tick_until(
    coordinator: LiveExecutionCoordinator, clock: MutableClock, until: datetime
) -> None:
    """Tick every second, which is more often than any order comes due."""

    while clock.current < until:
        clock.current = min(clock.current + timedelta(seconds=1), until)
        await coordinator.tick(clock.current)


GRACE = ExecutionPolicy().unacknowledged_order_grace

#: That account's ledger for the lot, float residue and all.
LEDGER_LOT = PositionExpectation(
    symbol="BTC/USDT:USDT",
    direction=ExchangePositionDirection.LONG,
    quantity=0.0009999999999999992,
)


def venue_long(quantity: float) -> ExchangePosition:
    return ExchangePosition(
        symbol="BTC/USDT:USDT",
        leverage=1.0,
        mark_price=85_000.0,
        avg_price=85_000.0,
        position_side=ExchangePositionSide.BOTH,
        direction=ExchangePositionDirection.LONG,
        position_amount=quantity,
        initial_margin=85.0,
        maintenance_margin=1.0,
        unrealized_pnl=0.0,
    )


async def account_agrees(coordinator: LiveExecutionCoordinator, at: datetime) -> None:
    result = await coordinator.reconcile_position(LEDGER_LOT, venue_long(0.001), now=at)
    assert result.kind is PositionReconciliationKind.MATCHED


def stuck_entry() -> ExecutionOrderSnapshot:
    """An entry registered and never acknowledged, in the shape of the stuck close."""

    return stuck_close(
        side=OrderSide.BUY,
        amount=0.001,
        logical_risk=StrategyRisk.INCREASE,
        tag="entry",
    )
