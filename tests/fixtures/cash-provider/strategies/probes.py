from datetime import UTC, datetime, timedelta

from ohlryn.models.trade import PositionSide
from ohlryn.strategy import (
    IntervalSchedule,
    IStrategy,
    PortfolioData,
    PortfolioStrategy,
    PortfolioWeight,
    TargetDecision,
)

EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


class CashSignals(IStrategy):
    can_short = True
    short = False
    stake = 400.0
    custom_leverage = 1
    position_adjustment_enable = True
    max_position_adjustments = 1
    add = 0.0

    async def calculate_indicators(self, pair, dataframe):
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        days = (dataframe["date"] - EPOCH).dt.days
        dataframe["enter_short" if self.short else "enter_long"] = (days % 4 == 0).astype(int)
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        days = (dataframe["date"] - EPOCH).dt.days
        dataframe["exit_short" if self.short else "exit_long"] = (days % 4 == 2).astype(int)
        return dataframe

    async def custom_stake_amount(self, current_time, pair, side, current_rate):
        return self.stake

    async def adjust_trade_position(
        self, current_time, trade, current_rate, current_profit, **kwargs
    ):
        return self.add if self.add > 0 and current_profit < -1 else None


class CashPortfolio(PortfolioStrategy):
    can_short = True
    short = False
    stake = 400.0
    custom_leverage = 1
    data = PortfolioData(history_bars=2, min_history_bars=2)
    schedule = IntervalSchedule(anchor=EPOCH, interval=timedelta(days=1))

    async def compute_target(self, context):
        cycle = (context.data_through - EPOCH).days % 4
        if cycle == 3:
            return TargetDecision.cash()
        first = 0.2 if cycle == 2 else 0.7
        return TargetDecision.allocate(
            tuple(
                PortfolioWeight(
                    pair,
                    PositionSide.SHORT if self.short else PositionSide.LONG,
                    first if i == 0 else 0.8 - first,
                )
                for i, pair in enumerate(sorted(context.price_data))
            ),
            cash_weight=0.2,
        )
