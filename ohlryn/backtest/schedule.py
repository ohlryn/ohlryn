"""Parameter schedule reading and interval resolution.

A ``ParameterScheduleSpec`` names the intervals in which a strategy runs with
different parameter values. Ohlryn owns the mechanism -- the document shape, the
interval semantics, and the resolution -- and, since the walk-forward producer
landed, can be the caller that fills one in: see ``ohlryn.wfa``. A schedule
written by hand is no less valid for it, and says nothing about where its values
came from.

``schemas/shared/v1/parameter-schedule.schema.json`` is the published contract
and these checks are its executable half: the runtime carries no JSON Schema
dependency, so the shape is enforced here and the two must agree.

Resolution is forward-only. A run asks which interval owns each candle, and
because the intervals are chronological and non-overlapping the answer never
moves backwards, so a cursor answers in constant time rather than rescanning a
schedule that may hold dozens of windows on every one of a few hundred thousand
candles.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ohlryn.backtest._validation import SpecValidationError, _require_stable_key

RUNTIME_ONLY = "runtime-only"
RECOMPUTE_INDICATORS = "recompute-indicators"
_EFFECTS = (RUNTIME_ONLY, RECOMPUTE_INDICATORS)
_GAP_POLICIES = ("use-base-parameters", "reject")
_AFTER_END_POLICIES = ("use-base-parameters", "hold-last", "reject")
_ROOT_FIELDS = frozenset(
    {
        "schema_version",
        "schedule_id",
        "strategy_id",
        "provenance",
        "gap_policy",
        "after_end_policy",
        "entries",
    }
)
_ENTRY_FIELDS = frozenset({"start", "end", "parameters", "effects"})
# How an interval got its values. A schedule produced by a search covers every
# moment between its first window and its planned end, but not every moment was
# chosen: an interval no candidate could be scored on carries the values that
# came before it, and the stretch before the first window carries the first
# values chosen. Left unsaid, a file cannot be asked which of its intervals the
# search actually decided -- so the reader would have to guess, and a carried
# interval reads as a decision nobody made.
SEARCHED = "searched"
CARRIED = "carried"
INITIAL = "initial"
_ORIGINS = (SEARCHED, CARRIED, INITIAL)
_OPTIONAL_ENTRY_FIELDS = frozenset({"origin"})
_PROVENANCE_REQUIRED = frozenset({"wfa_run_id"})
# What a schedule points at to say where its values came from. A caller that ran
# one backtest names its artifact. A walk-forward search ran thousands and none
# of them is "the" run, so naming one would be arbitrary -- it names the record
# of the search instead. Either is evidence; neither is optional, so a document
# carrying no digest at all is refused.
_PROVENANCE_EVIDENCE = ("run_artifact_fingerprint", "witness_fingerprint")
_PROVENANCE_FIELDS = _PROVENANCE_REQUIRED | frozenset(_PROVENANCE_EVIDENCE)
_UTC_INSTANT = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|\+00:00)$"
)
_SHA256 = re.compile(r"^[0-9a-f]{64}$")

# What ``index_for`` answers with where no interval owns the moment. A run
# outside every interval either falls back to the parameters the strategy was
# configured with or fails, which the schedule declares rather than implies.
BASE_PARAMETERS = -1
REJECTED_GAP = -2
REJECTED_AFTER_END = -3


@dataclass(frozen=True, slots=True)
class ScheduleEntry:
    """One half-open interval and the parameter values that own it."""

    start: datetime
    end: datetime
    parameters: Mapping[str, Any]
    effects: Mapping[str, str]
    origin: str | None = None


@dataclass(frozen=True, slots=True)
class ParameterSchedule:
    """A whole schedule document, already checked against its published shape."""

    schedule_id: str
    strategy_id: str
    gap_policy: str
    after_end_policy: str
    entries: Sequence[ScheduleEntry]
    provenance: Mapping[str, str]

    @property
    def scheduled_keys(self) -> frozenset[str]:
        return frozenset(key for entry in self.entries for key in entry.parameters)

    @property
    def recomputed_keys(self) -> frozenset[str]:
        """Keys whose change rebuilds indicator state rather than only runtime reads."""

        return frozenset(
            key
            for entry in self.entries
            for key, effect in entry.effects.items()
            if effect == RECOMPUTE_INDICATORS
        )


class ParameterScheduleCursor:
    """Forward-only resolution of which interval owns a moment."""

    __slots__ = ("_after_end_policy", "_cursor", "_entries", "_gap_policy", "_last_moment")

    def __init__(self, schedule: ParameterSchedule) -> None:
        self._entries = schedule.entries
        self._gap_policy = schedule.gap_policy
        self._after_end_policy = schedule.after_end_policy
        self._cursor = 0
        self._last_moment: datetime | None = None

    def index_for(self, moment: datetime) -> int:
        """Return the owning entry index, or one of the module's sentinels.

        An interval is start-inclusive and end-exclusive, so an interval whose
        end has passed can never own a later moment and the cursor never needs
        to look at it again. A moment before the first interval is a gap, the
        same as a moment between two of them.
        """

        entries = self._entries
        # A clock that moved backwards would leave the cursor past its answer.
        if self._last_moment is not None and moment < self._last_moment:
            self._cursor = 0
        self._last_moment = moment
        cursor = self._cursor
        while cursor < len(entries) and entries[cursor].end <= moment:
            cursor += 1
        self._cursor = cursor
        if cursor == len(entries):
            if self._after_end_policy == "hold-last":
                return len(entries) - 1
            if self._after_end_policy == "reject":
                return REJECTED_AFTER_END
            return BASE_PARAMETERS
        if entries[cursor].start <= moment:
            return cursor
        return REJECTED_GAP if self._gap_policy == "reject" else BASE_PARAMETERS


def load_parameter_schedule(text: str) -> ParameterSchedule:
    """Read one schedule document, rejecting everything its schema rejects."""

    from ohlryn.config import parse_jsonc

    try:
        document = parse_jsonc(text)
    except SpecValidationError as exc:
        raise SpecValidationError(f"parameter schedule is not valid JSONC: {exc}") from exc
    if not isinstance(document, Mapping):
        raise SpecValidationError("parameter schedule must be a JSON object")
    unknown = sorted(set(document) - _ROOT_FIELDS)
    if unknown:
        raise SpecValidationError(f"parameter schedule has an unsupported field: {unknown[0]}")
    missing = sorted(_ROOT_FIELDS - set(document))
    if missing:
        raise SpecValidationError(f"parameter schedule requires field: {missing[0]}")
    version = document["schema_version"]
    # The type check comes first: ``True != 1`` is false, so the value check
    # alone would read as if it accepted a boolean.
    if type(version) is not int or version != 1:
        raise SpecValidationError("parameter schedule schema_version must be 1")
    schedule_id = _require_identity(document["schedule_id"], "parameter schedule schedule_id")
    strategy_id = _require_identity(document["strategy_id"], "parameter schedule strategy_id")
    gap_policy = _require_choice(
        document["gap_policy"], _GAP_POLICIES, "parameter schedule gap_policy"
    )
    after_end_policy = _require_choice(
        document["after_end_policy"],
        _AFTER_END_POLICIES,
        "parameter schedule after_end_policy",
    )
    return ParameterSchedule(
        schedule_id=schedule_id,
        strategy_id=strategy_id,
        gap_policy=gap_policy,
        after_end_policy=after_end_policy,
        entries=_parse_entries(document["entries"]),
        provenance=_parse_provenance(document["provenance"]),
    )


def _parse_entries(value: object) -> tuple[ScheduleEntry, ...]:
    if not isinstance(value, Sequence) or isinstance(value, str) or not value:
        raise SpecValidationError("parameter schedule entries must be a non-empty array")
    entries: list[ScheduleEntry] = []
    previous_end: datetime | None = None
    for index, item in enumerate(value):
        if not isinstance(item, Mapping) or not _ENTRY_FIELDS <= set(item):
            raise SpecValidationError(
                f"schedule entry {index} must declare exactly start, end, parameters, and effects"
            )
        unknown = sorted(set(item) - _ENTRY_FIELDS - _OPTIONAL_ENTRY_FIELDS)
        if unknown:
            raise SpecValidationError(
                f"schedule entry {index} has an unsupported field: {unknown[0]}"
            )
        start = _parse_instant(item["start"], index, "start")
        end = _parse_instant(item["end"], index, "end")
        if start >= end:
            raise SpecValidationError(f"schedule entry {index} must start before it ends")
        if previous_end is not None and start < previous_end:
            raise SpecValidationError(f"schedule entry {index} overlaps or is out of order")
        previous_end = end
        parameters = _parse_parameters(item["parameters"], index)
        entries.append(
            ScheduleEntry(
                start=start,
                end=end,
                parameters=parameters,
                effects=_parse_effects(item["effects"], parameters, index),
                origin=_parse_origin(item.get("origin"), index),
            )
        )
    return tuple(entries)


def _parse_parameters(value: object, index: int) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or not value:
        raise SpecValidationError(f"schedule entry {index} parameters must be a non-empty object")
    parameters: dict[str, Any] = {}
    for key in sorted(value):
        _require_text(key, f"schedule entry {index} parameter name")
        scheduled = value[key]
        # bool is an int in Python, so the boolean case is settled first.
        if type(scheduled) is not bool and type(scheduled) not in (int, float):
            raise SpecValidationError(
                f"schedule entry {index} parameter {key} must be a number or a boolean"
            )
        parameters[key] = scheduled
    return parameters


def _parse_effects(value: object, parameters: Mapping[str, Any], index: int) -> Mapping[str, str]:
    if not isinstance(value, Mapping) or set(value) != set(parameters):
        raise SpecValidationError(
            f"schedule entry {index} effect keys must be exactly its parameter keys"
        )
    effects: dict[str, str] = {}
    for key in sorted(value):
        effects[key] = _require_choice(value[key], _EFFECTS, f"schedule entry {index} effect {key}")
    return effects


def _parse_origin(value: object, index: int) -> str | None:
    """How this interval got its values, when the producer said.

    A hand-written schedule says nothing, which is not the same as claiming the
    values were searched for. `None` is that silence.
    """

    if value is None:
        return None
    return _require_choice(value, _ORIGINS, f"schedule entry {index} origin")


def _parse_provenance(value: object) -> Mapping[str, str]:
    if not isinstance(value, Mapping) or not _PROVENANCE_REQUIRED <= set(value):
        raise SpecValidationError("parameter schedule provenance must declare wfa_run_id")
    unknown = sorted(set(value) - _PROVENANCE_FIELDS)
    if unknown:
        raise SpecValidationError(
            f"parameter schedule provenance has an unsupported field: {unknown[0]}"
        )
    provenance = {
        "wfa_run_id": _require_identity(
            value["wfa_run_id"], "parameter schedule provenance wfa_run_id"
        )
    }
    for name in _PROVENANCE_EVIDENCE:
        if name not in value:
            continue
        digest = value[name]
        if type(digest) is not str or not _SHA256.match(digest):
            raise SpecValidationError(
                f"parameter schedule {name} must be a lowercase sha256 digest"
            )
        provenance[name] = digest
    if not any(name in provenance for name in _PROVENANCE_EVIDENCE):
        raise SpecValidationError(
            "parameter schedule provenance must name its evidence: "
            "run_artifact_fingerprint or witness_fingerprint"
        )
    return provenance


def _parse_instant(value: object, index: int, field: str) -> datetime:
    # The published pattern fixes the shape but not the field ranges, so a
    # calendrically impossible instant like 2024-02-30 matches it and only fails
    # when it is read. That failure is this document's, so it leaves as one.
    if type(value) is not str or not _UTC_INSTANT.match(value):
        raise SpecValidationError(f"schedule entry {index} {field} must be an RFC 3339 UTC instant")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SpecValidationError(
            f"schedule entry {index} {field} must be an RFC 3339 UTC instant"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() != UTC.utcoffset(None):
        raise SpecValidationError(f"schedule entry {index} {field} must be UTC")
    return parsed


def _require_identity(value: object, label: str) -> str:
    """Hold a schema ``stableId`` to the identity rules the rest of a run uses.

    The published pattern excludes control characters and bounds the length; the
    canonical helper does that and also rejects surrounding whitespace, which is
    stricter than the schema by exactly the amount that keeps a schedule's
    strategy id comparable to the payload id it has to match.
    """

    return _require_stable_key(value, label)


def _require_text(value: object, label: str) -> str:
    """Hold a schema ``nonBlankString`` to containing something other than space."""

    if type(value) is not str or not value.strip():
        raise SpecValidationError(f"{label} must be a non-blank string")
    return value


def _require_choice(value: object, allowed: Sequence[str], label: str) -> str:
    if value not in allowed:
        choices = " or ".join(allowed)
        raise SpecValidationError(f"{label} must be {choices}")
    return str(value)


__all__ = [
    "BASE_PARAMETERS",
    "CARRIED",
    "INITIAL",
    "RECOMPUTE_INDICATORS",
    "REJECTED_AFTER_END",
    "REJECTED_GAP",
    "RUNTIME_ONLY",
    "SEARCHED",
    "ParameterSchedule",
    "ParameterScheduleCursor",
    "ScheduleEntry",
    "load_parameter_schedule",
]
