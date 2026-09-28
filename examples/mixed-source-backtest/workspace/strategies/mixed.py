"""Small, deterministic mixed-market examples for the backtest guide."""

from ohlryn.strategy import IStrategy


class DailyIbs(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        frame = dataframe.copy()
        spread = (frame["high"] - frame["low"]).where(frame["high"] != frame["low"], 1.0)
        frame["ibs"] = (frame["close"] - frame["low"]) / spread
        return frame

    async def calculate_entry_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["enter_long"] = (frame["ibs"] < 0.2).astype(int)
        return frame

    async def calculate_exit_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["exit_long"] = (frame["ibs"] > 0.8).astype(int)
        return frame

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return 100.0  # account USDT


class CryptoPulse(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["enter_long"] = (frame["close"] > frame["open"]).astype(int)
        return frame

    async def calculate_exit_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["exit_long"] = (frame["close"] < frame["open"]).astype(int)
        return frame

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return 100.0  # account USDT
