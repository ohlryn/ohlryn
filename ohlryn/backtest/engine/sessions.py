"""Calendar profile validation for the pairs in a run.

Which profile a pair trades on is stated by the caller; the engine only checks
that the named calendar exists.
"""

from __future__ import annotations

from ohlryn.calendar import get_calendar


def normalize_session_name(name: str) -> str:
    """Validate a calendar id, accepting ``none`` as a spelling of always-open."""
    normalized = "always_open" if name == "none" else name
    return get_calendar(normalized).id.value


__all__ = ["normalize_session_name"]
