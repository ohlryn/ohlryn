"""Shaping for what a live run says about itself, and what must never appear in it.

What used to live here as well -- a second SQLite database holding a snapshot,
an analysis archive, a log table and the account's capital -- is gone. The run
keeps its current state in memory, its logs in a file, and its capital beside
the trades that moved it, so a live runtime now keeps one database rather than
two.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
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
