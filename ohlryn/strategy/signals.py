"""The one pass that turns candles into a strategy's signal columns.

Every execution mode asks a strategy the same three questions in the same
order, and the order is the contract rather than a convenience: indicators
first, because the trend callbacks read the columns they produce; the four
signal columns seeded to zero next, so a strategy that answers only about
entries does not leave an exit column absent for whoever reads the row; then
entry and exit.

It lives here, beside the contract it calls, because a mode that reimplemented
it would be free to drift -- and two modes drifting on *what a signal is* is
exactly the divergence that makes a backtest stop predicting a live run.

What this does not decide is which rows a strategy may see. That is the caller's
point-in-time bound: a backtest hands over the frame its run window loaded, and
a live driver hands over the prefix that has closed. This pass answers about
whatever it is given.
"""

from __future__ import annotations

import pandas as pd

from ohlryn.models.trade import PositionSide

from .base import IStrategy

#: Seeded before the trend callbacks and in this order, so a frame carries all
#: four whichever ones a strategy chooses to answer about.
SIGNAL_COLUMNS = ("enter_long", "enter_short", "exit_long", "exit_short")


async def analyze_signals(
    strategy: IStrategy,
    pair: str,
    dataframe: pd.DataFrame,
) -> pd.DataFrame:
    """Return ``dataframe`` with indicators and signal columns, indexed by date.

    The incoming frame is shallow-copied rather than handed over: under
    Copy-on-Write that isolates the caller's frame from anything the callbacks
    assign without paying for the candle columns nobody rewrites.
    """

    working = dataframe.copy(deep=False)
    working = await strategy.calculate_indicators(pair, working)
    for column in SIGNAL_COLUMNS:
        working[column] = 0
    working = await strategy.calculate_entry_trend(pair, working)
    working = await strategy.calculate_exit_trend(pair, working)
    working.index = pd.to_datetime(working["date"])
    return working


def entry_signals(
    *,
    enter_long: bool,
    enter_short: bool,
    can_short: bool,
) -> tuple[PositionSide, ...]:
    """The sides this row asks to enter, in the order a run must consider them.

    Long first, then short, because a row may ask for both and something has to
    decide which is looked at first. A side that is offered and then declined --
    by a strategy refusing the entry, by capital running out -- does not
    suppress the one after it, which is why this answers with an ordered
    sequence rather than with one side.

    Taken as booleans rather than as a row: a backtest reads these out of a
    numpy column and a live driver out of a mapping, and building a common row
    type for them would put an allocation in a per-candle loop to share a rule
    that is about neither.
    """

    sides = []
    if enter_long:
        sides.append(PositionSide.LONG)
    if can_short and enter_short:
        sides.append(PositionSide.SHORT)
    return tuple(sides)


def wants_signal_exit(
    *,
    exit_long: bool,
    exit_short: bool,
    side: PositionSide,
    exit_profit_only: bool,
    unrealized_pnl: float,
) -> bool:
    """Whether this row asks to close a position that is open on ``side``.

    ``exit_profit_only`` withholds a *signalled* exit from a position that is
    down, and only that one: a strategy's own ``custom_exit`` is asked
    separately and is not gated by it, because a strategy saying "close this
    now" has already accounted for what it is worth.
    """

    signalled = exit_long if side is PositionSide.LONG else exit_short
    if not signalled:
        return False
    return not (exit_profit_only and unrealized_pnl < 0)


__all__ = [
    "SIGNAL_COLUMNS",
    "analyze_signals",
    "entry_signals",
    "wants_signal_exit",
]
