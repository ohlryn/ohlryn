"""Assembling one live run, and stopping before anything is opened.

Assembling is the whole preflight. Everything a run refuses before its first
tick -- a config field it does not read, a plugin that will not import, a
strategy that does not answer the calls the loop makes, an environment variable
the deployment forgot, a release lock that is not this engine's -- is decided by
putting the run together. So ``live doctor`` is this function followed by a
report, and ``live run`` is this function followed by opening what it named.

Nothing here opens a socket, takes a lock, writes a file or calls
``initialize``. That is what makes the same code answerable offline.
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from dataclasses import dataclass

from ohlryn.application.live.account import (
    LiveAccountProfile,
    load_live_account_profile,
    resolve_credentials,
)
from ohlryn.application.live.config import LiveRunConfig, LiveStrategyDeclaration
from ohlryn.application.live.errors import LiveConfigError, LivePluginError
from ohlryn.application.live.orders import (
    OrderGateDecision,
    build_venue,
    decide_order_gate,
    missing_credentials,
)
from ohlryn.application.live.plugins import call_plugin, load_plugin, plugin_path
from ohlryn.application.live.release_lock import ReleaseLock, load_release_lock
from ohlryn.application.live.strategy import LiveStrategy, is_live_strategy
from ohlryn.live import IExchange, Secret

# Venues this package ships a connector for. A profile that names one of these
# needs no plugin; anything else states its own ``connector`` reference, which
# is what lets a consumer bring a venue Ohlryn has never heard of.
_BUILTIN_VENUES: Mapping[str, str] = {
    "binance": "ohlryn.live:BinanceFuturesClient",
    "bybit": "ohlryn.live:BybitFuturesClient",
}


@dataclass(frozen=True, slots=True)
class LiveComposition:
    """One assembled live run, before any resource has been acquired."""

    config: LiveRunConfig
    profile: LiveAccountProfile
    venue: IExchange
    venue_reference: str
    strategies: tuple[LiveStrategy, ...]
    gate: OrderGateDecision
    release_lock: ReleaseLock | None
    #: What the connector said about the endpoint it opened: ``True`` on a
    #: rehearsal one, ``False`` explicitly not, ``None`` where it does not say.
    #: Read from the connector itself, before it is wrapped -- a read-only view
    #: forwards no such attribute, so asking the composed venue would report
    #: every run as unconfirmed.
    testnet_confirmed: bool | None


def compose_live_run(
    config: LiveRunConfig, *, command_requested_orders: bool = False
) -> LiveComposition:
    """Put one live run together without starting it."""

    profile = load_live_account_profile(config.account_profile)
    release_lock = _release_lock(config)
    gate = decide_order_gate(
        account_id=profile.account_id,
        config_requested=config.orders.requested,
        command_requested=command_requested_orders,
        release_semantic_fingerprint=(
            None if release_lock is None else release_lock.semantic_fingerprint
        ),
    )

    credentials = resolve_credentials(profile)
    reference = _venue_reference(config, profile)
    with plugin_path(config.workspace):
        delegate = _venue(reference, credentials, testnet=config.testnet)
        strategies = tuple(_strategy(declaration) for declaration in config.strategies)

    return LiveComposition(
        config=config,
        profile=profile,
        venue=build_venue(delegate, gate.authorization),
        venue_reference=reference,
        strategies=strategies,
        gate=gate,
        release_lock=release_lock,
        testnet_confirmed=_testnet_confirmation(delegate),
    )


def _release_lock(config: LiveRunConfig) -> ReleaseLock | None:
    """Read the lock whenever one is declared, whether or not writes are asked for.

    Reading it on a read-only run is the point: an operator finds out that the
    lock is stale on the safe run rather than on the one that would have traded.
    """

    if config.orders.release_lock is None:
        return None
    return load_release_lock(config.orders.release_lock)


def _venue_reference(config: LiveRunConfig, profile: LiveAccountProfile) -> str:
    if config.connector is not None:
        return config.connector
    builtin = _BUILTIN_VENUES.get(profile.exchange)
    if builtin is None:
        raise LiveConfigError(
            f"no connector ships for exchange {profile.exchange!r}; "
            f"state one as the live config's connector, or use one of "
            f"{sorted(_BUILTIN_VENUES)}"
        )
    return builtin


def _venue(reference: str, credentials: Mapping[str, Secret], *, testnet: bool) -> IExchange:
    """Build the connector, asking for a rehearsal endpoint only when one is stated.

    ``testnet`` is passed through rather than translated, because which venues
    publish a rehearsal endpoint is the connector's knowledge, not this layer's.
    Whether a connector *can* be asked is read from its own signature before the
    call, so "this venue has no testnet" stays a different refusal from "this
    connector failed to build" -- telling an operator to drop ``venue.testnet``
    is advice that moves the run to production, and it must not be the answer to
    an unrelated fault.
    """

    factory = load_plugin(reference, label="live connector")
    if not callable(factory):
        raise LivePluginError(f"live connector {reference!r} is not callable")
    if testnet and not _accepts_testnet(factory):
        raise LivePluginError(
            f"live connector {reference!r} publishes no testnet endpoint to ask for; "
            "drop venue.testnet only if you mean to reach the venue's live endpoint, "
            "or state a connector that has a rehearsal one"
        )
    keywords: dict[str, object] = {**credentials}
    if testnet:
        keywords["testnet"] = True
    try:
        venue = factory(**keywords)
    except Exception as exc:  # noqa: BLE001 - the reference is the useful context
        raise LivePluginError(
            f"live connector {reference!r} failed to build: "
            f"{_without_credentials(str(exc), credentials)}"
        ) from None
    if not isinstance(venue, IExchange):
        raise LivePluginError(f"live connector {reference!r} did not build an IExchange")
    if testnet and getattr(venue, "testnet", None) is False:
        # It took the argument and did not act on it. Nothing downstream would
        # notice, and the operator asked for the one property that decides
        # whether a mistake costs money.
        raise LivePluginError(
            f"live connector {reference!r} accepted venue.testnet and reports it is not "
            "on a testnet endpoint"
        )
    absent = missing_credentials(venue, credentials)
    if absent:
        raise LiveConfigError(
            f"venue {venue.name!r} requires the credentials {list(absent)}, "
            "which the account profile does not name"
        )
    return venue


def _accepts_testnet(factory: object) -> bool:
    """Whether this connector can be asked for a rehearsal endpoint at all.

    Read from the factory rather than from a table here, so a consumer's own
    connector answers for itself. A factory whose signature cannot be read, or
    that takes arbitrary keywords, is given the benefit of the doubt and
    answered by the post-condition after it is built instead.
    """

    try:
        parameters = inspect.signature(factory).parameters  # type: ignore[arg-type]
    except (TypeError, ValueError):  # pragma: no cover - builtins and C callables
        return True
    if any(parameter.kind is parameter.VAR_KEYWORD for parameter in parameters.values()):
        return True
    return "testnet" in parameters


def _testnet_confirmation(venue: IExchange) -> bool | None:
    """Whether the built connector says it is on a rehearsal endpoint.

    ``None`` where it does not report one either way, which is the honest answer
    for a venue Ohlryn has never seen: the run asked, and nothing can confirm
    what it got.
    """

    reported = getattr(venue, "testnet", None)
    return reported if type(reported) is bool else None


#: Below this length a value is not searched for in a refusal. A one- or
#: two-character "secret" is a fixture rather than a credential, and matching it
#: would redact the message instead of the secret.
_SHORTEST_SEARCHABLE_CREDENTIAL = 6


def _without_credentials(message: str, credentials: Mapping[str, Secret]) -> str:
    """Take any resolved credential back out of text that is about to be printed.

    A connector is third-party code, and one that formats its own key into the
    exception it raises would otherwise put a live credential on stdout by way
    of ``live doctor``. This cannot make such a connector safe -- it can only
    stop this package from being the thing that prints it.
    """

    for secret in credentials.values():
        value = secret.reveal()
        if len(value) >= _SHORTEST_SEARCHABLE_CREDENTIAL:
            message = message.replace(value, "<redacted>")
    return message


def _strategy(declaration: LiveStrategyDeclaration) -> LiveStrategy:
    label = f"strategy {declaration.strategy_id!r}"
    strategy = call_plugin(
        declaration.loader,
        label=label,
        strategy_id=declaration.strategy_id,
        params=declaration.params,
        instrument_ids=declaration.instrument_ids,
    )
    if not is_live_strategy(strategy):
        raise LivePluginError(
            f"{label} built {type(strategy).__name__}, which does not answer the live "
            "strategy contract: it needs a strategy_id and start, on_tick and stop"
        )
    if strategy.strategy_id != declaration.strategy_id:
        raise LivePluginError(
            f"{label} reports strategy_id {strategy.strategy_id!r}, "
            "which is not the id the config declared"
        )
    return strategy


__all__ = ["LiveComposition", "compose_live_run"]
