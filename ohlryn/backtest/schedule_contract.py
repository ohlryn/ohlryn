"""Lightweight schedule-shape checks shared by config and engine assembly."""

from __future__ import annotations

from collections.abc import Mapping

_SCHEDULE_WINDOW_FIELDS = frozenset({"start", "end", "params", "source"})
_SCHEDULE_WINDOW_REQUIRED = frozenset({"start", "end", "params"})


class EngineAssemblyError(ValueError):
    """A backtest document cannot be assembled into the engine."""


def _require_schedule_shape(schedule: object) -> None:
    """Refuse a schedule this engine cannot read before running its loop."""
    if schedule is None:
        return
    if isinstance(schedule, Mapping) or not isinstance(schedule, (list, tuple)):
        raise EngineAssemblyError("strategy parameter_schedule must be a list of windows")
    for index, window in enumerate(schedule):
        label = f"strategy parameter_schedule window {index}"
        if not isinstance(window, Mapping):
            raise EngineAssemblyError(f"{label} must be an object")
        unread = sorted(set(window) - _SCHEDULE_WINDOW_FIELDS)
        if unread:
            raise EngineAssemblyError(
                f"{label} states {unread[0]!r}, which this runtime does not read; "
                f"the canonical schedule document spells a window differently"
            )
        missing = sorted(_SCHEDULE_WINDOW_REQUIRED - set(window))
        if missing:
            raise EngineAssemblyError(f"{label} requires field: {missing[0]}")
        if not isinstance(window["params"], Mapping):
            raise EngineAssemblyError(f"{label} params must be an object")
        if "source" in window and window["source"] not in {
            "wfa",
            "prefix",
            "bridge",
            "carry_forward",
        }:
            raise EngineAssemblyError(f"{label} source is unknown")
