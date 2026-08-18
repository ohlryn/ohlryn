"""Public causal bar-event strategy using the compatible DataFrame callback surface."""

import pandas as pd

from ohlryn.strategy import IStrategy


class PublicToyStrategy(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        return dataframe

    async def calculate_entry_trend(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        dataframe["enter_long"] = dataframe.index == dataframe.index[0]
        return dataframe

    async def calculate_exit_trend(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        dataframe["exit_long"] = False
        if len(dataframe) >= 3:
            dataframe.loc[dataframe.index[2], "exit_long"] = True
        return dataframe
