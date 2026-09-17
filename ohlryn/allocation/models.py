"""Value objects returned by the read-only allocation kernel."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum


class PlanStatus(StrEnum):
    """Outcome of a side-effect-free planning attempt."""

    READY = "ready"
    NO_TRADE = "no_trade"
    BLOCKED = "blocked"


class PlannedOrderSide(StrEnum):
    """Direction of an order intent; this type has no submission behavior."""

    BUY = "BUY"
    SELL = "SELL"


@dataclass(frozen=True)
class HoldingSnapshot:
    """One integer holding marked in the account currency."""

    symbol: str
    quantity: int
    mark_price: Decimal


@dataclass(frozen=True)
class OpenOrderSnapshot:
    """Evidence of an existing order that must block a new plan."""

    symbol: str
    side: PlannedOrderSide
    quantity: int


@dataclass(frozen=True)
class AccountSnapshot:
    """Read-only cash, holding, and open-order evidence for one account."""

    account_fingerprint: str
    cash_usd: Decimal
    holdings: tuple[HoldingSnapshot, ...] = ()
    open_orders: tuple[OpenOrderSnapshot, ...] = ()

    @property
    def account_nav(self) -> Decimal:
        """Return cash plus marked holding value without float conversion."""
        return self.cash_usd + sum(
            (holding.mark_price * holding.quantity for holding in self.holdings),
            start=Decimal("0"),
        )


@dataclass(frozen=True)
class PlannedOrder:
    """One integer delta emitted for review, never for submission."""

    symbol: str
    side: PlannedOrderSide
    quantity: int
    reference_price: Decimal
    estimated_notional: Decimal


@dataclass(frozen=True)
class DryRunPlan:
    """Deterministic result of planning against one account snapshot."""

    status: PlanStatus
    account_nav: Decimal
    deployable_nav: Decimal
    target_quantities: Mapping[str, int]
    orders: tuple[PlannedOrder, ...]
    estimated_residual_cash_usd: Decimal
    intent_hash: str
    block_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class AllocationSignal:
    """Validated target weights computed at a completed period boundary."""

    signal_date: datetime
    data_cutoff: datetime
    target_weights: Mapping[str, Decimal]
