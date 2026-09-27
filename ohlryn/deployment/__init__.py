"""Versioned standalone deployment artifact contracts (no host operations)."""

from .builder import EngineWheel, build_capsule, build_engine_wheel
from .candidate import seal_candidate
from .contract import canonical_bytes, digest, read_artifact, seal, verify, verify_payload
from .dependencies import dependency_identity
from .gc import collect, collect_garbage
from .materialize import bootstrap_command, inspect_materialization, materialize_capsule
from .registry import (
    activate,
    prepare,
    protected_candidate_digests,
    protected_capsule_digests,
    read_entry,
    read_events,
    retire,
    rollback,
)
from .target import runtime_target

__all__ = [
    "EngineWheel",
    "activate",
    "bootstrap_command",
    "collect",
    "collect_garbage",
    "inspect_materialization",
    "materialize_capsule",
    "build_capsule",
    "build_engine_wheel",
    "canonical_bytes",
    "dependency_identity",
    "digest",
    "prepare",
    "protected_candidate_digests",
    "protected_capsule_digests",
    "read_artifact",
    "read_entry",
    "read_events",
    "retire",
    "rollback",
    "runtime_target",
    "seal",
    "seal_candidate",
    "verify",
    "verify_payload",
]
