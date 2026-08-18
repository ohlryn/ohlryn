"""A minimal external strategy, written to be read rather than to make money.

It buys each time the close starts rising and sells when it falls back, so the
published artifact contains two round trips whose numbers can be checked against
the candle file by hand. The second one is still open when the candles run out,
so the run flattens it and the record names that close `end_of_data` rather than
attributing it to a signal the strategy never gave.
"""

from __future__ import annotations

from ohlryn.strategy import IStrategy


class ExampleStrategy(IStrategy):
    """Enter on the first rise, exit on the first fall after entering."""

    can_short = False
    custom_leverage = 1
    stake_amount = 500.0

    async def calculate_indicators(self, pair, dataframe):
        dataframe["previous_close"] = dataframe["close"].shift(1)
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        rising = dataframe["close"] > dataframe["previous_close"]
        dataframe["enter_long"] = (rising & ~rising.shift(1, fill_value=False)).astype(int)
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        dataframe["exit_long"] = (dataframe["close"] < dataframe["previous_close"]).astype(int)
        return dataframe

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return self.stake_amount
