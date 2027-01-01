import ohlryn.indicators as indicators
from ohlryn.strategy import IStrategy


class MyStrategy(IStrategy):
    can_short = False
    rsi_length = 14

    async def calculate_indicators(self, pair, dataframe):
        dataframe["rsi"] = indicators.rsi(dataframe, length=self.rsi_length)
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        dataframe["enter_long"] = (dataframe["rsi"] < 30).astype(int)
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        dataframe["exit_long"] = (dataframe["rsi"] > 60).astype(int)
        return dataframe
