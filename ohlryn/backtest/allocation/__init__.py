"""Backtesting a portfolio that rebalances on a calendar.

This is the other half of :mod:`ohlryn.allocation`. That package is a read-only
kernel: it validates one target and turns it into order intents, and it holds no
state. A backtest has to walk time, carry an account across sessions, and pay
for what it trades, so the loop that does so lives here -- beside the event-driven
candle engine rather than inside the kernel, which would otherwise stop being
read-only.

The two agree on the contract in between. A strategy is the same ordinary Python
object in both: ``compute_weights(context)`` receiving an
:class:`~ohlryn.allocation.AllocationContext` of completed data. Research and
live therefore ask the same question of the same code; what differs is who
answers it with money.
"""

from ohlryn.backtest.allocation.engine import AllocationBacktester
from ohlryn.backtest.allocation.models import (
    AllocationPriceError,
    AllocationRun,
    ExecutionMode,
    RebalanceFrequency,
    RebalanceRecord,
)
from ohlryn.backtest.allocation.sessions import SessionPoint, session_instant

# `session_instant` is public for a reason the loop alone does not explain: a
# caller that prepares a strategy's data derives the same signal cutoff, and if
# it derives it from its own copy the two can drift. The calendar work the loop
# does on a rebalancing session -- grouping, month-end, price indexing -- has no
# second consumer and stays in its submodule.
__all__ = [
    "AllocationBacktester",
    "AllocationPriceError",
    "AllocationRun",
    "ExecutionMode",
    "RebalanceFrequency",
    "RebalanceRecord",
    "SessionPoint",
    "session_instant",
]
