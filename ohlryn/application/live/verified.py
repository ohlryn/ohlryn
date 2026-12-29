"""Compare a proposed live strategy with its published backtest settings.

The order gate requires a manifest with a resolved spec. It compares source
digest, parameters, the fixed historical instruments (or, for a selector-only
strategy, the selector policy that decided its membership), timeframe and
calendar.
Nested live settings are recomputed for inspection but are not backtest
claims, so no stored aggregate or live-only value is attested here.

Engine version is always checked. Legacy capsule runs require an exact match
of capsule digest, engine commit and wheel. A local-performance candidate may
instead carry a sealed candidate.json beside the original run manifest. That
explicit mode binds the run's actual local capsule to the current target through
identical engine/source/documents/lock and a target installation/import receipt.
It does not claim a full performance run on the target dependency combination.
Strategy source and resolved settings are compared on both paths.

A candidate sealed without a backtest has no manifest to compare. Its
candidate.json stands alone, and ``sealed_release`` requires this process, its
documents, strategy source, engine and packages to be the sealed capsule's.

A matching run is not an investment approval. The operator reviews research
quality and live-only account and execution settings separately. See
``docs/guide/live-trading.md`` for the checks and their limits.

None of this reads back a signature: this whole module trusts the plain JSON
manifest at ``verified_run`` and the plain process environment. Someone able
to edit the manifest can always delete ``build_attestation`` and fall back to
the weaker version check; someone able to set process environment variables
can always claim any attestation string. The exact-build check guards against
build drift and misconfiguration -- a run tagged the same version but built
from a different commit or wheel -- not against an operator or attacker who
can already write the files or environment a deploy trusts. That is the same
boundary Q1's capsule inspector states for itself.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ohlryn import __version__
from ohlryn.application.live.bot_config import LiveOrderPolicy
from ohlryn.application.live.errors import LiveConfigError, LiveVerificationError
from ohlryn.application.live.fingerprints import resolve_fingerprints
from ohlryn.application.live.sealed_release import (
    read_capsule_only_candidate,
    require_capsule_process,
    require_sealed_release,
)
from ohlryn.application.live.shared_config import (
    InstrumentUniverse,
    SharedStrategyConfig,
    strategy_settings,
)
from ohlryn.backtest.artifacts import SpecValidationError, current_build_attestation

logger = logging.getLogger("ohlryn.live")

#: What binding a strategy to its verified run proves, in the order it is
#: proved. Reported by ``live doctor`` so an operator reads what was checked
#: rather than assuming it.
PERFORMED_CHECKS = (
    "the run manifest parses and names this strategy",
    "the run engine version string matches this package version",
    "if the run also carries a build attestation, this process's exact capsule "
    "digest, git commit and wheel additionally match it, or sealed local-performance "
    "evidence binds the original run to this target with the same engine and strategy code",
    "the strategy source resolves to the digest that run attested",
    "resolved parameters, historical instruments, data requirements and calendar match",
    "components and aggregate are recomputed for inspection, not compared to a stored aggregate",
)

#: What it does not. Named for the same reason.
DEFERRED_CHECKS = (
    "legacy runs without candidate evidence rely on the operator-selected manifest; "
    "local-performance candidates do not attest a full backtest on target dependencies",
    "nothing binds the run to the account this process trades on; margin, capital and "
    "live-only execution settings require separate operator review",
)


def require_verified(
    strategies: tuple[SharedStrategyConfig, ...],
    workspace: Path | None,
    execution_policy: LiveOrderPolicy | None = None,
    *,
    workspace_layout: str = "nested",
) -> None:
    """Refuse to open orders unless every strategy still matches its verified run.

    A candidate sealed without a backtest has no run: the installed release is
    held to the sealed capsule instead.

    Every strategy, not any: a process that traded three strategies on the
    strength of one being verified would be trading two that were not.
    """

    sealed: dict[tuple[Path, Path], dict[str, Any]] = {}
    for shared in strategies:
        if shared.verified_run is None:
            raise LiveVerificationError(
                f"strategy {shared.strategy_id!r} names no verified_run, so this run has "
                "nothing to hold it against; point it at the backtest that verified it, or "
                "run with orders disabled"
            )
        candidate = read_capsule_only_candidate(shared.verified_run)
        if candidate is not None:
            sealed[shared.verified_run, shared.path] = candidate
            continue
        _require_match(
            shared, workspace, shared.execution_policy or execution_policy, workspace_layout
        )
    for (_evidence, config_path), candidate in sealed.items():
        require_sealed_release(candidate, config_path, workspace)
        logger.info(
            "running release is the candidate %s, sealed without a backtest", candidate["digest"]
        )


_BUILD_ATTESTATION_KEYS = frozenset({"capsule_digest", "git_ref", "wheel_sha256"})


def _require_engine_identity(manifest: dict[str, Any], shared: SharedStrategyConfig) -> None:
    """Require the same package version, and the same exact build if attested.

    The version check always runs: it is the one every run, attested or not,
    has always had to satisfy, and a build attestation only ever adds to it --
    it never lets a run with a different version through. A run produced
    inside a Q1 capsule additionally carries ``build_attestation`` and is held
    to that exact build. A run without one -- everything before Q2, and every
    compatibility-mode deployment that still bypasses a capsule launcher --
    stops at the version check, so neither existing verified runs nor
    compatibility-mode deployments are refused by a check they cannot satisfy.
    """

    ran_on = _text(manifest, "engine_version", shared)
    if ran_on != __version__:
        raise LiveVerificationError(
            f"strategy {shared.strategy_id!r} was verified by Ohlryn {ran_on} and this is "
            f"Ohlryn {__version__}; a run verified by one engine is not verified for another"
        )
    assert shared.verified_run is not None
    evidence = shared.verified_run / "candidate.json"
    if evidence.exists() or evidence.is_symlink():
        _require_local_candidate(evidence, manifest)
        return
    if "build_attestation" not in manifest:
        return
    attested = manifest["build_attestation"]
    if not isinstance(attested, dict) or set(attested) != _BUILD_ATTESTATION_KEYS:
        raise LiveVerificationError(
            f"the run that verified strategy {shared.strategy_id!r} has an invalid build "
            "attestation"
        )
    for field in _BUILD_ATTESTATION_KEYS:
        if type(attested[field]) is not str or not attested[field]:
            raise LiveVerificationError(
                f"the run that verified strategy {shared.strategy_id!r} has an invalid build "
                "attestation"
            )
    try:
        current = current_build_attestation()
    except SpecValidationError as exc:
        raise LiveVerificationError(
            f"strategy {shared.strategy_id!r} was verified by a run with an exact build "
            f"attestation, and this process's own build attestation environment is invalid: "
            f"{exc}"
        ) from exc
    if current is None:
        raise LiveVerificationError(
            f"strategy {shared.strategy_id!r} was verified by a run with an exact build "
            "attestation, and this process is not running inside a materialized capsule that "
            "can prove one; run it through a Q1 capsule launcher, or verify against a run "
            "without a build attestation"
        )
    live = {
        "capsule_digest": current.capsule_digest,
        "git_ref": current.git_ref,
        "wheel_sha256": current.wheel_sha256,
    }
    if attested != live:
        raise LiveVerificationError(
            f"strategy {shared.strategy_id!r} was verified by a different exact build than "
            f"this process ({attested} != {live}); a run verified by one build is not "
            "verified for another, even when they share a package version"
        )


def _require_local_candidate(evidence: Path, manifest: dict[str, Any]) -> None:
    from ohlryn.deployment import read_artifact
    from ohlryn.deployment.candidate import require_local_run_binding

    try:
        candidate = read_artifact(evidence)
        raw = (evidence.parent / "manifest.json").read_bytes()
        if json.loads(raw) != manifest:
            raise ValueError("run manifest changed during verification")
        require_local_run_binding(candidate, raw)
        require_capsule_process(candidate["capsule"])
    except (OSError, UnicodeError, ValueError) as exc:
        raise LiveVerificationError(f"invalid local performance candidate evidence: {exc}") from exc


def _require_match(
    shared: SharedStrategyConfig,
    workspace: Path | None,
    execution_policy: LiveOrderPolicy | None,
    workspace_layout: str,
) -> None:
    assert shared.verified_run is not None  # noqa: S101 - narrowed by the caller
    manifest = _manifest(shared.verified_run)
    # An external backend ran a port of this Python strategy, not the strategy
    # itself. Only a sealed candidate may stand on such a run: its evidence binds
    # the run to the capsule this process runs and names the provider that
    # produced it. A bare research result does not verify live trading.
    # Built-in Python artifacts retain the field-absent v1 representation.
    evidence = shared.verified_run / "candidate.json"
    if "backend" in manifest and not (evidence.exists() or evidence.is_symlink()):
        raise LiveVerificationError(
            f"strategy {shared.strategy_id!r} names a run with an external backend and no "
            "sealed candidate evidence; deploy a candidate built with ohlryn build-candidate, "
            "or verify this Python live strategy with the built-in Python backtest"
        )
    _require_engine_identity(manifest, shared)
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
    fingerprints = resolve_fingerprints(
        shared, workspace, execution_policy, workspace_layout=workspace_layout
    )
    expected, basis = _expected_run_fingerprint(manifest, shared, fingerprints.source_only)
    if ran != expected:
        raise LiveVerificationError(
            f"strategy {shared.strategy_id!r} was verified as {ran} and now resolves to "
            f"{expected}{basis}; it changed after the run that verified it, so "
            "back-test what is about to trade and point verified_run at that"
        )
    _require_resolved_config_match(manifest, shared)
    logger.info(
        "strategy %s matches compared backtest settings (current semantic %s)",
        shared.strategy_id,
        fingerprints.semantic,
    )


def _expected_run_fingerprint(
    manifest: dict[str, Any], shared: SharedStrategyConfig, source_only: str
) -> tuple[str, str]:
    """What the run must have attested for the current source, and how that was derived.

    A Python run attests the source digest as is. A native run attests it bound to
    the implementation that executed the port, so the same binding is applied to
    the current source before comparing. Any other external backend is refused:
    its attestation format is unknown, and comparing it blindly would either
    reject every run or accept one it cannot read.
    """

    if "backend" not in manifest:
        return source_only, ""
    from ohlryn.backtest.engine.artifact import (
        native_implementation_digest,
        native_strategy_fingerprint,
    )

    implementation = native_implementation_digest(manifest["backend"])
    if implementation is None:
        raise LiveVerificationError(
            f"strategy {shared.strategy_id!r} names a run from an unrecognised external "
            f"backend ({manifest['backend']!r}); only the built-in Python backtest and the "
            "native (.rust) backend can verify live trading"
        )
    return (
        native_strategy_fingerprint(implementation, shared.class_name, source_only),
        f" (source {source_only} bound to native implementation {implementation})",
    )


def _require_resolved_config_match(
    manifest: dict[str, Any],
    shared: SharedStrategyConfig,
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
    current["instrument_ids"] = list(shared.instrument_ids)
    attested["instrument_ids"] = list(previous.instrument_ids)
    # A selector-only strategy has no fixed list to compare. The selector policy
    # that decided its historical membership stands in for it, so a fixed run
    # cannot verify a selector-only document or the reverse.
    if not shared.instrument_ids:
        current["instrument_universe"] = _membership_policy(shared.instrument_universe)
    if not previous.instrument_ids:
        attested["instrument_universe"] = _membership_policy(previous.instrument_universe)
    if _canonical(current) != _canonical(attested):
        raise LiveVerificationError(
            f"strategy {shared.strategy_id!r} resolved parameters, instruments or "
            "instrument selector differ "
            "from the run that verified it; back-test this bot document again"
        )


def _membership_policy(universe: InstrumentUniverse | None) -> dict[str, Any] | None:
    """The selector fields a backtest resolves membership by.

    How often live re-reads the venue's catalog decides no historical member,
    so retuning it does not ask for a new backtest.
    """

    if universe is None:
        return None
    policy = asdict(universe)
    del policy["refresh_interval_seconds"]
    return policy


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
