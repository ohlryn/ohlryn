"""Venue-safe client order identity shared by live application and connectors."""

from __future__ import annotations

import hashlib
import uuid

_PERSONALIZATION = b"ohlryn-order-v1"
_PREFIX = "oh1_"
_GRID_PREFIX = "ohg_"


def _compact(prefix: str, components: tuple[object, ...]) -> str:
    """Hash a length-framed logical identity under one fixed wire namespace."""

    digest = hashlib.blake2b(digest_size=16, person=_PERSONALIZATION)
    for component in components:
        encoded = str(component).encode("utf-8")
        digest.update(len(encoded).to_bytes(4, "big"))
        digest.update(encoded)
    return f"{prefix}{digest.hexdigest()}"


def compact_client_order_id(*components: object) -> str:
    """Hash a length-framed logical identity into the common 36-char wire shape."""

    return _compact(_PREFIX, components)


def compact_grid_order_id(*components: object) -> str:
    """Reproduce an older grid identity while restoring existing orders."""

    return _compact(_GRID_PREFIX, components)


def new_grid_order_id() -> str:
    """Give a new grid submission its own venue-safe, 36-character identity."""

    return f"{_GRID_PREFIX}{uuid.uuid4().hex}"


def new_position_order_id() -> str:
    """Give a new position exit or protection attempt its own wire identity."""

    return f"{_PREFIX}{uuid.uuid4().hex}"


def is_compact_grid_order_id(value: str) -> bool:
    """Whether an opaque ID belongs to the private grid wire namespace."""

    return value.startswith(_GRID_PREFIX) and len(value) == 36


__all__ = [
    "compact_client_order_id",
    "compact_grid_order_id",
    "is_compact_grid_order_id",
    "new_grid_order_id",
    "new_position_order_id",
]
