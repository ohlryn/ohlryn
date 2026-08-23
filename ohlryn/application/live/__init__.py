"""Running one live process over the public live contracts.

``ohlryn.live`` is the venue-facing library: connectors, the order lifecycle
coordinator, and the durable seams a consumer supplies. This package is the
process around it -- the composition root that reads a config, binds an
account's environment references to secret values, loads external strategies
and adapters, decides whether order writes are opened at all, and owns startup,
the tick loop, shutdown and restart recovery.

The split is what keeps the library reusable: ``ohlryn.live`` never reads an
environment variable or learns a deployment, and everything that does lives
here.
"""

from ohlryn.application.live.account import (
    LiveAccountProfile,
    load_live_account_profile,
    resolve_credentials,
)
from ohlryn.application.live.composition import LiveComposition, compose_live_run
from ohlryn.application.live.config import (
    LiveOrderSettings,
    LiveRunConfig,
    LiveRuntimeSettings,
    LiveStrategyDeclaration,
    load_live_run_config,
)
from ohlryn.application.live.errors import (
    LiveApplicationError,
    LiveConfigError,
    LiveCredentialError,
    LivePluginError,
    LiveReleaseLockError,
    LiveRuntimeLockError,
    OrdersNotEnabledError,
)
from ohlryn.application.live.orders import (
    OrderAuthorization,
    OrderGateDecision,
    ReadOnlyExchange,
    build_venue,
    decide_order_gate,
)
from ohlryn.application.live.release_lock import ReleaseLock, load_release_lock
from ohlryn.application.live.strategy import (
    CancelOrder,
    LiveContext,
    LiveOrderBook,
    LiveStrategy,
    OrderCommand,
    SubmitOrder,
)

__all__ = [
    "CancelOrder",
    "LiveAccountProfile",
    "LiveApplicationError",
    "LiveComposition",
    "LiveConfigError",
    "LiveContext",
    "LiveCredentialError",
    "LiveOrderBook",
    "LiveOrderSettings",
    "LivePluginError",
    "LiveReleaseLockError",
    "LiveRunConfig",
    "LiveRuntimeLockError",
    "LiveRuntimeSettings",
    "LiveStrategy",
    "LiveStrategyDeclaration",
    "OrderAuthorization",
    "OrderCommand",
    "OrderGateDecision",
    "OrdersNotEnabledError",
    "ReadOnlyExchange",
    "ReleaseLock",
    "SubmitOrder",
    "build_venue",
    "compose_live_run",
    "decide_order_gate",
    "load_live_account_profile",
    "load_live_run_config",
    "load_release_lock",
    "resolve_credentials",
]
