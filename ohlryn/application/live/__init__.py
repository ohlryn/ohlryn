"""Running one live process over the public live contracts.

``ohlryn.live`` is the venue-facing library: connectors, the order lifecycle
coordinator, and the durable seams a consumer supplies. This package is the
process around it, in four layers that only ever depend downward:

**Documents** state what a run is. A live run config says what a *process* is --
which strategies, where durable state lives, how often a tick fires, which
account, whether order writes are opened at all. What a *strategy* is lives in
its own Shared Strategy config, which both execution modes read, so nothing
about a strategy is stated in two places.

**Assembly** turns those documents into a run without opening anything. Every
refusal a live process could reach in its first second is reachable here, which
is what makes ``live doctor`` answerable offline.

**The order gate** decides once, at assembly, whether this run can write at all
-- and expresses the answer as the *type* of the venue it hands downward rather
than as a flag anything could consult.

**Execution** is the process: the runner owns the lock, the venue, the
coordinator, the checkpoint and the cadence, and knows nothing about strategies.
Once per tick it asks a :class:`TickHandler`. The one handler in this package is
:class:`LiveStrategyDriver`, which drives a canonical ``ohlryn.strategy``
strategy -- the only contract a strategy author writes against.

The split is what keeps the library reusable: ``ohlryn.live`` never reads an
environment variable or learns a deployment, and everything that does lives here.
"""

# ---- documents -----------------------------------------------------------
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
from ohlryn.application.live.observation import (
    Availability,
    AvailabilityReason,
    CostReconcileObservation,
    EvidenceObservation,
    LiveObservationReader,
    LiveObservationSnapshot,
    ManagedOrderObservation,
    ObservationValue,
    PositionObservation,
    ProcessObservation,
    ProcessStatus,
    ReconciliationObservation,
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
    FileSafetyRepository,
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

# ---- the tick port -------------------------------------------------------
from ohlryn.application.live.tick import (
    CancelOrder,
    LiveContext,
    LiveOrderBook,
    OrderCommand,
    SubmitOrder,
    TickHandler,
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
    "LiveObservationReader",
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
    "ReconciliationObservation",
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
    "TickHandler",
    "TradeObservation",
    "UNINITIALIZED_INCIDENT_ID",
    "UndrivenCapabilityError",
    "build_venue",
    "compose_live_run",
    "decide_order_gate",
    "decision_id",
    "FileSafetyRepository",
    "load_live_run_config",
    "strategy_settings",
    "preflight_driven_strategy",
    "resolve_credentials",
    "undriven_callbacks",
]
