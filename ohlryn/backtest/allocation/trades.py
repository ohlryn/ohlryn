"""Round trips, assembled from what each rebalance actually traded.

A rebalance records fills, not trades: `SPY 10 @ 500` in one period and
`SPY 10 @ 520` four periods later are two entries in two records, and nothing
says they are the same position opening and closing. This pairs them.

**A trade is a position, not a fill pair.** It opens when a symbol goes from
nothing to something and closes when it returns to nothing, however many
rebalances that spans and however many times the size moved in between. That is
what `TradeResult` describes -- its own docstring separates `initial_quantity`
from `quantity` precisely because a position that scaled in ends larger than it
opened. Emitting one trade per fill pair would report a scale-in as two
positions and price an opening stop against a size nobody opened.

**A partial sell realises part of the position and leaves the rest open.** The
cost basis is the running average, so selling 3 of 10 realises 3 units of the
difference and the remaining 7 keep carrying the same average. Anything else
would make the order in which equal-priced lots were bought change the answer.

**A position still open when the run ends is not a trade.** It has no exit, so
it has no result; reporting it as one would price it against a close nobody
took. After the loop stopped selling the whole book every period, a symbol the
target keeps is exactly this case -- which is why an allocation run can finish
with fewer trades than it has holdings.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ohlryn.backtest.allocation.models import RebalanceRecord


@dataclass(frozen=True, slots=True)
class AllocationTrade:
    """One symbol held from nothing back to nothing."""

    instrument_id: str
    opened_at: datetime
    closed_at: datetime
    #: What the position opened with, before any scale-in moved it.
    initial_quantity: float
    initial_entry_price: float
    #: The whole round trip's size: everything bought over its life.
    quantity: float
    #: The average cost the position was carrying when it closed.
    entry_execution_price: float
    gross_pnl: float
    #: Gross less every commission this position paid, on both sides.
    net_pnl: float


@dataclass(slots=True)
class _Open:
    """A position being carried, and what it has realised so far."""

    opened_at: datetime
    initial_quantity: float
    initial_entry_price: float
    quantity: float = 0.0
    bought: float = 0.0
    average_cost: float = 0.0
    commission: float = 0.0
    gross: float = 0.0
    closed_at: datetime | None = None
    last_average_cost: float = 0.0


def round_trips(rebalances: tuple[RebalanceRecord, ...]) -> tuple[AllocationTrade, ...]:
    """Every position that opened and closed over these rebalances, in order."""

    open_by_symbol: dict[str, _Open] = {}
    closed: list[AllocationTrade] = []

    for rebalance in rebalances:
        for fill in rebalance.fills:
            position = open_by_symbol.get(fill.symbol)
            if fill.side == "BUY":
                if position is None:
                    position = _Open(
                        opened_at=rebalance.execution_at,
                        initial_quantity=fill.quantity,
                        initial_entry_price=fill.price,
                    )
                    open_by_symbol[fill.symbol] = position
                # Weighted average, so a scale-in moves the basis and a later
                # sale is priced against what the position actually cost.
                position.average_cost = (
                    position.average_cost * position.quantity + fill.price * fill.quantity
                ) / (position.quantity + fill.quantity)
                position.quantity += fill.quantity
                position.bought += fill.quantity
                position.commission += fill.commission
                continue

            if position is None:
                # A sale with nothing open is not reachable from the engine --
                # it only sells what the book holds -- and inventing a position
                # to hang it on would report a trade that never opened.
                continue
            position.gross += (fill.price - position.average_cost) * fill.quantity
            position.commission += fill.commission
            position.quantity -= fill.quantity
            position.closed_at = rebalance.execution_at
            position.last_average_cost = position.average_cost
            if position.quantity > _FLAT:
                continue
            closed.append(
                AllocationTrade(
                    instrument_id=fill.symbol,
                    opened_at=position.opened_at,
                    closed_at=rebalance.execution_at,
                    initial_quantity=position.initial_quantity,
                    initial_entry_price=position.initial_entry_price,
                    quantity=position.bought,
                    entry_execution_price=position.last_average_cost,
                    gross_pnl=position.gross,
                    net_pnl=position.gross - position.commission,
                )
            )
            del open_by_symbol[fill.symbol]

    return tuple(closed)


#: A full exit leaves the remainder at exactly zero in the engine, which pops
#: the holding. This tolerance is for a book carried in floats, not a policy:
#: anything above it is a position that is still open.
_FLAT = 1e-9

__all__ = ["AllocationTrade", "round_trips"]
