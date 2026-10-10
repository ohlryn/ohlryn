"""Validated access to Ohlryn's machine-readable capability manifest."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from importlib.resources import files
from types import MappingProxyType
from typing import Any


class CapabilityState(StrEnum):
    """Delivery or ownership state of a public capability identifier."""

    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    PRIVATE_EXTENSION = "private-extension"


KNOWN_CAPABILITY_IDS = frozenset(
    {
        "account.instrument",
        "backtest.event_driven",
        "calendar.trading",
        "capability.preflight",
        "config.backtest_spec",
        "cost.model",
        "data.candle_frame",
        "live.strategy_driver",
        "loader.workspace",
        "margin.cash",
        "margin.cross",
        "margin.isolated",
        "migration.vector_legacy_adapter",
        "randomness.seeded",
        "report.run_artifact",
        "rust.strategy_backend",
        "strategy.callback.entry_control",
        "strategy.callback.grid",
        "strategy.callback.lifecycle",
        "strategy.callback.orders",
        "strategy.callback.position_adjustment",
        "strategy.callback.portfolio",
        "strategy.callback.ranking",
        "strategy.callback.risk_exit",
        "strategy.callback.signals",
        "strategy.contract",
        "strategy.domain_types",
        "strategy.filters",
        "strategy.import_identity",
        "strategy.production_catalog",
        "strategy.service_protocols",
        "wfa.fitness.standard",
        "wfa.neighbor_selection",
        "wfa.orchestration",
        "wfa.windows",
    }
)

_STRATEGY_CALLBACK_GROUPS = {
    "strategy.callback.lifecycle": ("bot_start", "bot_end"),
    "strategy.callback.entry_control": (
        "confirm_trade_entry",
        "custom_stake_amount",
        "long_entry_target",
        "short_entry_target",
    ),
    "strategy.callback.orders": ("get_entry_order", "get_exit_order", "get_adjust_order"),
    "strategy.callback.risk_exit": (
        "custom_exit",
        "custom_stop_loss",
        "custom_take_profit",
        "after_close_position",
    ),
    "strategy.callback.grid": ("grid_entries",),
    "strategy.callback.ranking": ("rank_candidates",),
    "strategy.callback.portfolio": (
        "portfolio_request",
        "portfolio_weights",
        "portfolio_rebalance_due",
    ),
}


# Names the contract once carried and has since dropped, mapped to the capability
# that would have to exist for them to mean anything. A dropped name is not the
# same as an absent one: source written against the older shape still defines it,
# and because nothing calls it any more that code is unreachable rather than
# wrong. Detecting the definition is what turns the removal into a refusal.
_RETIRED_CALLBACKS = {"apply_filters": "strategy.filters"}

# Declarations the contract once read and now takes from somewhere else, mapped to
# where the value lives instead. Unlike a retired callback nothing became
# unavailable: the number moved. A class still carrying it would otherwise run on
# whatever its settings say while its source reads as though the attribute
# decided, so the refusal says where to move it rather than which capability is
# missing.
_RETIRED_DECLARATIONS = {
    "warmup_bars": (
        "the history a run loads before its start is the strategy's "
        "required_history_bars setting, stated beside timeframe in its config; "
        "remove warmup_bars and state that value as required_history_bars for "
        "the primary timeframe"
    ),
    **dict.fromkeys(
        ("checkpoint_state_version", "export_backtest_state", "restore_backtest_state"),
        "a backtest checkpoint carries no strategy state; the engine makes one only "
        "when nothing the strategy owns changed after bot_start(), so remove it and "
        "keep what must last across runs in the repository or the portfolio "
        "decision's state",
    ),
}


class ManifestValidationError(ValueError):
    """Raised when a capability manifest has an unknown shape or value."""


class UnknownCapabilityError(LookupError):
    """Raised when a caller requests a capability absent from the manifest."""


class UnavailableCapabilityError(RuntimeError):
    """Raised when a known capability cannot be provided by public Ohlryn."""


class RetiredDeclarationError(UnavailableCapabilityError):
    """Raised when a strategy declares a contract member the engine no longer reads.

    A capability refusal, so every boundary that answers one answers this, but
    with the place the value moved to instead of a capability name.
    """


@dataclass(frozen=True, slots=True)
class Capability:
    """One validated capability declaration."""

    state: CapabilityState
    notes: str


@dataclass(frozen=True, slots=True)
class CapabilityManifest:
    """Immutable, validated startup view of public capability states."""

    capabilities: Mapping[str, Capability]

    def state_for(self, capability: str) -> CapabilityState:
        try:
            return self.capabilities[capability].state
        except KeyError as exc:
            raise UnknownCapabilityError(f"Unknown capability: {capability}") from exc

    def require(self, requested: Iterable[str]) -> None:
        capability_states = {
            capability: self.state_for(capability) for capability in sorted(set(requested))
        }
        for capability, state in capability_states.items():
            if state is not CapabilityState.SUPPORTED:
                raise UnavailableCapabilityError(
                    f"Capability {capability!r} is {state.value}; execution cannot continue"
                )


def validate_capability_manifest(payload: Any) -> CapabilityManifest:
    """Validate untrusted JSON data and return an immutable manifest."""

    if not isinstance(payload, dict):
        raise ManifestValidationError("capability manifest must be an object")
    if set(payload) != {"capabilities"}:
        raise ManifestValidationError("capability manifest keys must be exactly capabilities")
    entries = payload["capabilities"]
    if not isinstance(entries, dict) or not entries:
        raise ManifestValidationError("capabilities must be a non-empty object")
    capability_ids = set(entries)
    if capability_ids != KNOWN_CAPABILITY_IDS:
        unknown = sorted(capability_ids - KNOWN_CAPABILITY_IDS)
        missing = sorted(KNOWN_CAPABILITY_IDS - capability_ids)
        raise ManifestValidationError(
            f"capability IDs must match the known registry; unknown={unknown}, missing={missing}"
        )

    validated: dict[str, Capability] = {}
    for name, declaration in entries.items():
        if not isinstance(name, str) or not name:
            raise ManifestValidationError("capability names must be non-empty strings")
        if not isinstance(declaration, dict) or set(declaration) != {"state", "notes"}:
            raise ManifestValidationError(
                f"capability {name!r} must contain exactly state and notes"
            )
        raw_state = declaration["state"]
        try:
            state = CapabilityState(raw_state)
        except (TypeError, ValueError) as exc:
            raise ManifestValidationError(
                f"capability {name!r} has unknown state {raw_state!r}"
            ) from exc
        notes = declaration["notes"]
        if not isinstance(notes, str) or not notes:
            raise ManifestValidationError(f"capability {name!r} notes must be a non-empty string")
        validated[name] = Capability(state=state, notes=notes)

    return CapabilityManifest(capabilities=MappingProxyType(validated))


def load_capability_manifest() -> CapabilityManifest:
    """Load and validate the manifest bundled with the installed package."""

    manifest_path = files("ohlryn.strategy").joinpath("capabilities.json")
    return validate_capability_manifest(json.loads(manifest_path.read_text(encoding="utf-8")))


def require_capabilities(requested: Iterable[str]) -> None:
    """Fail fast unless every requested capability is publicly supported."""

    load_capability_manifest().require(requested)


def _validated_required_capabilities(value: Any) -> frozenset[str]:
    if type(value) is not frozenset or any(
        type(capability) is not str or not capability or capability.strip() != capability
        for capability in value
    ):
        raise ManifestValidationError(
            "strategy required_capabilities must be an exact frozenset of "
            "non-empty capability identifiers"
        )
    return value


def capabilities_for_strategy_type(strategy_type: type[Any]) -> frozenset[str]:
    """Infer execution capabilities used by a strategy subclass.

    The required signal capability is unconditional because every executable
    strategy implements the three abstract signal callbacks. Optional callback
    groups are inferred from overrides and their enabling class attributes.
    Strategies may add engine capabilities through ``required_capabilities``.
    """

    from .base import IStrategy

    if not isinstance(strategy_type, type) or not issubclass(strategy_type, IStrategy):
        raise TypeError("strategy_type must be an IStrategy subclass")

    required = {
        "strategy.contract",
        "strategy.callback.signals",
    }
    for capability, method_names in _STRATEGY_CALLBACK_GROUPS.items():
        if any(
            getattr(strategy_type, name) is not getattr(IStrategy, name) for name in method_names
        ):
            required.add(capability)

    if strategy_type.position_adjustment_enable or (
        strategy_type.adjust_trade_position is not IStrategy.adjust_trade_position
    ):
        required.add("strategy.callback.position_adjustment")
    if strategy_type.max_open_trades is not None:
        required.add("strategy.callback.ranking")
    for name, capability in _RETIRED_CALLBACKS.items():
        # The contract no longer declares the name, so defining it at all is the
        # override; there is no inherited default to compare against.
        if hasattr(strategy_type, name):  # inherited or declared here alike
            required.add(capability)

    required.update(_validated_required_capabilities(strategy_type.required_capabilities))
    return frozenset(required)


def capabilities_for_strategy(strategy: object) -> frozenset[str]:
    """Infer type-level and constructor-level capabilities for one instance."""

    from .base import IStrategy

    if not isinstance(strategy, IStrategy):
        raise TypeError("strategy must be an IStrategy instance")
    required = set(capabilities_for_strategy_type(type(strategy)))
    instance_attributes = vars(strategy)
    for capability, method_names in _STRATEGY_CALLBACK_GROUPS.items():
        if any(name in instance_attributes for name in method_names):
            required.add(capability)
    if "adjust_trade_position" in instance_attributes:
        required.add("strategy.callback.position_adjustment")
    for name, capability in _RETIRED_CALLBACKS.items():
        if name in instance_attributes:
            required.add(capability)
    if strategy.filters:
        required.add("strategy.filters")
    required.update(_validated_required_capabilities(strategy.required_capabilities))
    return frozenset(required)


def refuse_retired_declarations(strategy: type[Any] | object) -> None:
    """Refuse a strategy type or instance that declares a retired member.

    The contract no longer carries these names, so having one at all -- on the
    class, a base it derives from, or the instance -- is the declaration.
    """

    strategy_type = strategy if isinstance(strategy, type) else type(strategy)
    for name, moved_to in _RETIRED_DECLARATIONS.items():
        if hasattr(strategy, name):
            raise RetiredDeclarationError(
                f"strategy {strategy_type.__name__} declares {name} = "
                f"{getattr(strategy, name)!r}, which the engine no longer reads: {moved_to}"
            )


def preflight_strategy(strategy: type[Any] | object) -> None:
    """Reject a strategy type or instance before any callback is executed."""

    refuse_retired_declarations(strategy)
    if isinstance(strategy, type):
        require_capabilities(capabilities_for_strategy_type(strategy))
        return

    required = capabilities_for_strategy(strategy)
    if "strategy.filters" in required:
        require_capabilities(["strategy.filters"])
    require_capabilities(required)
