"""Lift a strategy's declared parameter schedule onto the canonical contract.

``IStrategy.param_schedule`` is a public field holding intervals as plain
mappings. Interval semantics -- half-open bounds, the forward-only cursor, the
gap and after-end policies -- belong to :mod:`ohlryn.backtest.schedule`; this
module only converts the declared shape into those types.

The canonical contract requires entries to be ordered and non-overlapping, so a
schedule that breaks either is rejected rather than silently resolved by
first-match scan, which would answer differently.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

from ohlryn.backtest.schedule import ParameterSchedule, ScheduleEntry

# Outside every interval -- before the first and inside a gap -- the strategy's
# own parameters apply again; past the last end the last interval holds.
_GAP_POLICY = "use-base-parameters"
_AFTER_END_POLICY = "hold-last"


class ScheduleContractError(ValueError):
    """The declared schedule does not satisfy the canonical interval contract."""


def build_parameter_schedule(
    entries: Sequence[Mapping[str, Any]],
    *,
    strategy_id: str,
    indicator_param_keys: Iterable[str] = (),
) -> ParameterSchedule:
    """Convert declared ``{start, end, params}`` intervals into a schedule.

    Effects are derived from the strategy's ``indicator_param_keys``: a key in
    that list rebuilds indicator state when it changes, every other key only
    affects runtime reads. A strategy declaring ``parameter_contracts`` states
    the same fact canonically; this list is the fallback until it does.
    """

    indicator_keys = frozenset(indicator_param_keys)
    parsed: list[ScheduleEntry] = []
    previous_end: datetime | None = None
    for index, entry in enumerate(entries):
        start = _parse(entry["start"], index, "start")
        end = _parse(entry["end"], index, "end")
        if start >= end:
            raise ScheduleContractError(
                f"schedule entry {index} must start before it ends: {start} >= {end}"
            )
        if previous_end is not None and start < previous_end:
            raise ScheduleContractError(
                f"schedule entry {index} overlaps or is out of order: {start} < {previous_end}"
            )
        previous_end = end
        parameters = dict(entry["params"])
        parsed.append(
            ScheduleEntry(
                start=start,
                end=end,
                parameters=parameters,
                effects={
                    name: (
                        "recompute-indicators" if name in indicator_keys else "runtime-only"
                    )
                    for name in parameters
                },
            )
        )
    return ParameterSchedule(
        schedule_id=f"{strategy_id}:param_schedule",
        strategy_id=strategy_id,
        gap_policy=_GAP_POLICY,
        after_end_policy=_AFTER_END_POLICY,
        entries=tuple(parsed),
        # A declared schedule carries no provenance. Inventing one here would
        # make the attestation false.
        provenance={},
    )


def _parse(value: Any, index: int, field: str) -> datetime:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ScheduleContractError(
            f"schedule entry {index} {field} must be an ISO 8601 instant: {value!r}"
        ) from exc


__all__ = ["ScheduleContractError", "build_parameter_schedule"]
