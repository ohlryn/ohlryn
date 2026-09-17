"""Public read-only allocation strategy and planning kernel."""

from .context import (
    AllocationContext,
    AllocationValidationError,
    IAllocationStrategy,
    WeightValue,
    compute_allocation_signal,
    validate_target_weights,
)
from .models import (
    AccountSnapshot,
    AllocationSignal,
    DryRunPlan,
    ForcedDefense,
    HoldingSnapshot,
    OpenOrderSnapshot,
    PlannedOrder,
    PlannedOrderSide,
    PlanStatus,
)
from .planner import build_dry_run_plan

__all__ = [
    "AccountSnapshot",
    "AllocationContext",
    "AllocationSignal",
    "AllocationValidationError",
    "DryRunPlan",
    "ForcedDefense",
    "HoldingSnapshot",
    "IAllocationStrategy",
    "OpenOrderSnapshot",
    "PlanStatus",
    "PlannedOrder",
    "PlannedOrderSide",
    "WeightValue",
    "build_dry_run_plan",
    "compute_allocation_signal",
    "validate_target_weights",
]
