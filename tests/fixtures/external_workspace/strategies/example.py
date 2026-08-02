"""Public example strategy used by installed-package discovery probes."""

from ohlryn.strategy import IStrategy


class WheelExampleStrategy(IStrategy):
    async def calculate_indicators(self, pair, dataframe):
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        return dataframe
