"""Bind completed run bytes to their actual execution and deployment evidence.

Legacy candidates bind one run to one capsule. Local-performance candidates
retain the execution capsule's identity in the attestation and carry separate
target checks. The contract verifies the relationship between both capsules;
this module verifies the original run bytes and build identity. A capsule-only
candidate had no backtest: it carries no attestation, and the live order gate
holds the installed release to the capsule instead.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ohlryn._validation import require_utc_datetime

from .contract import seal, verify
from .integrity import digest, relative_path

CAPSULE_ONLY = "capsule-only"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _run_files(run_directory: Path) -> dict[str, str]:
    """Every regular file under a published run artifact, by relative path.

    A symlink or anything that is not a plain file is refused outright, for
    the same reason a payload directory refuses one: a candidate that could
    point outside its own run directory would not attest what it claims to.
    """

    if run_directory.is_symlink() or not run_directory.is_dir():
        raise ValueError(f"run artifact must be a real directory: {run_directory}")
    result: dict[str, str] = {}
    for path in sorted(run_directory.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"run artifact symlink: {path.relative_to(run_directory)}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError("run artifact must contain only regular files")
        name = path.relative_to(run_directory).as_posix()
        relative_path(name)
        result[name] = _sha(path.read_bytes())
    if "manifest.json" not in result:
        raise ValueError("run artifact has no manifest.json")
    return result


def _resolved_spec_fingerprint(run_directory: Path) -> str:
    """The one field this module reads out of the run's own manifest.

    Reading it through ``ArtifactReader`` first, rather than a bare
    ``json.loads``, means a run artifact that fails its own dataset or
    fingerprint validation is refused here too -- a candidate is never sealed
    against a run this repository would not otherwise call valid.
    """

    from ohlryn.backtest import ArtifactReader

    ArtifactReader().read(run_directory)
    manifest = json.loads((run_directory / "manifest.json").read_bytes())
    fingerprint = manifest.get("spec_fingerprint")
    if type(fingerprint) is not str or not fingerprint:
        raise ValueError("run artifact manifest has no spec_fingerprint")
    return fingerprint


def seal_candidate(
    capsule: dict[str, Any],
    run_directory: Path,
    *,
    verified_at: datetime | None = None,
    verification: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Bind one verified capsule to one completed backtest run, immutably.

    ``capsule`` must already be a verified ``runtime-capsule`` document (its
    own digest checked, typically read back from a materialized release's
    ``capsule.json``). ``run_directory`` is a published run artifact -- the
    directory ``LocalRunArtifactStore.write`` returned -- read but never
    modified or moved; sealing hashes its files in place.

    The returned document is a sealed ``deployment-candidate``: capsule and
    attestation combined, with its own top-level digest. Nothing here decides
    activation, placement or rollback -- that is the release registry's job.
    """

    if capsule.get("kind") != "runtime-capsule":
        raise ValueError("seal_candidate requires a verified runtime-capsule")
    moment = (
        datetime.now(UTC)
        if verified_at is None
        else require_utc_datetime(verified_at, "seal_candidate verified_at")
    )
    run_files = _run_files(run_directory)
    execution = capsule if verification is None else verification["execution_capsule"]
    if verification is not None:
        manifest = json.loads((run_directory / "manifest.json").read_bytes())
        require_run_build(manifest, execution)
    attestation = seal(
        {
            "kind": "verified-run-attestation",
            **({"scope": "local-performance"} if verification is not None else {}),
            "capsule_digest": execution["digest"],
            "engine": execution["engine"],
            "source_fingerprint": digest(execution["source"]),
            "resolved_spec_fingerprint": _resolved_spec_fingerprint(run_directory),
            "run_files": run_files,
            "run_digest": digest(run_files),
            "verified_at": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    )
    return seal(
        {
            "kind": "deployment-candidate",
            "capsule": capsule,
            "attestation": attestation,
            **({"verification": verification} if verification is not None else {}),
        }
    )


def seal_capsule_only_candidate(
    capsule: dict[str, Any],
    *,
    execution_capsule: dict[str, Any],
    local_inputs: dict[str, Any],
    server_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Seal a capsule no backtest ran on; the document says so by carrying no attestation."""

    return seal(
        {
            "kind": "deployment-candidate",
            "capsule": capsule,
            "verification": {
                "mode": CAPSULE_ONLY,
                "execution_capsule": execution_capsule,
                "local_inputs": local_inputs,
                **({} if server_data is None else {"server_data": server_data}),
            },
        }
    )


def is_capsule_only(candidate: dict[str, Any]) -> bool:
    return candidate.get("verification", {}).get("mode") == CAPSULE_ONLY


def execution_capsule_digest(candidate: dict[str, Any]) -> str:
    if is_capsule_only(candidate):
        return candidate["verification"]["execution_capsule"]["digest"]
    return candidate["attestation"]["capsule_digest"]


def require_run_build(manifest: dict[str, Any], execution: dict[str, Any]) -> None:
    if manifest.get("build_attestation") != {
        "capsule_digest": execution["digest"],
        "git_ref": execution["engine"]["git_ref"],
        "wheel_sha256": execution["engine"]["wheel"]["sha256"],
    }:
        raise ValueError("run build attestation differs from the execution capsule")
    # An external backend's run is sealed evidence of performance; its identity
    # is in the sealed manifest, which the live order gate accepts only with
    # this candidate's evidence beside it.


def require_local_run_binding(candidate: dict[str, Any], manifest_bytes: bytes) -> None:
    """Validate the original manifest against the sealed local-performance evidence."""
    verify(candidate)
    if (
        candidate["kind"] != "deployment-candidate"
        or "verification" not in candidate
        or is_capsule_only(candidate)
    ):
        raise ValueError("candidate has no local performance evidence")
    attestation = candidate["attestation"]
    if attestation["run_files"].get("manifest.json") != _sha(manifest_bytes):
        raise ValueError("run manifest differs from the candidate attestation")
    manifest = json.loads(manifest_bytes)
    require_run_build(manifest, candidate["verification"]["execution_capsule"])
    if manifest.get("spec_fingerprint") != attestation["resolved_spec_fingerprint"]:
        raise ValueError("run spec differs from the candidate attestation")


__all__ = [
    "CAPSULE_ONLY",
    "execution_capsule_digest",
    "is_capsule_only",
    "seal_candidate",
    "seal_capsule_only_candidate",
]
