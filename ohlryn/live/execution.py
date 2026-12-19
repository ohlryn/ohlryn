"""Canonical order lifecycle coordination over a live exchange connector.

The coordinator owns the meaning of a pending order and its cumulative fill
watermark.  A connector owns transport; a consumer owns strategy and account
composition.  In particular, this module never resolves credentials and never
knows a database or notification vendor.
"""

from __future__ import annotations

import asyncio
import logging
import math
import zlib
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final, Protocol

from ohlryn._validation import require_utc_datetime
from ohlryn.live._quantity import quantity_difference
from ohlryn.live.errors import (
    AmbiguousOrderSubmission,
    DefinitiveOrderRejection,
    ExchangeRateLimited,
    InvalidClientOrderIdentity,
    OrderNotSent,
)
from ohlryn.live.exchange.base import IExchange, UnsupportedOperation
from ohlryn.live.exchange.declarations import VenueDeclarations
from ohlryn.live.instruments import InstrumentSymbols
from ohlryn.live.models import (
    ExchangeOrder,
    ExchangePosition,
    ExchangePositionDirection,
    OrderSide,
    OrderStatus,
    TimeInForce,
)
from ohlryn.live.trace import TraceStage, trace_active, trace_current, trace_key, trace_span, traced
from ohlryn.models.trade import OrderType

logger = logging.getLogger(__name__)


class ExecutionStatus(StrEnum):
    """Canonical state of an order managed by the live execution loop."""

    SUBMITTING = "submitting"
    PENDING = "pending"
    PARTIALLY_FILLED = "partially_filled"
    CANCEL_PENDING = "cancel_pending"
    FILLED = "filled"
    CANCELED = "canceled"
    EXPIRED = "expired"
    REJECTED = "rejected"

    @property
    def is_terminal(self) -> bool:
        return self in {
            ExecutionStatus.FILLED,
            ExecutionStatus.CANCELED,
            ExecutionStatus.EXPIRED,
            ExecutionStatus.REJECTED,
        }


class ExecutionOrderRole(StrEnum):
    PRIMARY = "primary"
    PROTECTIVE = "protective"


class StrategyRisk(StrEnum):
    """Whether an order grows or shrinks the position owned by its strategy.

    This is deliberately independent of the venue's account-level
    ``reduceOnly`` flag. In a one-way shared account, shrinking one strategy's
    position can grow the exchange net after other strategies and external
    activity have been netted against it.
    """

    INCREASE = "increase"
    DECREASE = "decrease"


class ExecutionEventKind(StrEnum):
    """Facts emitted by the lifecycle, independent of an operations transport."""

    SUBMISSION_REGISTERED = "submission_registered"
    SUBMISSION_REJECTED = "submission_rejected"
    ORDER_ACCEPTED = "order_accepted"
    FILL_APPLIED = "fill_applied"
    CANCEL_REQUESTED = "cancel_requested"
    TERMINAL_CONFIRMED = "terminal_confirmed"
    RECOVERY_REQUIRED = "recovery_required"
    POSITION_RECONCILIATION_REQUIRED = "position_reconciliation_required"


class ExecutionEventSeverity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class PositionReconciliationKind(StrEnum):
    MATCHED = "matched"
    DEFERRED_RECENT_FILL = "deferred_recent_fill"
    MISSING = "missing"
    DISCOVERED = "discovered"
    QUANTITY_CHANGED = "quantity_changed"
    SIDE_CHANGED = "side_changed"


#: Order types a venue may keep apart from its ordinary book. Held here rather
#: than in a connector because the caller has to decide which path to try
#: before it knows which venue answers.
CONDITIONAL_ORDER_TYPES: Final = frozenset(
    {
        OrderType.STOP,
        OrderType.STOP_MARKET,
        OrderType.TAKE_PROFIT,
        OrderType.TAKE_PROFIT_MARKET,
        OrderType.TRAILING_STOP_MARKET,
    }
)

#: How long an undelivered outbox event waits before delivery is tried again.
#: The sink is this process's own ledger and event log; what makes it fail is
#: a file lock or a disk, neither of which clears in milliseconds.
OUTBOX_RETRY: Final = timedelta(seconds=5)

#: How much earlier than the run's resting cadence an order may be polled next,
#: as a share of that cadence. Orders restored together, or placed in one
#: burst, would otherwise come due on the same tick for as long as they rest.
RESTING_POLL_SPREAD: Final = 0.1


class LiveExecutionError(Exception):
    """Base error for canonical live execution."""


class DuplicateOrderError(LiveExecutionError):
    """Raised when a client order id is already owned by the coordinator."""


class ShortSellingUnsupported(LiveExecutionError):
    """Raised when an intent would open a short on a venue that cannot hold one."""


class UnknownOrderError(LiveExecutionError):
    """Raised when a command names no managed order."""


@dataclass(frozen=True, slots=True)
class ExecutionPolicy:
    """Lifecycle timing policy; transport retry remains connector-owned."""

    order_timeout: timedelta = timedelta(seconds=10)
    cancel_confirmation_interval: timedelta = timedelta(seconds=10)
    unmatched_update_ttl: timedelta = timedelta(seconds=30)
    retired_order_ttl: timedelta = timedelta(minutes=5)
    missing_position_grace: timedelta = timedelta(seconds=30)
    defer_market_partial_fills: bool = True
    #: How long a venue that carries our label must keep answering "no such
    #: order" before a market order it never acknowledged is closed as never
    #: placed. See `LiveExecutionCoordinator._never_placed`.
    unacknowledged_order_grace: timedelta = timedelta(minutes=5)

    def __post_init__(self) -> None:
        for name in (
            "order_timeout",
            "cancel_confirmation_interval",
            "unmatched_update_ttl",
            "retired_order_ttl",
            "missing_position_grace",
            "unacknowledged_order_grace",
        ):
            value = getattr(self, name)
            if not isinstance(value, timedelta) or value <= timedelta(0):
                raise ValueError(f"execution policy {name} must be a positive timedelta")
        if type(self.defer_market_partial_fills) is not bool:
            raise TypeError("execution policy defer_market_partial_fills must be bool")


@dataclass(frozen=True, slots=True)
class EntryCapital:
    """The account an entry was sized against, as the strategy saw it.

    ``account_capital`` is the whole account's realized capital before any
    weight; ``account_unrealized_pnl`` the unrealized profit then open across
    the account, ``None`` when the run had not read it; ``weight`` the
    strategy's share. Recorded on the position the entry opens, so its risk
    can be read against the account it was taken in.
    """

    account_capital: float
    account_unrealized_pnl: float | None
    weight: float

    def __post_init__(self) -> None:
        for name in ("account_capital", "weight"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f"entry capital {name} must be a finite number")
        unrealized = self.account_unrealized_pnl
        if unrealized is not None and (
            type(unrealized) not in (int, float) or not math.isfinite(unrealized)
        ):
            raise ValueError("entry capital account_unrealized_pnl must be finite when provided")


@dataclass(frozen=True, slots=True)
class OrderIntent:
    """One explicit semantic order attempt.

    ``client_order_id`` is supplied by the composition root so it can be
    registered durably before the connector is called.  Reusing an id is never
    interpreted as permission to create a replacement order.
    """

    client_order_id: str
    symbol: str
    side: OrderSide
    order_type: OrderType
    amount: float
    price: float | None = None
    reduce_only: bool = False
    timeout: timedelta | None = None
    role: ExecutionOrderRole = ExecutionOrderRole.PRIMARY
    #: Whether this order is meant to sit on the book until it triggers or is
    #: withdrawn. An ordinary order that outlives its deadline is cancelled,
    #: because waiting forever for a fill is not a plan; a resting one is the
    #: opposite, and its deadline is a polling cadence rather than a patience
    #: limit. Said by the order rather than read off its role, because a stop
    #: and a grid level rest for the same reason and are for different things.
    rests: bool = False
    strategy_id: str | None = None
    logical_risk: StrategyRisk | None = None
    tag: str | None = None
    time_in_force: TimeInForce | None = None
    sizing_leverage: int | None = None
    #: The price the decision to send this order was made at -- the quote or
    #: closed candle the strategy was looking at -- for an order that names no
    #: price of its own. Never sent; it is what fill slippage is measured
    #: against, and a market order has nothing else to measure it by.
    reference_price: float | None = None
    #: The account this order was sized against, carried to the position an
    #: entry opens. Never sent.
    entry_capital: EntryCapital | None = None

    def __post_init__(self) -> None:
        if self.entry_capital is not None and not isinstance(self.entry_capital, EntryCapital):
            raise TypeError("order intent entry_capital must be EntryCapital when provided")
        if self.sizing_leverage is not None and (
            type(self.sizing_leverage) is not int or self.sizing_leverage < 1
        ):
            raise ValueError("order sizing leverage must be a positive integer")
        if type(self.client_order_id) is not str or not self.client_order_id.strip():
            raise ValueError("order intent client_order_id must be a non-empty string")
        if type(self.symbol) is not str or not self.symbol.strip():
            raise ValueError("order intent symbol must be a non-empty string")
        if not isinstance(self.side, OrderSide):
            raise TypeError("order intent side must be OrderSide")
        if not isinstance(self.order_type, OrderType):
            raise TypeError("order intent order_type must be OrderType")
        if not _positive_finite(self.amount):
            raise ValueError("order intent amount must be positive and finite")
        if self.price is not None and not _positive_finite(self.price):
            raise ValueError("order intent price must be positive and finite when provided")
        if self.order_type in {OrderType.LIMIT, OrderType.STOP_MARKET} and self.price is None:
            raise ValueError(f"order intent price is required for {self.order_type.value}")
        if self.timeout is not None and (
            not isinstance(self.timeout, timedelta) or self.timeout <= timedelta(0)
        ):
            raise ValueError("order intent timeout must be a positive timedelta")
        if not isinstance(self.role, ExecutionOrderRole):
            raise TypeError("order intent role must be ExecutionOrderRole")
        if self.strategy_id is not None and (
            type(self.strategy_id) is not str or not self.strategy_id.strip()
        ):
            raise ValueError("order intent strategy_id must be a non-empty string when provided")
        if self.logical_risk is None:
            object.__setattr__(
                self,
                "logical_risk",
                StrategyRisk.DECREASE if self.reduce_only else StrategyRisk.INCREASE,
            )
        elif not isinstance(self.logical_risk, StrategyRisk):
            raise TypeError("order intent logical_risk must be StrategyRisk")
        if self.tag is not None and (type(self.tag) is not str or not self.tag.strip()):
            raise ValueError("order intent tag must be a non-empty string when provided")
        if self.time_in_force is not None and not isinstance(self.time_in_force, TimeInForce):
            raise TypeError("order intent time_in_force must be TimeInForce when provided")
        if self.time_in_force is not None and self.order_type is not OrderType.LIMIT:
            raise ValueError("order intent time_in_force is supported only for LIMIT orders")
        if self.reference_price is not None and not _positive_finite(self.reference_price):
            raise ValueError(
                "order intent reference_price must be positive and finite when provided"
            )


@dataclass(frozen=True, slots=True)
class ExecutionOrderSnapshot:
    client_order_id: str
    order_id: str | None
    symbol: str
    side: OrderSide
    order_type: OrderType
    amount: float
    price: float | None
    reduce_only: bool
    role: ExecutionOrderRole
    strategy_id: str | None
    status: ExecutionStatus
    cumulative_filled_quantity: float
    cumulative_filled_quote: float
    average_fill_price: float
    created_at: datetime
    updated_at: datetime
    deadline: datetime
    cancel_requested_at: datetime | None
    last_fill_at: datetime | None
    event_sequence: int
    #: Whether this order was placed to sit on the book. Defaulted so a
    #: checkpoint written before the field existed reads back as what it was:
    #: every order in one was an ordinary order.
    rests: bool = False
    #: Missing on legacy checkpoints; recovery derives it from ``reduce_only``.
    logical_risk: StrategyRisk | None = None
    tag: str | None = None
    time_in_force: TimeInForce | None = None
    sizing_leverage: int | None = None
    #: Independent REST/stream observation, excluding the create-order ACK.
    last_venue_observed_at: datetime | None = None
    conditional_triggered: bool = False
    #: Stored only when set, so a checkpoint without one stays readable by an
    #: engine from before the field -- a rollback target among them.
    reference_price: float | None = field(default=None, metadata={"omit_when_none": True})
    entry_capital: EntryCapital | None = field(default=None, metadata={"omit_when_none": True})

    @property
    def refused_on_submission(self) -> bool:
        """Whether this order was refused by the call that submitted it, so it never existed.

        `submit` registers an order as its first event and, when the venue or
        the connector refuses it outright, records that refusal as its second.
        Nothing else ends an order that way. A lost request
        (`AmbiguousOrderSubmission`) opens recovery as that second event, so
        one later closed as never placed has a longer history; an order the
        venue took carries the venue's id. Either may have reached the venue,
        and only this one certainly did not.

        Read off the lifecycle rather than stored, because a stored flag is a
        checkpoint field an engine rolled back to would refuse to read.
        """

        return (
            self.status is ExecutionStatus.REJECTED
            and self.order_id is None
            and self.cumulative_filled_quantity == 0
            and self.event_sequence == 2
        )


@dataclass(frozen=True, slots=True)
class ExecutionEvent:
    event_id: str
    kind: ExecutionEventKind
    severity: ExecutionEventSeverity
    client_order_id: str | None
    order_id: str | None
    symbol: str
    occurred_at: datetime
    status: ExecutionStatus | None
    cancel_requested: bool = False
    strategy_id: str | None = None
    side: OrderSide | None = None
    order_type: OrderType | None = None
    role: ExecutionOrderRole | None = None
    logical_risk: StrategyRisk | None = None
    tag: str | None = None
    fill_quantity: float = 0.0
    fill_quote: float = 0.0
    fill_price: float = 0.0
    cumulative_filled_quantity: float = 0.0
    cumulative_filled_quote: float = 0.0
    position_reconciliation: PositionReconciliationKind | None = None
    expected_position_direction: ExchangePositionDirection | None = None
    expected_position_quantity: float | None = None
    observed_position_direction: ExchangePositionDirection | None = None
    observed_position_quantity: float | None = None

    sizing_leverage: int | None = None
    #: On a fill only, and stored only when set (see the order snapshot).
    entry_capital: EntryCapital | None = field(default=None, metadata={"omit_when_none": True})
    #: Resolved order price or market decision price, carried in the durable outbox.
    reference_price: float | None = field(default=None, metadata={"omit_when_none": True})


@dataclass(frozen=True, slots=True)
class BufferedExchangeUpdate:
    received_at: datetime
    update: ExchangeOrder


@dataclass(frozen=True, slots=True)
class PositionExpectation:
    symbol: str
    direction: ExchangePositionDirection
    quantity: float

    def __post_init__(self) -> None:
        if type(self.symbol) is not str or not self.symbol.strip():
            raise ValueError("position expectation symbol must be a non-empty string")
        if not isinstance(self.direction, ExchangePositionDirection):
            raise TypeError("position expectation direction must be ExchangePositionDirection")
        if not _positive_finite(self.quantity):
            raise ValueError("position expectation quantity must be positive and finite")


@dataclass(frozen=True, slots=True)
class PositionReconciliation:
    kind: PositionReconciliationKind
    expected: PositionExpectation | None
    observed: ExchangePosition | None


@dataclass(frozen=True, slots=True)
class ExecutionCheckpoint:
    """One atomically replaceable aggregate snapshot.

    Saving one checkpoint must be atomic from the repository's perspective.
    Event delivery is intentionally only at-least-once: an event remains in
    ``pending_events`` until its sink call succeeds, so a crash may redeliver
    the same ``event_id`` but cannot require the coordinator to invent a fill.
    """

    revision: int
    saved_at: datetime
    orders: tuple[ExecutionOrderSnapshot, ...]
    unmatched_updates: tuple[BufferedExchangeUpdate, ...]
    pending_events: tuple[ExecutionEvent, ...]
    position_event_sequence: int


class ExecutionRepository(Protocol):
    """Durable checkpoint boundary supplied by the consumer."""

    async def load_checkpoint(self) -> ExecutionCheckpoint | None: ...

    async def save_checkpoint(self, checkpoint: ExecutionCheckpoint) -> None: ...


class EventSink(Protocol):
    """Idempotent consumer of canonical execution events."""

    async def emit(self, event: ExecutionEvent) -> None: ...


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(tz=UTC)


@dataclass(slots=True)
class _ManagedOrder:
    intent: OrderIntent
    order_id: str | None
    status: ExecutionStatus
    cumulative_filled_quantity: float
    cumulative_filled_quote: float
    average_fill_price: float
    created_at: datetime
    updated_at: datetime
    deadline: datetime
    cancel_requested_at: datetime | None = None
    last_fill_at: datetime | None = None
    event_sequence: int = 0
    last_venue_observed_at: datetime | None = None
    conditional_triggered: bool = False
    #: When this process first heard the venue say it has no such order. Not
    #: checkpointed: a restart starts the count again, which only ever waits
    #: longer.
    denied_since: datetime | None = None

    def snapshot(self) -> ExecutionOrderSnapshot:
        return ExecutionOrderSnapshot(
            client_order_id=self.intent.client_order_id,
            order_id=self.order_id,
            symbol=self.intent.symbol,
            side=self.intent.side,
            order_type=self.intent.order_type,
            amount=self.intent.amount,
            price=self.intent.price,
            reduce_only=self.intent.reduce_only,
            role=self.intent.role,
            rests=self.intent.rests,
            strategy_id=self.intent.strategy_id,
            status=self.status,
            cumulative_filled_quantity=self.cumulative_filled_quantity,
            cumulative_filled_quote=self.cumulative_filled_quote,
            average_fill_price=self.average_fill_price,
            created_at=self.created_at,
            updated_at=self.updated_at,
            deadline=self.deadline,
            cancel_requested_at=self.cancel_requested_at,
            last_fill_at=self.last_fill_at,
            event_sequence=self.event_sequence,
            logical_risk=self.intent.logical_risk,
            tag=self.intent.tag,
            sizing_leverage=self.intent.sizing_leverage,
            time_in_force=self.intent.time_in_force,
            last_venue_observed_at=self.last_venue_observed_at,
            conditional_triggered=self.conditional_triggered,
            reference_price=self.intent.reference_price,
            entry_capital=self.intent.entry_capital,
        )


def _positive_finite(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and float(value) > 0
    )


@dataclass(frozen=True)
class ObservedOrderMismatch:
    """What a routine poll saw of a resting order that is not what this run held.

    The poll applies what it saw, as every observation does; this record is
    what the runner says out loud, because a difference found while the order
    stream is healthy is an update the stream did not push, and that is never
    corrected quietly. ``seen_status`` and ``seen_filled`` are ``None`` when
    the venue listed nothing under the order at all.
    """

    client_order_id: str
    symbol: str
    known_status: ExecutionStatus
    known_filled: float
    seen_status: ExecutionStatus | None
    seen_filled: float | None


def _execution_status(status: OrderStatus) -> ExecutionStatus:
    return {
        OrderStatus.PENDING: ExecutionStatus.PENDING,
        OrderStatus.PARTIALLY_FILLED: ExecutionStatus.PARTIALLY_FILLED,
        OrderStatus.FILLED: ExecutionStatus.FILLED,
        OrderStatus.CANCELED: ExecutionStatus.CANCELED,
        OrderStatus.EXPIRED: ExecutionStatus.EXPIRED,
        OrderStatus.EXPIRED_IN_MATCH: ExecutionStatus.EXPIRED,
        OrderStatus.REJECTED: ExecutionStatus.REJECTED,
    }[status]


class LiveExecutionCoordinator:
    """Single source of truth for live order lifecycle state."""

    def __init__(
        self,
        exchange: IExchange,
        repository: ExecutionRepository,
        event_sink: EventSink,
        *,
        policy: ExecutionPolicy | None = None,
        clock: Clock | None = None,
        instrument_symbols: InstrumentSymbols | None = None,
        declarations: VenueDeclarations | None = None,
    ) -> None:
        # `getattr` with the same default `IExchange` declares, because this
        # class is typed against the contract but not every caller subclasses
        # it -- a duck-typed exchange is a venue that carries a client order
        # id, which is every venue but the one that says otherwise.
        self._exchange = exchange
        # A venue that stores no client order id is driven, not refused. The
        # id this class keys its own book by is *local* -- it is chosen before
        # the venue is called and it is what a checkpoint, a lock and every
        # lookup here use. Only sending it is optional, and `_find_order`
        # already falls back to the venue's own id for an update that carries
        # no label.
        #
        # What is lost is not "this venue cannot be driven", but it is not
        # nothing either: a venue that stores the id rejects a second order
        # carrying one it has seen, and that backstop is gone. `DuplicateOrderError`
        # below is an in-process check against `self._orders`, which a restart
        # restores from the checkpoint, so re-submitting the same intent is
        # still refused; and one process at a time holds a runtime directory.
        # What neither covers is two *independently configured* processes on one
        # account -- separate runtime directories, or an allocation submission
        # beside a live driver -- where nothing downstream rejects the second
        # order. One account, one live process, until that is closed.
        #
        # Narrower, and handled: a submission whose acknowledgement never
        # arrived has no venue id either, so `recover` cannot attribute it and
        # opens a recovery for it instead of dropping it; and a fill seen
        # before its acknowledgement rides the unmatched-update buffer, which
        # expires, where a labelled venue would have matched it outright.
        # Taken from the caller where there is one, because `exchange` here may
        # be the read-only view rather than the connector: that view subclasses
        # `IExchange`, carries none of the delegate's declarations, and so
        # answers the permissive default for all six. A run with orders disabled
        # cannot write, so nothing is lost today -- but a coordinator whose
        # answers depend on how its venue was wrapped is the shape of the defect
        # this record exists to remove, not one to leave in it.
        declarations = declarations or VenueDeclarations.of(exchange)
        self._sends_client_order_id = declarations.client_order_id_supported
        # Declared by the venue, enforced here, and nowhere earlier. `can_short`
        # defaults to true on a strategy, so refusing at assembly would turn
        # every strategy that never shorts into one this venue cannot run --
        # which is why `ohlryn/backtest/engine/assembly.py` says the account's
        # short permission is deliberately not checked there. The declaration
        # has to meet an intent that is actually a short, and this is the only
        # place that sees both.
        self._venue_can_short = declarations.short_selling_supported
        self._repository = repository
        self._event_sink = event_sink
        self._policy = policy or ExecutionPolicy()
        self._clock = clock or SystemClock()
        self._instrument_symbols = instrument_symbols or InstrumentSymbols.passthrough()
        self._orders: dict[str, _ManagedOrder] = {}
        self._client_id_by_order_id: dict[str, str] = {}
        self._pair_locks: dict[str, asyncio.Lock] = {}
        self._checkpoint_lock = asyncio.Lock()
        self._unmatched_updates: list[BufferedExchangeUpdate] = []
        self._pending_events: list[ExecutionEvent] = []
        # When a delivery last failed, the moment it is tried again. Fixed at
        # the failure: asked relative to every caller's clock it would move
        # with every ask and never arrive.
        self._outbox_retry_at: datetime | None = None
        self._revision = 0
        self._position_event_sequence = 0
        self._emitted_position_evidence: dict[str, tuple[object, ...]] = {}
        # When the account last agreed with the ledger, per instrument, while
        # it still does. A disagreement drops the entry. See `_never_placed`.
        self._position_matched_at: dict[str, datetime] = {}
        # How often a resting order is asked about. ``None`` is the policy's
        # ``order_timeout``: the cadence for a run whose order stream is not
        # telling it about fills.
        self._resting_poll: timedelta | None = None
        # The deadline each resting order's last routine poll set. One whose
        # deadline is still that is due for nothing but the routine; any other
        # path that moves it -- a recovery look, a cancel confirmation -- makes
        # it something else without having to say so here. In memory alone:
        # after a restart nothing is known to be routine, so nothing is held
        # back -- see `tick(hold_resting_polls=...)`.
        self._routine_deadlines: dict[str, datetime] = {}
        # What routine polls saw while the stream was healthy that the run did
        # not hold, by order; applied, and the runner takes these to say so.
        self._observed_mismatches: dict[str, ObservedOrderMismatch] = {}

    def poll_resting_every(self, interval: timedelta | None) -> None:
        """Set how often an order placed to rest is asked about.

        A resting order waits hours for a fill, and a venue that pushes its
        order updates says so the moment it happens -- so while that push is
        healthy, polling each one every few seconds buys nothing but request
        weight. It is still polled, on this slower cadence, because the push is
        what the run acts on and the poll is what catches the update it missed.

        ``None`` returns to the policy's ``order_timeout``, and so does a
        shorter interval than the one in force: every resting order is due by
        the new cadence at the latest, rather than waiting out the long one the
        stream's health had allowed. A longer one takes effect as each order is
        next polled.
        """

        if interval is not None and interval <= timedelta(0):
            raise ValueError("resting poll interval must be positive")
        previous = self._resting_poll or self._policy.order_timeout
        self._resting_poll = interval
        current = interval or self._policy.order_timeout
        if current >= previous:
            return
        latest = require_utc_datetime(self._clock.now(), "execution clock now") + current
        for order in self._orders.values():
            if order.intent.rests and not order.status.is_terminal and order.deadline > latest:
                order.deadline = latest

    def knows(self, update: ExchangeOrder) -> bool:
        """Whether this venue update is about an order this coordinator placed.

        What is left is somebody else's: another process, a manual order on the
        same account. A pushed update for one is the earliest sign the account
        changed under the run, so a caller can look at the account then rather
        than on its next scheduled audit.
        """

        return self._find_order(update) is not None

    def get_order(self, client_order_id: str) -> ExecutionOrderSnapshot | None:
        """Return an immutable read model without exposing lifecycle storage."""

        order = self._orders.get(client_order_id)
        return order.snapshot() if order is not None else None

    def has_pending_fill_projection(self, client_order_id: str) -> bool:
        """Whether this order still has a fill in the durable delivery outbox."""

        return any(
            event.kind is ExecutionEventKind.FILL_APPLIED
            and event.client_order_id == client_order_id
            for event in self._pending_events
        )

    def may_never_have_been_placed(self, client_order_id: str) -> bool:
        """Whether a "no such order" for this one may only mean the venue never took it.

        The shape `_never_placed` closes after a steady denial and an account
        that agrees: a market order nothing ever acknowledged or filled, on a
        venue asked by the label this run sent with it. A caller that would
        otherwise treat one denial as fatal leaves such an order open for the
        tick loop to settle instead of refusing to run -- refusing would also
        stop the very loop that settles it. Any other shape keeps its existing
        handling: an order with a venue id or a fill certainly existed, and a
        resting or conditional one can be missed by a lookup.
        """

        order = self._orders.get(client_order_id)
        return order is not None and self._unacknowledged(order)

    def orders(self, symbol: str | None = None) -> tuple[ExecutionOrderSnapshot, ...]:
        return tuple(
            order.snapshot()
            for order in self._orders.values()
            if symbol is None
            or self._instrument_symbols.correlation_key(order.intent.symbol)
            == self._instrument_symbols.correlation_key(symbol)
        )

    def pending_orders(
        self,
        symbol: str | None = None,
        *,
        strategy_id: str | None = None,
        include_protective: bool = False,
    ) -> tuple[ExecutionOrderSnapshot, ...]:
        return tuple(
            order.snapshot()
            for order in self._orders.values()
            if not order.status.is_terminal
            and (
                symbol is None
                or self._instrument_symbols.correlation_key(order.intent.symbol)
                == self._instrument_symbols.correlation_key(symbol)
            )
            and (strategy_id is None or order.intent.strategy_id == strategy_id)
            and (include_protective or order.intent.role is ExecutionOrderRole.PRIMARY)
        )

    def pending_pairs(
        self,
        symbols: set[str] | frozenset[str] | None = None,
        *,
        include_protective: bool = False,
    ) -> frozenset[str]:
        symbol_keys = (
            None
            if symbols is None
            else {self._instrument_symbols.correlation_key(symbol) for symbol in symbols}
        )
        return frozenset(
            order.symbol
            for order in self.pending_orders(include_protective=include_protective)
            if symbol_keys is None
            or self._instrument_symbols.correlation_key(order.symbol) in symbol_keys
        )

    def has_pending_order(
        self,
        symbol: str,
        *,
        strategy_id: str | None = None,
        include_protective: bool = False,
    ) -> bool:
        return bool(
            self.pending_orders(
                symbol,
                strategy_id=strategy_id,
                include_protective=include_protective,
            )
        )

    async def submit(self, intent: OrderIntent) -> ExecutionOrderSnapshot:
        """Register intent before transport use, then apply the venue acknowledgement."""

        if not isinstance(intent, OrderIntent):
            raise TypeError("live execution submit requires OrderIntent")
        lock = self._pair_locks.setdefault(
            self._instrument_symbols.correlation_key(intent.symbol), asyncio.Lock()
        )
        async with lock:
            if intent.client_order_id in self._orders:
                raise DuplicateOrderError(
                    f"client order id is already managed: {intent.client_order_id}"
                )
            # Selling is not shorting. What makes an intent a short is that it
            # *opens* exposure by selling -- the driver says which, and says it
            # rather than leaving it to be inferred (`driver.py` builds an entry
            # with `StrategyRisk.INCREASE` and an exit with `DECREASE`). Reading
            # `side is SELL` alone would refuse every exit from a long position,
            # which is most of what a cash account does.
            #
            # Refused before the order is registered, so nothing is recorded as
            # submitting that was never sent, and the caller is told rather than
            # left to find an empty response.
            if (
                not self._venue_can_short
                and intent.side is OrderSide.SELL
                and intent.logical_risk is StrategyRisk.INCREASE
            ):
                raise ShortSellingUnsupported(
                    f"{type(self._exchange).__name__} holds no short position, and this intent "
                    f"opens one by selling {intent.symbol}"
                )
            now = require_utc_datetime(self._clock.now(), "execution clock now")
            order = _ManagedOrder(
                intent=intent,
                order_id=None,
                status=ExecutionStatus.SUBMITTING,
                cumulative_filled_quantity=0.0,
                cumulative_filled_quote=0.0,
                average_fill_price=0.0,
                created_at=now,
                updated_at=now,
                deadline=now + (intent.timeout or self._policy.order_timeout),
            )
            self._orders[intent.client_order_id] = order
            self._append_event(order, ExecutionEventKind.SUBMISSION_REGISTERED)
            await self._save_and_flush()

            try:
                with trace_span(TraceStage.ORDER_CONNECTOR) as trace:
                    if trace_active():
                        trace["ohlryn.order.key"] = trace_key("order", intent.client_order_id)
                        trace["ohlryn.order.role"] = intent.role.value
                    acknowledgement = await self._exchange.create_order(
                        symbol=intent.symbol,
                        side=intent.side.value,
                        order_type=intent.order_type.value,
                        amount=intent.amount,
                        # Omitted for a venue that would not store it. Sending one
                        # anyway would hand back an identity from this call that no
                        # later read carries, which is worse than not sending it.
                        client_order_id=(
                            intent.client_order_id if self._sends_client_order_id else None
                        ),
                        price=intent.price,
                        params=(
                            None
                            if intent.time_in_force is None
                            else {"timeInForce": intent.time_in_force}
                        ),
                        reduce_only=intent.reduce_only,
                    )
            except (
                DefinitiveOrderRejection,
                InvalidClientOrderIdentity,
                # Refused by the connector before anything went out: as final
                # as the venue's refusal, and left `SUBMITTING` it would be
                # asked about for ever while every later decision on the same
                # position waits behind it. A venue that cannot do what was
                # asked refuses before sending for the same reason.
                OrderNotSent,
                UnsupportedOperation,
            ) as exc:
                with trace_span(TraceStage.ORDER_ADMISSION) as trace:
                    if trace_active():
                        trace["ohlryn.order.key"] = trace_key("order", intent.client_order_id)
                        trace["ohlryn.order.result"] = (
                            "not_sent"
                            if isinstance(
                                exc,
                                (OrderNotSent, UnsupportedOperation, InvalidClientOrderIdentity),
                            )
                            else "rejected"
                        )
                rejected_at = require_utc_datetime(self._clock.now(), "execution clock now")
                order.status = ExecutionStatus.REJECTED
                order.updated_at = max(order.updated_at, rejected_at)
                self._append_event(order, ExecutionEventKind.SUBMISSION_REJECTED)
                await self._save_and_flush()
                raise
            except AmbiguousOrderSubmission:
                ambiguous_at = require_utc_datetime(self._clock.now(), "execution clock now")
                order.updated_at = max(order.updated_at, ambiguous_at)
                self._append_event(
                    order,
                    ExecutionEventKind.RECOVERY_REQUIRED,
                    severity=ExecutionEventSeverity.WARNING,
                )
                await self._save_and_flush()
                raise
            if trace_active():
                with trace_span(TraceStage.ORDER_ACKNOWLEDGEMENT) as trace:
                    trace["ohlryn.order.key"] = trace_key("order", intent.client_order_id)
                    trace["ohlryn.order.venue_status"] = acknowledgement.status.value
                    trace["ohlryn.order.has_venue_id"] = int(bool(acknowledgement.order_id))
            self._apply_exchange_update(
                order,
                self._canonical_order(acknowledgement),
                independent_observation=False,
                source="submit",
            )
            self._replay_unmatched_updates(order)
            await self._save_and_flush()
            return order.snapshot()

    async def on_exchange_update(
        self, update: ExchangeOrder, *, source: str = "observed"
    ) -> ExecutionOrderSnapshot | None:
        """Apply one REST or WebSocket observation through the cumulative watermark.

        ``source`` only labels the log line a fill leaves (``stream`` for a
        venue push, ``observed`` for a lookup the caller made). It changes
        nothing about how the update is applied.
        """

        if not isinstance(update, ExchangeOrder):
            raise TypeError("live execution update requires ExchangeOrder")
        update = self._canonical_order(update)
        order = self._find_order(update)
        if order is None:
            # Any status, not only the two fill ones. For a venue that carries
            # the chosen label this gate barely mattered: an order is registered
            # under its label *before* the venue is called, so a mid-flight
            # update matched by label and never reached here. A venue that
            # stores no label has neither a label nor an `order_id` yet, so an
            # acknowledgement that loses a race to its own terminal update --
            # `CANCELED`, `REJECTED`, `EXPIRED` -- used to be dropped here and
            # the order went on being counted as live exposure.
            #
            # Widening cannot mis-attribute: `_replay_unmatched_updates` matches
            # strictly on `order_id`, and the symbol comparison below is only a
            # gate on whether to hold the update at all.
            #
            # Only widened for a venue that carries no label. On one that does,
            # an unmatched update is somebody else's order -- another strategy,
            # another process, a manual order on the same instrument -- and
            # holding all of it would mean a durable checkpoint write per piece
            # of foreign chatter. There the narrow gate is right for the reason
            # above: this coordinator's own orders match by label.
            if (
                update.order_id
                and (
                    not self._sends_client_order_id
                    or update.status in {OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED}
                )
                and any(
                    not pending.status.is_terminal
                    and self._instrument_symbols.correlation_key(pending.intent.symbol)
                    == self._instrument_symbols.correlation_key(update.symbol)
                    for pending in self._orders.values()
                )
            ):
                now = require_utc_datetime(self._clock.now(), "execution clock now")
                self._expire_unmatched_updates(now)
                self._unmatched_updates.append(BufferedExchangeUpdate(now, update))
                await self._save_and_flush()
            if source == "stream" and float(update.exec_qty) > 0:
                logger.info(
                    "pushed fill matches no managed order: source=%s venue_order_id=%s "
                    "symbol=%s buffered=%s",
                    source,
                    update.order_id,
                    update.symbol,
                    any(held.update is update for held in self._unmatched_updates),
                )
            return None
        lock = self._pair_locks.setdefault(
            self._instrument_symbols.correlation_key(order.intent.symbol), asyncio.Lock()
        )
        async with lock:
            order = self._find_order(update)
            if order is None:
                return None
            self._apply_exchange_update(order, update, source=source)
            self._replay_unmatched_updates(order)
            await self._save_and_flush()
            return order.snapshot()

    async def cancel(self, client_order_id: str) -> ExecutionOrderSnapshot:
        """Request cancellation without treating its transport ACK as terminal."""

        order = self._orders.get(client_order_id)
        if order is None:
            raise UnknownOrderError(f"managed order not found: {client_order_id}")
        lock = self._pair_locks.setdefault(
            self._instrument_symbols.correlation_key(order.intent.symbol), asyncio.Lock()
        )
        async with lock:
            order = self._orders.get(client_order_id)
            if order is None:
                raise UnknownOrderError(f"managed order not found: {client_order_id}")
            if order.status.is_terminal or order.status is ExecutionStatus.CANCEL_PENDING:
                # The first request is checkpointed and the due tick confirms
                # its result. Repeating it here would keep moving that check
                # into the future while sending another DELETE every tick.
                return order.snapshot()
            now = require_utc_datetime(self._clock.now(), "execution clock now")
            await self._request_cancel_unlocked(order, now)
            return order.snapshot()

    def next_due_at(self, now: datetime) -> datetime | None:
        """When `tick` next has something to do, or ``None`` when nothing is owed.

        The earliest of: an open order's deadline -- a cancellation, a resting
        poll, a confirmation still owed -- an undelivered outbox event's retry,
        a buffered update's expiry, and a terminal order's retirement. A run
        with no periodic tick sets a timer for this moment after every change
        it makes or hears about, so an order is asked about exactly when it is
        due and never because a clock went round.
        """

        current = require_utc_datetime(now, "live execution now")
        due: list[datetime] = []
        if self._pending_events:
            retry = self._outbox_retry_at
            due.append(current + OUTBOX_RETRY if retry is None else retry)
        for order in self._orders.values():
            if order.status.is_terminal:
                if not self.has_pending_fill_projection(order.intent.client_order_id):
                    due.append(order.updated_at + self._policy.retired_order_ttl)
            elif self._can_ask_the_venue_about(order):
                due.append(order.deadline)
        if self._unmatched_updates:
            due.append(
                min(buffered.received_at for buffered in self._unmatched_updates)
                + self._policy.unmatched_update_ttl
            )
        return min(due, default=None)

    async def tick(
        self,
        now: datetime,
        *,
        hold_resting_polls: bool = False,
        announce_resting_polls: bool = False,
    ) -> tuple[ExecutionOrderSnapshot, ...]:
        """Retry pending fill delivery, then reconcile due orders.

        The returned snapshots name orders whose local fill projection completed
        or whose venue reconciliation changed during this tick. Application
        admission can therefore resume symbol-scoped deferred work without a
        second exchange observation.

        ``hold_resting_polls`` leaves out, for this tick only, a resting order
        that is due for nothing but its routine poll -- one the venue already
        acknowledged, still simply open, last seen on that poll. Its deadline
        is left where it is, so the next tick asks. A submission or a cancel
        still owed its confirmation is never held.

        ``announce_resting_polls`` has that routine poll say what it found:
        while the venue's order stream is healthy it is what the run acts on,
        so a difference the poll finds between what the venue reports and what
        the run holds is an update the stream did not push. It is applied, as
        every observation is -- left alone it would stay wrong until the next
        reconnection or restart -- and recorded (`take_observed_mismatches`)
        for the runner to announce, so it is never corrected quietly.
        """

        current = require_utc_datetime(now, "live execution tick now")
        pending_fill_client_ids = tuple(
            dict.fromkeys(
                event.client_order_id
                for event in self._pending_events
                if event.kind is ExecutionEventKind.FILL_APPLIED
                and event.client_order_id is not None
            )
        )
        unmatched_count = len(self._unmatched_updates)
        self._expire_unmatched_updates(current)
        retired_count = self._expire_retired_orders(current)
        if (
            len(self._unmatched_updates) != unmatched_count
            or retired_count
            or pending_fill_client_ids
        ):
            await self._save_and_flush()
        changed: dict[str, ExecutionOrderSnapshot] = {
            client_order_id: order.snapshot()
            for client_order_id in pending_fill_client_ids
            if not self.has_pending_fill_projection(client_order_id)
            and (order := self._orders.get(client_order_id)) is not None
        }
        due_client_ids = [
            order.intent.client_order_id
            for order in self._orders.values()
            if not order.status.is_terminal
            and order.deadline <= current
            and self._can_ask_the_venue_about(order)
            and not (
                hold_resting_polls
                and self._routine_deadlines.get(order.intent.client_order_id) == order.deadline
                and self._listable(order)
            )
        ]
        for group in self._resting_groups(due_client_ids):
            # Every order confirmed here moves its deadline on, so the loop
            # below passes over it and asks only about the rest.
            await self._confirm_listed_resting(group, current, changed)
        for client_order_id in due_client_ids:
            order = self._orders.get(client_order_id)
            if order is None:
                continue
            lock = self._pair_locks.setdefault(
                self._instrument_symbols.correlation_key(order.intent.symbol), asyncio.Lock()
            )
            async with lock:
                order = self._orders.get(client_order_id)
                if order is None or order.status.is_terminal or order.deadline > current:
                    continue
                routine = self._routine_deadlines.get(
                    client_order_id
                ) == order.deadline and self._listable(order)
                try:
                    observation = await self._exchange.get_order(
                        symbol=order.intent.symbol,
                        order_id=order.order_id,
                        client_order_id=order.intent.client_order_id,
                    )
                except InvalidClientOrderIdentity:
                    # A restored local identity can be invalid even while
                    # unrelated managed orders remain safe to observe. Keep
                    # this order recoverable and continue this tick; transport
                    # failures deliberately remain visible to the caller.
                    order.deadline = current + self._policy.cancel_confirmation_interval
                    order.updated_at = max(order.updated_at, current)
                    self._append_event(
                        order,
                        ExecutionEventKind.RECOVERY_REQUIRED,
                        severity=ExecutionEventSeverity.WARNING,
                    )
                    await self._save_and_flush()
                    changed[client_order_id] = order.snapshot()
                    continue
                if announce_resting_polls and routine:
                    self._note_resting_difference(order, observation)
                if observation is None:
                    order.denied_since = order.denied_since or current
                    if self._never_placed(order, current):
                        order.status = ExecutionStatus.REJECTED
                        order.updated_at = max(order.updated_at, current)
                        self._append_event(
                            order,
                            ExecutionEventKind.SUBMISSION_REJECTED,
                            severity=ExecutionEventSeverity.WARNING,
                        )
                        await self._save_and_flush()
                        changed[client_order_id] = order.snapshot()
                        continue
                    order.deadline = current + self._policy.cancel_confirmation_interval
                    order.updated_at = max(order.updated_at, current)
                    self._append_event(
                        order,
                        ExecutionEventKind.RECOVERY_REQUIRED,
                        severity=ExecutionEventSeverity.WARNING,
                    )
                    await self._save_and_flush()
                    changed[client_order_id] = order.snapshot()
                    continue

                self._apply_exchange_update(
                    order, self._canonical_order(observation), source="poll"
                )
                self._replay_unmatched_updates(order)
                await self._save_and_flush()
                if order.status.is_terminal:
                    changed[client_order_id] = order.snapshot()
                    continue
                if order.status is ExecutionStatus.CANCEL_PENDING:
                    # A resting order may still be open after its cancel ACK
                    # or a failed transport. The coordinator, not the driver,
                    # retries only after this due observation confirms that.
                    await self._request_cancel_unlocked(order, current)
                    changed[client_order_id] = order.snapshot()
                    continue
                if order.intent.rests:
                    # This one was placed to sit there. Expiring it would
                    # withdraw the thing it was placed to do, on a schedule
                    # measured in seconds while what it waits for is measured
                    # in hours. It is still polled -- that is how its fill is
                    # seen -- so the deadline moves rather than being ignored.
                    #
                    # The run's cadence, never the order's own timeout: recovery
                    # rebuilds that as deadline minus creation, and a resting
                    # order's deadline moves on with every poll -- so after a
                    # restart it is the order's age, and hours on the book would
                    # become hours between polls.
                    order.deadline = self._next_resting_poll(order, current)
                    self._routine_deadlines[client_order_id] = order.deadline
                    order.updated_at = max(order.updated_at, current)
                    await self._save_and_flush()
                    changed[client_order_id] = order.snapshot()
                    continue
                await self._request_cancel_unlocked(order, current)
                changed[client_order_id] = order.snapshot()
        return tuple(changed.values())

    def _note_resting_difference(
        self, order: _ManagedOrder, observation: ExchangeOrder | None
    ) -> None:
        """Record what a routine poll found that the stream had not pushed, before it is applied.

        An order seen exactly as this run last knew it is nothing to say.
        Anything else -- a fill the stream has not pushed, a status that
        moved, nothing listed under the order at all -- is what the runner
        announces: the poll goes on to apply it, so the ledger is right again
        now rather than at the next reconnection, and the operator hears that
        the stream missed something.
        """

        client_order_id = order.intent.client_order_id
        seen = None if observation is None else self._canonical_order(observation)
        if seen is not None and self._listed_as_known(order, seen):
            return
        mismatch = ObservedOrderMismatch(
            client_order_id=client_order_id,
            symbol=order.intent.symbol,
            known_status=order.status,
            known_filled=order.cumulative_filled_quantity,
            seen_status=None if seen is None else _execution_status(seen.status),
            seen_filled=None if seen is None else float(seen.exec_qty),
        )
        self._observed_mismatches[client_order_id] = mismatch
        logger.warning(
            "routine poll: the venue reports order %s on %s as %s (filled %g) while this run "
            "held it as %s (filled %g); the order stream is healthy, so this is an update it "
            "did not push -- applied now, and said",
            client_order_id,
            order.intent.symbol,
            "nothing" if mismatch.seen_status is None else mismatch.seen_status.value,
            mismatch.seen_filled or 0.0,
            mismatch.known_status.value,
            mismatch.known_filled,
        )

    def take_observed_mismatches(self) -> tuple[ObservedOrderMismatch, ...]:
        """What routine polls found that the run had not held, once each; the runner says it."""

        taken = tuple(self._observed_mismatches.values())
        self._observed_mismatches.clear()
        return taken

    @traced(TraceStage.ORDER_RECOVERY)
    async def recover(
        self,
        exchange_snapshot: list[ExchangeOrder] | tuple[ExchangeOrder, ...],
    ) -> tuple[ExecutionOrderSnapshot, ...]:
        """Restore one checkpoint and reconcile only explicitly observed orders.

        Absence from an open-order snapshot is not terminal evidence.  A known
        order remains owned until an exchange observation names a terminal
        status, so restart cannot silently turn uncertainty into cancellation.
        """

        if self._orders:
            raise LiveExecutionError("live execution recovery requires an empty coordinator")
        checkpoint = await self._repository.load_checkpoint()
        if checkpoint is None:
            return ()
        if not isinstance(checkpoint, ExecutionCheckpoint):
            raise LiveExecutionError("live execution recovery requires an ExecutionCheckpoint")

        self._revision = checkpoint.revision
        self._position_event_sequence = checkpoint.position_event_sequence
        self._pending_events = list(checkpoint.pending_events)
        self._unmatched_updates = [
            replace(buffered, update=self._canonical_order(buffered.update))
            for buffered in checkpoint.unmatched_updates
        ]
        for snapshot in checkpoint.orders:
            timeout = snapshot.deadline - snapshot.created_at
            intent = OrderIntent(
                client_order_id=snapshot.client_order_id,
                symbol=self._instrument_symbols.canonical(snapshot.symbol),
                side=snapshot.side,
                order_type=snapshot.order_type,
                amount=snapshot.amount,
                price=snapshot.price,
                reduce_only=snapshot.reduce_only,
                role=snapshot.role,
                rests=snapshot.rests,
                strategy_id=snapshot.strategy_id,
                logical_risk=snapshot.logical_risk,
                tag=snapshot.tag,
                sizing_leverage=snapshot.sizing_leverage,
                time_in_force=snapshot.time_in_force,
                reference_price=snapshot.reference_price,
                entry_capital=snapshot.entry_capital,
                timeout=timeout if timeout > timedelta(0) else self._policy.order_timeout,
            )
            recovered_order = _ManagedOrder(
                intent=intent,
                order_id=snapshot.order_id,
                status=snapshot.status,
                cumulative_filled_quantity=snapshot.cumulative_filled_quantity,
                cumulative_filled_quote=snapshot.cumulative_filled_quote,
                average_fill_price=snapshot.average_fill_price,
                created_at=snapshot.created_at,
                updated_at=snapshot.updated_at,
                deadline=snapshot.deadline,
                cancel_requested_at=snapshot.cancel_requested_at,
                last_fill_at=snapshot.last_fill_at,
                event_sequence=snapshot.event_sequence,
                # A checkpoint records what the previous process saw. It does
                # not confirm that a conditional order still rests now.
                last_venue_observed_at=None,
                conditional_triggered=snapshot.conditional_triggered,
            )
            self._orders[intent.client_order_id] = recovered_order
            self._pair_locks.setdefault(
                self._instrument_symbols.correlation_key(intent.symbol), asyncio.Lock()
            )
            if recovered_order.order_id:
                self._client_id_by_order_id[recovered_order.order_id] = intent.client_order_id
            elif (
                recovered_order.status is ExecutionStatus.SUBMITTING
                and not self._sends_client_order_id
            ):
                # This order was written to the checkpoint and the process
                # stopped before the venue answered. On a venue that carries the
                # chosen label the snapshot below still finds it -- the label is
                # on the order. On one that does not, there is nothing to match
                # it by: no label was sent and no venue id came back, so the
                # snapshot cannot be attributed and this coordinator can neither
                # observe nor cancel it.
                #
                # No exception was raised, so no `AmbiguousOrderSubmission`
                # recovery was opened for it. Open one here. A live order that
                # nobody owns has to be loud.
                self._append_event(
                    recovered_order,
                    ExecutionEventKind.RECOVERY_REQUIRED,
                    severity=ExecutionEventSeverity.WARNING,
                )

        if self._pending_events:
            await self._save_and_flush()

        for observation in exchange_snapshot:
            observation = self._canonical_order(observation)
            matched_order = self._find_order(observation)
            if matched_order is None:
                continue
            lock = self._pair_locks[
                self._instrument_symbols.correlation_key(matched_order.intent.symbol)
            ]
            async with lock:
                matched_order = self._find_order(observation)
                if matched_order is None:
                    continue
                self._apply_exchange_update(matched_order, observation, source="recover")
                self._replay_unmatched_updates(matched_order)
                await self._save_and_flush()
        return self.orders()

    async def adopt_prepared(
        self,
        intent: OrderIntent,
        observation: ExchangeOrder,
    ) -> ExecutionOrderSnapshot:
        """Restore a durable intent missing from the coordinator checkpoint.

        The caller must first find this exact client ID at the venue. This
        path checkpoints the observed order and projects its cumulative fill;
        it never sends an order or treats a failed lookup as proof of absence.
        """

        observed = self._canonical_order(observation)
        if (
            not observed.order_id
            or observed.client_order_id != intent.client_order_id
            or observed.symbol != self._instrument_symbols.canonical(intent.symbol)
            or observed.side is not intent.side
            or observed.type is not intent.order_type
            or not _positive_finite(observed.orig_qty)
            or not math.isfinite(observed.exec_qty)
            or observed.exec_qty < 0
            or not math.isfinite(observed.exec_quote)
            or observed.exec_quote < 0
            or not math.isfinite(observed.avg_price)
            or observed.avg_price < 0
            or (
                observed.orig_qty > intent.amount
                and not math.isclose(observed.orig_qty, intent.amount, rel_tol=1e-9, abs_tol=1e-12)
            )
            or observed.exec_qty > observed.orig_qty
            or (
                intent.price is not None
                and not math.isclose(observed.price, intent.price, rel_tol=1e-9, abs_tol=1e-12)
            )
            or (
                intent.time_in_force is not None
                and observed.time_in_force is not intent.time_in_force
            )
        ):
            raise ValueError("prepared order intent disagrees with the venue observation")
        key = self._instrument_symbols.correlation_key(intent.symbol)
        lock = self._pair_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if intent.client_order_id in self._orders or (
                observed.order_id and observed.order_id in self._client_id_by_order_id
            ):
                raise DuplicateOrderError("prepared order is already managed")
            now = require_utc_datetime(self._clock.now(), "prepared order recovery now")
            order = _ManagedOrder(
                intent=replace(intent, amount=observed.orig_qty),
                order_id=None,
                status=ExecutionStatus.SUBMITTING,
                cumulative_filled_quantity=0.0,
                cumulative_filled_quote=0.0,
                average_fill_price=0.0,
                created_at=now,
                updated_at=now,
                deadline=now + (intent.timeout or self._policy.order_timeout),
            )
            self._orders[intent.client_order_id] = order
            self._apply_exchange_update(order, observed, source="adopt")
            self._replay_unmatched_updates(order)
            await self._save_and_flush()
            return order.snapshot()

    @traced(TraceStage.POSITION_RECONCILIATION)
    async def reconcile_position(
        self,
        expected: PositionExpectation | None,
        observed: ExchangePosition | None,
        *,
        now: datetime,
        minimum_quantity: float | None = None,
        symbol: str | None = None,
    ) -> PositionReconciliation:
        """Classify a position snapshot without mutating a consumer's trade book.

        ``symbol`` names the instrument when neither side does: a ledger and an
        account both flat agree, and that agreement is evidence too -- it is
        what lets an entry the venue never took be closed (`_never_placed`).
        """

        current = require_utc_datetime(now, "position reconciliation now")
        if expected is not None and not isinstance(expected, PositionExpectation):
            raise TypeError("position reconciliation expected must be PositionExpectation")
        if observed is not None and not isinstance(observed, ExchangePosition):
            raise TypeError("position reconciliation observed must be ExchangePosition")
        if minimum_quantity is not None and not _positive_finite(minimum_quantity):
            raise ValueError("position reconciliation minimum_quantity must be positive and finite")
        symbol = (
            expected.symbol
            if expected is not None
            else observed.symbol
            if observed is not None
            else symbol or ""
        )
        lock = self._pair_locks.setdefault(
            self._instrument_symbols.correlation_key(symbol), asyncio.Lock()
        )
        async with lock:
            if (
                observed is not None
                and minimum_quantity is not None
                and observed.position_amount < minimum_quantity
            ):
                observed = None
            if expected is None:
                kind = (
                    PositionReconciliationKind.MATCHED
                    if observed is None
                    else PositionReconciliationKind.DISCOVERED
                )
            elif observed is None:
                latest_fill = max(
                    (
                        order.last_fill_at
                        for order in self._orders.values()
                        if self._instrument_symbols.correlation_key(order.intent.symbol)
                        == self._instrument_symbols.correlation_key(expected.symbol)
                        and order.last_fill_at is not None
                    ),
                    default=None,
                )
                kind = (
                    PositionReconciliationKind.DEFERRED_RECENT_FILL
                    if latest_fill is not None
                    and current - latest_fill <= self._policy.missing_position_grace
                    else PositionReconciliationKind.MISSING
                )
            elif expected.direction is not observed.direction:
                kind = PositionReconciliationKind.SIDE_CHANGED
            elif not math.isclose(
                expected.quantity,
                observed.position_amount,
                rel_tol=1e-9,
                abs_tol=1e-12,
            ):
                kind = PositionReconciliationKind.QUANTITY_CHANGED
            else:
                kind = PositionReconciliationKind.MATCHED

            result = PositionReconciliation(kind, expected, observed)
            trace = trace_current(TraceStage.POSITION_RECONCILIATION)
            if trace is not None:
                trace["ohlryn.instrument.key"] = trace_key("instrument", symbol)
                trace["ohlryn.position.result"] = kind.value
            evidence = (
                kind,
                None if expected is None else expected.direction,
                None if expected is None else expected.quantity,
                None if observed is None else observed.direction,
                None if observed is None else observed.position_amount,
            )
            key = self._instrument_symbols.correlation_key(symbol)
            changed = self._emitted_position_evidence.get(key) != evidence
            if kind is PositionReconciliationKind.MATCHED:
                self._emitted_position_evidence.pop(key, None)
                self._position_matched_at[key] = current
            else:
                self._position_matched_at.pop(key, None)
            if kind is not PositionReconciliationKind.MATCHED and changed:
                self._emitted_position_evidence[key] = evidence
                self._append_position_event(result, symbol, current)
                await self._save_and_flush()
            return result

    def _next_resting_poll(self, order: _ManagedOrder, now: datetime) -> datetime:
        """When a resting order that was just observed is next asked about.

        On the run's own cadence the order is due a little early, by a share of
        that cadence fixed per order. Never later: the cadence is what bounds
        how long a fill the stream missed goes unseen. The fast fallback is
        left exact -- it is a couple of ticks, too short to spread.
        """

        if self._resting_poll is None:
            return now + self._policy.order_timeout
        share = zlib.crc32(order.intent.client_order_id.encode()) / 2**32
        return now + self._resting_poll * (1 - RESTING_POLL_SPREAD * share)

    def _listable(self, order: _ManagedOrder) -> bool:
        """Whether an open-order listing can stand in for asking about this one.

        A resting order the venue acknowledged and that is still simply open.
        One still being submitted, or one whose cancel is awaiting
        confirmation, is asked about on its own, as before.
        """

        return (
            order.intent.rests
            and order.order_id is not None
            and order.status in {ExecutionStatus.PENDING, ExecutionStatus.PARTIALLY_FILLED}
        )

    def _resting_groups(self, due_client_ids: list[str]) -> list[list[str]]:
        """Due resting orders that share an instrument, where there is more than one.

        One due order is asked about on its own: a listing costs Binance two
        requests where a lookup costs one.
        """

        groups: dict[str, list[str]] = {}
        for client_order_id in due_client_ids:
            order = self._orders[client_order_id]
            if self._listable(order):
                key = self._instrument_symbols.correlation_key(order.intent.symbol)
                groups.setdefault(key, []).append(client_order_id)
        return [group for group in groups.values() if len(group) > 1]

    async def _confirm_listed_resting(
        self,
        client_order_ids: list[str],
        now: datetime,
        changed: dict[str, ExecutionOrderSnapshot],
    ) -> None:
        """Ask once for an instrument's open orders, and let it answer for these.

        Each resting order otherwise costs a lookup (two on Bybit), and resting
        orders tend to come due together, so a grid's polls landed on one tick.
        A listing confirms only what it shows: an order there exactly as this
        coordinator last knew it is still resting, and is due again on the
        run's cadence. Anything else -- missing from the listing, shown with a
        fill this coordinator has not applied, triggered, or matched twice --
        is left due for its own lookup, because the listing carries neither a
        terminal status nor the fill detail a lookup fetches, and because a
        missing order is not a finished one. A listing that fails or that the
        venue does not offer leaves every one of them to its lookup.
        """

        symbol = self._orders[client_order_ids[0]].intent.symbol
        lock = self._pair_locks.setdefault(
            self._instrument_symbols.correlation_key(symbol), asyncio.Lock()
        )
        async with lock:
            try:
                listed = await self._exchange.get_open_orders_strict(symbol)
            except ExchangeRateLimited:
                # A lookup in its place would be refused too, and spend more.
                raise
            except UnsupportedOperation:
                return
            except Exception as exc:
                logger.warning(
                    "open-order listing for %s failed; looking up %d resting orders one by one: %s",
                    symbol,
                    len(client_order_ids),
                    exc,
                )
                return
            rows = self._listed_rows(listed)
            confirmed = False
            for client_order_id in client_order_ids:
                order = self._orders.get(client_order_id)
                if order is None or order.deadline > now or not self._listable(order):
                    continue
                row = rows.get(client_order_id)
                if row is None or not self._listed_as_known(order, row):
                    continue
                observed_at = require_utc_datetime(self._clock.now(), "execution clock now")
                order.last_venue_observed_at = max(
                    order.last_venue_observed_at or observed_at, observed_at
                )
                self._replay_unmatched_updates(order)
                if not order.status.is_terminal:
                    order.deadline = self._next_resting_poll(order, now)
                    self._routine_deadlines[client_order_id] = order.deadline
                    order.updated_at = max(order.updated_at, now)
                changed[client_order_id] = order.snapshot()
                confirmed = True
            if confirmed:
                await self._save_and_flush()

    def listed_as_known(self, listed: Iterable[ExchangeOrder]) -> frozenset[str]:
        """The managed orders a complete open-order listing shows exactly as known.

        The test the resting poll applies (`_confirm_listed_resting`), offered to
        a caller holding a listing of its own: startup recovery reads the whole
        book once, and an order on it as this coordinator last knew it needs no
        lookup of its own. Ask before applying the listing -- once its rows are
        applied, a fill one of them shows would look known too.

        A conditional order already triggered is left to its lookup. A venue may
        keep listing it while the order it became fills, and only the lookup
        follows it there; at startup there is no later poll to have caught it
        while the process was down.
        """

        return frozenset(
            client_order_id
            for client_order_id, row in self._listed_rows(listed).items()
            if row is not None
            and self._listable(order := self._orders[client_order_id])
            and not order.conditional_triggered
            and self._listed_as_known(order, row)
        )

    def _listed_rows(self, listed: Iterable[ExchangeOrder]) -> dict[str, ExchangeOrder | None]:
        """Each managed order's row in a listing, or ``None`` where it matched twice."""

        rows: dict[str, ExchangeOrder | None] = {}
        for listed_row in listed:
            canonical = self._canonical_order(listed_row)
            owner = self._find_order(canonical)
            if owner is not None:
                client_order_id = owner.intent.client_order_id
                rows[client_order_id] = None if client_order_id in rows else canonical
        return rows

    @staticmethod
    def _listed_as_known(order: _ManagedOrder, row: ExchangeOrder) -> bool:
        """Whether a listed order is open exactly as the coordinator last knew it."""

        return (
            _execution_status(row.status)
            in {ExecutionStatus.PENDING, ExecutionStatus.PARTIALLY_FILLED}
            and (not row.order_id or str(row.order_id) == order.order_id)
            and math.isclose(
                float(row.exec_qty),
                order.cumulative_filled_quantity,
                rel_tol=1e-9,
                abs_tol=1e-12,
            )
            and (order.conditional_triggered or not row.conditional_triggered)
        )

    async def _request_cancel_unlocked(self, order: _ManagedOrder, now: datetime) -> None:
        if order.status is not ExecutionStatus.CANCEL_PENDING:
            order.status = ExecutionStatus.CANCEL_PENDING
            order.cancel_requested_at = now
            self._append_event(order, ExecutionEventKind.CANCEL_REQUESTED)
        order.updated_at = max(order.updated_at, now)
        order.deadline = now + self._policy.cancel_confirmation_interval
        await self._save_and_flush()
        await self._cancel_at_venue(order)

    async def _cancel_at_venue(self, order: _ManagedOrder) -> None:
        """Cancel where this kind of order lives, which is not one place.

        A venue that keeps conditional orders on their own endpoint gives them
        their own identifiers, and cancelling one through the ordinary path
        finds nothing and reports success -- leaving a stop resting behind a
        position that is gone. A venue whose conditional orders are ordinary
        ones says so, and the ordinary path is taken.
        """

        if order.intent.order_type in CONDITIONAL_ORDER_TYPES and order.order_id:
            try:
                await self._exchange.cancel_algo_order(
                    symbol=order.intent.symbol, algo_id=order.order_id
                )
                return
            except UnsupportedOperation:
                pass
        await self._exchange.cancel_order(
            symbol=order.intent.symbol,
            order_id=order.order_id,
            # Omitted for the same reason the submission omits it, and it has to
            # be omitted in both places or the venue is one this coordinator can
            # open a position on and never close: a venue that stores no such id
            # refuses one here too, and this call is the way out of a resting
            # order.
            client_order_id=(order.intent.client_order_id if self._sends_client_order_id else None),
        )

    def checkpoint(self) -> ExecutionCheckpoint:
        now = require_utc_datetime(self._clock.now(), "execution clock now")
        return ExecutionCheckpoint(
            revision=self._revision,
            saved_at=now,
            orders=self.orders(),
            unmatched_updates=tuple(self._unmatched_updates),
            pending_events=tuple(self._pending_events),
            position_event_sequence=self._position_event_sequence,
        )

    def _can_ask_the_venue_about(self, order: _ManagedOrder) -> bool:
        """Whether this order can be named to the venue at all.

        Reconciliation asks the venue about an order, which needs an identifier
        the venue answers to. An order that has a venue id always has one; one
        that does not is still fine on a venue that stores the chosen label,
        because that label went out with the submission.

        Neither holds for an order checkpointed before a no-label venue
        answered: no label was sent and no venue id came back. Asking anyway
        means calling `get_order` with nothing to ask by, and a connector that
        refuses that aborts the whole tick -- every other order's reconciliation
        with it, on every symbol, on every tick, because this order can never
        leave the book.

        This does not make it terminal. `recover` is explicit that absence of
        evidence never becomes cancellation, and that holds here: the order is
        unowned, not known to be gone. It was announced as `RECOVERY_REQUIRED`
        when it was restored, and an operator resolves it against the account.
        """

        return order.order_id is not None or self._sends_client_order_id

    def _unacknowledged(self, order: _ManagedOrder) -> bool:
        """The shape of an order whose denial can be evidence; see `_never_placed`."""

        return (
            order.status is ExecutionStatus.SUBMITTING
            and order.order_id is None
            and order.cumulative_filled_quantity == 0
            and order.intent.order_type is OrderType.MARKET
            and not order.intent.rests
            and self._sends_client_order_id
        )

    def _never_placed(self, order: _ManagedOrder, now: datetime) -> bool:
        """Whether the venue's steady "no such order" proves this one never existed.

        `recover` holds that absence of evidence never becomes cancellation, and
        for most orders that has to stand: a lookup can miss an order that is
        resting, and an order with a venue id or a fill certainly existed. This
        is the one shape where a denial *is* evidence. The venue was asked by
        the label this run sent with the submission, the order is a market one
        and so cannot be sitting on a book, and nothing ever acknowledged or
        filled it. Had the venue taken it, a lookup by that label would find
        it filled or expired.

        A denial alone is still not enough, because closing an order that did
        fill is the expensive mistake: a close is not reduce-only, so a second
        close sent behind it opens the opposite position. Three things have to
        agree before it is closed:

        - **The denial is steady.** At least two answers, the first and one a
          whole grace later. A single sighting in between ends it for good: an
          order the venue has shown is no longer `SUBMITTING`. The grace covers
          a venue slow to show an order it has just taken, and counts from the
          first denial this process heard rather than from the order's age, so
          an order restored from a day-old checkpoint still gets the whole of
          it.
        - **Every book the venue keeps says so.** That is the connector's
          contract for `get_order` returning ``None``: Binance asks its
          ordinary and its conditional book by the label, Bybit its open and
          its history.
        - **The account agrees with the ledger.** The latest position
          reconciliation for this instrument matched, and was taken a whole
          grace after the first denial. A fill this coordinator never saw moved
          the account and not the ledger, so it shows up there as a mismatch;
          a market order does not fill minutes late, so a read that much later
          has seen any fill it had. Taken earlier, the read may even predate
          the denial it is meant to follow: a run reads its account before it
          ticks, and records the time it finished. With no reconciliation to go
          on -- a venue that reports no positions, a read that failed, a run
          standing down for its rate limit -- the order is not closed and the
          warning stays.

        That last one is also what covers a venue that has forgotten. Binance
        answers for an order for ninety days, and for one that expired unfilled
        only three; Bybit's history reads back seven days by default. An order
        first asked about further back than that can be denied after it
        filled, and the account is what still remembers.

        Such an order got here one of two ways. It was refused before it was
        sent, by a connector that said so in a way this class did not
        recognise -- the live incident that made this necessary. Or the
        request was lost on the way (`AmbiguousOrderSubmission`) and the venue
        never received it. Both are closed the same way, and only after the
        same grace.
        """

        return (
            self._unacknowledged(order)
            and order.denied_since is not None
            and now - order.denied_since >= self._policy.unacknowledged_order_grace
            and (
                matched_at := self._position_matched_at.get(
                    self._instrument_symbols.correlation_key(order.intent.symbol)
                )
            )
            is not None
            and matched_at >= order.denied_since + self._policy.unacknowledged_order_grace
        )

    def _find_order(self, update: ExchangeOrder) -> _ManagedOrder | None:
        if update.client_order_id and update.client_order_id in self._orders:
            return self._orders[update.client_order_id]
        client_order_id = self._client_id_by_order_id.get(str(update.order_id))
        return self._orders.get(client_order_id) if client_order_id is not None else None

    def _canonical_order(self, update: ExchangeOrder) -> ExchangeOrder:
        """Translate only the identity label; venue quantities and status stay authoritative."""

        canonical = self._instrument_symbols.canonical(update.symbol)
        return update if canonical == update.symbol else replace(update, symbol=canonical)

    def _apply_exchange_update(
        self,
        order: _ManagedOrder,
        update: ExchangeOrder,
        *,
        independent_observation: bool = True,
        source: str = "observed",
    ) -> None:
        update_time = require_utc_datetime(update.updated_at, "exchange order updated_at")
        if independent_observation:
            observed_at = require_utc_datetime(self._clock.now(), "execution clock now")
            order.last_venue_observed_at = max(
                order.last_venue_observed_at or observed_at, observed_at
            )
        order.conditional_triggered |= update.conditional_triggered
        had_order_id = order.order_id is not None
        if update.order_id:
            order.order_id = str(update.order_id)
            self._client_id_by_order_id[order.order_id] = order.intent.client_order_id
        if (
            self._policy.defer_market_partial_fills
            and update.type is OrderType.MARKET
            and update.status is OrderStatus.PARTIALLY_FILLED
        ):
            if not had_order_id and order.order_id is not None:
                self._append_event(order, ExecutionEventKind.ORDER_ACCEPTED)
            return

        previous_quantity = order.cumulative_filled_quantity
        previous_quote = order.cumulative_filled_quote
        observed_quantity = float(update.exec_qty)
        next_quantity = max(previous_quantity, observed_quantity)
        fill_delta = quantity_difference(next_quantity, previous_quantity)
        reported_quote = float(update.exec_quote)
        if reported_quote <= 0 and update.avg_price > 0:
            reported_quote = float(update.avg_price) * observed_quantity
        quote_observation_is_current = observed_quantity > previous_quantity or (
            math.isclose(observed_quantity, previous_quantity, rel_tol=1e-9, abs_tol=1e-12)
            and update_time >= order.updated_at
        )
        next_quote = (
            max(previous_quote, reported_quote) if quote_observation_is_current else previous_quote
        )
        order.cumulative_filled_quote = next_quote
        if fill_delta > 0:
            order.cumulative_filled_quantity = next_quantity
            if update.avg_price > 0:
                order.average_fill_price = float(update.avg_price)
            order.last_fill_at = max(order.last_fill_at or update_time, update_time)

        observed_status = _execution_status(update.status)
        was_terminal = order.status.is_terminal
        if not was_terminal:
            if observed_status.is_terminal:
                order.status = observed_status
            elif order.status is ExecutionStatus.CANCEL_PENDING:
                pass
            elif next_quantity > 0 or observed_status is ExecutionStatus.PARTIALLY_FILLED:
                order.status = ExecutionStatus.PARTIALLY_FILLED
            else:
                order.status = ExecutionStatus.PENDING
        order.updated_at = max(order.updated_at, update_time)

        if fill_delta > 0:
            self._append_event(
                order,
                ExecutionEventKind.FILL_APPLIED,
                fill_quantity=fill_delta,
                fill_quote=max(0.0, next_quote - previous_quote),
                occurred_at=update_time,
            )
            logger.info(
                "fill applied: source=%s order=%s venue_order_id=%s symbol=%s "
                "quantity=%s cumulative=%s",
                source,
                order.intent.client_order_id,
                order.order_id,
                order.intent.symbol,
                fill_delta,
                order.cumulative_filled_quantity,
            )
        elif source == "stream" and observed_quantity > 0:
            logger.info(
                "pushed fill added nothing: an earlier observation already applied it: "
                "order=%s venue_order_id=%s symbol=%s cumulative=%s",
                order.intent.client_order_id,
                order.order_id,
                order.intent.symbol,
                order.cumulative_filled_quantity,
            )
        if order.order_id is not None and order.status in {
            ExecutionStatus.PENDING,
            ExecutionStatus.PARTIALLY_FILLED,
        }:
            if not had_order_id:
                self._append_event(order, ExecutionEventKind.ORDER_ACCEPTED)
        if not was_terminal and order.status.is_terminal:
            self._append_event(order, ExecutionEventKind.TERMINAL_CONFIRMED)

    def _replay_unmatched_updates(self, order: _ManagedOrder) -> None:
        if order.order_id is None:
            return
        now = require_utc_datetime(self._clock.now(), "execution clock now")
        self._expire_unmatched_updates(now)
        matching = [
            buffered
            for buffered in self._unmatched_updates
            if str(buffered.update.order_id) == order.order_id
        ]
        self._unmatched_updates = [
            buffered
            for buffered in self._unmatched_updates
            if str(buffered.update.order_id) != order.order_id
        ]
        for buffered in matching:
            self._apply_exchange_update(order, buffered.update, source="buffered")

    def _expire_unmatched_updates(self, now: datetime) -> None:
        cutoff = now - self._policy.unmatched_update_ttl
        self._unmatched_updates = [
            buffered for buffered in self._unmatched_updates if buffered.received_at > cutoff
        ]

    def _expire_retired_orders(self, now: datetime) -> int:
        cutoff = now - self._policy.retired_order_ttl
        client_order_ids = [
            client_order_id
            for client_order_id, order in self._orders.items()
            if order.status.is_terminal
            and order.updated_at <= cutoff
            and not self.has_pending_fill_projection(client_order_id)
        ]
        for client_order_id in client_order_ids:
            order = self._orders.pop(client_order_id)
            self._routine_deadlines.pop(client_order_id, None)
            if (
                order.order_id is not None
                and self._client_id_by_order_id.get(order.order_id) == client_order_id
            ):
                del self._client_id_by_order_id[order.order_id]
        return len(client_order_ids)

    def _append_event(
        self,
        order: _ManagedOrder,
        kind: ExecutionEventKind,
        *,
        fill_quantity: float = 0.0,
        severity: ExecutionEventSeverity = ExecutionEventSeverity.INFO,
        fill_quote: float = 0.0,
        occurred_at: datetime | None = None,
    ) -> None:
        order.event_sequence += 1
        self._pending_events.append(
            ExecutionEvent(
                event_id=f"{order.intent.client_order_id}:{order.event_sequence}",
                kind=kind,
                severity=severity,
                client_order_id=order.intent.client_order_id,
                order_id=order.order_id,
                symbol=order.intent.symbol,
                occurred_at=require_utc_datetime(
                    occurred_at or self._clock.now(), "execution event time"
                ),
                status=order.status,
                cancel_requested=order.cancel_requested_at is not None,
                strategy_id=order.intent.strategy_id,
                side=order.intent.side,
                order_type=order.intent.order_type,
                role=order.intent.role,
                logical_risk=order.intent.logical_risk,
                tag=order.intent.tag,
                sizing_leverage=order.intent.sizing_leverage,
                fill_quantity=fill_quantity,
                fill_quote=fill_quote,
                fill_price=fill_quote / fill_quantity if fill_quantity > 0 else 0.0,
                cumulative_filled_quantity=order.cumulative_filled_quantity,
                cumulative_filled_quote=order.cumulative_filled_quote,
                reference_price=(
                    order.intent.price
                    if order.intent.price is not None
                    else order.intent.reference_price
                )
                if kind is ExecutionEventKind.FILL_APPLIED
                else None,
                entry_capital=(
                    order.intent.entry_capital if kind is ExecutionEventKind.FILL_APPLIED else None
                ),
            )
        )

    def _append_position_event(
        self,
        reconciliation: PositionReconciliation,
        symbol: str,
        occurred_at: datetime,
    ) -> None:
        self._position_event_sequence += 1
        self._pending_events.append(
            ExecutionEvent(
                event_id=(
                    "position:"
                    f"{self._instrument_symbols.correlation_key(symbol)}:"
                    f"{self._position_event_sequence}"
                ),
                kind=ExecutionEventKind.POSITION_RECONCILIATION_REQUIRED,
                severity=(
                    ExecutionEventSeverity.WARNING
                    if reconciliation.kind is PositionReconciliationKind.DEFERRED_RECENT_FILL
                    else ExecutionEventSeverity.INFO
                ),
                client_order_id=None,
                order_id=None,
                symbol=symbol,
                occurred_at=occurred_at,
                status=None,
                position_reconciliation=reconciliation.kind,
                expected_position_direction=(
                    reconciliation.expected.direction
                    if reconciliation.expected is not None
                    else None
                ),
                expected_position_quantity=(
                    reconciliation.expected.quantity
                    if reconciliation.expected is not None
                    else None
                ),
                observed_position_direction=(
                    reconciliation.observed.direction
                    if reconciliation.observed is not None
                    else None
                ),
                observed_position_quantity=(
                    reconciliation.observed.position_amount
                    if reconciliation.observed is not None
                    else None
                ),
            )
        )

    async def _save_and_flush(self) -> None:
        async with self._checkpoint_lock:
            self._revision += 1
            await self._repository.save_checkpoint(self.checkpoint())
            while self._pending_events:
                event = self._pending_events[0]
                if trace_active():
                    with trace_span(TraceStage.ORDER_EVENT) as trace:
                        trace["ohlryn.event.key"] = trace_key("event", event.event_id)
                        trace["ohlryn.event.kind"] = event.kind.value
                        trace["ohlryn.event.occurred_at"] = event.occurred_at.isoformat()
                        trace["ohlryn.instrument.key"] = trace_key("instrument", event.symbol)
                        if event.client_order_id is not None:
                            trace["ohlryn.order.key"] = trace_key("order", event.client_order_id)
                        if event.status is not None:
                            trace["ohlryn.order.status"] = event.status.value
                        if event.role is not None:
                            trace["ohlryn.order.role"] = event.role.value
                        if event.position_reconciliation is not None:
                            trace["ohlryn.position.result"] = event.position_reconciliation.value
                try:
                    await self._event_sink.emit(event)
                except Exception:
                    # The durable outbox retains the event; operations delivery
                    # cannot prevent the already-checkpointed order command.
                    self._outbox_retry_at = (
                        require_utc_datetime(self._clock.now(), "execution clock now")
                        + OUTBOX_RETRY
                    )
                    return
                self._outbox_retry_at = None
                del self._pending_events[0]
                self._revision += 1
                try:
                    await self._repository.save_checkpoint(self.checkpoint())
                except BaseException:
                    # Delivery is not acknowledged until its removal is
                    # durable. Redelivery is safe for idempotent projections
                    # and required for at-least-once operations evidence.
                    self._pending_events.insert(0, event)
                    raise


__all__ = [
    "BufferedExchangeUpdate",
    "Clock",
    "DuplicateOrderError",
    "EventSink",
    "ExecutionCheckpoint",
    "ExecutionEvent",
    "ExecutionEventKind",
    "ExecutionEventSeverity",
    "ExecutionOrderSnapshot",
    "ExecutionOrderRole",
    "ExecutionPolicy",
    "ExecutionRepository",
    "ExecutionStatus",
    "LiveExecutionCoordinator",
    "LiveExecutionError",
    "EntryCapital",
    "OrderIntent",
    "PositionExpectation",
    "PositionReconciliation",
    "PositionReconciliationKind",
    "SystemClock",
    "StrategyRisk",
    "UnknownOrderError",
]
