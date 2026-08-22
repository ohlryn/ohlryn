"""Turning what a search decided into a schedule the engine consumes.

A search answers one window at a time. A schedule has to answer every moment,
and the two are not the same thing: windows can be left undecided, the last one
runs past the data, and the stretch before the first one was never searched at
all. Every one of those is a hole, and a hole in a schedule is not empty -- the
run falls back to the values it was configured with, so a schedule meant to
carry a defensive setting silently stops carrying it exactly where the search
had least to say.

So the coverage is built to be total, and each interval says how it got its
values. An interval the search decided is ``searched``. One it could not decide
carries the previous decision forward -- never a later one, which would be
reading the future. The stretch before the first decision carries the first,
which is the one place there is nothing earlier to carry.

The tail is extended to where the plan meant to reach before any of that
happens. Doing it afterwards would leave a carried interval looking like the
last window, and a reader inferring the window length from it would infer the
wrong one.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ohlryn._validation import SpecValidationError, _require_stable_key
from ohlryn.backtest.reporting import canonical_json_bytes
from ohlryn.backtest.schedule import CARRIED, INITIAL, SEARCHED
from ohlryn.wfa.search import SearchResult, WalkForwardSearchSpec
from ohlryn.wfa.space import ParameterValue

SCHEDULE_SCHEMA_VERSION = 1
WITNESS_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class SearchDiagnostics:
    """What the search says about itself, beyond which values it chose.

    A walk-forward run's output is not only a parameter table; it is also an
    answer to whether the strategy is worth trusting. Values that jump from
    window to window are that answer arriving in the negative.

    No verdict is attached to any of these. Where a coefficient of variation
    stops being acceptable, and how many losing windows are too many, are
    judgements about a particular strategy; this package measures and the caller
    decides.
    """

    windows: int
    decided: int
    parameter_variation: Mapping[str, float]
    out_of_sample_mean: float | None
    out_of_sample_negative: int


CUSTOM_FITNESS = "custom"


def build_witness(
    result: SearchResult,
    *,
    spec: WalkForwardSearchSpec,
    wfa_run_id: str,
    fitness: str | None = None,
) -> bytes:
    """Record every candidate's score in every window, as canonical bytes.

    The schedule says which values each window chose. Only this says what it
    chose them over -- whether the winner won by a margin or by a hair, and
    which candidates could not be scored at all. Without it, a schedule cannot
    be re-examined for overfitting after the fact, because the evidence the
    decision was made on is gone.

    ``fitness`` names the comparison that actually ran. A search given its own
    callable did not use the name its spec carries, and a record saying it did
    would be a false one -- fingerprinted exactly, which makes it worse rather
    than better. Pass ``CUSTOM_FITNESS``, or a name of your own, whenever the
    search ran with an ``evaluate`` of its own.
    """

    payload = {
        "schema_version": WITNESS_SCHEMA_VERSION,
        "wfa_run_id": _require_stable_key(wfa_run_id, "walk-forward wfa_run_id"),
        "strategy_id": spec.strategy_id,
        "fitness": spec.fitness
        if fitness is None
        else _require_stable_key(fitness, "walk-forward witness fitness"),
        "windows": [
            {
                "train_start": _instant(outcome.window.train_start),
                "train_end": _instant(outcome.window.train_end),
                "test_start": _instant(outcome.window.test_start),
                "test_end": _instant(outcome.window.test_end),
                "planned_test_end": _instant(outcome.window.planned_test_end),
                "oos_complete": outcome.window.oos_complete,
                "winner": dict(outcome.winner.values) if outcome.winner else None,
                "out_of_sample": _score_payload(outcome.out_of_sample),
                "candidates": [
                    {
                        "parameters": dict(entry.combination.values),
                        "score": _score_payload(entry.score),
                    }
                    for entry in outcome.scores
                ],
            }
            for outcome in result.outcomes
        ],
    }
    return canonical_json_bytes(payload)


def witness_fingerprint(witness: bytes) -> str:
    """The digest a schedule names to say which search produced it."""

    return hashlib.sha256(witness).hexdigest()


def build_schedule(
    result: SearchResult,
    *,
    spec: WalkForwardSearchSpec,
    schedule_id: str,
    wfa_run_id: str,
    fingerprint: str,
    parameter_contracts: Mapping[str, Mapping[str, Any]],
    coverage_start: datetime | None = None,
    coverage_end: datetime | None = None,
) -> bytes:
    """Project a finished search into a parameter schedule document.

    Args:
        result: what the search decided, window by window.
        spec: the search those outcomes came from.
        schedule_id: this schedule's name.
        wfa_run_id: the search's name, which the witness carries too.
        fingerprint: the witness digest, so the schedule names its evidence.
        parameter_contracts: the strategy's own declarations. The effect of
            changing a parameter is the strategy's to state and this copies it;
            a search is not authority for what a parameter does.
        coverage_start: where the schedule begins. Defaults to the data start
            the windows were planned over.
        coverage_end: where it ends. Defaults to where the last window's
            measurement was planned to reach.

    Returns:
        The canonical bytes of a ParameterScheduleSpec document.
    """

    outcomes = result.outcomes
    if not outcomes:
        raise SpecValidationError("a schedule needs at least one window")
    decided = [outcome for outcome in outcomes if outcome.decided]
    if not decided:
        raise SpecValidationError(
            "no window decided on any candidate, so there are no values to schedule"
        )

    effects = _effects_for(sorted(spec.space.grid), parameter_contracts)
    start = coverage_start if coverage_start is not None else spec.windows.data_start
    if start > decided[0].window.test_start:
        # Every interval a window decided is emitted whole, so a later start
        # would not clip anything -- it would be quietly ignored, and the
        # schedule would apply searched values outside the range it was asked
        # for. Narrowing is a different operation and this is not it.
        raise SpecValidationError(
            "walk-forward coverage_start is after the first decided window, which would "
            "leave searched intervals outside the range asked for"
        )
    # The tail is extended here, before anything is carried, so the last
    # searched interval is still recognisable as a window.
    end = coverage_end if coverage_end is not None else outcomes[-1].window.planned_test_end
    if end < outcomes[-1].window.planned_test_end:
        raise SpecValidationError(
            "walk-forward coverage_end is before the last window's planned measurement, "
            "which would leave searched intervals outside the range asked for"
        )

    entries: list[dict[str, Any]] = []
    first = decided[0]
    if start < first.window.test_start:
        entries.append(
            _entry(start, first.window.test_start, _chosen(first, spec), effects, INITIAL)
        )
    carried: Mapping[str, ParameterValue] | None = None
    for outcome in outcomes:
        if outcome.window.test_start < first.window.test_start:
            # Absorbed by the initial interval above.
            continue
        values = _chosen(outcome, spec) if outcome.decided else carried
        if values is None:  # pragma: no cover - the first decided window sets it
            continue
        entries.append(
            _entry(
                outcome.window.test_start,
                outcome.window.planned_test_end,
                values,
                effects,
                SEARCHED if outcome.decided else CARRIED,
            )
        )
        if outcome.decided:
            carried = values
    last_end = outcomes[-1].window.planned_test_end
    if end > last_end and carried is not None:
        entries.append(_entry(last_end, end, carried, effects, CARRIED))

    document = {
        "schema_version": SCHEDULE_SCHEMA_VERSION,
        "schedule_id": _require_stable_key(schedule_id, "walk-forward schedule_id"),
        "strategy_id": spec.strategy_id,
        "provenance": {
            "wfa_run_id": _require_stable_key(wfa_run_id, "walk-forward wfa_run_id"),
            # A search is thousands of runs and none of them is "the" run, so
            # the schedule names the record of the search rather than picking
            # one arbitrarily and calling it the artifact this came from.
            "witness_fingerprint": _require_digest(fingerprint),
        },
        "gap_policy": "reject",
        "after_end_policy": "use-base-parameters",
        "entries": entries,
    }
    return canonical_json_bytes(document)


def diagnose(result: SearchResult, *, spec: WalkForwardSearchSpec) -> SearchDiagnostics:
    """Measure how settled the search was, without judging it."""

    decided = [outcome for outcome in result.outcomes if outcome.decided]
    variation: dict[str, float] = {}
    for name in sorted(spec.space.grid):
        values = [
            float(outcome.winner.values[name])
            for outcome in decided
            if outcome.winner is not None and isinstance(outcome.winner.values[name], (int, float))
        ]
        if len(values) < 2:
            continue
        variation[name] = _coefficient_of_variation(values)
    measured = [
        outcome.out_of_sample.value
        for outcome in decided
        if outcome.out_of_sample is not None and outcome.out_of_sample.value is not None
    ]
    return SearchDiagnostics(
        windows=len(result.outcomes),
        decided=len(decided),
        parameter_variation=variation,
        out_of_sample_mean=sum(measured) / len(measured) if measured else None,
        out_of_sample_negative=sum(1 for value in measured if value < 0),
    )


def _coefficient_of_variation(values: Sequence[float]) -> float:
    """Spread relative to level, so parameters on different scales compare.

    A lookback that moved between 20 and 40 and a stake that moved between
    2,000 and 4,000 moved by the same amount in the only sense that matters
    here. A mean of zero has no level to be relative to, and the spread is
    reported as it stands rather than divided by nothing.
    """

    average = sum(values) / len(values)
    deviation = math.sqrt(sum((value - average) ** 2 for value in values) / len(values))
    return deviation / abs(average) if average else deviation


def _chosen(outcome: Any, spec: WalkForwardSearchSpec) -> Mapping[str, ParameterValue]:
    """The searched values a window decided on, without the ones held constant.

    A held parameter is already in the run's configuration and does not change,
    so scheduling it would state the same value over and over and invite a
    reader to think it was chosen.
    """

    return {name: outcome.winner.values[name] for name in sorted(spec.space.grid)}


def _entry(
    start: datetime,
    end: datetime,
    values: Mapping[str, ParameterValue],
    effects: Mapping[str, str],
    origin: str,
) -> dict[str, Any]:
    if start >= end:
        raise SpecValidationError("a schedule interval must start before it ends")
    return {
        "start": _instant(start),
        "end": _instant(end),
        "parameters": dict(values),
        "effects": {name: effects[name] for name in values},
        "origin": origin,
    }


def _effects_for(
    names: Sequence[str], contracts: Mapping[str, Mapping[str, Any]]
) -> Mapping[str, str]:
    """Copy each searched parameter's declared effect, refusing what it may not move."""

    effects: dict[str, str] = {}
    for name in names:
        contract = contracts.get(name)
        if not isinstance(contract, Mapping):
            raise SpecValidationError(
                f"strategy declares no scheduling contract for searched parameter {name!r}"
            )
        if contract.get("schedulable") is not True:
            raise SpecValidationError(f"searched parameter {name!r} is not schedulable")
        effect = contract.get("effect")
        if effect not in ("runtime-only", "recompute-indicators"):
            raise SpecValidationError(f"parameter {name!r} declares no usable effect")
        effects[name] = str(effect)
    return effects


_HEX = frozenset("0123456789abcdef")


def _require_digest(value: object) -> str:
    if type(value) is not str or len(value) != 64 or not _HEX.issuperset(value):
        raise SpecValidationError("walk-forward fingerprint must be a lowercase sha256 digest")
    return value


def _instant(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _score_payload(score: Any) -> dict[str, Any] | None:
    if score is None:
        return None
    return {"value": score.value, "reason": score.reason}


__all__ = [
    "SCHEDULE_SCHEMA_VERSION",
    "WITNESS_SCHEMA_VERSION",
    "CUSTOM_FITNESS",
    "SearchDiagnostics",
    "build_schedule",
    "build_witness",
    "diagnose",
    "witness_fingerprint",
]
