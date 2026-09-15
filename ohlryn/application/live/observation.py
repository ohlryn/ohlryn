"""Read-only, transport-neutral observations of one registered live runtime."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from ohlryn.application.live.persistence import (
    CHECKPOINT_FILE,
    EVENT_LOG_FILE,
    FileExecutionRepository,
)
from ohlryn.application.live.safety import FileSafetyRepository, SafetyStatus
from ohlryn.application.live.trade_store import (
    TradeCostSnapshot,
    UnsupportedTradeStoreError,
    read_cost_reconcile_snapshot,
    read_live_trade_snapshot,
)
from ohlryn.live import ExecutionOrderSnapshot
from ohlryn.models.trade import Trade

OBSERVATION_FILE = "observation.json"
OBSERVATION_VERSION = 1
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


class Availability(StrEnum):
    """Whether a section can support an operator decision."""

    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


class AvailabilityReason(StrEnum):
    """Why a section has no trustworthy value."""

    RUNTIME_MISSING = "runtime-missing"
    OBSERVATION_NOT_RECORDED = "observation-not-recorded"
    ARTIFACT_NOT_RECORDED = "artifact-not-recorded"
    ARTIFACT_CORRUPT = "artifact-corrupt"
    ARTIFACT_UNSUPPORTED = "artifact-unsupported"
    RUNTIME_UPDATING = "runtime-updating"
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
    last_tick_at: datetime | None
    stopped_at: datetime | None
    orders_enabled: bool
    tick_interval_seconds: float
    ticks: int


@dataclass(frozen=True, slots=True)
class EvidenceObservation:
    """Counts whose absence must not be interpreted as zero."""

    refused: int
    limit_breaches: int
    submitted: int
    cancelled: int
    suppressed: int
    unmanaged_orders: int
    reconciliations: ObservationValue[tuple[ReconciliationObservation, ...]]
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
class ReconciliationObservation:
    """One canonical position disagreement, stripped of venue payloads."""

    event_id: str
    instrument_id: str
    occurred_at: datetime
    severity: str
    kind: str
    expected_direction: str | None
    expected_quantity: float | None
    observed_direction: str | None
    observed_quantity: float | None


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


@dataclass(frozen=True, slots=True)
class StrategyObservation:
    """Trades and open positions attributable to one public strategy id."""

    strategy_id: str
    trades: tuple[TradeObservation, ...]
    positions: tuple[PositionObservation, ...]


@dataclass(frozen=True, slots=True)
class SafetyObservation:
    """Public-safe operational entry permission and its current incident."""

    artifact_status: str
    schema_version: int | None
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


class LiveObservationReader:
    """Read one configured runtime without creating or repairing it."""

    __slots__ = ("_runtime",)

    def __init__(self, runtime: Path) -> None:
        self._runtime = Path(runtime)

    async def snapshot(self, *, captured_at: datetime | None = None) -> LiveObservationSnapshot:
        now = captured_at or datetime.now(UTC)
        return await self._snapshot(captured_at=now, attempts=3)

    async def _snapshot(self, *, captured_at: datetime, attempts: int) -> LiveObservationSnapshot:
        now = captured_at
        safety = _safety_of(await FileSafetyRepository(self._runtime).status())
        if not self._runtime.is_dir():
            return _unavailable_snapshot(
                captured_at=now,
                availability=Availability.UNAVAILABLE,
                reason=AvailabilityReason.RUNTIME_MISSING,
                safety=safety,
            )
        observation_path = self._runtime / OBSERVATION_FILE
        if not observation_path.is_file():
            return _unavailable_snapshot(
                captured_at=now,
                availability=Availability.UNKNOWN,
                reason=AvailabilityReason.OBSERVATION_NOT_RECORDED,
                safety=safety,
            )
        try:
            observation_text = await asyncio.to_thread(observation_path.read_text, encoding="utf-8")
            raw_document = json.loads(observation_text)
            if not isinstance(raw_document, dict):
                raise ValueError("observation document must be an object")
            document: dict[str, object] = raw_document
            version = document.get("version")
            if type(version) is not int:
                raise ValueError("observation version must be an integer")
            if version != OBSERVATION_VERSION:
                return _unavailable_snapshot(
                    captured_at=now,
                    availability=Availability.UNAVAILABLE,
                    reason=AvailabilityReason.ARTIFACT_UNSUPPORTED,
                    safety=safety,
                )
            process = _process_of(document)
            counters = _counters_of(document)
            revision = _revision_of(document)
        except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            return _unavailable_snapshot(
                captured_at=now,
                availability=Availability.UNAVAILABLE,
                reason=AvailabilityReason.ARTIFACT_CORRUPT,
                safety=safety,
            )
        # Nothing is refused for being mid-tick. That rule predicted a torn
        # read rather than observing one: it blanked three sections for the
        # part of every interval a tick was in flight, while the artifacts
        # underneath were individually whole the entire time -- the checkpoint
        # is replaced by rename, the ledger is a SQLite transaction, and the
        # event log only ever grows. The guard below is the one that answers
        # the real question, by looking at whether the run actually moved.
        orders = await self._orders()
        strategies = await _strategies_of(self._runtime)
        reconciliations = await _reconciliations_of(self._runtime)
        costs = await _costs_of(self._runtime)
        try:
            current_observation = await asyncio.to_thread(
                observation_path.read_text, encoding="utf-8"
            )
        except (OSError, UnicodeError):
            current_observation = ""
        if current_observation != observation_text:
            if attempts > 1:
                return await self._snapshot(captured_at=now, attempts=attempts - 1)
            return _unavailable_snapshot(
                captured_at=now,
                availability=Availability.UNKNOWN,
                reason=AvailabilityReason.RUNTIME_UPDATING,
                safety=safety,
            )
        return LiveObservationSnapshot(
            revision=_safety_revision(revision, safety),
            captured_at=now,
            safety=safety,
            process=_process_value(process, captured_at=now),
            orders=orders,
            strategies=strategies,
            evidence=ObservationValue(
                Availability.AVAILABLE,
                EvidenceObservation(
                    refused=counters.refused,
                    limit_breaches=counters.limit_breaches,
                    submitted=counters.submitted,
                    cancelled=counters.cancelled,
                    suppressed=counters.suppressed,
                    unmanaged_orders=counters.unmanaged_orders,
                    reconciliations=reconciliations,
                    costs=costs,
                ),
            ),
        )

    async def _orders(self) -> ObservationValue[tuple[ManagedOrderObservation, ...]]:
        path = self._runtime / CHECKPOINT_FILE
        if not path.is_file():
            return ObservationValue(
                Availability.UNKNOWN, None, AvailabilityReason.ARTIFACT_NOT_RECORDED
            )
        try:
            checkpoint = await FileExecutionRepository(path).load_checkpoint()
            if checkpoint is None:
                return ObservationValue(
                    Availability.UNKNOWN,
                    None,
                    AvailabilityReason.ARTIFACT_NOT_RECORDED,
                )
            orders = tuple(_order_of(order) for order in checkpoint.orders)
        except ValueError as exc:
            reason = (
                AvailabilityReason.ARTIFACT_UNSUPPORTED
                if "unsupported live execution checkpoint version" in str(exc)
                else AvailabilityReason.ARTIFACT_CORRUPT
            )
            return ObservationValue(Availability.UNAVAILABLE, None, reason)
        except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError):
            return ObservationValue(
                Availability.UNAVAILABLE, None, AvailabilityReason.ARTIFACT_CORRUPT
            )
        return ObservationValue(Availability.AVAILABLE, orders)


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
        safety = _safety_of(await FileSafetyRepository(self._runtime).status())
        recorded = self._recorded()
        if recorded is None:
            return _unavailable_snapshot(
                captured_at=now,
                availability=Availability.UNKNOWN,
                reason=AvailabilityReason.OBSERVATION_NOT_RECORDED,
                safety=safety,
            )
        counters = recorded.counters
        return LiveObservationSnapshot(
            revision=_safety_revision(recorded.revision, safety),
            captured_at=now,
            safety=safety,
            process=_process_value(recorded.process, captured_at=now),
            orders=self._orders(),
            strategies=await _strategies_of(self._runtime),
            evidence=ObservationValue(
                Availability.AVAILABLE,
                EvidenceObservation(
                    refused=counters.refused,
                    limit_breaches=counters.limit_breaches,
                    submitted=counters.submitted,
                    cancelled=counters.cancelled,
                    suppressed=counters.suppressed,
                    unmanaged_orders=counters.unmanaged_orders,
                    reconciliations=await _reconciliations_of(self._runtime),
                    costs=await _costs_of(self._runtime),
                ),
            ),
        )

    def _orders(self) -> ObservationValue[tuple[ManagedOrderObservation, ...]]:
        """Every order the coordinator owns, read from the coordinator itself.

        Not from the checkpoint it writes, and not from a per-tick document
        either: an order is submitted, filled and cancelled between ticks, and
        a section refreshed once per tick would show a resting order that is
        already gone. The checkpoint is written on each of those changes, so
        reading the coordinator keeps the freshness the file path already had
        and drops the parse.
        """

        orders = self._orders_of()
        if orders is None:
            return ObservationValue(
                Availability.UNKNOWN, None, AvailabilityReason.EXECUTION_NOT_OPENED
            )
        return ObservationValue(Availability.AVAILABLE, tuple(_order_of(order) for order in orders))


class RuntimeObservationRecorder:
    """Atomically publish runner-owned facts without knowing any transport."""

    __slots__ = ("_document", "_lock", "_path", "_phase", "_updates")

    def __init__(self, runtime: Path, *, run_id: str | None = None) -> None:
        self._path = Path(runtime) / OBSERVATION_FILE
        self._lock = asyncio.Lock()
        self._phase = ProcessStatus.STARTING
        self._updates = 0
        self._document: dict[str, object] = {
            "version": OBSERVATION_VERSION,
            "run_id": run_id or uuid4().hex,
            "revision": 0,
            "status": ProcessStatus.STARTING.value,
            "started_at": None,
            "last_tick_at": None,
            "stopped_at": None,
            "orders_enabled": False,
            "tick_interval_seconds": 0.0,
            "ticks": 0,
            "counters": _counters_document(RunCounters()),
        }

    async def started(
        self,
        *,
        at: datetime,
        orders_enabled: bool,
        tick_interval_seconds: float,
    ) -> None:
        async with self._lock:
            self._phase = ProcessStatus.STARTING
            self._document.update(
                status=self._visible_status().value,
                started_at=_instant(at),
                orders_enabled=orders_enabled,
                tick_interval_seconds=tick_interval_seconds,
            )
            await self._publish()

    async def running(self, *, at: datetime) -> None:
        async with self._lock:
            self._phase = ProcessStatus.RUNNING
            self._document["status"] = self._visible_status().value
            await self._publish()

    async def tick_started(self, *, at: datetime) -> None:
        await self.update_started(at=at)

    async def update_started(self, *, at: datetime) -> None:
        async with self._lock:
            self._updates += 1
            self._document["status"] = self._visible_status().value
            await self._publish()

    async def tick_completed(self, *, at: datetime, counters: RunCounters) -> None:
        async with self._lock:
            self._finish_update()
            self._document.update(
                status=self._visible_status().value,
                last_tick_at=_instant(at),
                ticks=_integer(self._document["ticks"]) + 1,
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

        No lock, and none needed. Every method above changes the document in one
        synchronous stretch and only then awaits the write, so a coroutine that
        reads here can never land between a status change and the revision that
        carries it. Taking the lock instead would make each read wait out an
        fsync for a value already settled in memory.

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
        payload = json.dumps(self._document, sort_keys=True, separators=(",", ":"))
        await asyncio.to_thread(self._write, payload)

    def _write(self, payload: str) -> None:
        temporary = self._path.with_name(f"{self._path.name}.{uuid4().hex}.tmp")
        try:
            with open(temporary, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self._path)
            _sync_directory(self._path.parent)
        except BaseException:
            temporary.unlink(missing_ok=True)
            try:
                self._path.unlink(missing_ok=True)
            except OSError:
                pass
            raise


def _sync_directory(directory: Path) -> None:
    """Commit the observation name as well as the bytes it points at."""

    try:
        descriptor = os.open(directory, os.O_RDONLY)
    except OSError:  # pragma: no cover - a directory we just wrote into
        return
    try:
        os.fsync(descriptor)
    except OSError:  # pragma: no cover - not every filesystem supports it
        pass
    finally:
        os.close(descriptor)


def _process_of(document: dict[str, object]) -> ProcessObservation:
    orders_enabled = document["orders_enabled"]
    if type(orders_enabled) is not bool:
        raise ValueError("observation orders_enabled must be bool")
    return ProcessObservation(
        status=ProcessStatus(str(document["status"])),
        started_at=_moment(document["started_at"]),
        last_tick_at=_optional_moment(document.get("last_tick_at")),
        stopped_at=_optional_moment(document.get("stopped_at")),
        orders_enabled=orders_enabled,
        tick_interval_seconds=_positive_number(document["tick_interval_seconds"]),
        ticks=_nonnegative_integer(document["ticks"]),
    )


def _process_value(
    process: ProcessObservation, *, captured_at: datetime
) -> ObservationValue[ProcessObservation]:
    cadence_anchor = process.last_tick_at or process.started_at
    if (
        process.status in {ProcessStatus.RUNNING, ProcessStatus.UPDATING}
        and (captured_at - cadence_anchor).total_seconds() > process.tick_interval_seconds * 3
    ):
        return ObservationValue(
            Availability.UNKNOWN,
            process,
            AvailabilityReason.RUNTIME_STALE,
        )
    return ObservationValue(Availability.AVAILABLE, process)


async def _strategies_of(runtime: Path) -> ObservationValue[tuple[StrategyObservation, ...]]:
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
                positions=tuple(_position_of(trade) for trade in owned if trade.is_open),
            )
            for strategy_id, owned in sorted(by_strategy.items())
        )
    except UnsupportedTradeStoreError:
        return ObservationValue(
            Availability.UNAVAILABLE, None, AvailabilityReason.ARTIFACT_UNSUPPORTED
        )
    except (OSError, sqlite3.DatabaseError, KeyError, TypeError, ValueError):
        return ObservationValue(Availability.UNAVAILABLE, None, AvailabilityReason.ARTIFACT_CORRUPT)
    return ObservationValue(Availability.AVAILABLE, strategies)


async def _reconciliations_of(
    runtime: Path,
) -> ObservationValue[tuple[ReconciliationObservation, ...]]:
    path = runtime / EVENT_LOG_FILE
    if not path.is_file():
        return ObservationValue(
            Availability.UNKNOWN, None, AvailabilityReason.ARTIFACT_NOT_RECORDED
        )
    try:
        # Parsed in the worker thread, not merely read there. The log holds every
        # execution event the run has emitted and only reconciliations are kept,
        # so the work is proportional to the whole file while the answer is a
        # handful of rows. On the loop that is a pause the trading tick waits
        # out -- and a reader beside the run asks far more often than one at a
        # distance, which used to skip this for the part of each interval a tick
        # was in flight.
        events = await asyncio.to_thread(_reconciliations_in, path)
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return ObservationValue(Availability.UNAVAILABLE, None, AvailabilityReason.ARTIFACT_CORRUPT)
    return ObservationValue(Availability.AVAILABLE, events)


def _reconciliations_in(path: Path) -> tuple[ReconciliationObservation, ...]:
    events: dict[str, ReconciliationObservation] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        raw = json.loads(line)
        if not isinstance(raw, dict):
            raise ValueError("event log line must be an object")
        if raw.get("kind") != "position_reconciliation_required":
            continue
        event = _reconciliation_of(raw)
        events[event.event_id] = event
    return tuple(sorted(events.values(), key=lambda event: (event.occurred_at, event.event_id)))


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


def _position_of(trade: Trade) -> PositionObservation:
    return PositionObservation(
        trade_id=_optional_nonnegative_integer(trade.id),
        instrument_id=_public_string(trade.pair),
        side=trade.side.name.lower(),
        opened_at=_aware_datetime(trade.entry_date),
        amount=_positive_number(trade.current_amount),
        average_price=_positive_number(trade.current_average_price),
        stake_amount=_positive_number(trade.current_stake_amount),
        leverage=_positive_integer(trade.leverage),
    )


def _reconciliation_of(raw: dict[str, object]) -> ReconciliationObservation:
    event_id = raw["event_id"]
    instrument_id = raw["symbol"]
    severity = raw["severity"]
    kind = raw["position_reconciliation"]
    return ReconciliationObservation(
        event_id=_public_string(event_id),
        instrument_id=_public_string(instrument_id),
        occurred_at=_moment(raw["occurred_at"]),
        severity=_public_string(severity),
        kind=_public_string(kind),
        expected_direction=_optional_string(raw.get("expected_position_direction")),
        expected_quantity=_optional_float(raw.get("expected_position_quantity")),
        observed_direction=_optional_string(raw.get("observed_position_direction")),
        observed_quantity=_optional_float(raw.get("observed_position_quantity")),
    )


def _optional_string(value: object) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise ValueError("optional observation value must be a string")


def _optional_float(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("optional observation value must be numeric")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("optional observation value must be finite")
    return result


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
        schema_version=status.schema_version,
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
    "LiveObservationReader",
    "LiveObservationSnapshot",
    "LiveObservationSource",
    "ManagedOrderObservation",
    "ObservationValue",
    "PositionObservation",
    "ProcessObservation",
    "ProcessStatus",
    "ReconciliationObservation",
    "RecordedObservation",
    "RunCounters",
    "RuntimeObservationReader",
    "RuntimeObservationRecorder",
    "SafetyObservation",
    "StrategyObservation",
    "TradeObservation",
]
