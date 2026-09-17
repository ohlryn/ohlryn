"""Decryption for the one KIS frame that arrives encrypted.

The execution-notice stream carries its body as base64 AES-256-CBC, and the
key and IV arrive in the subscription response rather than being derived from
anything. So this is transport, not security: KIS chose the cipher and the key
exchange, and the connector's job is to read what it is sent.

Worth writing down because it looks stronger than it is: the response that
carries the key travels over ``ws://``. An observer of that socket has both the
key and the ciphertext. Nothing here can change that — it is the venue's
protocol — and the mitigation that matters is elsewhere: no account number
reaches a log or an artifact, whatever the socket does.
"""

from __future__ import annotations

import base64

from ohlryn.live.errors import LiveDependencyError


def _decrypt_cbc(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    """AES-256-CBC, or the sentence that names the extra providing it."""

    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:  # pragma: no cover - only without the live extra
        raise LiveDependencyError(
            "reading kis execution notices needs the optional live dependency. "
            "Install it with: pip install 'ohlryn[live]'"
        ) from exc
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return bytes(decryptor.update(ciphertext) + decryptor.finalize())


def decrypt_notice(key: str, iv: str, payload: str) -> str:
    """One execution-notice body, as the caret-separated text it encodes.

    Unpadded by hand rather than through a PKCS7 helper, so that a frame whose
    padding does not describe itself raises here instead of returning a body
    with trailing bytes that would then be split into fields.
    """

    padded = _decrypt_cbc(key.encode(), iv.encode(), base64.b64decode(payload))
    if not padded:
        raise ValueError("kis execution notice decrypted to nothing")
    pad = padded[-1]
    if pad < 1 or pad > 16 or pad > len(padded):
        raise ValueError("kis execution notice carries padding that describes nothing")
    if any(byte != pad for byte in padded[-pad:]):
        raise ValueError("kis execution notice padding is inconsistent")
    return padded[:-pad].decode("utf-8")


__all__ = ["decrypt_notice"]
