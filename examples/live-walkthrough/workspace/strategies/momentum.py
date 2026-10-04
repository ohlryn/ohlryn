"""The strategy the live chapter runs, written once for both execution modes.

There is nothing live about it. It is an ordinary ``IStrategy``: it receives an
instrument's candles as a frame, adds a moving average, and says where it wants
to be long. A backtest reads that frame as a whole run window; a live process
reads it as the candles that have closed so far. The strategy cannot tell the
difference, and that is the point of the chapter it belongs to.
"""

from __future__ import annotations

from types import MappingProxyType

from ohlryn.strategy import IStrategy


class MomentumStrategy(IStrategy):
    """Long while the last close sits above a moving average of the closes."""

    can_short = False
    custom_leverage = 1
    # Every configurable value is a class attribute, and its default carries the
    # type a document has to supply.
    lookback: int = 20
    stake_amount: float = 100.0
    # How many closed candles it reads before deciding is not stated here: it is
    # the bot's required_history_bars setting, beside its timeframe.

    parameter_contracts = MappingProxyType(
        {
            "lookback": {
                "kind": "number",
                "schedulable": True,
                "effect": "recompute-indicators",
            },
            "stake_amount": {"kind": "number", "schedulable": True, "effect": "runtime-only"},
        }
    )

    async def calculate_indicators(self, pair, dataframe):
        dataframe["average"] = dataframe["close"].rolling(self.lookback).mean()
        # A column has to be a function of its own row and the ones before it.
        # `rolling` and `shift` are; anything reading `len(dataframe)` is not,
        # and a live run would answer differently every candle if it did.
        dataframe["above"] = dataframe["close"] > dataframe["average"]
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        dataframe["enter_long"] = dataframe["above"].astype(int)
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        dataframe["exit_long"] = (~dataframe["above"]).astype(int)
        return dataframe

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return self.stake_amount
