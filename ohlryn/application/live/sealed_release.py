"""Hold a running process to a candidate sealed without a backtest."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import ohlryn
from ohlryn.application.live.errors import LiveVerificationError
from ohlryn.backtest.artifacts import SpecValidationError, current_build_attestation
from ohlryn.deployment import inspect_materialization, is_capsule_only, read_artifact

CANDIDATE_EVIDENCE = "candidate.json"

PERFORMED_CHECKS = (
    "this process was started by the sealed capsule's launcher and runs its exact engine",
    "the bot document and strategy source are the sealed files, byte for byte",
    "every installed engine and package file matches the sealed capsule",
)

DEFERRED_CHECKS = (
    "no backtest ran for this candidate, so nothing here says how the strategy trades",
    "nothing binds the candidate to the account this process trades on; margin, capital and "
    "live-only execution settings require separate operator review",
)


def read_capsule_only_candidate(evidence_directory: Path) -> dict[str, Any] | None:
    """The candidate this directory names, or ``None`` when a backtest run is what it holds."""

    evidence = evidence_directory / CANDIDATE_EVIDENCE
    if not evidence.exists() and not evidence.is_symlink():
        return None
    try:
        candidate = read_artifact(evidence)
    except (OSError, UnicodeError, ValueError) as exc:
        raise LiveVerificationError(f"invalid candidate evidence {evidence}: {exc}") from exc
    return candidate if is_capsule_only(candidate) else None


def require_capsule_process(capsule: dict[str, Any]) -> None:
    current = current_build_attestation()
    if current is None or (
        current.capsule_digest != capsule["digest"]
        or current.git_ref != capsule["engine"]["git_ref"]
        or current.wheel_sha256 != capsule["engine"]["wheel"]["sha256"]
    ):
        raise ValueError("current process differs from the candidate target capsule")


def require_sealed_release(
    candidate: dict[str, Any], config_path: Path, workspace: Path | None
) -> None:
    capsule = candidate["capsule"]
    try:
        require_capsule_process(capsule)
        release = _release_holding(capsule, config_path)
        _require_sealed_workspace(capsule, release, workspace)
        _require_engine_of(capsule, release)
        inspect_materialization(release)
    except subprocess.CalledProcessError as exc:
        reason = (exc.stderr or "").strip().splitlines()
        raise _refusal(candidate, reason[-1] if reason else str(exc)) from exc
    except (OSError, UnicodeError, ValueError, SpecValidationError) as exc:
        raise _refusal(candidate, str(exc)) from exc


def _refusal(candidate: dict[str, Any], reason: str) -> LiveVerificationError:
    return LiveVerificationError(
        f"this process is not the sealed candidate {candidate['digest'][:12]}: {reason}; "
        "how to recover depends on what differs: see 'Seal without a backtest' "
        "in docs/guide/deploying.md"
    )


def _release_holding(capsule: dict[str, Any], config_path: Path) -> Path:
    payload = config_path.parent
    release = payload.parent
    if (
        payload.name != "payload"
        or release.name != capsule["digest"]
        or config_path.name not in capsule["documents"]
    ):
        raise ValueError(f"{config_path} is not a document of its installed release")
    return release


def _require_sealed_workspace(
    capsule: dict[str, Any], release: Path, workspace: Path | None
) -> None:
    sealed = {release / "payload" / root for root in capsule["source"].get("roots", ())}
    if workspace not in sealed:
        raise ValueError(f"strategies are read from {workspace}, not from the sealed source")


def _require_engine_of(capsule: dict[str, Any], release: Path) -> None:
    wheel = release.parent.parent / "wheels" / capsule["engine"]["wheel"]["sha256"]
    running = Path(ohlryn.__file__).resolve()
    if not running.is_relative_to(wheel / "site"):
        raise ValueError(f"the running engine {running} is not the sealed engine")


__all__ = [
    "DEFERRED_CHECKS",
    "PERFORMED_CHECKS",
    "read_capsule_only_candidate",
    "require_capsule_process",
    "require_sealed_release",
]
