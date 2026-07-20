"""Resolved run seeds and deterministic domain-separated child seeds."""

from __future__ import annotations

import hashlib
import secrets

from ohlryn.backtest._validation import SpecValidationError, _require_stable_key

MAX_SEED = 2**64 - 1
_CHILD_SEED_DOMAIN = b"ohlryn.backtest.child-seed.v1\x00"


def resolve_seed(seed: int | None = None) -> int:
    """Return an explicit uint64 seed or resolve one from system entropy."""

    if seed is None:
        return _require_seed(secrets.randbits(64))
    return _require_seed(seed)


def derive_child_seed(seed: int, stable_key: str) -> int:
    """Derive a stable uint64 child using SHA-256 and an exact UTF-8 key."""

    parent = _require_seed(seed)
    key_bytes = _stable_key_bytes(stable_key)
    payload = (
        _CHILD_SEED_DOMAIN
        + parent.to_bytes(8, "big")
        + len(key_bytes).to_bytes(8, "big")
        + key_bytes
    )
    return int.from_bytes(hashlib.sha256(payload).digest()[:8], "big")


def _require_seed(value: object) -> int:
    if type(value) is not int or not 0 <= value <= MAX_SEED:
        raise SpecValidationError("seed must be an integer from 0 through 2**64 - 1")
    return value


def _stable_key_bytes(value: object) -> bytes:
    return _require_stable_key(value, "stable_key").encode("utf-8")


__all__ = ["MAX_SEED", "derive_child_seed", "resolve_seed"]
