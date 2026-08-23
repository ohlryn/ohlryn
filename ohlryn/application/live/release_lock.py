"""Reading the generated ``release.lock`` a run must present to write orders.

A lock is not user-authored config. It is a strict-JSON projection from a
verified run artifact, so it is parsed strictly: duplicate keys and non-finite
numbers are refused before the shape is examined at all, because a document
whose meaning depends on which duplicate wins is not evidence of anything.

**What this check is and is not.** It reads the lock, holds it to the published
``release-lock.schema.json`` shape, requires the ``verified`` verdict, and
requires the engine that generated it to be the engine about to run. It does
*not* recompute the five component fingerprints from a run artifact and rebind
them, which is what ``spec/shared-backtest-live-config.md`` defines as full lock
projection preflight; no runtime resolver for that exists yet. Inventing a
second fingerprint under those field names would be worse than not computing
them, so this reports the limit rather than implying the stronger check.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ohlryn import __version__
from ohlryn.application.live.documents import require_exact_schema_version
from ohlryn.application.live.errors import LiveReleaseLockError

SCHEMA_VERSION = 1

#: The checks this reader performs, in the order it performs them. Reported by
#: ``live doctor`` so an operator reads what was proved rather than assuming.
PERFORMED_CHECKS = (
    "strict JSON parse: duplicate keys and non-finite numbers refused",
    "shape held to release-lock.schema.json",
    "exact integer schema_version 1",
    "verification verdict is 'verified'",
    "engine package version equals the running engine",
)

#: The checks this reader does not perform. Named for the same reason.
DEFERRED_CHECKS = (
    "component fingerprints are not recomputed from a verified RunArtifact",
    "the originating build receipt and verification receipt are not read",
    "no field in a lock names an account, a config or a strategy, so it is not "
    "compared with this run's account or strategies",
)

_TOP_LEVEL_FIELDS = frozenset(
    {
        "schema_version",
        "semantic_fingerprint",
        "verified_run_fingerprint",
        "strategy_source_fingerprint",
        "strategy_config_fingerprint",
        "parameter_schedule_fingerprint",
        "data_fingerprint",
        "execution_fingerprint",
        "engine",
        "generated_from",
        "verification",
    }
)
_FINGERPRINT_FIELDS = (
    "semantic_fingerprint",
    "verified_run_fingerprint",
    "strategy_source_fingerprint",
    "strategy_config_fingerprint",
    "data_fingerprint",
    "execution_fingerprint",
)
_ENGINE_FIELDS = frozenset({"package_version", "build_version", "build_fingerprint"})
_GENERATED_FROM_FIELDS = frozenset({"run_id", "manifest_fingerprint"})
_VERIFICATION_FIELDS = frozenset({"artifact_fingerprint", "verdict"})
_SHA256_LENGTH = 64


@dataclass(frozen=True, slots=True)
class ReleaseLock:
    """One accepted release lock, reduced to what the order gate consults."""

    semantic_fingerprint: str
    verified_run_fingerprint: str
    strategy_source_fingerprint: str
    strategy_config_fingerprint: str
    engine_package_version: str
    engine_build_version: str
    source_run_id: str


def load_release_lock(path: Path, *, engine_version: str = __version__) -> ReleaseLock:
    """Read and accept one release lock, or refuse it by name."""

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise LiveReleaseLockError(f"cannot read release lock {path}: {exc}") from exc

    document = _strict_json(text, path)
    unknown = sorted(set(document) - _TOP_LEVEL_FIELDS)
    if unknown:
        raise LiveReleaseLockError(f"unknown release lock field: {unknown[0]}")
    for name in sorted(_TOP_LEVEL_FIELDS):
        if name not in document:
            raise LiveReleaseLockError(f"release lock requires {name}")
    require_exact_schema_version(
        document["schema_version"],
        expected=SCHEMA_VERSION,
        label="release lock",
        error=LiveReleaseLockError,
    )

    for name in _FINGERPRINT_FIELDS:
        _require_sha256(document[name], f"release lock {name}")
    schedule = document["parameter_schedule_fingerprint"]
    if schedule is not None:
        _require_sha256(schedule, "release lock parameter_schedule_fingerprint")

    engine = _closed_object(document["engine"], _ENGINE_FIELDS, "release lock engine")
    _require_sha256(engine["build_fingerprint"], "release lock engine build_fingerprint")
    generated_from = _closed_object(
        document["generated_from"], _GENERATED_FROM_FIELDS, "release lock generated_from"
    )
    _require_sha256(
        generated_from["manifest_fingerprint"], "release lock generated_from manifest_fingerprint"
    )
    verification = _closed_object(
        document["verification"], _VERIFICATION_FIELDS, "release lock verification"
    )
    _require_sha256(
        verification["artifact_fingerprint"], "release lock verification artifact_fingerprint"
    )
    if verification["verdict"] != "verified":
        raise LiveReleaseLockError(
            f"release lock verdict is {verification['verdict']!r}, not 'verified'"
        )

    package_version = _text(engine["package_version"], "release lock engine package_version")
    if package_version != engine_version:
        raise LiveReleaseLockError(
            f"release lock was generated by Ohlryn {package_version}, "
            f"but this process is Ohlryn {engine_version}"
        )

    return ReleaseLock(
        semantic_fingerprint=document["semantic_fingerprint"],
        verified_run_fingerprint=document["verified_run_fingerprint"],
        strategy_source_fingerprint=document["strategy_source_fingerprint"],
        strategy_config_fingerprint=document["strategy_config_fingerprint"],
        engine_package_version=package_version,
        engine_build_version=_text(engine["build_version"], "release lock engine build_version"),
        source_run_id=_text(generated_from["run_id"], "release lock generated_from run_id"),
    )


def _strict_json(text: str, path: Path) -> dict[str, Any]:
    """Parse a generated document, refusing what JSON permits and a lock may not."""

    try:
        document = json.loads(
            text,
            parse_constant=_reject_constant,
            parse_float=_reject_non_finite,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except json.JSONDecodeError as exc:
        raise LiveReleaseLockError(f"release lock {path} is not valid JSON: {exc.msg}") from exc
    if not isinstance(document, dict):
        raise LiveReleaseLockError("release lock must be an object")
    return document


def _reject_constant(value: str) -> None:
    raise LiveReleaseLockError(f"release lock contains the non-finite number {value}")


def _reject_non_finite(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise LiveReleaseLockError("release lock contains a non-finite number")
    return parsed


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise LiveReleaseLockError(f"release lock repeats the key {key!r}")
        result[key] = value
    return result


def _closed_object(value: object, allowed: frozenset[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise LiveReleaseLockError(f"{label} must be an object")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise LiveReleaseLockError(f"unknown {label} field: {unknown[0]}")
    for name in sorted(allowed):
        if name not in value:
            raise LiveReleaseLockError(f"{label} requires {name}")
    return value


def _require_sha256(value: object, label: str) -> str:
    text = _text(value, label)
    if len(text) != _SHA256_LENGTH or any(
        character not in "0123456789abcdef" for character in text
    ):
        raise LiveReleaseLockError(f"{label} must be a lowercase hex SHA-256 digest")
    return text


def _text(value: object, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise LiveReleaseLockError(f"{label} must be a non-empty string")
    return value


__all__ = ["DEFERRED_CHECKS", "PERFORMED_CHECKS", "ReleaseLock", "load_release_lock"]
