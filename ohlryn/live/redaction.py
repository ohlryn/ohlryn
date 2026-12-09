"""Taking credentials out of text before anything writes it.

Here, below both the connectors and the live run that logs for them, so a
connector cleaning the exception it raises and a run cleaning each line it logs
apply one rule rather than two that drift apart.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

_BEARER = re.compile(r"(?i)(authorization[\"']?\s*[:=]\s*)(?:Bearer|Basic)\s+[^\s,;]+")
_NAMED_SECRET = re.compile(
    r"(?i)((?:api[_-]?key|secret(?:[_-]?key)?|password|token|authorization|listenkey)"
    r"[\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_URL_CREDENTIALS = re.compile(r"(https?://)[^\s/@]+:[^\s/@]+@")
#: KIS sends an account number in two fields -- ``CANO`` the number and
#: ``ACNT_PRDT_CD`` its product code -- so the credential as configured never
#: appears whole and matching its value finds nothing. A query string ends a
#: value at ``&``.
_ACCOUNT_FIELD = re.compile(
    r"(?i)\b((?:CANO|ACNT_PRDT_CD)[\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&'\"]+)"
)

#: The shortest value this will match by substring. Below it, a "credential" is
#: indistinguishable from ordinary text -- a secret of ``s`` turns "Task was
#: destroyed" into "Ta[REDACTED][REDACTED] wa[REDACTED] de[REDACTED]troyed", so
#: the line that would have explained an incident becomes the one thing nobody
#: can read.
#:
#: This is not a weaker rule, it is an honest one: a value that short cannot be
#: protected by matching it, and pretending otherwise costs the log without
#: buying the secrecy. What still covers it is the shape matching below -- an
#: `api_key=` field or an `Authorization` header is removed whatever its value.
#: Callers that hold the names tell the operator which ones fall through.
MIN_REDACTABLE_LENGTH = 8


def unredactable(secrets: Mapping[str, str]) -> tuple[str, ...]:
    """The environment names whose values are too short to remove by matching.

    Returned as names rather than values, for a caller that wants to say so out
    loud. Saying it matters: a protection that quietly is not there is worse
    than one that was never claimed.
    """

    return tuple(
        sorted(
            name for name, value in secrets.items() if value and len(value) < MIN_REDACTABLE_LENGTH
        )
    )


def redact(message: str, secrets: Sequence[str] = ()) -> str:
    """Remove credentials from one line of log output.

    Two kinds are removed. The values this run was handed are matched exactly,
    longest first, so a short secret that is a prefix of a longer one cannot
    leave the tail of the longer one behind -- and values below
    :data:`MIN_REDACTABLE_LENGTH` are left to the shape matching, because a
    value that short matches ordinary words and would shred the line rather than
    clean it. Everything else is matched by shape -- an `Authorization` header, a
    field named like a key, an account-number field, a URL with a password in
    it -- because a third-party library logging its own request is not obliged
    to tell us which of its values are secret.

    Public because the destination is a deployment's choice. A run may keep its
    logs in a file, a journal, or both, and each of those needs the same line to
    have been cleaned the same way; leaving this inside one handler would mean
    whichever destination that handler is not writing to carries the secret.
    A connector uses it too, on the text of an exception it is about to raise,
    because an alert or a status screen reads that text without passing through
    any log handler.
    """

    matchable = (secret for secret in secrets if secret and len(secret) >= MIN_REDACTABLE_LENGTH)
    for secret in sorted(matchable, key=len, reverse=True):
        message = message.replace(secret, "[REDACTED]")
    message = _BEARER.sub(r"\1[REDACTED]", message)
    message = _NAMED_SECRET.sub(r"\1[REDACTED]", message)
    message = _ACCOUNT_FIELD.sub(r"\1[REDACTED]", message)
    return _URL_CREDENTIALS.sub(r"\1[REDACTED]@", message)


__all__ = ["MIN_REDACTABLE_LENGTH", "redact", "unredactable"]
