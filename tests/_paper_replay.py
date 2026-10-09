"""The public market a paper run reads in the end-to-end checks.

One candle series whose closed candles and price a check sets as it goes,
with settled funding a check states. Every account and order
method is intercepted and counted: a paper run must never reach one, because
on a funded connector that is the half that signs.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pandas as pd
from _live_driver_fixtures import ReplayVenue, candles
from _paper_market import ACCOUNT_METHODS, refuse

from ohlryn.live import FundingRate

#: Twelve candles at 100. A check reveals them and moves the price itself, step
#: by step, so the scenario follows what the run has done rather than how many
#: ticks a loaded machine managed to fit in.
CLOSES = [100.0] * 12

#: Every connector built, so a check can read what each was asked.
BUILT: list[PaperReplayMarket] = []
#: Settled funding the market publishes, set by a check.
FUNDING: list[FundingRate] = []
#: What the market shows now: how many candles have closed, and the price.
STATE: dict[str, float] = {"revealed": 4, "price": 100.0}


class PaperReplayMarket(ReplayVenue):
    def __init__(self) -> None:
        object.__setattr__(self, "account_calls", [])
        super().__init__(candles(CLOSES))

    def __getattribute__(self, name: str) -> Any:
        if name in ACCOUNT_METHODS:
            return refuse(object.__getattribute__(self, "account_calls"), name)
        return object.__getattribute__(self, name)

    async def fetch_ohlcv(
        self, symbol: str, timeframe: str, limit: int = 1000, since: datetime | None = None
    ) -> pd.DataFrame:
        self.ohlcv_calls += 1
        return self._frame.iloc[: int(STATE["revealed"])].tail(limit).copy()

    async def get_current_price(self, symbol: str) -> float:
        return STATE["price"]

    async def get_funding_rates(
        self, symbol: str, start_date: datetime, end_date: datetime
    ) -> list[FundingRate]:
        await asyncio.sleep(0)
        return [
            rate
            for rate in FUNDING
            if rate.symbol == self.clean_symbol(symbol)
            and start_date <= rate.funding_time <= end_date
        ]


def make_connector() -> PaperReplayMarket:
    market = PaperReplayMarket()
    BUILT.append(market)
    return market
