"""A moving-average crossover, written so every section of the guide has
something real to point at.

It is deliberately ordinary: two averages, a long when the fast one crosses up,
a flat when it crosses back. What matters here is not the rule but everything
around it -- the parameters a document may set, which of them a schedule may
move, and what the strategy reads besides candles.
"""

from __future__ import annotations

from types import MappingProxyType

from ohlryn.strategy import IStrategy


class CrossoverStrategy(IStrategy):
    """Long while a fast average sits above a slow one."""

    can_short = False
    custom_leverage = 1
    # Every configurable value is a class attribute, and its default carries the
    # type a document has to supply.
    fast: int = 10
    slow: int = 40
    stake_amount: float = 2_000.0

    # Which of them a walk-forward schedule may move, and what moving one costs.
    # `fast` and `slow` both feed the averages, so changing either has to rebuild
    # indicator state; the stake is read at entry and rebuilds nothing.
    parameter_contracts = MappingProxyType(
        {
            "fast": {"kind": "number", "schedulable": True, "effect": "recompute-indicators"},
            "slow": {"kind": "number", "schedulable": True, "effect": "recompute-indicators"},
            "stake_amount": {
                "kind": "number",
                "schedulable": True,
                "effect": "runtime-only",
            },
        }
    )

    async def calculate_indicators(self, pair, dataframe):
        rows = dataframe.copy()
        rows["fast_ma"] = rows["close"].rolling(self.fast).mean()
        rows["slow_ma"] = rows["close"].rolling(self.slow).mean()
        # A callback receives the instrument's whole executed timeline, so a
        # column has to be a function of its own row. `rolling` and `shift` are;
        # anything reading `len(dataframe)` is not.
        rows["above"] = rows["fast_ma"] > rows["slow_ma"]
        return rows

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        crossed_up = rows["above"] & ~rows["above"].shift(1, fill_value=False)
        rows["enter_long"] = crossed_up.astype(int)
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        crossed_down = ~rows["above"] & rows["above"].shift(1, fill_value=False)
        rows["exit_long"] = crossed_down.astype(int)
        return rows

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return self.stake_amount


class OpenInterestCrossoverStrategy(CrossoverStrategy):
    """The same crossover, entering only while open interest is building.

    Shows the second kind of input a strategy can read. The series arrives as
    the whole run window, exactly as the candle frame does, so it is joined onto
    the frame by date and then read one row at a time -- a column that reduced
    over the whole series would be reading its own future.
    """

    async def calculate_indicators(self, pair, dataframe):
        rows = await super().calculate_indicators(pair, dataframe)
        series = self.dp.load_oi_data(pair, self.timeframe)
        rows = rows.merge(series[["date", "open_interest"]], on="date", how="left")
        rows.index = dataframe.index
        rows["oi_building"] = rows["open_interest"] > rows["open_interest"].shift(1)
        return rows

    async def calculate_entry_trend(self, pair, dataframe):
        rows = await super().calculate_entry_trend(pair, dataframe)
        rows["enter_long"] = (rows["enter_long"].astype(bool) & rows["oi_building"]).astype(int)
        return rows
