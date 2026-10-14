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
from ohlryn.application.live.performance import (
    CumulativePerformancePoint,
    LivePerformance,
    PerformanceBreakdown,
    PeriodPerformance,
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
    last_heartbeat_at: datetime | None
    stopped_at: datetime | None
    orders_enabled: bool
    heartbeat_interval_seconds: float
    heartbeats: int
    order_mode: Literal["disabled", "paper", "enabled"]


class SafetyDTO(_DTO):
    artifact_status: str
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


class StopProtectionDTO(_DTO):
    requested_quantity: float
    confirmed_quantity: float
    unprotected_quantity: float
    excess_quantity: float
    unknown: bool
    last_confirmed_at: datetime | None


class PositionDTO(_DTO):
    trade_id: int | None
    instrument_id: str
    side: str
    opened_at: datetime
    amount: float
    average_price: float
    stake_amount: float
    leverage: int
    stop_protection: StopProtectionDTO | None = None


class StrategyDTO(_DTO):
    strategy_id: str
    trades: tuple[TradeDTO, ...]
    positions: tuple[PositionDTO, ...]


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
    costs: ObservationValueDTO[CostReconcileDTO]


class PerformanceBreakdownDTO(_DTO):
    instrument_id: str | None
    strategy_id: str | None
    trade_count: int
    win_count: int
    loss_count: int
    gross_realized_pnl: float
    commission: ObservationValueDTO[float]
    funding: ObservationValueDTO[float]
    net_realized_pnl: ObservationValueDTO[float]

    @classmethod
    def from_observation(cls, value: PerformanceBreakdown) -> PerformanceBreakdownDTO:
        return cls.model_validate(value)


class CumulativePerformancePointDTO(_DTO):
    trade_id: int
    at: datetime
    gross_realized_pnl: float
    net_realized_pnl: ObservationValueDTO[float]

    @classmethod
    def from_observation(cls, value: CumulativePerformancePoint) -> CumulativePerformancePointDTO:
        return cls.model_validate(value)


class PeriodPerformanceDTO(_DTO):
    period: str
    trade_count: int
    gross_realized_pnl: float
    net_realized_pnl: ObservationValueDTO[float]

    @classmethod
    def from_observation(cls, value: PeriodPerformance) -> PeriodPerformanceDTO:
        return cls.model_validate(value)


class PerformanceDTO(_DTO):
    closed_trade_count: int
    open_trade_count: int
    win_count: int
    loss_count: int
    win_rate: float | None
    profit_factor: float | None
    gross_realized_pnl: float
    commission: ObservationValueDTO[float]
    funding: ObservationValueDTO[float]
    net_realized_pnl: ObservationValueDTO[float]
    return_on_baseline: ObservationValueDTO[float]
    first_trade_at: datetime | None
    last_trade_at: datetime | None
    per_instrument: tuple[PerformanceBreakdownDTO, ...]
    per_strategy: tuple[PerformanceBreakdownDTO, ...]
    cumulative: tuple[CumulativePerformancePointDTO, ...]
    daily: tuple[PeriodPerformanceDTO, ...]

    @classmethod
    def from_observation(cls, value: LivePerformance) -> PerformanceDTO:
        return cls.model_validate(value)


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


__all__ = [
    "EvidenceDTO",
    "ManagedOrderDTO",
    "ObservationValueDTO",
    "PositionDTO",
    "PerformanceBreakdownDTO",
    "PerformanceDTO",
    "CumulativePerformancePointDTO",
    "ProcessDTO",
    "SafetyDTO",
    "SnapshotDTO",
    "StopProtectionDTO",
    "StrategyDTO",
    "TradeDTO",
]
