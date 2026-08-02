"""The strategies the artifact golden runs, kept where nothing else edits them.

A published artifact attests the source of the strategy that produced it, so a
digest over that artifact moves whenever this file does. Holding these classes
apart from the checks that use them means a golden only changes when a strategy
changes -- and never as a side effect of editing the test around it.
"""

from __future__ import annotations

from _engine_backtest import _EnterThenExitStrategy


class _LeveredStrategy(_EnterThenExitStrategy):
    """Enter at fifty times leverage so an adverse move exhausts the margin."""

    custom_leverage = 50


class _AddingStrategy(_EnterThenExitStrategy):
    """Scale into the position once it is open."""

    position_adjustment_enable = True
    max_position_adjustments: int | None = None

    async def adjust_trade_position(
        self,
        current_time,
        trade,
        current_rate,
        current_profit,
        min_stake=None,
        max_stake=None,
        **kwargs,
    ):
        if trade.nr_of_successful_entries > 1:
            return None
        return 100.0


class _ShortStrategy(_EnterThenExitStrategy):
    """Enter short on the second candle and cover on the fourth."""

    can_short = True

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = 0
        rows["enter_short"] = [int(position == 1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        rows["exit_short"] = [int(position == 3) for position in range(len(rows))]
        return rows
