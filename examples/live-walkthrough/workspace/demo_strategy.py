"""A live strategy small enough to read, so the guide can show what one is.

It has no signal. Once per instrument it asks for one market order under an id
it can reproduce, and after that it finds that order in the order book and asks
for nothing. That is the whole point of the example: the id is what makes a
restart safe, so the run that comes back after a crash recognises the order it
already placed instead of placing a second one.

A real strategy decides *whether* to trade here. Where the decision comes from
-- indicators over candles, a model, another service -- is its own business;
this contract only asks what it wants done this tick.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from ohlryn.application.live import LiveContext, OrderCommand, SubmitOrder
from ohlryn.live import OrderIntent, OrderSide
from ohlryn.models.trade import OrderType


class DemoStrategy:
    """Places one market order per instrument, once."""

    def __init__(
        self,
        *,
        strategy_id: str,
        params: Mapping[str, object],
        instrument_ids: Sequence[str],
    ) -> None:
        self.strategy_id = strategy_id
        self.instrument_ids = tuple(instrument_ids)
        self.amount = float(params.get("amount", 0.01))  # type: ignore[arg-type]

    async def start(self, context: LiveContext) -> None:
        """Nothing to open. A strategy with a session or a file opens it here."""

    async def on_tick(self, context: LiveContext) -> Sequence[OrderCommand]:
        commands: list[OrderCommand] = []
        for symbol in self.instrument_ids:
            client_order_id = f"{self.strategy_id}:{_key(symbol)}:1"
            if context.order_book.get(client_order_id) is not None:
                continue
            commands.append(
                SubmitOrder(
                    OrderIntent(
                        client_order_id=client_order_id,
                        symbol=symbol,
                        side=OrderSide.BUY,
                        order_type=OrderType.MARKET,
                        amount=self.amount,
                        strategy_id=self.strategy_id,
                    )
                )
            )
        return commands

    async def stop(self) -> None:
        """Called on every shutdown path, including one where `start` refused."""


def _key(symbol: str) -> str:
    """Spell an instrument for an id: the venue's separators are not id material."""

    return symbol.replace("/", "_").replace(":", "_")
