"""Shaping for what a live run says about itself, and what must never appear in it.

What used to live here as well -- a second SQLite database holding a snapshot,
an analysis archive, a log table and the account's capital -- is gone. The run
keeps its current state in memory, its logs in a file, and its capital beside
the trades that moved it, so a live runtime now keeps one database rather than
two.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any


def json_value(value: Any) -> Any:
    """Keep public scalar data; non-finite/missing analysis becomes JSON null."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, datetime):
        # A missing instant is a fact about the analysis, not a broken contract. Higher
        # timeframes are attached one interval late so a candle never sees an unfinished
        # one, which leaves the warmup head of every merged frame without a counterpart
        # -- pandas spells that `NaT`, and `NaT` is a `datetime`. Refusing it lets one
        # row stop the whole run's publication, and the screen then loses positions and
        # performance too. Non-finite floats already become null here for the same
        # reason. An instant that exists but names no timezone is still refused: not
        # knowing when something happened is different from it not having happened.
        return None if value != value else _instant(value)
    if isinstance(value, Enum):
        return json_value(value.value)
    if is_dataclass(value) and not isinstance(value, type):
        return json_value(asdict(value))
    if isinstance(value, Mapping):
        return {str(key): json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(item) for item in value]
    if type(value).__module__.startswith("numpy") and callable(getattr(value, "item", None)):
        return json_value(value.item())
    return None


def _instant(value: datetime | str) -> str:
    moment = (
        datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    )
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("operator observation timestamps must have a timezone")
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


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
    it -- because a third-party
    library logging its own request is not obliged to tell us which of its
    values are secret.

    Public because the destination is a deployment's choice. A run may keep its
    logs in a file, a journal, or both, and each of those needs the same line to
    have been cleaned the same way; leaving this inside one handler would mean
    whichever destination that handler is not writing to carries the secret.
    """

    matchable = (secret for secret in secrets if secret and len(secret) >= MIN_REDACTABLE_LENGTH)
    for secret in sorted(matchable, key=len, reverse=True):
        message = message.replace(secret, "[REDACTED]")
    message = _BEARER.sub(r"\1[REDACTED]", message)
    message = _NAMED_SECRET.sub(r"\1[REDACTED]", message)
    message = _ACCOUNT_FIELD.sub(r"\1[REDACTED]", message)
    return _URL_CREDENTIALS.sub(r"\1[REDACTED]@", message)
