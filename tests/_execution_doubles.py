"""In-memory doubles for the execution coordinator's ports.

`LiveExecutionCoordinator` takes an exchange, a checkpoint repository, an event
sink and a clock. A test that does not care what they hold wants these, not
another copy of them.
"""

from __future__ import annotations

from datetime import UTC, datetime

from ohlryn.live import ExchangeOrder, ExchangePositionSide, OrderSide, OrderStatus, TimeInForce
from ohlryn.models.trade import OrderType


class MemoryRepository:
    """A checkpoint that lives for one test, optionally starting from one."""

    def __init__(self, checkpoint=None) -> None:
        self.checkpoint = checkpoint

    async def load_checkpoint(self):
        return self.checkpoint

    async def save_checkpoint(self, checkpoint) -> None:
        self.checkpoint = checkpoint


class MemoryEventSink:
    """Every event a run emitted, in order."""

    def __init__(self) -> None:
        self.events: list = []

    async def emit(self, event) -> None:
        self.events.append(event)


class NullEventSink:
    """Takes every event and keeps none."""

    async def emit(self, event) -> None:
        return None


NOW = datetime(2026, 8, 21, 1, tzinfo=UTC)


def exchange_order(
    *,
    status: OrderStatus,
    executed_quantity: float,
    updated_at: datetime = NOW,
    order_type: OrderType = OrderType.LIMIT,
    average_price: float = 100.0,
    executed_quote: float | None = None,
) -> ExchangeOrder:
    return ExchangeOrder(
        order_id="venue-1",
        client_order_id="client-1",
        symbol="BTC/USDT:USDT",
        status=status,
        type=order_type,
        side=OrderSide.BUY,
        position_side=ExchangePositionSide.BOTH,
        price=100.0,
        avg_price=average_price if executed_quantity else 0.0,
        orig_qty=10.0,
        exec_qty=executed_quantity,
        exec_quote=(
            executed_quantity * average_price if executed_quote is None else executed_quote
        ),
        time_in_force=TimeInForce.GTC,
        updated_at=updated_at,
    )


class RecordingExchange:
    def __init__(self) -> None:
        self.created = 0
        self.cancelled = []
        self.observations = []
        self.order_reads = []
        self.submissions = []

    async def create_order(self, **kwargs: object) -> ExchangeOrder:
        self.created += 1
        self.submissions.append(kwargs)
        return exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0)

    async def cancel_order(self, **kwargs: object) -> dict[str, str]:
        self.cancelled.append(kwargs)
        return {"id": "venue-1", "status": "CANCELED"}

    async def get_order(self, **kwargs: object) -> ExchangeOrder | None:
        self.order_reads.append(kwargs)
        return self.observations.pop(0) if self.observations else None


class MutableClock:
    def __init__(self, now: datetime = NOW) -> None:
        self.current = now

    def now(self) -> datetime:
        return self.current
