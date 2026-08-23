"""The contract an external strategy implements to be driven live.

This is deliberately not the backtest :class:`~ohlryn.strategy.IStrategy`.
That contract is a vectorized signal contract: it receives an instrument's whole
executed timeline as a frame and answers with signal columns, and driving it
live means owning candle assembly, indicator state, position bookkeeping and
entry/exit resolution -- a live signal engine, which this package does not have
and this runner does not pretend to be.

What the runner owns is the process: a tick fires, something decides what it
wants done, and the coordinator turns that into orders. So the live contract is
that decision and nothing else. One method receives the clock, a read-only view
of the venue and a read-only view of the order book, and answers with the
commands it wants applied. Whoever owns a signal engine -- a consumer with its
own, or a later slice of this package -- implements this in terms of theirs.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from ohlryn.live import (
    ExecutionOrderSnapshot,
    IExchange,
    LiveExecutionCoordinator,
    OrderIntent,
)


@dataclass(frozen=True, slots=True)
class SubmitOrder:
    """Ask for one order to be registered and sent.

    ``intent`` carries its own ``client_order_id`` because the coordinator
    registers that id durably before any transport is used: an id a strategy
    can reproduce after a restart is what keeps a retry from becoming a second
    position.
    """

    intent: OrderIntent


@dataclass(frozen=True, slots=True)
class CancelOrder:
    """Ask for one managed order to be cancelled."""

    client_order_id: str


OrderCommand = SubmitOrder | CancelOrder


class LiveOrderBook:
    """What a strategy may ask about the orders this process manages.

    A read model rather than the coordinator itself: a strategy that held the
    coordinator could submit around the runner, and the order gate would then
    be a convention rather than a boundary.
    """

    # Name-mangled for the same reason ``ReadOnlyExchange`` mangles its
    # delegate: a single underscore is a note to the reader, and this is meant
    # to be a boundary rather than a note.
    __slots__ = ("__coordinator",)

    def __init__(self, coordinator: LiveExecutionCoordinator) -> None:
        self.__coordinator = coordinator

    def get(self, client_order_id: str) -> ExecutionOrderSnapshot | None:
        return self.__coordinator.get_order(client_order_id)

    def all(self, symbol: str | None = None) -> tuple[ExecutionOrderSnapshot, ...]:
        return self.__coordinator.orders(symbol)

    def pending(
        self,
        symbol: str | None = None,
        *,
        strategy_id: str | None = None,
        include_protective: bool = False,
    ) -> tuple[ExecutionOrderSnapshot, ...]:
        return self.__coordinator.pending_orders(
            symbol, strategy_id=strategy_id, include_protective=include_protective
        )

    def has_pending(
        self,
        symbol: str,
        *,
        strategy_id: str | None = None,
        include_protective: bool = False,
    ) -> bool:
        return self.__coordinator.has_pending_order(
            symbol, strategy_id=strategy_id, include_protective=include_protective
        )


@dataclass(frozen=True, slots=True)
class LiveContext:
    """Everything one tick hands a strategy.

    ``market`` is always the read-only venue view, even on a run that has been
    authorized to trade: order writes belong to the coordinator, which owns
    order identity and the fill watermark, and a strategy that could write
    directly would be keeping a second, unreconciled book.
    """

    now: datetime
    market: IExchange
    order_book: LiveOrderBook
    orders_enabled: bool


class LiveStrategy(Protocol):
    """One externally supplied decision maker, driven once per tick.

    Deliberately not ``@runtime_checkable``: that check only asks whether the
    attributes exist, so an object whose ``strategy_id`` is a number would pass
    it and then produce order ids the coordinator cannot key on. Ask
    :func:`is_live_strategy` instead of ``isinstance``.
    """

    strategy_id: str

    async def start(self, context: LiveContext) -> None:
        """Prepare for the first tick. Raising here refuses the whole run."""
        ...

    async def on_tick(self, context: LiveContext) -> Sequence[OrderCommand]:
        """Decide what this tick wants done. Returning nothing is normal."""
        ...

    async def stop(self) -> None:
        """Release whatever ``start`` acquired. Called on every shutdown path."""
        ...


def is_live_strategy(candidate: object) -> bool:
    """Whether an object answers every call the tick loop will make of it.

    Hand-written rather than ``isinstance`` against a ``runtime_checkable``
    protocol, which only checks that the attributes exist: an object whose
    ``strategy_id`` is a number would pass that and then produce order ids the
    coordinator cannot key on.
    """

    return all(
        callable(getattr(candidate, name, None)) for name in ("start", "on_tick", "stop")
    ) and isinstance(getattr(candidate, "strategy_id", None), str)


__all__ = [
    "CancelOrder",
    "LiveContext",
    "LiveOrderBook",
    "LiveStrategy",
    "OrderCommand",
    "SubmitOrder",
    "is_live_strategy",
]
