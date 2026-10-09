"""A venue's public market, standing in for a connector a paper book reads.

Every account and order method raises and is counted. A paper book that
reaches one has reached the half of a connector it must never touch -- which,
on a funded connector, is the half that signs -- so the count is the evidence
that a paper run sent nothing signed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Any

import pandas as pd

from ohlryn.live import (
    FundingRate,
    IExchange,
    MarketStreamBinding,
    MarkPrice,
    StreamData,
)

#: Every method of `IExchange` that reads or writes an account. A paper book
#: answers all of them itself.
ACCOUNT_METHODS = (
    "set_leverage",
    "set_leverage_strict",
    "set_margin_mode",
    "ensure_margin_mode",
    "get_balance",
    "get_positions",
    "get_position",
    "create_order",
    "cancel_order",
    "cancel_algo_order",
    "cancel_all_open_orders",
    "get_open_orders",
    "get_open_orders_strict",
    "get_order",
    "get_orders",
    "get_executions",
    "get_executions_window",
    "get_funding_fee_events",
    "get_account_funding_fee_events",
    "get_account_cash_flows",
    "order_stream",
)


def refuse(calls: list[str], name: str) -> Any:
    """A stand-in for an account method: counted and refused when it is called.

    Looking it up is not a call -- assembly reads a connector's signatures --
    so only a call counts.
    """

    def called(*args: Any, **kwargs: Any) -> Any:
        calls.append(name)
        raise AssertionError(f"a paper book reached the venue's {name}")

    return called


class _Manager:
    """A market stream manager that is never connected: a check pushes by hand."""

    def __init__(self) -> None:
        self.handlers: dict[str, list[Any]] = {}
        self.subscribed: list[str] = []
        self.started = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.started = False

    def add_stream_data_handler(self, stream: str, callback: Any) -> None:
        self.handlers.setdefault(stream, []).append(callback)

    async def subscribe(self, stream: str) -> int:
        self.subscribed.append(stream)
        return 1

    async def unsubscribe(self, stream: str) -> int:
        return 1

    def parse_mark_price_stream(self, stream_data: StreamData) -> MarkPrice | None:
        data = stream_data.data
        assert isinstance(data, dict)
        return MarkPrice(
            symbol=data["s"],
            price=float(data["p"]),
            index_price=float(data["p"]),
            funding_rate=0.0,
            next_funding_time=0,
            timestamp=int(data["E"]),
        )

    async def push(self, symbol: str, price: float, at: datetime) -> None:
        stream = f"{symbol.lower()}@price"
        event = StreamData(
            stream=stream,
            timestamp=int(at.timestamp() * 1000),
            data={"s": symbol, "p": price, "E": int(at.timestamp() * 1000)},
        )
        for handler in self.handlers.get(stream, []):
            await handler(event)


class PublicMarket(IExchange):
    """The public half of a venue: prices a check sets, rules it states."""

    name = "example"
    REQUIRED_CREDENTIALS = ()

    def __init__(self, prices: dict[str, float] | None = None) -> None:
        self.prices = dict(prices or {"BTCUSDT": 100.0})
        self.step = Decimal("0.001")
        self.min_quantity: float | None = 0.001
        self.min_notional: float | None = 5.0
        self.funding: dict[str, list[FundingRate]] = {}
        self.candles: dict[str, pd.DataFrame] = {}
        self.account_calls: list[str] = []
        self.price_reads = 0
        self.manager = _Manager()
        self.initialized = 0

    def __getattribute__(self, name: str) -> Any:
        if name in ACCOUNT_METHODS:
            return refuse(object.__getattribute__(self, "account_calls"), name)
        return object.__getattribute__(self, name)

    def clean_symbol(self, symbol: str) -> str:
        return super().clean_symbol(symbol)

    async def initialize(self) -> None:
        self.initialized += 1

    async def close(self) -> None:
        return None

    def get_min_order_quantity(self, symbol: str) -> float | None:
        return self.min_quantity

    def get_min_notional_value(self, symbol: str) -> float | None:
        return self.min_notional

    def get_price_precision(self, symbol: str) -> int | None:
        return 2

    def round_price(self, symbol: str, price: float) -> str:
        return str(Decimal(str(price)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))

    def round_amount(self, symbol: str, amount: float) -> str:
        steps = (Decimal(str(amount)) / self.step).quantize(Decimal(1), rounding=ROUND_DOWN)
        return str(steps * self.step)

    async def fetch_ohlcv(
        self, symbol: str, timeframe: str, limit: int = 1000, since: datetime | None = None
    ) -> pd.DataFrame:
        frame = self.candles.get(self.clean_symbol(symbol))
        if frame is None:
            return pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume"])
        if since is not None:
            frame = frame[frame["date"] >= pd.Timestamp(since)]
        return frame.head(limit).copy()

    async def get_current_price(self, symbol: str) -> float:
        self.price_reads += 1
        return self.prices[self.clean_symbol(symbol)]

    async def get_funding_rates(
        self, symbol: str, start_date: datetime, end_date: datetime
    ) -> list[FundingRate]:
        # A request yields to the loop, as a real one does; without this two
        # readers could never be in flight at once.
        await asyncio.sleep(0)
        return [
            rate
            for rate in self.funding.get(self.clean_symbol(symbol), [])
            if start_date <= rate.funding_time <= end_date
        ]

    def market_stream(self, symbols: Sequence[str]) -> MarketStreamBinding:
        return MarketStreamBinding(
            manager=self.manager,
            mark_price_streams={
                symbol: f"{self.clean_symbol(symbol).lower()}@price" for symbol in symbols
            },
        )

    # The abstract account half, declared so the class can be built. Every one
    # of these is intercepted above before it can run.
    async def set_leverage(self, symbol: str, leverage: int) -> None:  # pragma: no cover
        raise AssertionError

    async def set_margin_mode(self, symbol: str, margin_mode: Any) -> None:  # pragma: no cover
        raise AssertionError

    async def get_balance(self, *, retry_rate_limit: bool = True) -> Any:  # pragma: no cover
        raise AssertionError

    async def get_positions(self, *, retry_rate_limit: bool = True) -> Any:  # pragma: no cover
        raise AssertionError

    async def get_position(self, symbol: str) -> Any:  # pragma: no cover
        raise AssertionError

    async def create_order(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise AssertionError

    async def cancel_order(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise AssertionError

    async def cancel_all_open_orders(self, symbol: str) -> Any:  # pragma: no cover
        raise AssertionError

    async def get_open_orders(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise AssertionError

    async def get_order(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise AssertionError

    async def get_orders(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise AssertionError

    async def get_executions(self, symbol: str, order_id: str) -> Any:  # pragma: no cover
        raise AssertionError


class Clock:
    """A clock a check moves by hand."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> datetime:
        self.now = self.now + timedelta(**delta)
        return self.now
