"""Authentication primitives for the read-only monitor transport."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
from collections.abc import Iterable

MONITOR_WS_PROTOCOL = "ohlryn.monitor.v1"
_AUTH_PROTOCOL_PREFIX = "ohlryn.auth."
_ACCESS_TOKEN = re.compile(r"[A-Za-z0-9._~-]{32,256}")


def validate_access_token(token: str) -> None:
    """Require a header-safe format and a minimum random-token length."""

    if _ACCESS_TOKEN.fullmatch(token) is None:
        raise ValueError("monitor access token must contain 32-256 URL-safe ASCII characters")


def bearer_token(authorization: str | None) -> str | None:
    """Return an exact Bearer credential without accepting other schemes."""

    if authorization is None:
        return None
    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.casefold() != "bearer" or not token:
        return None
    return token


def token_matches(candidate: str | None, expected: str) -> bool:
    """Compare fixed-size digests so candidate length does not affect comparison."""

    candidate_digest = hashlib.sha256((candidate or "").encode()).digest()
    expected_digest = hashlib.sha256(expected.encode()).digest()
    return hmac.compare_digest(candidate_digest, expected_digest)


def websocket_token(protocols: Iterable[str]) -> str | None:
    """Decode the first well-formed auth subprotocol without reflecting it."""

    for protocol in protocols:
        if not protocol.startswith(_AUTH_PROTOCOL_PREFIX):
            continue
        encoded = protocol.removeprefix(_AUTH_PROTOCOL_PREFIX)
        padding = "=" * (-len(encoded) % 4)
        try:
            return base64.b64decode(
                encoded + padding,
                altchars=b"-_",
                validate=True,
            ).decode()
        except (binascii.Error, UnicodeDecodeError):
            return None
    return None


def websocket_is_authorized(protocols: Iterable[str], expected: str) -> bool:
    """Require both the versioned monitor protocol and the shared token."""

    offered = tuple(protocols)
    return MONITOR_WS_PROTOCOL in offered and token_matches(websocket_token(offered), expected)


__all__ = [
    "MONITOR_WS_PROTOCOL",
    "bearer_token",
    "token_matches",
    "validate_access_token",
    "websocket_is_authorized",
]
