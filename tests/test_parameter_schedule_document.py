"""What a parameter schedule document may say, and how it is walked.

The runtime carries no JSON Schema dependency, so the loader is the published
``ParameterScheduleSpec`` schema's executable half rather than a check on top of
it. These are its own contract: half-open UTC intervals in order, an explicit
gap and after-end policy, values a strategy can actually take, and provenance
naming the search that produced the windows.

Reading a document is separate from running one. What a run then does with the
windows it was given is pinned where the runs are.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ohlryn.backtest.schedule import (
    ParameterSchedule,
    ParameterScheduleCursor,
    ScheduleEntry,
    load_parameter_schedule,
)
from ohlryn.backtest.spec import SpecValidationError

_FINGERPRINT = "a" * 64


def _hour(hour: int) -> str:
    return f"2026-01-01T{hour:02d}:00:00Z"


def _entry(
    start_hour: int,
    end_hour: int,
    parameters: dict[str, object],
    effects: dict[str, str],
) -> dict[str, object]:
    return {
        "start": _hour(start_hour),
        "end": _hour(end_hour),
        "parameters": parameters,
        "effects": effects,
    }


_TWO_INTERVALS = [
    _entry(0, 3, {"exit_on": 5}, {"exit_on": "recompute-indicators"}),
    _entry(3, 6, {"exit_on": 4}, {"exit_on": "recompute-indicators"}),
]


def _document(
    entries: list[dict[str, object]], overrides: dict[str, object] | None = None
) -> dict[str, object]:
    document: dict[str, object] = {
        "schema_version": 1,
        "schedule_id": "example-wfa-2026-01",
        "strategy_id": "example",
        "provenance": {
            "wfa_run_id": "wfa-2026-01",
            "run_artifact_fingerprint": _FINGERPRINT,
        },
        "gap_policy": "use-base-parameters",
        "after_end_policy": "hold-last",
        "entries": entries,
    }
    document.update(overrides or {})
    return document


def _load(document: dict[str, object]) -> ParameterSchedule:
    return load_parameter_schedule(json.dumps(document))


def test_a_well_formed_document_loads_the_windows_it_declares() -> None:
    schedule = _load(_document(_TWO_INTERVALS))

    assert schedule.strategy_id == "example"
    assert len(schedule.entries) == 2
    assert schedule.scheduled_keys == {"exit_on"}
    assert schedule.recomputed_keys == {"exit_on"}


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"gap_policy": "carry-forward"}, "gap_policy must be"),
        ({"after_end_policy": "extend"}, "after_end_policy must be"),
        ({"entries": []}, "entries must be a non-empty array"),
        (
            {"provenance": {"wfa_run_id": "wfa-2026-01"}},
            "must name its evidence",
        ),
        ({"schedule_id": "  "}, "schedule_id must be a non-empty exact string"),
        (
            {"schedule_id": "example\u0001"},
            "schedule_id must not contain Unicode control characters",
        ),
        (
            {"provenance": {"wfa_run_id": " ", "run_artifact_fingerprint": _FINGERPRINT}},
            "provenance wfa_run_id must be a non-empty exact string",
        ),
        (
            {"provenance": {"wfa_run_id": "wfa-2026-01", "run_artifact_fingerprint": "A" * 64}},
            "run_artifact_fingerprint must be a lowercase sha256 digest",
        ),
    ],
)
def test_a_malformed_document_fails_closed(overrides: dict, message: str) -> None:
    with pytest.raises(SpecValidationError, match=message):
        _load(_document(_TWO_INTERVALS, overrides))


def test_a_schedule_reads_the_same_with_or_without_the_old_version_field() -> None:
    # Earlier schedules carried schema_version 1. It never changed and nothing
    # reads it, so it is neither required nor checked.
    written = _document(_TWO_INTERVALS, {})
    without = {k: v for k, v in written.items() if k != "schema_version"}
    assert _load(without) == _load({**without, "schema_version": 1})
    assert _load(without) == _load({**without, "schema_version": 7})


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        (
            [_entry(3, 3, {"exit_on": 4}, {"exit_on": "recompute-indicators"})],
            "must start before it ends",
        ),
        (
            [
                _entry(0, 4, {"exit_on": 4}, {"exit_on": "recompute-indicators"}),
                _entry(2, 6, {"exit_on": 5}, {"exit_on": "recompute-indicators"}),
            ],
            "overlaps or is out of order",
        ),
        (
            [_entry(0, 6, {"exit_on": 4}, {"note": "runtime-only"})],
            "effect keys must be exactly its parameter keys",
        ),
        (
            [_entry(0, 6, {"exit_on": "4"}, {"exit_on": "recompute-indicators"})],
            "must be a number or a boolean",
        ),
        (
            [_entry(0, 6, {}, {})],
            "parameters must be a non-empty object",
        ),
    ],
)
def test_malformed_intervals_fail_closed(entries: list, message: str) -> None:
    with pytest.raises(SpecValidationError, match=message):
        _load(_document(entries))


@pytest.mark.parametrize("instant", ["2026-01-01T00:00:00", "2026-02-30T00:00:00Z"])
def test_an_instant_that_is_not_an_rfc_3339_utc_instant_fails_closed(instant: str) -> None:
    # The second is calendrically impossible rather than misspelled: the
    # published pattern fixes the shape but not the field ranges.
    entry = _entry(0, 6, {"exit_on": 4}, {"exit_on": "recompute-indicators"})
    entry["start"] = instant

    with pytest.raises(SpecValidationError, match="must be an RFC 3339 UTC instant"):
        _load(_document([entry]))


def test_the_published_schemas_own_valid_example_loads() -> None:
    """The code path and the published schema must accept the same documents.

    The fixture the shared config contract validates against the schema is the
    one document that must round-trip here, or the two halves have drifted.
    """

    fixture = Path(__file__).parent / "fixtures" / "shared_config" / "valid-parameter_schedule.json"

    schedule = load_parameter_schedule(fixture.read_text(encoding="utf-8"))

    assert schedule.strategy_id == "momentum-btc"
    assert schedule.gap_policy == "use-base-parameters"
    assert schedule.after_end_policy == "hold-last"
    assert schedule.scheduled_keys == {"lookback", "risk_enabled"}
    assert schedule.recomputed_keys == {"lookback"}


class _ReadCounter:
    __slots__ = ("count",)

    def __init__(self) -> None:
        self.count = 0


class _CountingEntry:
    """A schedule entry that reports how often its interval bounds were read."""

    __slots__ = ("_counter", "_entry")

    def __init__(self, entry: object, counter: _ReadCounter) -> None:
        self._entry = entry
        self._counter = counter

    @property
    def start(self):
        self._counter.count += 1
        return self._entry.start

    @property
    def end(self):
        self._counter.count += 1
        return self._entry.end


def test_resolution_does_not_rescan_the_schedule_for_every_candle() -> None:
    """A run's resolution cost must not be its windows times its candles.

    The real workload is dozens of windows over hundreds of thousands of
    candles, where rescanning the schedule per candle is the difference between
    a linear run and a quadratic one. Because the intervals are chronological
    and the simulation clock only moves forward, each interval need be looked at
    once for the whole run.
    """

    epoch = datetime(2026, 1, 1, tzinfo=UTC)
    windows = 70
    candles_per_window = 100
    counter = _ReadCounter()
    entries = [
        _CountingEntry(
            ScheduleEntry(
                start=epoch + timedelta(hours=index * candles_per_window),
                end=epoch + timedelta(hours=(index + 1) * candles_per_window),
                parameters={"exit_on": index + 2},
                effects={"exit_on": "recompute-indicators"},
            ),
            counter,
        )
        for index in range(windows)
    ]
    schedule = ParameterSchedule(
        schedule_id="scale",
        strategy_id="example",
        gap_policy="use-base-parameters",
        after_end_policy="hold-last",
        entries=entries,
        provenance={"wfa_run_id": "wfa", "run_artifact_fingerprint": _FINGERPRINT},
    )
    cursor = ParameterScheduleCursor(schedule)
    moments = [epoch + timedelta(hours=hour) for hour in range(windows * candles_per_window)]

    resolved = [cursor.index_for(moment) for moment in moments]

    assert resolved[0] == 0
    assert resolved[-1] == windows - 1
    # A rescan would cost about windows * len(moments) / 2 reads.
    assert counter.count <= 2 * (windows + len(moments))


class TestEntryOrigin:
    """How an interval got its values, when the producer said."""

    @staticmethod
    def _entries(origin: str | None = None) -> list[dict[str, object]]:
        entries = copy.deepcopy(_TWO_INTERVALS)
        if origin is not None:
            for entry in entries:
                entry["origin"] = origin
        return entries

    def test_a_schedule_that_says_nothing_is_still_valid(self) -> None:
        """A hand-written schedule was not produced by a search.

        Silence is not a claim that the values were searched for, so the field
        stays optional and absence reads as nothing said.
        """

        schedule = _load(_document(self._entries()))

        assert all(entry.origin is None for entry in schedule.entries)

    @pytest.mark.parametrize("origin", ["searched", "carried", "initial"])
    def test_a_producer_can_say_how_each_interval_got_its_values(self, origin: str) -> None:
        schedule = _load(_document(self._entries(origin)))

        assert all(entry.origin == origin for entry in schedule.entries)

    def test_an_origin_outside_the_vocabulary_is_refused(self) -> None:
        with pytest.raises(SpecValidationError, match="origin must be"):
            _load(_document(self._entries("guessed")))

    def test_an_unsupported_entry_field_is_still_refused(self) -> None:
        # Widening the shape for one named field must not open it to anything.
        entries = self._entries()
        entries[0]["confidence"] = 0.9

        with pytest.raises(SpecValidationError, match="unsupported field: confidence"):
            _load(_document(entries))


class TestProvenanceEvidence:
    """What a schedule points at to say where its values came from."""

    @staticmethod
    def _with(provenance: dict[str, object]):
        return _load(_document(_TWO_INTERVALS, {"provenance": provenance}))

    def test_a_schedule_may_name_a_run_artifact(self) -> None:
        # A caller that ran one backtest names its artifact, as before.
        schedule = self._with(
            {"wfa_run_id": "wfa-2026-01", "run_artifact_fingerprint": _FINGERPRINT}
        )

        assert schedule.provenance["run_artifact_fingerprint"] == _FINGERPRINT
        assert "witness_fingerprint" not in schedule.provenance

    def test_a_schedule_may_name_a_search_record_instead(self) -> None:
        """A walk-forward search is thousands of runs and none of them is the run.

        Naming one arbitrarily would attest something that did not produce the
        schedule; naming the record of the search is exact.
        """

        schedule = self._with({"wfa_run_id": "wfa-2026-01", "witness_fingerprint": _FINGERPRINT})

        assert schedule.provenance["witness_fingerprint"] == _FINGERPRINT

    def test_a_schedule_may_name_both(self) -> None:
        schedule = self._with(
            {
                "wfa_run_id": "wfa-2026-01",
                "run_artifact_fingerprint": _FINGERPRINT,
                "witness_fingerprint": _FINGERPRINT,
            }
        )

        assert set(schedule.provenance) == {
            "wfa_run_id",
            "run_artifact_fingerprint",
            "witness_fingerprint",
        }

    def test_a_schedule_naming_no_evidence_at_all_is_refused(self) -> None:
        with pytest.raises(SpecValidationError, match="must name its evidence"):
            self._with({"wfa_run_id": "wfa-2026-01"})

    def test_an_unsupported_provenance_field_is_refused(self) -> None:
        with pytest.raises(SpecValidationError, match="unsupported field: source"):
            self._with(
                {
                    "wfa_run_id": "wfa-2026-01",
                    "witness_fingerprint": _FINGERPRINT,
                    "source": "elsewhere",
                }
            )

    def test_a_witness_fingerprint_must_still_be_a_digest(self) -> None:
        with pytest.raises(SpecValidationError, match="witness_fingerprint must be a lowercase"):
            self._with({"wfa_run_id": "wfa-2026-01", "witness_fingerprint": "A" * 64})
