"""Read-only, transport-neutral observations of one registered live runtime."""

from __future__ import annotations

import asyncio
import math
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from ohlryn.application.live.safety import LedgerSafetyRepository, SafetyStatus
from ohlryn.application.live.trade_store import (
    TradeCostSnapshot,
    read_cost_reconcile_snapshot,
    read_live_trade_snapshot,
    read_open_trades,
)
from ohlryn.live import (
    ExecutionOrderRole,
    ExecutionOrderSnapshot,
    ExecutionStatus,
    OrderSide,
)
from ohlryn.models.trade import OrderType, PositionSide, Trade

_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_ORDER_MODES = frozenset({"disabled", "paper", "enabled"})


class Availability(StrEnum):
    """Whether a section can support an operator decision."""

    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


class AvailabilityReason(StrEnum):
    """Why a section has no trustworthy value."""

    OBSERVATION_NOT_RECORDED = "observation-not-recorded"
    ARTIFACT_NOT_RECORDED = "artifact-not-recorded"
    ARTIFACT_CORRUPT = "artifact-corrupt"
    EXECUTION_NOT_OPENED = "execution-not-opened"
    ACTUAL_FEE_NOT_RECORDED = "actual-fee-not-recorded"
    COST_RECONCILE_PENDING = "cost-reconcile-pending"
    COST_RECONCILE_FAILED = "cost-reconcile-failed"
    COST_HISTORY_UNAVAILABLE = "cost-history-unavailable"
    ACCOUNT_OBSERVATION_FAILED = "account-observation-failed"
    ACCOUNT_LEDGER_UNSUPPORTED = "account-ledger-unsupported"
    ACCOUNT_BASELINE_UNAVAILABLE = "account-baseline-unavailable"
    MARKET_OBSERVATION_FAILED = "market-observation-failed"
    RUNTIME_STALE = "runtime-stale"


class ProcessStatus(StrEnum):
    """The last lifecycle boundary the live process durably completed."""

    STARTING = "starting"
    UPDATING = "updating"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class RunCounters:
    """Runner-owned evidence that has no truthful value in another artifact."""

    submitted: int = 0
    cancelled: int = 0
    suppressed: int = 0
    refused: int = 0
    limit_breaches: int = 0
    unmanaged_orders: int = 0


@dataclass(frozen=True, slots=True)
class ProcessObservation:
    """Durable lifecycle and cadence facts for one process generation."""

    status: ProcessStatus
    started_at: datetime
    #: When the run last said it was alive. The run has no periodic tick; it
    #: sweeps its own schedule every `heartbeat_interval_seconds` and says so.
    last_heartbeat_at: datetime | None
    stopped_at: datetime | None
    orders_enabled: bool
    heartbeat_interval_seconds: float
    heartbeats: int
    #: ``disabled``, ``paper`` or ``enabled``. ``orders_enabled`` is true for
    #: both of the last two, because both write orders; this says whether
    #: they reach the venue or a paper book.
    order_mode: str = "disabled"


@dataclass(frozen=True, slots=True)
class EvidenceObservation:
    """Counts whose absence must not be interpreted as zero."""

    refused: int
    limit_breaches: int
    submitted: int
    cancelled: int
    suppressed: int
    unmanaged_orders: int
    costs: ObservationValue[CostReconcileObservation]


@dataclass(frozen=True, slots=True)
class CostReconcileObservation:
    """Public-safe backlog and attribution health for authoritative costs."""

    pending: int
    failed: int
    unavailable: int
    unmatched: int
    orphan: int
    last_success_at: datetime | None


@dataclass(frozen=True, slots=True)
class ManagedOrderObservation:
    """The public lifecycle view of one coordinator-owned order."""

    client_order_id: str
    venue_order_id: str | None
    instrument_id: str
    strategy_id: str | None
    side: str
    order_type: str
    status: str
    amount: float
    price: float | None
    filled_quantity: float
    average_fill_price: float
    logical_risk: str | None
    reduce_only: bool
    tag: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class TradeObservation:
    """One public round trip without private strategy state or synthetic fees."""

    trade_id: int | None
    instrument_id: str
    side: str
    opened_at: datetime
    closed_at: datetime | None
    entry_price: float
    exit_price: float | None
    amount: float
    pnl: float
    pnl_percent: float
    actual_fee: ObservationValue[float]


@dataclass(frozen=True, slots=True)
class StopProtectionObservation:
    """Last known resting SL quantity, not a promise that a future trigger fills."""

    requested_quantity: float
    confirmed_quantity: float
    unprotected_quantity: float
    excess_quantity: float
    unknown: bool
    last_confirmed_at: datetime | None


@dataclass(frozen=True, slots=True)
class PositionObservation:
    """The still-open part of a strategy-owned trade."""

    trade_id: int | None
    instrument_id: str
    side: str
    opened_at: datetime
    amount: float
    average_price: float
    stake_amount: float
    leverage: int
    stop_protection: StopProtectionObservation | None = None


@dataclass(frozen=True, slots=True)
class StrategyObservation:
    """Trades and open positions attributable to one public strategy id."""

    strategy_id: str
    trades: tuple[TradeObservation, ...]
    positions: tuple[PositionObservation, ...]


@dataclass(frozen=True, slots=True)
class StrategyPositions:
    """One strategy's open positions, read without the trades it has closed."""

    strategy_id: str
    positions: tuple[PositionObservation, ...]


@dataclass(frozen=True, slots=True)
class SafetyObservation:
    """Public-safe operational entry permission and its current incident."""

    artifact_status: str
    revision: int | None
    state: str
    incident_id: str | None
    occurred_at: datetime | None
    trigger: str | None
    source: str | None
    reason: str | None
    exposure_allowed: bool


@dataclass(frozen=True, slots=True)
class ObservationValue[T]:
    """One value together with the trust decision a reader made about it."""

    availability: Availability
    value: T | None
    reason: AvailabilityReason | None = None


@dataclass(frozen=True, slots=True)
class LiveObservationSnapshot:
    """One immutable public answer assembled from a live runtime directory."""

    revision: str
    captured_at: datetime
    safety: SafetyObservation
    process: ObservationValue[ProcessObservation]
    orders: ObservationValue[tuple[ManagedOrderObservation, ...]]
    strategies: ObservationValue[tuple[StrategyObservation, ...]]
    evidence: ObservationValue[EvidenceObservation]


@dataclass(frozen=True, slots=True)
class RecordedObservation:
    """What one process has published about its own run, held rather than parsed."""

    revision: str
    process: ProcessObservation
    counters: RunCounters


class LiveObservationSource(Protocol):
    """Whatever can answer for one live runtime, beside it or at a distance."""

    async def snapshot(self, *, captured_at: datetime | None = None) -> LiveObservationSnapshot: ...

    def process(
        self, *, captured_at: datetime | None = None
    ) -> ObservationValue[ProcessObservation]: ...

    def orders(self) -> ObservationValue[tuple[ManagedOrderObservation, ...]]: ...

    async def positions(self) -> ObservationValue[tuple[StrategyPositions, ...]]: ...


class RuntimeObservationReader:
    """Answer for the run this process is executing, without reading what it wrote.

    The file reader pays for distance. An observation written while a tick is
    in flight can be read half-written, so "the run is updating" is the only
    honest answer it has for the sections that tick touches -- and a tick holds
    that state for much of every interval, which is why a third of the requests
    for resting orders used to fail against a run that was working perfectly.

    Beside the run there is nothing to tear. The recorder holds the document it
    last published and the coordinator hands out a tuple of frozen order
    snapshots, so a request arriving mid-tick is answered from the same values
    the tick is working from. The blanking rule is not relaxed here; the
    condition it existed for is gone.

    Both accessors answer ``None`` until the run binds them. A transport is
    attached before the run acquires anything, so "nothing observed yet" is a
    state this must be able to report rather than one it can assume away.
    """

    __slots__ = ("_orders_of", "_recorded", "_runtime")

    def __init__(
        self,
        runtime: Path,
        *,
        recorded: Callable[[], RecordedObservation | None],
        orders: Callable[[], tuple[ExecutionOrderSnapshot, ...] | None],
    ) -> None:
        self._runtime = Path(runtime)
        self._recorded = recorded
        self._orders_of = orders

    async def snapshot(self, *, captured_at: datetime | None = None) -> LiveObservationSnapshot:
        now = captured_at or datetime.now(UTC)
        safety = _safety_of(await LedgerSafetyRepository(self._runtime).status())
        recorded = self._recorded()
        if recorded is None:
            return _unavailable_snapshot(
                captured_at=now,
                availability=Availability.UNKNOWN,
                reason=AvailabilityReason.OBSERVATION_NOT_RECORDED,
                safety=safety,
            )
        counters = recorded.counters
        orders = self._orders_of()
        return LiveObservationSnapshot(
            revision=_safety_revision(recorded.revision, safety),
            captured_at=now,
            safety=safety,
            process=_process_value(recorded.process, captured_at=now),
            orders=self._orders(orders),
            strategies=await _strategies_of(self._runtime, orders),
            evidence=ObservationValue(
                Availability.AVAILABLE,
                EvidenceObservation(
                    refused=counters.refused,
                    limit_breaches=counters.limit_breaches,
                    submitted=counters.submitted,
                    cancelled=counters.cancelled,
                    suppressed=counters.suppressed,
                    unmanaged_orders=counters.unmanaged_orders,
                    costs=await _costs_of(self._runtime),
                ),
            ),
        )

    # The snapshot answers every section at once, and two of them read the
    # whole ledger: every trade ever recorded, three queries apiece, and the
    # cost backlog besides. A caller that wants one section pays for all of
    # them -- which is what the console did, several times per screen refresh,
    # for a tick interval, the resting orders or the open positions. These
    # answer one section each, with the same value the snapshot would give it.

    def process(
        self, *, captured_at: datetime | None = None
    ) -> ObservationValue[ProcessObservation]:
        """The snapshot's process section: what the recorder holds, checked for cadence."""

        recorded = self._recorded()
        if recorded is None:
            return _not_recorded()
        return _process_value(recorded.process, captured_at=captured_at or datetime.now(UTC))

    def orders(self) -> ObservationValue[tuple[ManagedOrderObservation, ...]]:
        """The snapshot's orders section, from the coordinator and nothing else."""

        if self._recorded() is None:
            return _not_recorded()
        return self._orders(self._orders_of())

    async def positions(self) -> ObservationValue[tuple[StrategyPositions, ...]]:
        """The snapshot's open positions, read from the open trades alone.

        The same positions the snapshot's strategies section carries, in the
        same order, but without the closed trades that make up most of a
        long-running ledger. A strategy holding nothing has no row here, where
        the snapshot would give it one with no positions.
        """

        if self._recorded() is None:
            return _not_recorded()
        return await _positions_of(self._runtime, self._orders_of())

    def _orders(
        self, orders: tuple[ExecutionOrderSnapshot, ...] | None
    ) -> ObservationValue[tuple[ManagedOrderObservation, ...]]:
        """Every order the coordinator owns, read from the coordinator itself.

        Not from the checkpoint it writes, and not from a periodic document
        either: an order is submitted, filled and cancelled between two
        refreshes, and a section refreshed on a period would show a resting
        order that is already gone. The checkpoint is written on each of those changes, so
        reading the coordinator keeps the freshness the file path already had
        and drops the parse.
        """

        if orders is None:
            return ObservationValue(
                Availability.UNKNOWN, None, AvailabilityReason.EXECUTION_NOT_OPENED
            )
        return ObservationValue(Availability.AVAILABLE, tuple(_order_of(order) for order in orders))


class RuntimeObservationRecorder:
    """Hold runner-owned facts for a reader beside the run.

    There is no longer a file under this. The document existed to cross a
    process boundary, and a transport attached to the run reads the same object
    the run is updating -- which is why the revision still moves on every
    change: a websocket decides whether to send a delta by comparing it.
    """

    __slots__ = ("_document", "_lock", "_phase", "_updates")

    def __init__(self, *, run_id: str | None = None) -> None:
        self._lock = asyncio.Lock()
        self._phase = ProcessStatus.STARTING
        self._updates = 0
        self._document: dict[str, object] = {
            "run_id": run_id or uuid4().hex,
            "revision": 0,
            "status": ProcessStatus.STARTING.value,
            "started_at": None,
            "last_heartbeat_at": None,
            "stopped_at": None,
            "orders_enabled": False,
            "order_mode": "disabled",
            "heartbeat_interval_seconds": 0.0,
            "heartbeats": 0,
            "counters": _counters_document(RunCounters()),
        }

    async def started(
        self,
        *,
        at: datetime,
        orders_enabled: bool,
        heartbeat_interval_seconds: float,
        order_mode: str | None = None,
    ) -> None:
        mode = order_mode or ("enabled" if orders_enabled else "disabled")
        if mode not in _ORDER_MODES or (mode != "disabled") is not orders_enabled:
            raise ValueError(f"order mode {mode!r} does not agree with orders_enabled")
        async with self._lock:
            self._phase = ProcessStatus.STARTING
            self._document.update(
                status=self._visible_status().value,
                started_at=_instant(at),
                orders_enabled=orders_enabled,
                order_mode=mode,
                heartbeat_interval_seconds=heartbeat_interval_seconds,
            )
            await self._publish()

    async def running(self, *, at: datetime) -> None:
        async with self._lock:
            self._phase = ProcessStatus.RUNNING
            self._document["status"] = self._visible_status().value
            await self._publish()

    async def update_started(self, *, at: datetime) -> None:
        async with self._lock:
            self._updates += 1
            self._document["status"] = self._visible_status().value
            await self._publish()

    async def heartbeat(self, *, at: datetime, counters: RunCounters) -> None:
        """Say the run is alive and what it has counted, on the sweep's cadence."""

        async with self._lock:
            self._document.update(
                status=self._visible_status().value,
                last_heartbeat_at=_instant(at),
                heartbeats=_integer(self._document["heartbeats"]) + 1,
                counters=_counters_document(counters),
            )
            await self._publish()

    async def update_completed(self, *, at: datetime, counters: RunCounters) -> None:
        async with self._lock:
            self._finish_update()
            self._document.update(
                status=self._visible_status().value,
                counters=_counters_document(counters),
            )
            await self._publish()

    async def stopping(self, *, at: datetime) -> None:
        async with self._lock:
            self._phase = ProcessStatus.STOPPING
            self._document["status"] = self._visible_status().value
            await self._publish()

    async def stopped(self, *, at: datetime, counters: RunCounters) -> None:
        async with self._lock:
            self._phase = ProcessStatus.STOPPED
            self._updates = 0
            self._document.update(
                status=self._visible_status().value,
                stopped_at=_instant(at),
                counters=_counters_document(counters),
            )
            await self._publish()

    async def failed(self, *, at: datetime, counters: RunCounters) -> None:
        async with self._lock:
            self._phase = ProcessStatus.FAILED
            self._updates = 0
            self._document.update(
                status=self._visible_status().value,
                stopped_at=_instant(at),
                counters=_counters_document(counters),
            )
            await self._publish()

    def observation(self) -> RecordedObservation | None:
        """What this process has published about itself, for a reader beside it.

        No lock, and none needed. Every method above changes the document and
        its revision in one synchronous stretch -- `_publish` only counts, it
        writes nothing -- so a coroutine that reads here can never land between
        a status change and the revision that carries it.

        ``None`` until the run has started, which is the state a transport
        attached before the run finds when it is asked early.
        """

        if self._document["started_at"] is None:
            return None
        return RecordedObservation(
            revision=_revision_of(self._document),
            process=_process_of(self._document),
            counters=_counters_of(self._document),
        )

    def _visible_status(self) -> ProcessStatus:
        if self._phase is ProcessStatus.RUNNING and self._updates:
            return ProcessStatus.UPDATING
        return self._phase

    def _finish_update(self) -> None:
        if self._updates <= 0:
            raise ValueError("observation update completed without a matching start")
        self._updates -= 1

    async def _publish(self) -> None:
        self._document["revision"] = _integer(self._document["revision"]) + 1


def _process_of(document: dict[str, object]) -> ProcessObservation:
    orders_enabled = document["orders_enabled"]
    if type(orders_enabled) is not bool:
        raise ValueError("observation orders_enabled must be bool")
    return ProcessObservation(
        status=ProcessStatus(str(document["status"])),
        started_at=_moment(document["started_at"]),
        last_heartbeat_at=_optional_moment(document.get("last_heartbeat_at")),
        stopped_at=_optional_moment(document.get("stopped_at")),
        orders_enabled=orders_enabled,
        heartbeat_interval_seconds=_positive_number(document["heartbeat_interval_seconds"]),
        heartbeats=_nonnegative_integer(document["heartbeats"]),
        order_mode=str(document["order_mode"]),
    )


def _process_value(
    process: ProcessObservation, *, captured_at: datetime
) -> ObservationValue[ProcessObservation]:
    cadence_anchor = process.last_heartbeat_at or process.started_at
    if (
        process.status in {ProcessStatus.RUNNING, ProcessStatus.UPDATING}
        and (captured_at - cadence_anchor).total_seconds() > process.heartbeat_interval_seconds * 3
    ):
        return ObservationValue(
            Availability.UNKNOWN,
            process,
            AvailabilityReason.RUNTIME_STALE,
        )
    return ObservationValue(Availability.AVAILABLE, process)


async def _strategies_of(
    runtime: Path, orders: tuple[ExecutionOrderSnapshot, ...] | None = None
) -> ObservationValue[tuple[StrategyObservation, ...]]:
    path = runtime / "trades.db"
    if not path.is_file():
        return ObservationValue(
            Availability.UNKNOWN, None, AvailabilityReason.ARTIFACT_NOT_RECORDED
        )
    try:
        trade_snapshots = await read_live_trade_snapshot(path)
        by_strategy: dict[str, list[Trade]] = {}
        costs: dict[int, TradeCostSnapshot] = {}
        for trade, cost in trade_snapshots:
            if trade.strategy_id is not None:
                by_strategy.setdefault(_public_string(trade.strategy_id), []).append(trade)
                if trade.id is not None:
                    costs[trade.id] = cost
        strategies = tuple(
            StrategyObservation(
                strategy_id=strategy_id,
                trades=tuple(_trade_of(trade, costs.get(int(trade.id or 0))) for trade in owned),
                positions=tuple(_position_of(trade, orders) for trade in owned if trade.is_open),
            )
            for strategy_id, owned in sorted(by_strategy.items())
        )
    except (OSError, sqlite3.DatabaseError, KeyError, TypeError, ValueError):
        return ObservationValue(Availability.UNAVAILABLE, None, AvailabilityReason.ARTIFACT_CORRUPT)
    return ObservationValue(Availability.AVAILABLE, strategies)


async def _positions_of(
    runtime: Path, orders: tuple[ExecutionOrderSnapshot, ...] | None
) -> ObservationValue[tuple[StrategyPositions, ...]]:
    """`_strategies_of`'s positions, from a query that never reaches a closed trade."""

    path = runtime / "trades.db"
    if not path.is_file():
        return ObservationValue(
            Availability.UNKNOWN, None, AvailabilityReason.ARTIFACT_NOT_RECORDED
        )
    try:
        trades = await read_open_trades(path)
        by_strategy: dict[str, list[Trade]] = {}
        for trade in trades:
            if trade.strategy_id is not None:
                by_strategy.setdefault(_public_string(trade.strategy_id), []).append(trade)
        strategies = tuple(
            StrategyPositions(
                strategy_id=strategy_id,
                positions=tuple(_position_of(trade, orders) for trade in owned),
            )
            for strategy_id, owned in sorted(by_strategy.items())
        )
    except (OSError, sqlite3.DatabaseError, KeyError, TypeError, ValueError):
        return ObservationValue(Availability.UNAVAILABLE, None, AvailabilityReason.ARTIFACT_CORRUPT)
    return ObservationValue(Availability.AVAILABLE, strategies)


def _not_recorded[T]() -> ObservationValue[T]:
    """A section of a run that has not started, as the snapshot reports it."""

    return ObservationValue(Availability.UNKNOWN, None, AvailabilityReason.OBSERVATION_NOT_RECORDED)


async def _costs_of(runtime: Path) -> ObservationValue[CostReconcileObservation]:
    path = runtime / "trades.db"
    if not path.is_file():
        return ObservationValue(
            Availability.UNKNOWN, None, AvailabilityReason.ARTIFACT_NOT_RECORDED
        )
    try:
        snapshot = await read_cost_reconcile_snapshot(path)
    except (OSError, sqlite3.DatabaseError, ValueError):
        return ObservationValue(Availability.UNAVAILABLE, None, AvailabilityReason.ARTIFACT_CORRUPT)
    return ObservationValue(
        Availability.AVAILABLE,
        CostReconcileObservation(
            pending=snapshot.pending,
            failed=snapshot.failed,
            unavailable=snapshot.unavailable,
            unmatched=snapshot.unmatched,
            orphan=snapshot.orphan,
            last_success_at=snapshot.last_success_at,
        ),
    )


def _order_of(order: ExecutionOrderSnapshot) -> ManagedOrderObservation:
    return ManagedOrderObservation(
        client_order_id=_public_string(order.client_order_id),
        venue_order_id=_optional_public_string(order.order_id),
        instrument_id=_public_string(order.symbol),
        strategy_id=_optional_public_string(order.strategy_id),
        side=order.side.value,
        order_type=order.order_type.value,
        status=order.status.value,
        amount=_positive_number(order.amount),
        price=_optional_positive_number(order.price),
        filled_quantity=_nonnegative_number(order.cumulative_filled_quantity),
        average_fill_price=_nonnegative_number(order.average_fill_price),
        logical_risk=None if order.logical_risk is None else order.logical_risk.value,
        reduce_only=order.reduce_only,
        tag=_optional_public_string(order.tag),
        created_at=_aware_datetime(order.created_at),
        updated_at=_aware_datetime(order.updated_at),
    )


def _trade_of(trade: Trade, cost: TradeCostSnapshot | None = None) -> TradeObservation:
    actual_fee: ObservationValue[float] = ObservationValue(
        Availability.UNKNOWN,
        None,
        AvailabilityReason.ACTUAL_FEE_NOT_RECORDED,
    )
    if cost is not None and cost.commission_status == "succeeded":
        actual_fee = ObservationValue(Availability.AVAILABLE, cost.commission)
    elif cost is not None and cost.commission_status == "pending":
        actual_fee = ObservationValue(
            Availability.UNKNOWN,
            None,
            AvailabilityReason.COST_RECONCILE_PENDING,
        )
    elif cost is not None and cost.commission_status == "failed":
        actual_fee = ObservationValue(
            Availability.UNKNOWN,
            None,
            AvailabilityReason.COST_RECONCILE_FAILED,
        )
    elif cost is not None and cost.commission_status == "unavailable":
        actual_fee = ObservationValue(
            Availability.UNKNOWN,
            None,
            AvailabilityReason.COST_HISTORY_UNAVAILABLE,
        )
    return TradeObservation(
        trade_id=_optional_nonnegative_integer(trade.id),
        instrument_id=_public_string(trade.pair),
        side=trade.side.name.lower(),
        opened_at=_aware_datetime(trade.entry_date),
        closed_at=_optional_aware_datetime(trade.exit_date),
        entry_price=_positive_number(trade.entry_price),
        exit_price=_optional_positive_number(trade.exit_price),
        amount=_positive_number(trade.amount),
        pnl=_number(trade.pnl),
        pnl_percent=_number(trade.pnl_pct),
        actual_fee=actual_fee,
    )


def _position_of(
    trade: Trade, orders: tuple[ExecutionOrderSnapshot, ...] | None = None
) -> PositionObservation:
    return PositionObservation(
        trade_id=_optional_nonnegative_integer(trade.id),
        instrument_id=_public_string(trade.pair),
        side=trade.side.name.lower(),
        opened_at=_aware_datetime(trade.entry_date),
        amount=_positive_number(trade.current_amount),
        average_price=_positive_number(trade.current_average_price),
        stake_amount=_positive_number(trade.current_stake_amount),
        leverage=_positive_integer(trade.leverage),
        stop_protection=stop_protection_of(trade, orders),
    )


def stop_protection_of(
    trade: Trade, orders: tuple[ExecutionOrderSnapshot, ...] | None
) -> StopProtectionObservation | None:
    owner_id = trade.get_custom_data("live_position_order_id:vsl")
    shortfall = trade.get_custom_data("live_venue_protection_shortfall:vsl")
    if not isinstance(owner_id, str) and shortfall is None:
        return None
    requested = _positive_number(trade.current_amount)
    if orders is None:
        return StopProtectionObservation(requested, 0.0, requested, 0.0, True, None)
    active = tuple(
        order
        for order in orders
        if order.symbol == trade.pair
        and order.strategy_id == trade.strategy_id
        and order.role is ExecutionOrderRole.PROTECTIVE
        and order.order_type is OrderType.STOP_MARKET
        and not order.status.is_terminal
    )
    side = OrderSide.SELL if trade.side is PositionSide.LONG else OrderSide.BUY
    level = trade.get_custom_data("live_venue_stop_level", trade.stop_loss)
    observed = tuple(
        order
        for order in active
        if order.client_order_id == owner_id
        and order.side is side
        and not order.reduce_only
        and order.price is not None
        and trade.stop_loss is not None
        and trade.stop_loss > 0
        and isinstance(level, (int, float))
        and math.isclose(order.price, level, rel_tol=0, abs_tol=1e-8)
        and order.status in {ExecutionStatus.PENDING, ExecutionStatus.PARTIALLY_FILLED}
        and not order.conditional_triggered
        and order.last_venue_observed_at is not None
    )
    known_remaining = sum(
        max(0.0, order.amount - order.cumulative_filled_quantity) for order in observed
    )
    confirmed = min(requested, known_remaining)
    last_confirmed = max(
        (
            order.last_venue_observed_at
            for order in observed
            if order.last_venue_observed_at is not None
        ),
        default=None,
    )
    return StopProtectionObservation(
        requested_quantity=requested,
        confirmed_quantity=confirmed,
        unprotected_quantity=max(0.0, requested - confirmed),
        excess_quantity=max(0.0, known_remaining - requested),
        unknown=len(observed) != len(active) or len(active) > 1,
        last_confirmed_at=last_confirmed,
    )


def _integer(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("observation value must be an integer")
    return value


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("observation value must be numeric")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("observation value must be finite")
    return result


def _positive_number(value: object) -> float:
    result = _number(value)
    if result <= 0:
        raise ValueError("observation value must be positive")
    return result


def _nonnegative_integer(value: object) -> int:
    result = _integer(value)
    if result < 0:
        raise ValueError("observation value must be non-negative")
    return result


def _positive_integer(value: object) -> int:
    result = _integer(value)
    if result <= 0:
        raise ValueError("observation value must be positive")
    return result


def _optional_nonnegative_integer(value: object) -> int | None:
    return None if value is None else _nonnegative_integer(value)


def _nonnegative_number(value: object) -> float:
    result = _number(value)
    if result < 0:
        raise ValueError("observation value must be non-negative")
    return result


def _optional_positive_number(value: object) -> float | None:
    return None if value is None else _positive_number(value)


def _public_string(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("public observation value must be a non-empty string")
    return value


def _optional_public_string(value: object) -> str | None:
    return None if value is None else _public_string(value)


def _aware_datetime(value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("observation datetime must include a UTC offset")
    return value


def _optional_aware_datetime(value: object) -> datetime | None:
    return None if value is None else _aware_datetime(value)


def _counters_of(document: dict[str, object]) -> RunCounters:
    raw = document["counters"]
    if not isinstance(raw, dict):
        raise ValueError("observation counters must be an object")
    return RunCounters(
        **{name: _nonnegative_integer(raw[name]) for name in RunCounters.__dataclass_fields__}
    )


def _revision_of(document: dict[str, object]) -> str:
    run_id = document["run_id"]
    if not isinstance(run_id, str) or _RUN_ID.fullmatch(run_id) is None:
        raise ValueError("observation run id is not public-safe")
    return f"{run_id}:{_nonnegative_integer(document['revision'])}"


def _counters_document(counters: RunCounters) -> dict[str, int]:
    return {name: int(getattr(counters, name)) for name in RunCounters.__dataclass_fields__}


def _instant(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("observation timestamps must include a UTC offset")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _moment(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("observation timestamp must be a string")
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("observation timestamp must include a UTC offset")
    return moment


def _optional_moment(value: object) -> datetime | None:
    return None if value is None else _moment(value)


def _unavailable_snapshot(
    *,
    captured_at: datetime,
    availability: Availability,
    reason: AvailabilityReason,
    safety: SafetyObservation,
) -> LiveObservationSnapshot:
    return LiveObservationSnapshot(
        revision=_safety_revision(f"unavailable:{reason.value}", safety),
        captured_at=captured_at,
        safety=safety,
        process=ObservationValue(availability, None, reason),
        orders=ObservationValue(availability, None, reason),
        strategies=ObservationValue(availability, None, reason),
        evidence=ObservationValue(availability, None, reason),
    )


def _safety_of(status: SafetyStatus) -> SafetyObservation:
    return SafetyObservation(
        artifact_status=status.artifact_status.value,
        revision=status.revision,
        state=status.state.value,
        incident_id=status.incident_id,
        occurred_at=status.occurred_at,
        trigger=status.trigger,
        source=status.source,
        reason=status.reason,
        exposure_allowed=status.exposure_allowed,
    )


def _safety_revision(revision: str, safety: SafetyObservation) -> str:
    if safety.artifact_status == "missing":
        return revision
    return f"{revision}|safety:{safety.artifact_status}:{safety.revision or 'unknown'}"


__all__ = [
    "Availability",
    "AvailabilityReason",
    "CostReconcileObservation",
    "EvidenceObservation",
    "LiveObservationSnapshot",
    "LiveObservationSource",
    "ManagedOrderObservation",
    "ObservationValue",
    "PositionObservation",
    "ProcessObservation",
    "ProcessStatus",
    "RecordedObservation",
    "RunCounters",
    "RuntimeObservationReader",
    "RuntimeObservationRecorder",
    "SafetyObservation",
    "StopProtectionObservation",
    "stop_protection_of",
    "StrategyObservation",
    "StrategyPositions",
    "TradeObservation",
]
