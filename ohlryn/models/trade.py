"""Domain values exposed to strategy callbacks."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum, StrEnum
from typing import Any


def _quantity_sum(held: float, change: float) -> float:
    """Add a fill to a held quantity in decimal, so lot steps stay whole.

    In floats 0.013 - 0.006 is 0.006999999999999999, which a venue floors to
    one lot fewer than the position holds.
    """

    return float(Decimal(str(held)) + Decimal(str(change)))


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


@dataclass(frozen=True, slots=True)
class EntryTargetContext:
    """Market information exposed to a long or short entry-target callback."""

    time: datetime
    pair: str
    market_price: float
    candle_open: float | None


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
    order_type: OrderType = OrderType.MARKET

    def __post_init__(self) -> None:
        self.order_type = OrderType(self.order_type)
        if self.order_type not in (OrderType.MARKET, OrderType.LIMIT):
            raise ValueError("take profit order_type must be MARKET or LIMIT")

    def to_dict(self) -> dict[str, Any]:
        return {
            **({"order_type": self.order_type.value} if self.order_type is OrderType.LIMIT else {}),
            "price": self.price,
            "percent": self.percent,
            "amount": self.amount,
            "tag": self.tag,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TakeProfitRequest:
        return cls(
            price=data["price"],
            percent=data.get("percent"),
            amount=data.get("amount"),
            tag=data.get("tag"),
            order_type=OrderType(data.get("order_type", OrderType.MARKET)),
        )

    @classmethod
    def from_result(cls, result: float | int | TakeProfitRequest) -> TakeProfitRequest:
        if isinstance(result, (float, int)):
            return cls(price=float(result))
        if isinstance(result, cls):
            return result
        raise TypeError(f"Invalid take profit type: {type(result)}")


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

    #: Live measurement provenance; None does not certify legacy slippage (even zero).
    reference_price: float | None = None
    provenance: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.order_id:
            self.order_id = str(uuid.uuid4())

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            **({"provenance": self.provenance} if self.provenance else {}),
            "client_order_id": self.client_order_id,
            "timestamp": self.timestamp.isoformat(),
            "position_effect": self.position_effect.value,
            "symbol": self.symbol,
            "side": self.side.name,
            "price": self.price,
            "avg_price": self.avg_price,
            "amount": self.amount,
            "stake_amount": self.stake_amount,
            "fees": self.fees,
            "slippage": self.slippage,
            **(
                {"reference_price": self.reference_price}
                if self.reference_price is not None
                else {}
            ),
            "is_filled": self.is_filled,
            "tag": self.tag,
            "realized_pnl": self.realized_pnl,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Order:
        return cls(
            order_id=data["order_id"],
            provenance=data.get("provenance") or {},
            client_order_id=data["client_order_id"],
            timestamp=datetime.fromisoformat(data["timestamp"]),
            order_type=OrderType(data.get("order_type", OrderType.MARKET)),
            position_effect=PositionEffect(data["position_effect"]),
            symbol=data["symbol"],
            side=getattr(PositionSide, data["side"]),
            price=data["price"],
            avg_price=data["avg_price"],
            amount=data["amount"],
            stake_amount=data["stake_amount"],
            fees=data.get("fees", 0.0),
            slippage=data.get("slippage", 0.0),
            reference_price=data.get("reference_price"),
            is_filled=data.get("is_filled", True),
            tag=data.get("tag"),
            realized_pnl=data.get("realized_pnl", 0.0),
        )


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
    # Base units per contract. ``amount`` counts contracts, so every notional
    # this position implies is ``price * amount * multiplier``. One is the
    # ordinary case -- a pair quoted directly in its base asset -- and is the
    # default so a caller with no contract to declare states nothing.
    multiplier: float = 1.0
    id: int | None = None
    exit_date: datetime | None = None
    exit_price: float | None = None
    stop_loss: float | None = None
    initial_stop_loss: float | None = None
    initial_take_profit_request: TakeProfitRequest | None = None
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
    #: The account as the entry was sized against it, recorded when the
    #: position opened: its realized capital before any strategy's weight
    #: (ledger cash in a backtest, the wallet balance live), the unrealized
    #: profit then open across the account, and this strategy's weight. Kept
    #: as the inputs rather than a ratio so a risk can be read against any of
    #: them later. ``None`` on a trade opened before they were recorded.
    entry_account_capital: float | None = None
    entry_account_unrealized_pnl: float | None = None
    entry_capital_weight: float | None = None

    def __post_init__(self) -> None:
        if self.id is None:
            self.current_amount = self.amount
            self.current_stake_amount = self.stake_amount
            self.current_average_price = self.entry_price
            self.max_stake_amount = self.stake_amount

    @property
    def take_profit(self) -> float | None:
        return self.take_profit_request.price if self.take_profit_request else None

    @property
    def initial_take_profit(self) -> float | None:
        request = self.initial_take_profit_request
        return request.price if request else None

    def entry_risk_pct(self, *, include_unrealized: bool = False) -> float | None:
        """What the initial stop would have cost, as a fraction of the account.

        Against the account's realized capital at entry -- what the entry was
        sized against -- or, with ``include_unrealized``, against its equity
        then. ``None`` when the trade has no initial stop or no recorded
        account.
        """

        capital = self.entry_account_capital
        if capital is None or self.initial_stop_loss is None or not self.entry_price:
            return None
        if include_unrealized:
            if self.entry_account_unrealized_pnl is None:
                return None
            capital += self.entry_account_unrealized_pnl
        if capital <= 0:
            return None
        distance = abs(self.entry_price - self.initial_stop_loss) / self.entry_price
        return distance * self.leverage * self.stake_amount / capital

    def add_order(self, order: Order) -> None:
        self.orders.append(order)
        if order.position_effect == PositionEffect.OPEN:
            if order.tag:
                self.set_custom_data("enter_tag", order.tag)
            if order.is_filled:
                self.nr_of_successful_entries = 1
        elif order.position_effect == PositionEffect.ADD:
            total_value = (self.current_average_price * self.current_amount) + (
                order.avg_price * order.amount
            )
            self.current_amount = _quantity_sum(self.current_amount, order.amount)
            self.current_average_price = total_value / self.current_amount
            self.current_stake_amount = (
                self.current_average_price * self.current_amount * self.multiplier / self.leverage
            )
            self.fees += order.fees
            self.slippage += order.slippage
            if order.is_filled:
                self.nr_of_successful_entries += 1
            if self.current_stake_amount > self.max_stake_amount:
                self.max_stake_amount = self.current_stake_amount
        elif order.position_effect == PositionEffect.REDUCE:
            avg_price = (
                self.current_average_price if self.current_average_price > 0 else self.entry_price
            )
            realized_pnl = (
                (order.avg_price - avg_price) * order.amount * self.multiplier * self.side.value
            )
            order.realized_pnl = realized_pnl
            self.pnl += realized_pnl
            self.current_amount = _quantity_sum(self.current_amount, -order.amount)
            # Remaining cost follows the entry basis, independent of exit proceeds.
            self.current_stake_amount = (
                avg_price * self.current_amount * self.multiplier / self.leverage
            )
            self.fees += order.fees
            self.slippage += order.slippage
            if order.is_filled:
                self.nr_of_successful_exits += 1
            if self.current_amount <= 0:
                raise ValueError("current_amount is less than 0")
        elif order.position_effect == PositionEffect.CLOSE:
            if order.tag:
                self.set_custom_data("exit_tag", order.tag)
            filled_date = order.timestamp
            avg_price = (
                self.current_average_price if self.current_average_price > 0 else self.entry_price
            )
            realized_pnl = (
                (order.avg_price - avg_price) * order.amount * self.multiplier * self.side.value
            )
            order.realized_pnl = realized_pnl
            self.pnl += realized_pnl
            self.current_amount = _quantity_sum(self.current_amount, -order.amount)
            self.current_stake_amount = (
                avg_price * self.current_amount * self.multiplier / self.leverage
            )
            self.fees += order.fees
            self.slippage += order.slippage
            if order.is_filled:
                self.exit_date = filled_date
                self.exit_price = order.avg_price
                self.duration = filled_date - self.entry_date
                self.is_open = False
                self.pnl_pct = self.calculate_total_pnl_pct()
                self.nr_of_successful_exits += 1
        else:
            raise ValueError(f"Invalid PositionEffect: {order.position_effect}")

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

    def get_filled_orders(self, position_effect: PositionEffect | None = None) -> list[Order]:
        orders = [order for order in self.orders if order.is_filled]
        if position_effect:
            orders = [order for order in orders if order.position_effect == position_effect]
        return orders

    def get_exit_orders(self) -> list[Order]:
        return [
            order
            for order in self.orders
            if order.position_effect in {PositionEffect.CLOSE, PositionEffect.REDUCE}
        ]

    def calculate_unrealized_pnl(self, current_price: float) -> float:
        avg_price = (
            self.current_average_price if self.current_average_price > 0 else self.entry_price
        )
        return (current_price - avg_price) * self.current_amount * self.multiplier * self.side.value

    def calculate_unrealized_pnl_pct(self, current_price: float) -> float:
        if self.current_average_price <= 0:
            raise ValueError("current_average_price must be greater than 0")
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

    @property
    def duration_str(self) -> str:
        days = self.duration.days
        seconds = self.duration.seconds
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        return f"{days}d {hours:02d}h {minutes:02d}m"

    def __str__(self) -> str:
        exit_price = f"{self.exit_price:.2f}" if self.exit_price else "N/A"
        entry_date = self.entry_date.strftime("%Y-%m-%d %H:%M:%S")
        exit_date = self.exit_date.strftime("%Y-%m-%d %H:%M:%S") if self.exit_date else "N/A"
        return (
            f"[{self.pair}]({entry_date} ~ {exit_date}) {self.side.name} {self.amount} "
            f"@ {self.entry_price:.2f} -> {exit_price} ({self.pnl:.2f} / {self.pnl_pct:.2f}%)"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "pair": self.pair,
            "entry_date": self.entry_date.isoformat(),
            "exit_date": self.exit_date.isoformat() if self.exit_date else None,
            "entry_price": self.entry_price,
            "exit_price": self.exit_price,
            "side": self.side.name,
            "stake_amount": self.stake_amount,
            "amount": self.amount,
            "multiplier": self.multiplier,
            "leverage": self.leverage,
            "stop_loss": self.stop_loss,
            "initial_stop_loss": self.initial_stop_loss,
            "initial_take_profit_request": (
                self.initial_take_profit_request.to_dict()
                if self.initial_take_profit_request
                else None
            ),
            "initial_take_profit": self.initial_take_profit,
            "take_profit_request": (
                self.take_profit_request.to_dict() if self.take_profit_request else None
            ),
            "take_profit": self.take_profit,
            "is_open": self.is_open,
            "duration": self.duration.total_seconds(),
            "pnl": self.pnl,
            "pnl_pct": self.pnl_pct,
            "fees": self.fees,
            "funding_fee": self.funding_fee,
            "slippage": self.slippage,
            "orders": [order.to_dict() for order in self.orders],
            "current_amount": self.current_amount,
            "current_stake_amount": self.current_stake_amount,
            "current_average_price": self.current_average_price,
            "max_stake_amount": self.max_stake_amount,
            "nr_of_successful_entries": self.nr_of_successful_entries,
            "nr_of_successful_exits": self.nr_of_successful_exits,
            "strategy_id": self.strategy_id,
            "custom_data": self.custom_data if self.custom_data else None,
            "entry_account_capital": self.entry_account_capital,
            "entry_account_unrealized_pnl": self.entry_account_unrealized_pnl,
            "entry_capital_weight": self.entry_capital_weight,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Trade:
        take_profit_request = None
        if "take_profit_request" in data and data["take_profit_request"]:
            take_profit_request = TakeProfitRequest.from_dict(data["take_profit_request"])
        elif "take_profit" in data and data["take_profit"] is not None:
            take_profit_request = TakeProfitRequest(price=float(data["take_profit"]))
        initial_take_profit_request = None
        if data.get("initial_take_profit_request"):
            initial_take_profit_request = TakeProfitRequest.from_dict(
                data["initial_take_profit_request"]
            )
        elif data.get("initial_take_profit") is not None:
            initial_take_profit_request = TakeProfitRequest(
                price=float(data["initial_take_profit"])
            )

        trade = cls(
            pair=data["pair"],
            entry_date=datetime.fromisoformat(data["entry_date"]),
            entry_price=data["entry_price"],
            exit_date=datetime.fromisoformat(data["exit_date"]) if data["exit_date"] else None,
            exit_price=data["exit_price"] if data["exit_price"] else None,
            side=getattr(PositionSide, data["side"]),
            stake_amount=data["stake_amount"],
            amount=data["amount"],
            # A payload written before instruments declared a contract size
            # describes a position counted directly in its base asset.
            multiplier=data.get("multiplier", 1.0),
            leverage=data["leverage"],
            stop_loss=data["stop_loss"],
            initial_stop_loss=data.get("initial_stop_loss"),
            initial_take_profit_request=initial_take_profit_request,
            take_profit_request=take_profit_request,
            is_open=data["is_open"],
            duration=timedelta(seconds=data["duration"]),
            pnl=data["pnl"],
            pnl_pct=data["pnl_pct"],
            fees=data["fees"],
            funding_fee=data.get("funding_fee", 0.0),
            slippage=data["slippage"],
            current_amount=data["current_amount"],
            current_stake_amount=data["current_stake_amount"],
            current_average_price=data["current_average_price"],
            max_stake_amount=data["max_stake_amount"],
            nr_of_successful_entries=data["nr_of_successful_entries"],
            nr_of_successful_exits=data["nr_of_successful_exits"],
            strategy_id=data.get("strategy_id"),
            entry_account_capital=data.get("entry_account_capital"),
            entry_account_unrealized_pnl=data.get("entry_account_unrealized_pnl"),
            entry_capital_weight=data.get("entry_capital_weight"),
        )
        trade.current_amount = data["current_amount"]
        trade.current_stake_amount = data["current_stake_amount"]
        trade.current_average_price = data["current_average_price"]
        trade.max_stake_amount = data["max_stake_amount"]
        trade.nr_of_successful_entries = data["nr_of_successful_entries"]
        trade.nr_of_successful_exits = data["nr_of_successful_exits"]
        if "orders" in data:
            trade.orders = [Order.from_dict(order_data) for order_data in data["orders"]]
        if "custom_data" in data and data["custom_data"] is not None:
            trade.custom_data = data["custom_data"]
        return trade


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "price": self.price,
            "position_side": self.position_side.name,
            "stake_amount": self.stake_amount,
            "filled": self.filled,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GridEntry:
        return cls(
            level=data["level"],
            price=data["price"],
            position_side=getattr(PositionSide, data["position_side"]),
            stake_amount=data["stake_amount"],
            filled=data["filled"],
        )
