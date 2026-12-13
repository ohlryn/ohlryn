"""Compute strategy components for inspection and change diagnosis.

The five components cover source, parameters/instruments, parameter schedule,
data requirements and execution policy/calendar. Their aggregate describes the
current resolved strategy. The verified-run gate compares source and selected
resolved manifest fields; it does not compare this aggregate to a stored lock.

Account settings and simulation costs belong to each mode's own configuration.
Data fingerprints here cover requirements, while backtest artifact fingerprints
cover the historical files. A live stream cannot reproduce those file hashes.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ohlryn.application.live.bot_config import LiveOrderPolicy
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.shared_config import (
    EVENT_ORDER,
    SharedStrategyConfig,
    StrategyDataRequirements,
)
from ohlryn.backtest.engine.artifact import strategy_source_fingerprint
from ohlryn.signal_inputs import signal_payload
from ohlryn.strategy import IStrategy
from ohlryn.strategy.loader import StrategyLoader, WorkspaceStrategySource
from ohlryn.strategy.schedule_metadata import resolve_parameter_contracts

#: Domain separation, so a digest of one component can never be mistaken for a
#: digest of another that happens to serialize identically.
_DOMAIN = b"ohlryn.shared-config.v1\0"


@dataclass(frozen=True, slots=True)
class ReleaseFingerprints:
    """The five resolved components and the aggregate over them."""

    #: The strategy source digest on its own, as a RunArtifact attests it. Held
    #: apart from the component because the component also covers the parameter
    #: contracts, and a run manifest attests only the source.
    source_only: str
    strategy_source: str
    strategy_config: str
    parameter_schedule: str | None
    data: str
    execution: str
    semantic: str

    def as_lock_fields(self) -> dict[str, Any]:
        """The names a release lock stores these under."""

        return {
            "semantic_fingerprint": self.semantic,
            "strategy_source_fingerprint": self.strategy_source,
            "strategy_config_fingerprint": self.strategy_config,
            "parameter_schedule_fingerprint": self.parameter_schedule,
            "data_fingerprint": self.data,
            "execution_fingerprint": self.execution,
        }


def resolve_fingerprints(
    shared: SharedStrategyConfig,
    workspace: Path | None,
    execution_policy: LiveOrderPolicy | None = None,
    *,
    workspace_layout: str = "nested",
) -> ReleaseFingerprints:
    """Compute what this strategy config *means*, from content rather than names."""

    effective_execution_policy = shared.execution_policy or execution_policy

    strategy_class = _strategy_class(shared, workspace, workspace_layout)
    try:
        source = strategy_source_fingerprint(strategy_class)
    except ValueError as exc:
        raise LiveConfigError(f"strategy {shared.strategy_id!r} cannot be attested: {exc}") from exc

    strategy_source = _digest(
        "strategy_source",
        {
            "source": source,
            # Owned by the strategy and able to change what a scheduled
            # parameter *does* without changing a line of signal logic, so it
            # is attested beside the source rather than left to it.
            "parameter_contracts": _plain(
                {
                    name: dict(contract)
                    for name, contract in resolve_parameter_contracts(strategy_class).items()
                }
            ),
        },
    )
    strategy_payload: dict[str, Any] = {
        "strategy_id": shared.strategy_id,
        "params": _plain(dict(shared.params)),
        "instrument_ids": list(shared.instrument_ids),
    }
    if shared.pair_params:
        strategy_payload["pair_params"] = _plain(
            {instrument: dict(params) for instrument, params in shared.pair_params.items()}
        )
    if shared.instrument_universe is not None:
        strategy_payload["instrument_universe"] = {
            "source": shared.instrument_universe.source,
            "quote": shared.instrument_universe.quote,
            "contract": shared.instrument_universe.contract,
            "status": shared.instrument_universe.status,
            "refresh_interval_seconds": shared.instrument_universe.refresh_interval_seconds,
        }
        if shared.instrument_universe.asset_classes != ("crypto",):
            strategy_payload["instrument_universe"]["asset_classes"] = list(
                shared.instrument_universe.asset_classes
            )
    strategy_config = _digest("strategy_config", strategy_payload)
    declared = list(
        shared.parameter_schedule
        if shared.parameter_schedule is not None
        else (getattr(strategy_class, "param_schedule", ()) or ())
    )
    parameter_schedule = (
        None if not declared else _digest("parameter_schedule", {"entries": _plain(declared)})
    )
    requirements = shared.requirements
    data_payload: dict[str, Any] = {
        "primary_timeframe": requirements.primary_timeframe,
        "informative_timeframes": list(requirements.informative_timeframes),
        "required_history_bars": _history_budget(requirements),
        "event_timing": requirements.event_timing,
    }
    if requirements.signal_inputs or requirements.series_inputs:
        # Absent when none are declared, so every existing release keeps its
        # data fingerprint.
        data_payload["signal_inputs"] = signal_payload(
            requirements.signal_inputs, requirements.series_inputs
        )
    data = _digest("data", data_payload)
    execution_payload: dict[str, Any] = {
        "event_order": EVENT_ORDER,
        "calendar": shared.calendar.id.value,
    }
    if effective_execution_policy is not None:
        execution_payload["orders"] = {
            "order_type": effective_execution_policy.order_type.value,
            "timeout_seconds": effective_execution_policy.timeout_seconds,
            **(
                {}
                if effective_execution_policy.time_in_force is None
                else {"time_in_force": effective_execution_policy.time_in_force.value}
            ),
        }
    execution = _digest("execution", execution_payload)
    semantic = _digest(
        "semantic",
        {
            "strategy_source_fingerprint": strategy_source,
            "strategy_config_fingerprint": strategy_config,
            "parameter_schedule_fingerprint": parameter_schedule,
            "data_fingerprint": data,
            "execution_fingerprint": execution,
        },
    )
    return ReleaseFingerprints(
        source_only=source,
        strategy_source=strategy_source,
        strategy_config=strategy_config,
        parameter_schedule=parameter_schedule,
        data=data,
        execution=execution,
        semantic=semantic,
    )


def _history_budget(requirements: StrategyDataRequirements) -> int | dict[str, int]:
    """Keep scalar release identities stable; attest a varied map without loss."""

    budgets = {
        timeframe: requirements.history_bars_for(timeframe) for timeframe in requirements.timeframes
    }
    if len(set(budgets.values())) == 1:
        return next(iter(budgets.values()))
    return budgets


def _strategy_class(
    shared: SharedStrategyConfig, workspace: Path | None, workspace_layout: str
) -> type[IStrategy]:
    """The class this strategy names, found the way both modes find it.

    By name, in the workspace the document states. Resolving it any other way
    here would attest a class the run might not have loaded, and a fingerprint
    that attests the wrong source is worse than none: it would match.
    """

    if workspace is None:
        raise LiveConfigError(
            f"strategy {shared.strategy_id!r} names the class {shared.class_name!r} and this "
            "document states no workspace to find it in"
        )
    try:
        loader = StrategyLoader(IStrategy)  # type: ignore[type-abstract]
        catalog = loader.load(
            WorkspaceStrategySource(workspace, direct=workspace_layout == "direct"),
            attested_sources=True,
        )
        return catalog.select(shared.class_name)
    except (ValueError, LookupError, TypeError, OSError) as exc:
        raise LiveConfigError(
            f"strategy {shared.strategy_id!r} could not be attested: {exc}"
        ) from None


def _digest(component: str, payload: object) -> str:
    """One component, hashed the way v1 says: sorted keys, strict JSON, SHA-256."""

    engine = hashlib.sha256()
    engine.update(_DOMAIN)
    engine.update(f"{component}\0".encode())
    engine.update(
        json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    )
    return engine.hexdigest()


def _plain(value: object) -> Any:
    """JSON-ready content with numerically equal meanings made identical.

    ``20.0`` hashes exactly like ``20`` and ``20.5`` stays its own value, which
    is what stops a config reformatted by a tool that writes floats from reading
    as a different release. Applied recursively, because parameters and
    schedules nest.
    """

    if isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


__all__ = ["ReleaseFingerprints", "resolve_fingerprints"]
