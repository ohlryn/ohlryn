"""Seal one completed backtest run against one materialized capsule.

The schema and its cross-checks already live in ``contract.py``: sealing a
``deployment-candidate`` there already verifies that the attestation's engine,
source fingerprint and capsule digest all describe the same capsule. This
module supplies the one thing ``contract.py`` cannot derive on its own -- the
concrete bytes of a published run artifact directory -- and does nothing else.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ohlryn._validation import require_utc_datetime

from .contract import seal
from .integrity import digest, relative_path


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
    attestation = seal(
        {
            "kind": "verified-run-attestation",
            "schema_version": 1,
            "capsule_digest": capsule["digest"],
            "engine": capsule["engine"],
            "source_fingerprint": digest(capsule["source"]),
            "resolved_spec_fingerprint": _resolved_spec_fingerprint(run_directory),
            "run_files": run_files,
            "run_digest": digest(run_files),
            "verified_at": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "verification_schema_version": 1,
        }
    )
    return seal(
        {
            "kind": "deployment-candidate",
            "schema_version": 1,
            "capsule": capsule,
            "attestation": attestation,
        }
    )


__all__ = ["seal_candidate"]
