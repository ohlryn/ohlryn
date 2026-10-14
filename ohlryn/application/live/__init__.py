"""Running one live process over the public live contracts.

``ohlryn.live`` is the venue-facing library: connectors, the order lifecycle
coordinator, and the durable seams a consumer supplies. This package is the
process around it, in four layers that only ever depend downward:

**Documents** state what a run is. A live run config says what a *process* is --
which strategies, where durable state lives, how often the account is audited,
which account, whether order writes are opened at all. What a *strategy* is lives in
its own Shared Strategy config, which both execution modes read, so nothing
about a strategy is stated in two places.

**Assembly** turns those documents into a run without opening anything. Every
refusal a live process could reach in its first second is reachable here, which
is what makes ``live doctor`` answerable offline.

**The order gate** decides once, at assembly, whether this run can write at all
-- and expresses the answer as the *type* of the venue it hands downward rather
than as a flag anything could consult.

**Execution** is the process: the runner owns the lock, the venue, the
coordinator, the checkpoint and the queue of timers and events, and knows
nothing about strategies. At each moment a strategy is due it asks a
:class:`LiveHandler`. The one handler in this package is
:class:`LiveStrategyDriver`, which drives a canonical ``ohlryn.strategy``
strategy -- the only contract a strategy author writes against.

The split is what keeps the library reusable: ``ohlryn.live`` never reads an
environment variable or learns a deployment, and everything that does lives here.
"""

# ---- documents -----------------------------------------------------------
from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ohlryn.application.live.account import (
        resolve_credentials,
    )
    from ohlryn.application.live.bot_config import LiveOrderPolicy
    from ohlryn.application.live.composition import LiveComposition, compose_live_run
    from ohlryn.application.live.config import (
        LiveRunConfig,
        load_live_run_config,
    )
    from ohlryn.application.live.cost_ledger import LiveCostLedger
    from ohlryn.application.live.decrease_admission import StrategyDecreaseAdmission

    # ---- execution -----------------------------------------------------------
    from ohlryn.application.live.driven_capabilities import (
        DRIVEN_CALLBACKS,
        DRIVER_CAPABILITY,
        UNDRIVEN_CALLBACKS,
        UNDRIVEN_DECLARATIONS,
        UndrivenCapabilityError,
        preflight_driven_strategy,
        undriven_callbacks,
    )
    from ohlryn.application.live.driver import LiveStrategyDriver, decision_id
    from ohlryn.application.live.errors import (
        LiveApplicationError,
        LiveConfigError,
        LiveCredentialError,
        LivePluginError,
        LiveRuntimeLockError,
        LiveVerificationError,
        OrdersNotEnabledError,
        SafetyControlError,
        SafetyTransitionError,
    )

    # ---- the handler port -------------------------------------------------------
    from ohlryn.application.live.handler import (
        CancelOrder,
        LiveContext,
        LiveHandler,
        LiveOrderBook,
        OrderCommand,
        SubmitOrder,
    )
    from ohlryn.application.live.observation import (
        Availability,
        AvailabilityReason,
        CostReconcileObservation,
        EvidenceObservation,
        LiveObservationSnapshot,
        ManagedOrderObservation,
        ObservationValue,
        PositionObservation,
        ProcessObservation,
        ProcessStatus,
        SafetyObservation,
        StrategyObservation,
        TradeObservation,
    )

    # ---- the order gate ------------------------------------------------------
    from ohlryn.application.live.orders import (
        OrderAuthorization,
        OrderGateDecision,
        ReadOnlyExchange,
        build_venue,
        decide_order_gate,
    )
    from ohlryn.application.live.safety import (
        UNINITIALIZED_INCIDENT_ID,
        LedgerSafetyRepository,
        SafetyArtifactStatus,
        SafetyStateName,
        SafetyStatus,
    )
    from ohlryn.application.live.shared_config import (
        CLOSED_CANDLE_ONLY,
        InstrumentUniverse,
        ResolvedInstrumentUniverse,
        SharedStrategyConfig,
        StrategyDataRequirements,
        strategy_settings,
    )


__all__ = [
    "Availability",
    "AvailabilityReason",
    "CLOSED_CANDLE_ONLY",
    "CostReconcileObservation",
    "DRIVEN_CALLBACKS",
    "DRIVER_CAPABILITY",
    "UNDRIVEN_CALLBACKS",
    "UNDRIVEN_DECLARATIONS",
    "CancelOrder",
    "EvidenceObservation",
    "LiveApplicationError",
    "LiveComposition",
    "LiveConfigError",
    "LiveCostLedger",
    "LiveContext",
    "LiveCredentialError",
    "LiveOrderBook",
    "LiveObservationSnapshot",
    "LiveOrderPolicy",
    "LivePluginError",
    "LiveVerificationError",
    "LiveRunConfig",
    "LiveRuntimeLockError",
    "LiveStrategyDriver",
    "InstrumentUniverse",
    "OrderAuthorization",
    "OrderCommand",
    "OrderGateDecision",
    "OrdersNotEnabledError",
    "ManagedOrderObservation",
    "ObservationValue",
    "PositionObservation",
    "ProcessObservation",
    "ProcessStatus",
    "ReadOnlyExchange",
    "ResolvedInstrumentUniverse",
    "SafetyArtifactStatus",
    "SafetyControlError",
    "SafetyObservation",
    "SafetyStateName",
    "SafetyStatus",
    "SafetyTransitionError",
    "SharedStrategyConfig",
    "StrategyDataRequirements",
    "StrategyDecreaseAdmission",
    "SubmitOrder",
    "StrategyObservation",
    "LiveHandler",
    "TradeObservation",
    "UNINITIALIZED_INCIDENT_ID",
    "UndrivenCapabilityError",
    "build_venue",
    "compose_live_run",
    "decide_order_gate",
    "decision_id",
    "LedgerSafetyRepository",
    "load_live_run_config",
    "strategy_settings",
    "preflight_driven_strategy",
    "resolve_credentials",
    "undriven_callbacks",
]

_SOURCE_MODULES = {
    "Availability": "ohlryn.application.live.observation",
    "AvailabilityReason": "ohlryn.application.live.observation",
    "CLOSED_CANDLE_ONLY": "ohlryn.application.live.shared_config",
    "CostReconcileObservation": "ohlryn.application.live.observation",
    "DRIVEN_CALLBACKS": "ohlryn.application.live.driven_capabilities",
    "DRIVER_CAPABILITY": "ohlryn.application.live.driven_capabilities",
    "UNDRIVEN_CALLBACKS": "ohlryn.application.live.driven_capabilities",
    "UNDRIVEN_DECLARATIONS": "ohlryn.application.live.driven_capabilities",
    "CancelOrder": "ohlryn.application.live.handler",
    "EvidenceObservation": "ohlryn.application.live.observation",
    "LiveApplicationError": "ohlryn.application.live.errors",
    "LiveComposition": "ohlryn.application.live.composition",
    "LiveConfigError": "ohlryn.application.live.errors",
    "LiveCostLedger": "ohlryn.application.live.cost_ledger",
    "LiveContext": "ohlryn.application.live.handler",
    "LiveCredentialError": "ohlryn.application.live.errors",
    "LiveOrderBook": "ohlryn.application.live.handler",
    "LiveObservationSnapshot": "ohlryn.application.live.observation",
    "LiveOrderPolicy": "ohlryn.application.live.bot_config",
    "LivePluginError": "ohlryn.application.live.errors",
    "LiveVerificationError": "ohlryn.application.live.errors",
    "LiveRunConfig": "ohlryn.application.live.config",
    "LiveRuntimeLockError": "ohlryn.application.live.errors",
    "LiveStrategyDriver": "ohlryn.application.live.driver",
    "InstrumentUniverse": "ohlryn.application.live.shared_config",
    "OrderAuthorization": "ohlryn.application.live.orders",
    "OrderCommand": "ohlryn.application.live.handler",
    "OrderGateDecision": "ohlryn.application.live.orders",
    "OrdersNotEnabledError": "ohlryn.application.live.errors",
    "ManagedOrderObservation": "ohlryn.application.live.observation",
    "ObservationValue": "ohlryn.application.live.observation",
    "PositionObservation": "ohlryn.application.live.observation",
    "ProcessObservation": "ohlryn.application.live.observation",
    "ProcessStatus": "ohlryn.application.live.observation",
    "ReadOnlyExchange": "ohlryn.application.live.orders",
    "ResolvedInstrumentUniverse": "ohlryn.application.live.shared_config",
    "SafetyArtifactStatus": "ohlryn.application.live.safety",
    "SafetyControlError": "ohlryn.application.live.errors",
    "SafetyObservation": "ohlryn.application.live.observation",
    "SafetyStateName": "ohlryn.application.live.safety",
    "SafetyStatus": "ohlryn.application.live.safety",
    "SafetyTransitionError": "ohlryn.application.live.errors",
    "SharedStrategyConfig": "ohlryn.application.live.shared_config",
    "StrategyDataRequirements": "ohlryn.application.live.shared_config",
    "StrategyDecreaseAdmission": "ohlryn.application.live.decrease_admission",
    "SubmitOrder": "ohlryn.application.live.handler",
    "StrategyObservation": "ohlryn.application.live.observation",
    "LiveHandler": "ohlryn.application.live.handler",
    "TradeObservation": "ohlryn.application.live.observation",
    "UNINITIALIZED_INCIDENT_ID": "ohlryn.application.live.safety",
    "UndrivenCapabilityError": "ohlryn.application.live.driven_capabilities",
    "build_venue": "ohlryn.application.live.orders",
    "compose_live_run": "ohlryn.application.live.composition",
    "decide_order_gate": "ohlryn.application.live.orders",
    "decision_id": "ohlryn.application.live.driver",
    "LedgerSafetyRepository": "ohlryn.application.live.safety",
    "load_live_run_config": "ohlryn.application.live.config",
    "strategy_settings": "ohlryn.application.live.shared_config",
    "preflight_driven_strategy": "ohlryn.application.live.driven_capabilities",
    "resolve_credentials": "ohlryn.application.live.account",
    "undriven_callbacks": "ohlryn.application.live.driven_capabilities",
}


def __getattr__(name: str) -> Any:
    module_name = _SOURCE_MODULES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
