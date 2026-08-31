"""Versioned transport DTOs for the read-only observation API."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from ohlryn.application.live.observation import (
    Availability,
    AvailabilityReason,
    LiveObservationSnapshot,
)


class _DTO(BaseModel):
    model_config = ConfigDict(from_attributes=True, frozen=True, extra="forbid")


class ObservationValueDTO[V](_DTO):
    availability: Availability
    reason: AvailabilityReason | None
    value: V | None


class ProcessDTO(_DTO):
    status: str
    started_at: datetime
    last_tick_at: datetime | None
    stopped_at: datetime | None
    orders_enabled: bool
    tick_interval_seconds: float
    ticks: int


class SafetyDTO(_DTO):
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


class ManagedOrderDTO(_DTO):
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
    reduce_only: bool
    created_at: datetime
    updated_at: datetime


class TradeDTO(_DTO):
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
    actual_fee: ObservationValueDTO[float]


class PositionDTO(_DTO):
    trade_id: int | None
    instrument_id: str
    side: str
    opened_at: datetime
    amount: float
    average_price: float
    stake_amount: float
    leverage: int


class StrategyDTO(_DTO):
    strategy_id: str
    trades: tuple[TradeDTO, ...]
    positions: tuple[PositionDTO, ...]


class ReconciliationDTO(_DTO):
    event_id: str
    instrument_id: str
    occurred_at: datetime
    severity: str
    kind: str
    expected_direction: str | None
    expected_quantity: float | None
    observed_direction: str | None
    observed_quantity: float | None


class CostReconcileDTO(_DTO):
    pending: int
    failed: int
    unavailable: int
    unmatched: int
    orphan: int
    last_success_at: datetime | None


class EvidenceDTO(_DTO):
    refused: int
    limit_breaches: int
    submitted: int
    cancelled: int
    suppressed: int
    unmanaged_orders: int
    reconciliations: ObservationValueDTO[tuple[ReconciliationDTO, ...]]
    costs: ObservationValueDTO[CostReconcileDTO]


class SnapshotDTO(_DTO):
    """The complete v1 answer for one registered runtime."""

    api_version: Literal["v1"] = "v1"
    runtime_id: str
    revision: str
    captured_at: datetime
    safety: SafetyDTO
    process: ObservationValueDTO[ProcessDTO]
    orders: ObservationValueDTO[tuple[ManagedOrderDTO, ...]]
    strategies: ObservationValueDTO[tuple[StrategyDTO, ...]]
    evidence: ObservationValueDTO[EvidenceDTO]

    @classmethod
    def from_observation(cls, runtime_id: str, snapshot: LiveObservationSnapshot) -> SnapshotDTO:
        return cls.model_validate(
            {
                "runtime_id": runtime_id,
                "revision": snapshot.revision,
                "captured_at": snapshot.captured_at,
                "safety": snapshot.safety,
                "process": snapshot.process,
                "orders": snapshot.orders,
                "strategies": snapshot.strategies,
                "evidence": snapshot.evidence,
            }
        )


class SnapshotMessageDTO(_DTO):
    type: Literal["snapshot"] = "snapshot"
    snapshot: SnapshotDTO


class DeltaChangesDTO(_DTO):
    safety: SafetyDTO | None = None
    process: ObservationValueDTO[ProcessDTO] | None = None
    orders: ObservationValueDTO[tuple[ManagedOrderDTO, ...]] | None = None
    strategies: ObservationValueDTO[tuple[StrategyDTO, ...]] | None = None
    evidence: ObservationValueDTO[EvidenceDTO] | None = None


class DeltaMessageDTO(_DTO):
    type: Literal["delta"] = "delta"
    api_version: Literal["v1"] = "v1"
    runtime_id: str
    from_revision: str
    revision: str
    captured_at: datetime
    changes: DeltaChangesDTO


def delta_between(previous: SnapshotDTO, current: SnapshotDTO) -> DeltaMessageDTO:
    """Return only sections changed between two application revisions."""

    changed = {
        name: getattr(current, name) if getattr(previous, name) != getattr(current, name) else None
        for name in ("safety", "process", "orders", "strategies", "evidence")
    }
    return DeltaMessageDTO(
        runtime_id=current.runtime_id,
        from_revision=previous.revision,
        revision=current.revision,
        captured_at=current.captured_at,
        changes=DeltaChangesDTO(**changed),
    )


__all__ = [
    "EvidenceDTO",
    "DeltaChangesDTO",
    "DeltaMessageDTO",
    "ManagedOrderDTO",
    "ObservationValueDTO",
    "PositionDTO",
    "ProcessDTO",
    "ReconciliationDTO",
    "SafetyDTO",
    "SnapshotDTO",
    "SnapshotMessageDTO",
    "StrategyDTO",
    "TradeDTO",
    "delta_between",
]
