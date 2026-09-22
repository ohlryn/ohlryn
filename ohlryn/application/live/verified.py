"""Compare a proposed live strategy with its published backtest settings.

The order gate requires a manifest with a resolved spec. It compares the engine
version string, source digest, parameters, instruments, data requirements,
calendar and effective order policy. Components are also recomputed for
inspection; no stored aggregate or exact engine build is attested here.

A matching run is not an investment approval. The operator reviews research
quality and live-only account and execution settings separately. See
``docs/guide/live-trading.md`` for the checks and their limits.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from ohlryn import __version__
from ohlryn.application.live.bot_config import LiveOrderPolicy
from ohlryn.application.live.errors import LiveConfigError, LiveVerificationError
from ohlryn.application.live.fingerprints import resolve_fingerprints
from ohlryn.application.live.shared_config import SharedStrategyConfig, strategy_settings

logger = logging.getLogger("ohlryn.live")

#: What binding a strategy to its verified run proves, in the order it is
#: proved. Reported by ``live doctor`` so an operator reads what was checked
#: rather than assuming it.
PERFORMED_CHECKS = (
    "the run manifest parses and names this strategy",
    "the run engine version string matches this package version",
    "the strategy source resolves to the digest that run attested",
    "resolved parameters, instruments, data requirements, calendar and order policy match",
    "components and aggregate are recomputed for inspection, not compared to a stored aggregate",
)

#: What it does not. Named for the same reason.
DEFERRED_CHECKS = (
    "no engine build receipt or verification receipt is read, so 'verified' means "
    "an operator pointed at a run they verified",
    "nothing binds the run to the account this process trades on; margin, capital and "
    "live-only execution settings require separate operator review",
)


def require_verified(
    strategies: tuple[SharedStrategyConfig, ...],
    workspace: Path | None,
    execution_policy: LiveOrderPolicy | None = None,
) -> None:
    """Refuse to open orders unless every strategy still matches its verified run.

    Every strategy, not any: a process that traded three strategies on the
    strength of one being verified would be trading two that were not.
    """

    for shared in strategies:
        if shared.verified_run is None:
            raise LiveVerificationError(
                f"strategy {shared.strategy_id!r} names no verified_run, so this run has "
                "nothing to hold it against; point it at the backtest that verified it, or "
                "run with orders disabled"
            )
        _require_match(shared, workspace, shared.execution_policy or execution_policy)


def _require_match(
    shared: SharedStrategyConfig,
    workspace: Path | None,
    execution_policy: LiveOrderPolicy | None,
) -> None:
    assert shared.verified_run is not None  # noqa: S101 - narrowed by the caller
    manifest = _manifest(shared.verified_run)
    # A native research result does not verify this Python live implementation.
    # Built-in Python artifacts retain the field-absent v1 representation.
    if "backend" in manifest:
        raise LiveVerificationError(
            f"strategy {shared.strategy_id!r} names a run with an external backend; "
            "verify this Python live strategy with the built-in Python backtest"
        )
    ran_on = _text(manifest, "engine_version", shared)
    if ran_on != __version__:
        raise LiveVerificationError(
            f"strategy {shared.strategy_id!r} was verified by Ohlryn {ran_on} and this is "
            f"Ohlryn {__version__}; a run verified by one engine is not verified for another"
        )
    attested = manifest.get("strategy_fingerprints")
    if not isinstance(attested, dict):
        raise LiveVerificationError(
            f"the run that verified strategy {shared.strategy_id!r} attests no strategies"
        )
    ran = attested.get(shared.strategy_id)
    if ran is None:
        raise LiveVerificationError(
            f"the run named by strategy {shared.strategy_id!r} attested {sorted(attested)}; "
            "a strategy cannot be verified by a run that did not run it"
        )
    fingerprints = resolve_fingerprints(shared, workspace, execution_policy)
    if ran != fingerprints.source_only:
        raise LiveVerificationError(
            f"strategy {shared.strategy_id!r} was verified as {ran} and now resolves to "
            f"{fingerprints.source_only}; it changed after the run that verified it, so "
            "back-test what is about to trade and point verified_run at that"
        )
    _require_resolved_config_match(manifest, shared, execution_policy)
    logger.info(
        "strategy %s matches compared backtest settings (current semantic %s)",
        shared.strategy_id,
        fingerprints.semantic,
    )


def _require_resolved_config_match(
    manifest: dict[str, Any],
    shared: SharedStrategyConfig,
    execution_policy: LiveOrderPolicy | None,
) -> None:
    """Require the settings needed to compare research with the proposed live run."""

    spec = manifest.get("spec")
    if not isinstance(spec, dict):
        raise LiveVerificationError(
            "the verified run has no resolved spec; back-test this bot document again "
            "before enabling orders"
        )
    strategies = spec.get("strategies")
    if not isinstance(strategies, list):
        raise LiveVerificationError("the verified run's spec names no strategies")
    candidates = [
        entry
        for entry in strategies
        if isinstance(entry, dict) and entry.get("id") == shared.strategy_id
    ]
    if len(candidates) != 1:
        raise LiveVerificationError(
            f"the verified run's resolved spec does not uniquely name strategy "
            f"{shared.strategy_id!r}"
        )
    ran = candidates[0]
    try:
        previous = strategy_settings(
            spec,
            ran,
            root=shared.verified_run or shared.path.parent,
            config_path=shared.path,
            manifest=True,
        )
    except LiveConfigError as exc:
        raise LiveVerificationError(
            f"the verified run's strategy settings cannot be resolved: {exc}; "
            "back-test this bot document again"
        ) from exc
    if previous.requirements != shared.requirements or previous.calendar != shared.calendar:
        raise LiveVerificationError(
            f"strategy {shared.strategy_id!r} data requirements or calendar differ "
            "from the run that verified it; back-test this bot document again"
        )
    current: dict[str, Any] = {
        "strategy_params": dict(shared.params),
        "pair_params": {
            instrument: dict(params) for instrument, params in shared.pair_params.items()
        },
        "parameter_schedule": (
            None
            if shared.parameter_schedule is None
            else [dict(window) for window in shared.parameter_schedule]
        ),
    }
    attested: dict[str, Any] = {
        "strategy_params": ran.get("strategy_params", {}),
        "pair_params": ran.get("pair_params") or {},
        "parameter_schedule": ran.get("parameter_schedule"),
    }
    if shared.instrument_universe is None:
        current["instrument_ids"] = list(shared.instrument_ids)
        attested["instrument_ids"] = list(previous.instrument_ids)
    else:
        universe = shared.instrument_universe
        current["instrument_universe"] = {
            "source": universe.source,
            "quote": universe.quote,
            "contract": universe.contract,
            "status": universe.status,
            "refresh_interval_seconds": universe.refresh_interval_seconds,
        }
        attested_universe = previous.instrument_universe
        attested["instrument_universe"] = (
            None
            if attested_universe is None
            else {
                "source": attested_universe.source,
                "quote": attested_universe.quote,
                "contract": attested_universe.contract,
                "status": attested_universe.status,
                "refresh_interval_seconds": attested_universe.refresh_interval_seconds,
            }
        )
    if _canonical(current) != _canonical(attested):
        raise LiveVerificationError(
            f"strategy {shared.strategy_id!r} resolved parameters or instruments differ "
            "from the run that verified it; back-test this bot document again"
        )
    if "execution_policy" in ran:
        ran_execution = ran["execution_policy"]
        if not isinstance(ran_execution, dict):
            raise LiveVerificationError(
                f"the run that verified strategy {shared.strategy_id!r} has an invalid "
                "strategy execution policy"
            )
    else:
        ran_execution = spec.get("execution_policy")
    ran_orders = ran_execution.get("orders") if isinstance(ran_execution, dict) else None
    current_orders = (
        None
        if execution_policy is None
        else {
            "order_type": execution_policy.order_type.value,
            "timeout_seconds": execution_policy.timeout_seconds,
            **(
                {}
                if execution_policy.time_in_force is None
                else {"time_in_force": execution_policy.time_in_force.value}
            ),
        }
    )
    if _canonical(ran_orders) != _canonical(current_orders):
        raise LiveVerificationError(
            f"strategy {shared.strategy_id!r} live execution order policy differs from the "
            "run that verified it; back-test this bot document again"
        )


def _canonical(value: object) -> object:
    if isinstance(value, dict):
        return {str(key): _canonical(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _manifest(artifact: Path) -> dict[str, Any]:
    path = artifact / "manifest.json"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise LiveVerificationError(
            f"cannot read the verified run's manifest {path}: {exc}"
        ) from exc
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise LiveVerificationError(
            f"the verified run's manifest {path} is not JSON: {exc}"
        ) from exc
    if not isinstance(document, dict):
        raise LiveVerificationError(f"the verified run's manifest {path} must be an object")
    return document


def _text(manifest: dict[str, Any], field: str, shared: SharedStrategyConfig) -> str:
    value = manifest.get(field)
    if type(value) is not str or not value:
        raise LiveVerificationError(
            f"the run that verified strategy {shared.strategy_id!r} states no {field}"
        )
    return value


__all__ = ["DEFERRED_CHECKS", "PERFORMED_CHECKS", "require_verified"]
