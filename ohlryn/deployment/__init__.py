"""Versioned standalone deployment artifact contracts (no host operations)."""

from .contract import canonical_bytes, digest, read_artifact, seal, verify, verify_payload
from .dependencies import dependency_identity
from .target import runtime_target

__all__ = [
    "canonical_bytes",
    "dependency_identity",
    "digest",
    "read_artifact",
    "runtime_target",
    "seal",
    "verify",
    "verify_payload",
]
