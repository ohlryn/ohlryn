"""An external strategy using only Ohlryn's public strategy contract."""

from ohlryn.strategy import IStrategy


class StandaloneSample(IStrategy):
    async def calculate_indicators(self, pair, dataframe):
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        return dataframe
