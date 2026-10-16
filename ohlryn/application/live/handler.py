"""What the runner hands a strategy handler, and what it may ask for back.

The runner owns the process -- the lock, the venue, the coordinator, the order
gate, the checkpoint, the schedule -- and knows nothing about strategies. At
each moment it keeps for a handler -- a candle closing, a lead window opening,
a price pushed, an order settling -- it hands a :class:`LiveContext` to a
:class:`LiveHandler` and routes whatever commands come back through the
coordinator.

That seam is internal. There is exactly one handler in this package, the live
strategy driver, and exactly one contract a strategy author writes against,
``ohlryn.strategy.IStrategy``. This is not a second one: nothing loads a
handler from a config, and a run cannot be pointed at one.

Keeping it a named port rather than folding it into the runner is what keeps
``runner.py`` free of candles, indicators and positions -- and is what lets the
process lifecycle be tested without a strategy at all.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from ohlryn.application.live.position_ledger import LivePositionLedger
from ohlryn.live import (
    ExecutionOrderSnapshot,
    IExchange,
    LiveExecutionCoordinator,
    OrderIntent,
)
from ohlryn.strategy import Repository


@dataclass(frozen=True, slots=True)
class SubmitOrder:
    """Ask for one order to be registered and sent.

    ``intent`` carries its own ``client_order_id`` because the coordinator
    registers that id durably before any transport is used. Recovery reads
    the registered id from the checkpoint; a new grid attempt gets a new id.
    """

    intent: OrderIntent


@dataclass(frozen=True, slots=True)
class CancelOrder:
    """Ask for one managed order to be cancelled."""

    client_order_id: str


OrderCommand = SubmitOrder | CancelOrder


class LiveOrderBook:
    """What a handler may ask about the orders this process manages.

    A read model rather than the coordinator itself: a handler that held the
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

    def has_pending_fill_projection(self, client_order_id: str) -> bool:
        """Whether a managed fill is still waiting to reach the position ledger."""

        return self.__coordinator.has_pending_fill_projection(client_order_id)


@dataclass(frozen=True, slots=True)
class LiveContext:
    """Everything one call hands a strategy.

    ``market`` is always the read-only venue view, even on a run that has been
    authorized to trade: order writes belong to the coordinator, which owns
    order identity and the fill watermark, and a handler that could write
    directly would be keeping a second, unreconciled book.
    """

    now: datetime
    market: IExchange
    order_book: LiveOrderBook
    orders_enabled: bool
    #: Where this run keeps what it holds and what a strategy chose to
    #: remember. Provided by the runner once the runtime directory is its own,
    #: which is why a handler is handed it rather than opening a file itself.
    store: Repository
    #: What each strategy holds, on an account that reports one position per
    #: symbol. A handler asks this rather than the venue, because the venue
    #: nets and cannot say whose a position is.
    ledger: LivePositionLedger


class LiveHandler(Protocol):
    """Whatever the runner asks at the moments it keeps, and how it is bracketed."""

    strategy_id: str

    @property
    def decision_retention(self) -> timedelta:
        """How long one of this handler's orders has to stay recognisable.

        The runner cannot know it: a handler recognises its own orders by ids
        it recomputes, and only the handler knows how long a decision of its
        own can still be remade. The coordinator forgets a terminal order after
        its policy's TTL, so the run raises that TTL to the longest any handler
        asks for. Asked here rather than guessed there.
        """
        ...

    @property
    def sizing_leverage(self) -> float:
        """The multiple this handler sizes its stakes at.

        Asked of the handler rather than read from the document, because it is
        the strategy that declares it and the same declaration is what a
        backtest sizes with. The runner needs it twice: to set the account up
        before trading, and to turn a fill back into the stake it was opened
        for.
        """
        ...

    @property
    def instrument_ids(self) -> tuple[str, ...]:
        """The instruments this handler trades, which the account is set up for."""
        ...

    async def start(self, context: LiveContext) -> None:
        """Prepare for the first decision. Raising here refuses the whole run."""
        ...

    async def on_candle_close(self, context: LiveContext) -> Sequence[OrderCommand]:
        """Decide what the latest closed candle wants done. Returning nothing is normal."""
        ...

    def next_decision_at(self, context: LiveContext, now: datetime) -> datetime:
        """When ``on_candle_close`` is next due: the next close, or sooner for a retry."""
        ...

    async def stop(self) -> None:
        """Release whatever ``start`` acquired. Called on every shutdown path."""
        ...


__all__ = [
    "CancelOrder",
    "LeadingHandler",
    "LiveContext",
    "LiveHandler",
    "LiveOrderBook",
    "OrderCommand",
    "PortfolioHandler",
    "ProtectingHandler",
    "SubmitOrder",
]


class PortfolioHandler(LiveHandler, Protocol):
    """Internal runner resume seam; strategy authors still implement IStrategy."""

    def portfolio_resume_token(self) -> tuple[Any, ...]: ...

    def portfolio_retry_at(self) -> datetime | None:
        """When the target under way asked to be tried again, if it did."""
        ...

    async def resume_portfolio(self, context: LiveContext) -> Sequence[OrderCommand]: ...


class ProtectingHandler(LiveHandler, Protocol):
    """Internal runner seam for the stop and target of a position that has just grown."""

    async def protect_position(
        self, context: LiveContext, symbol: str
    ) -> Sequence[OrderCommand]: ...


class LeadingHandler(LiveHandler, Protocol):
    """Internal runner seam for a strategy that decides its entries ahead of the close."""

    def next_lead_at(self, now: datetime) -> datetime | None: ...

    async def on_lead(self, context: LiveContext) -> Sequence[OrderCommand]: ...
