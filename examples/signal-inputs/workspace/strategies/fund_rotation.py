"""Rotate between two perpetuals on the daily closes of the funds they track."""

from datetime import UTC, datetime, timedelta

from ohlryn.models.trade import PositionSide
from ohlryn.strategy import (
    IntervalSchedule,
    PortfolioData,
    PortfolioStrategy,
    PortfolioWeight,
    TargetDecision,
)


class FundRotation(PortfolioStrategy):
    """Hold the contract whose fund rose most over ``lookback`` sessions, or cash.

    The signal is read from the funds' own sessions (``signal_inputs``); the
    orders go to the contracts the bot's venue quotes. Which contract a fund is
    traded through is this strategy's choice, so it is a parameter.
    """

    can_short = False
    custom_leverage = 1
    lookback: int = 20
    execution_map: dict = {"SPY": "SPY/USDT:USDT", "TLT": "TLT/USDT:USDT"}
    data = PortfolioData(history_bars=5)
    schedule = IntervalSchedule(datetime(2026, 1, 5, tzinfo=UTC), timedelta(days=7))

    async def compute_target(self, context):
        closes = context.signal_data.candles(list(self.execution_map))
        returns = {
            fund: frame["close"].iloc[-1] / frame["close"].iloc[-1 - self.lookback] - 1
            for fund, frame in closes.items()
            if len(frame) > self.lookback
        }
        if len(returns) < len(self.execution_map):
            return TargetDecision.unavailable("fewer sessions than the lookback")
        best = max(returns, key=returns.get)
        if returns[best] <= 0:
            return TargetDecision.cash()
        return TargetDecision.allocate(
            [PortfolioWeight(self.execution_map[best], PositionSide.LONG, 1.0)],
            diagnostics={
                "signal_session": closes[best].index[-1].date().isoformat(),
                "returns": {fund: float(value) for fund, value in returns.items()},
            },
        )
