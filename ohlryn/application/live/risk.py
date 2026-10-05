"""Public policy input/output port; the runner retains all execution authority."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from ohlryn.application.live.monitoring import AccountMonitorObservation
from ohlryn.application.live.observation import ObservationValue
from ohlryn.models.trade import Trade

#: Where a live strategy's sizing capital comes from: its weighted share of the
#: account's wallet balance (unrealized profit excluded), re-read with the
#: account. ``basis_at`` is when that balance was last applied.
CAPITAL_SOURCE = "account_wallet_times_weight"


@dataclass(frozen=True, slots=True)
class LiveStrategyRiskInput:
    strategy_id: str
    trades: tuple[Trade, ...]
    capital: float | None
    basis_at: datetime | None
    capital_source: str = CAPITAL_SOURCE


@dataclass(frozen=True, slots=True)
class LiveRiskObservation:
    now: datetime
    account: ObservationValue[AccountMonitorObservation]
    strategies: tuple[LiveStrategyRiskInput, ...]
    account_as_of: datetime | None = None


@dataclass(frozen=True, slots=True)
class LiveRiskDecision:
    strategy_id: str
    enabled: bool
    state: Literal["normal", "defensive", "blocked"] | None
    entry_scale: float
    should_close: bool
    as_of: datetime
    current_value: float | None = None
    peak_value: float | None = None
    drawdown_pct: float | None = None
    reason: str | None = None
    reference_as_of: datetime | None = None
    defensive_trigger_pct: float | None = None
    cb_trigger_pct: float | None = None
    cb_resume_pct: float | None = None
    ref_data_end: str | None = None
    ref_generated_at: str | None = None


class LiveRiskService(Protocol):
    async def observe(self, observation: LiveRiskObservation) -> Sequence[LiveRiskDecision]:
        """Return exactly one decision per configured strategy without executing orders."""
        ...
