"""What an exchange reports, in venue-neutral shape.

These are *responses*, not domain values. ``ohlryn.models.trade`` owns what a
strategy sees — ``Order``, ``Trade``, ``PositionSide`` — and those carry a
backtest's accounting decisions with them (stake, slippage, position effect).
An exchange reports none of that: it reports what it filled, at what price, for
what fee. Keeping the two apart is what stops a modeled cost and an observed
one from being added together, so nothing here converts itself into a domain
value. That conversion is a consumer's accounting policy and lives with the
consumer.

Two conventions are worth stating because they are easy to misread:

- **Absent is explicit where it changes meaning.** A venue that does not
  publish realized PnL reports ``None`` rather than manufacturing zero.
  Numeric fields whose documented fallback remains zero say so locally.
- **Margin is quoted at entry.** Both venues publish a position's initial
  margin against the *mark* notional, which moves with the market. What a
  caller reconciling against its own entries needs is the margin that was
  committed at the entry average, so that is what these carry.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, StrEnum

from ohlryn.models.trade import OrderType


class MarginMode(StrEnum):
    """How margin is shared between a symbol's position and the account."""

    ISOLATED = "isolated"
    CROSS = "cross"


class OrderSide(StrEnum):
    """Which way an order transacts, as the exchange labels it."""

    BUY = "BUY"
    SELL = "SELL"


class ExchangePositionSide(StrEnum):
    """Which position an order or report applies to.

    ``BOTH`` is one-way mode, where a symbol has a single net position. It is
    not a third direction.
    """

    LONG = "LONG"
    SHORT = "SHORT"
    BOTH = "BOTH"


class ExchangePositionDirection(StrEnum):
    """Whether an open position is long or short."""

    LONG = "LONG"
    SHORT = "SHORT"


class OrderStatus(StrEnum):
    """An order's lifecycle state, normalized across venues.

    ``PENDING`` is spelled ``NEW`` because that is the wire value Binance
    sends; the name says what it means to a caller.

    A status this enum does not list raises rather than being folded into a
    catch-all. Folding would turn a venue adding a state — which has happened,
    and is how ``EXPIRED_IN_MATCH`` arrived — into orders quietly reported as
    something they are not.
    """

    PENDING = "NEW"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    EXPIRED = "EXPIRED"
    EXPIRED_IN_MATCH = "EXPIRED_IN_MATCH"
    """Expired because self-trade prevention matched it against our own order."""
    REJECTED = "REJECTED"


class TimeInForce(StrEnum):
    """How long an unfilled order stays on the book."""

    GTC = "GTC"
    """Good til canceled."""
    GTE_GTC = "GTE_GTC"
    """Binance conditional-order TIF, preserved as received rather than mapped to GTC.

    This is an observation value, not an advertised order-submission capability.
    """
    IOC = "IOC"
    """Immediate or cancel: fill what can fill now, cancel the rest."""
    FOK = "FOK"
    """Fill or kill: fill all of it now or none of it."""
    GTD = "GTD"
    """Good til date: stay open until the venue expiry timestamp."""
    POST_ONLY = "POST_ONLY"
    """Post only, independent of a venue's wire spelling."""
    RPI = "RPI"
    """Retail price improvement order."""
    DAY = "DAY"
    """Good for this session only: the venue cancels what is unfilled at the close.

    A cash equity market's ordinary resting order. It is not `GTD` with the
    close as its expiry -- the venue decides when its own session ends, and a
    connector that computed that instant would be asserting a calendar the
    venue never agreed to. Reporting such an order as `GTC` says "until
    cancelled" about something that disappears at the bell.
    """


@dataclass(frozen=True, slots=True)
class AccountBalance:
    """One currency's balance on a futures account."""

    total_equity: float
    """Wallet balance plus unrealized PnL."""
    total: float
    """Wallet balance, excluding unrealized PnL."""
    free: float
    """What is available to open with."""
    used: float
    """What is committed as margin."""
    unrealized_pnl: float


class AccountCashFlowKind(StrEnum):
    DEPOSIT = "deposit"
    WITHDRAWAL = "withdrawal"


@dataclass(frozen=True, slots=True)
class AccountCashFlow:
    """One venue-observed movement into or out of the trading account."""

    exchange: str
    event_id: str
    kind: AccountCashFlowKind
    amount: float
    asset: str
    event_time: datetime


@dataclass(frozen=True, slots=True)
class OrderFill:
    """One execution against an order."""

    qty: float
    price: float
    commission: float = 0.0


@dataclass(frozen=True, slots=True)
class ExchangeOrder:
    """An order as the exchange currently reports it.

    ``exec_quote`` is ``0.0`` when the venue did not publish a cumulative
    quote value — Binance's order stream does not — so a caller reconciling
    notional should prefer ``avg_price * exec_qty`` when it is zero and
    ``exec_qty`` is not.
    """

    order_id: str
    client_order_id: str
    symbol: str
    status: OrderStatus
    type: OrderType
    side: OrderSide
    position_side: ExchangePositionSide
    price: float
    """The order's own price. Zero for a market order."""
    avg_price: float
    """Average fill price so far."""
    orig_qty: float
    exec_qty: float
    """Cumulative filled quantity."""
    exec_quote: float
    """Cumulative filled quote value, or ``0.0`` when unpublished."""
    time_in_force: TimeInForce
    updated_at: datetime

    commission: float = 0.0
    commission_asset: str = ""
    last_fill_qty: float = 0.0
    last_fill_price: float = 0.0
    last_fill_commission: float = 0.0
    fills: tuple[OrderFill, ...] = ()
    #: A conditional market order fired; its old trigger no longer rests.
    conditional_triggered: bool = False
    #: Venue close-all conditional; quantity may legitimately be zero.
    close_position: bool = False
    #: What placed the order, when the venue says so apart from the client id:
    #: Bybit's ``createType`` (``CreateByUser``, ``CreateByLiq``...), or
    #: ``LIQUIDATION`` for a Binance liquidation order. Empty when unpublished.
    created_by: str = ""
    #: The client id of the conditional order that placed this one when it
    #: fired, where the venue makes the fired order a separate one (a Binance
    #: algo order's ``actualOrderId``). Empty otherwise.
    parent_client_order_id: str = ""
    #: False when the venue's answer cannot say who placed the order -- an
    #: order rebuilt from its fills, or one whose conditional parent could not
    #: be read. Nothing is decided from such an order's authorship.
    authorship_known: bool = True
    order_family: str = "ordinary"
    parent_order_id: str = ""
    actual_order_id: str = ""
    event_at: datetime | None = None
    #: None means the venue did not publish trustworthy reduce-only evidence.
    reduce_only: bool | None = None
    #: Missing wire evidence is distinct from the compatibility defaults above.
    close_position_known: bool = False
    position_side_known: bool = False


@dataclass(frozen=True, slots=True)
class ExchangePosition:
    """An open position as the exchange reports it."""

    symbol: str
    leverage: float
    mark_price: float
    avg_price: float
    """Entry average."""
    position_side: ExchangePositionSide
    """The venue's position slot: one-way ``BOTH`` or hedge-mode side."""
    direction: ExchangePositionDirection
    position_amount: float
    """Absolute size. ``direction`` carries its sign independently of the slot."""
    initial_margin: float
    """Margin committed at the entry average, not against the mark notional."""
    maintenance_margin: float
    unrealized_pnl: float
    releasable_margin: float | None = None
    """Current margin released to free balance on a full close, excluding PnL
    already included in free. None means the connector cannot establish it.
    Only linearly attributable margin may be reported, not isolated excess
    collateral whose partial-close release is unknown.
    """


@dataclass(frozen=True, slots=True)
class ExchangeExecution:
    """One fill, with the fee the exchange charged for it.

    ``realized_pnl`` is ``None`` when the venue does not publish it per fill.
    """

    symbol: str
    order_id: str
    execution_id: str
    price: float
    amount: float
    quote_amount: float
    commission: float
    commission_asset: str
    realized_pnl: float | None
    side: OrderSide
    is_maker: bool
    executed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class AccountOrderHistory:
    """Complete pages for a bounded read, including conditional identities.

    Executions carry actual execution times, not an order's last update time.
    A connector raises when pages/parents cannot be completely collected.
    """

    orders: tuple[ExchangeOrder, ...]
    executions: tuple[ExchangeExecution, ...]
    collected_until: datetime | None = None


@dataclass(frozen=True, slots=True)
class MarkPrice:
    """A mark price update, with the funding it implies."""

    symbol: str
    price: float
    index_price: float
    funding_rate: float
    next_funding_time: int
    timestamp: int


@dataclass(frozen=True, slots=True)
class FundingRate:
    """One settled funding rate, as the venue publishes it to everyone.

    Public market data, not an account's ledger: it says what a position held
    at ``funding_time`` paid per unit of notional, not what any account paid.
    ``mark_price`` is the price the venue settled against, or ``None`` where
    the venue does not publish it beside the rate.
    """

    symbol: str
    rate: float
    funding_time: datetime
    mark_price: float | None = None


@dataclass(frozen=True, slots=True)
class ObservedCostEvent:
    """A cost the exchange actually charged, as a signed amount.

    This is an *observation*, and deliberately not the modeled ``CostEvent`` a
    backtest produces. Adding the two would report a simulation's assumption
    and a venue's ledger as the same kind of fact.

    ``amount`` is signed the way a ledger reads rather than the way the venue
    happens to sign it: **positive means paid, negative means received**.
    Funding income arrives from Binance positive-when-received, so it is
    negated on the way in.

    Neither the account it was charged to nor the raw payload it came from is
    here. An account identifier is a deployment's secret, and the raw row is a
    venue's private shape; a consumer that needs either owns its own record.
    """

    exchange: str
    symbol: str
    event_type: str
    event_id: str
    """The venue's identifier for this ledger row, for idempotent collection."""
    amount: float
    asset: str
    event_time: datetime
    order_id: str | None = None


class ConnectionState(Enum):
    """Where a stream connection is in its lifecycle."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"


class StreamType(Enum):
    """Which family of streams a manager is connected to."""

    SPOT = "spot"
    FUTURES = "futures"
    OPTIONS = "options"
    PRIVATE = "private"


@dataclass(frozen=True, slots=True)
class SubscriptionRequest:
    """A subscribe or unsubscribe the server has not confirmed yet."""

    id: int
    stream: str
    method: str
    timestamp: int


@dataclass(frozen=True, slots=True)
class StreamData:
    """One message routed to whatever registered for its stream."""

    stream: str
    timestamp: int
    data: dict | list = field(default_factory=dict)


__all__ = [
    "AccountBalance",
    "AccountCashFlow",
    "AccountCashFlowKind",
    "ConnectionState",
    "ExchangeExecution",
    "ExchangeOrder",
    "ExchangePosition",
    "ExchangePositionDirection",
    "ExchangePositionSide",
    "FundingRate",
    "MarginMode",
    "MarkPrice",
    "ObservedCostEvent",
    "OrderFill",
    "OrderSide",
    "OrderStatus",
    "StreamData",
    "StreamType",
    "SubscriptionRequest",
    "TimeInForce",
]
