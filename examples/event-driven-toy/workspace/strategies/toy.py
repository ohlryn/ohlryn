"""Public causal bar-event strategy using the compatible DataFrame callback surface."""

import pandas as pd

from ohlryn.strategy import IStrategy


class PublicToyStrategy(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        return dataframe.copy()

    async def calculate_entry_trend(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        rows = dataframe.copy()
        rows["enter_long"] = rows.index == 0
        return rows

    async def calculate_exit_trend(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        rows = dataframe.copy()
        rows["exit_long"] = rows.index == 2
        return rows
