"""Domain values exposed to strategy callbacks."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum, StrEnum
from typing import Any


class PositionSide(Enum):
    """Direction of an open position."""

    LONG = 1
    SHORT = -1


class OrderType(StrEnum):
    """Order execution type requested by a strategy."""

    LIMIT = "LIMIT"
    MARKET = "MARKET"
    STOP = "STOP"
    STOP_MARKET = "STOP_MARKET"
    TAKE_PROFIT = "TAKE_PROFIT"
    TAKE_PROFIT_MARKET = "TAKE_PROFIT_MARKET"
    TRAILING_STOP_MARKET = "TRAILING_STOP_MARKET"


class StopLossTakeProfitContext(StrEnum):
    """Reason a stop-loss or take-profit callback is running."""

    INITIAL_ENTRY = "initial_entry"
    POSITION_ADJUSTMENT = "position_adjustment"
    UPDATE = "update"


class PositionEffect(StrEnum):
    """How an order changes a position."""

    OPEN = "open"
    CLOSE = "close"
    ADD = "add"
    REDUCE = "reduce"


@dataclass
class OrderSpec:
    """Strategy request for market or limit order execution."""

    order_type: OrderType
    price: float
    time_in_force_seconds: int = 10
    max_retries: int = 0
    fallback_to_market: bool = False
    retry_count: int = 0
    name: str | None = None

    def increment_retry_count(self) -> None:
        self.retry_count += 1

    @classmethod
    def market(cls, price: float) -> OrderSpec:
        return cls(order_type=OrderType.MARKET, price=price)

    @classmethod
    def limit(cls, price: float, time_in_force_seconds: int = 60) -> OrderSpec:
        return cls(
            order_type=OrderType.LIMIT,
            price=price,
            time_in_force_seconds=time_in_force_seconds,
        )


@dataclass
class TakeProfitRequest:
    """A full or partial take-profit request."""

    price: float
    percent: float | None = None
    amount: float | None = None
    tag: str | None = None


@dataclass
class Order:
    """Callback-visible execution record attached to a trade."""

    order_id: str
    client_order_id: str
    timestamp: datetime
    order_type: OrderType
    position_effect: PositionEffect
    symbol: str
    side: PositionSide
    price: float
    avg_price: float
    amount: float
    stake_amount: float
    id: int | None = None
    fees: float = 0.0
    slippage: float = 0.0
    is_filled: bool = True
    realized_pnl: float = 0.0
    tag: str | None = None


@dataclass
class Trade:
    """Mutable position view supplied to strategy callbacks.

    Execution and persistence behavior belongs to later engine slices. This
    class defines the attributes strategies are allowed to observe or update.
    """

    pair: str
    entry_date: datetime
    entry_price: float
    side: PositionSide
    stake_amount: float
    amount: float
    leverage: int
    id: int | None = None
    exit_date: datetime | None = None
    exit_price: float | None = None
    stop_loss: float | None = None
    initial_stop_loss: float | None = None
    take_profit_request: TakeProfitRequest | None = None
    is_open: bool = True
    duration: timedelta = field(default_factory=timedelta)
    pnl: float = 0.0
    pnl_pct: float = 0.0
    fees: float = 0.0
    slippage: float = 0.0
    funding_fee: float = 0.0
    orders: list[Order] = field(default_factory=list)
    current_amount: float = 0.0
    current_stake_amount: float = 0.0
    current_average_price: float = 0.0
    max_stake_amount: float = 0.0
    nr_of_successful_entries: int = 0
    nr_of_successful_exits: int = 0
    custom_data: dict[str, Any] = field(default_factory=dict)
    strategy_id: str | None = None

    def __post_init__(self) -> None:
        if self.id is None:
            self.current_amount = self.amount
            self.current_stake_amount = self.stake_amount
            self.current_average_price = self.entry_price
            self.max_stake_amount = self.stake_amount

    @property
    def take_profit(self) -> float | None:
        return self.take_profit_request.price if self.take_profit_request else None

    def set_custom_data(self, key: str, value: Any) -> None:
        self.custom_data[key] = value

    def get_custom_data(self, key: str, default: Any = None) -> Any:
        return self.custom_data.get(key, default)

    def get_entry_orders(self) -> list[Order]:
        return [
            order
            for order in self.orders
            if order.position_effect in {PositionEffect.OPEN, PositionEffect.ADD}
        ]

    def calculate_unrealized_pnl(self, current_price: float) -> float:
        return (current_price - self.current_average_price) * self.current_amount * self.side.value

    def calculate_unrealized_pnl_pct(self, current_price: float) -> float:
        return (
            (current_price - self.current_average_price)
            / self.current_average_price
            * 100
            * self.side.value
            * self.leverage
        )

    def calculate_total_pnl(self, current_price: float | None = None) -> float:
        if self.is_open and current_price is not None:
            return self.pnl + self.calculate_unrealized_pnl(current_price)
        return self.pnl

    def calculate_total_pnl_pct(self, current_price: float | None = None) -> float:
        if self.max_stake_amount == 0:
            return 0.0
        return self.calculate_total_pnl(current_price) / self.max_stake_amount * 100


@dataclass
class EntryCandidate:
    """Potential entry passed to a cross-instrument ranking callback."""

    pair: str
    strategy_id: str
    side: PositionSide
    entry_price: float
    tag: str | None = None
    ranking_data: dict[str, Any] | None = None


@dataclass
class GridEntry:
    """One price level returned by a grid strategy."""

    level: int
    price: float
    position_side: PositionSide
    stake_amount: float
    filled: bool = False
