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


def redact(message: str, secrets: Sequence[str] = ()) -> str:
    """Remove credentials from one line of log output.

    Two kinds are removed. The values this run was handed are matched exactly,
    longest first, so a short secret that is a prefix of a longer one cannot
    leave the tail of the longer one behind. Everything else is matched by
    shape -- an `Authorization` header, a field named like a key, a URL with a
    password in it -- because a third-party library logging its own request is
    not obliged to tell us which of its values are secret.

    Public because the destination is a deployment's choice. A run may keep its
    logs in a file, a journal, or both, and each of those needs the same line to
    have been cleaned the same way; leaving this inside one handler would mean
    whichever destination that handler is not writing to carries the secret.
    """

    for secret in sorted((secret for secret in secrets if secret), key=len, reverse=True):
        message = message.replace(secret, "[REDACTED]")
    message = _BEARER.sub(r"\1[REDACTED]", message)
    message = _NAMED_SECRET.sub(r"\1[REDACTED]", message)
    return _URL_CREDENTIALS.sub(r"\1[REDACTED]@", message)
