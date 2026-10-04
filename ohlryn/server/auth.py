"""Authentication primitives for the read-only monitor transport."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re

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


def validate_basic_credentials(username: str | None, password: str | None) -> None:
    """Require an explicit usable pair, without echoing either secret on failure."""
    if username is None and password is None:
        return
    for value in (username, password):
        if (
            not isinstance(value, str)
            or not value.strip()
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
        ):
            raise ValueError(
                "Basic authentication requires a nonempty username/password pair "
                "without control characters"
            )
    if username is not None and ":" in username:
        raise ValueError("Basic authentication username must not contain a colon")


def basic_credentials(authorization: str | None) -> tuple[str, str] | None:
    """Decode RFC 7617 UTF-8 user-pass; split only the first colon."""
    if authorization is None:
        return None
    scheme, separator, encoded = authorization.partition(" ")
    if not separator or scheme.casefold() != "basic" or not encoded:
        return None
    try:
        decoded = base64.b64decode(encoded.lstrip(" "), validate=True).decode("utf-8")
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return None
    username, separator, password = decoded.partition(":")
    if not separator:
        return None
    try:
        validate_basic_credentials(username, password)
    except ValueError:
        return None
    return username, password


def basic_is_authorized(
    authorization: str | None, username: str | None, password: str | None
) -> bool:
    """Compare both credentials even if the username differs."""
    candidate = basic_credentials(authorization)
    if candidate is None or username is None or password is None:
        return False
    username_matches = token_matches(candidate[0], username)
    password_matches = token_matches(candidate[1], password)
    return username_matches & password_matches


__all__ = [
    "basic_credentials",
    "basic_is_authorized",
    "bearer_token",
    "token_matches",
    "validate_access_token",
    "validate_basic_credentials",
]
