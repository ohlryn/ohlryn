"""Recover one managed order through the coordinator's normal update path."""

from enum import Enum, auto

from ohlryn.live import (
    ExecutionOrderSnapshot,
    IExchange,
    InvalidClientOrderIdentity,
    LiveExecutionCoordinator,
)


class OrderRecovery(Enum):
    RESOLVED = auto()
    MISSING = auto()
    OWNERSHIP_LOST = auto()
    FILL_PENDING = auto()


def terminal_and_projected(coordinator: LiveExecutionCoordinator, client_order_id: str) -> bool:
    current = coordinator.get_order(client_order_id)
    return (
        current is not None
        and current.status.is_terminal
        and not coordinator.has_pending_fill_projection(client_order_id)
    )


async def recover_managed_order(
    coordinator: LiveExecutionCoordinator, venue: IExchange, order: ExecutionOrderSnapshot
) -> OrderRecovery | InvalidClientOrderIdentity:
    try:
        observation = await venue.get_order(
            symbol=order.symbol,
            order_id=order.order_id,
            client_order_id=order.client_order_id,
        )
    except InvalidClientOrderIdentity as error:
        # Only a lookup failure can be tolerated by a read-only caller.
        return error

    if observation is None:
        # The stream can finish the order while the lookup is in flight.
        if terminal_and_projected(coordinator, order.client_order_id):
            return OrderRecovery.RESOLVED
        return OrderRecovery.MISSING

    # The coordinator matches ownership under its own locking and uses its
    # cumulative watermark to project only newly observed fills.
    if await coordinator.on_exchange_update(observation) is None:
        return OrderRecovery.OWNERSHIP_LOST
    if coordinator.has_pending_fill_projection(order.client_order_id):
        return OrderRecovery.FILL_PENDING
    return OrderRecovery.RESOLVED
