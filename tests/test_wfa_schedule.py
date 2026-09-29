"""Turning a finished search into a schedule that covers every moment."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Annotated

import pytest

from ohlryn._validation import SpecValidationError
from ohlryn.backtest.schedule import load_parameter_schedule
from ohlryn.strategy import IStrategy, ScheduleEffect, resolve_parameter_contracts
from ohlryn.wfa.fitness import scored, unscorable
from ohlryn.wfa.schedule import (
    build_schedule,
    build_witness,
    diagnose,
    witness_fingerprint,
)
from ohlryn.wfa.search import CandidateScore, SearchResult, WalkForwardSearchSpec, WindowOutcome
from ohlryn.wfa.space import ParameterCombination, ParameterSpaceSpec
from ohlryn.wfa.windows import WalkForwardWindow, WalkForwardWindowSpec

_START = datetime(2026, 1, 1, tzinfo=UTC)
_CONTRACTS = {
    "fast": {"kind": "number", "schedulable": True, "effect": "recompute-indicators"},
    "slow": {"kind": "number", "schedulable": True, "effect": "recompute-indicators"},
}


def test_wfa_schedule_uses_resolved_annotated_effects() -> None:
    class Declared(IStrategy):
        fast: Annotated[int, ScheduleEffect.RECOMPUTE_INDICATORS] = 10
        slow: Annotated[int, ScheduleEffect.RUNTIME_ONLY] = 40

    document = _built(
        [_outcome(0, {"fast": 5, "slow": 20})],
        parameter_contracts=resolve_parameter_contracts(Declared),
    )

    assert document["entries"][0]["effects"] == {
        "fast": "recompute-indicators",
        "slow": "runtime-only",
    }


def _spec() -> WalkForwardSearchSpec:
    return WalkForwardSearchSpec(
        windows=WalkForwardWindowSpec(
            data_start=_START,
            data_end=_START + timedelta(days=200),
            timeframe="1d",
            warmup_bars=0,
            train_days=60,
            test_days=30,
        ),
        space=ParameterSpaceSpec(grid={"fast": [5, 10], "slow": [20, 40]}, fixed={"stake": 100.0}),
        strategy_id="example",
        fitness="sqn",
    )


def _window(index: int, *, truncated_to: datetime | None = None) -> WalkForwardWindow:
    train_start = _START + timedelta(days=30 * index)
    train_end = train_start + timedelta(days=60)
    planned = train_end + timedelta(days=30)
    return WalkForwardWindow(
        train_start=train_start,
        train_end=train_end,
        test_start=train_end,
        test_end=truncated_to if truncated_to is not None else planned,
        planned_test_end=planned,
    )


def _outcome(index: int, values: dict | None, *, oos: float | None = 1.0, **kwargs):
    candidates = [
        ParameterCombination(values={"fast": fast, "slow": slow, "stake": 100.0})
        for fast in (5, 10)
        for slow in (20, 40)
    ]
    winner = None if values is None else ParameterCombination(values={**values, "stake": 100.0})
    scores = tuple(
        CandidateScore(
            combination=candidate,
            score=scored(2.0) if winner is not None and candidate == winner else unscorable("no"),
        )
        for candidate in candidates
    )
    return WindowOutcome(
        window=_window(index, **kwargs),
        scores=scores,
        winner=winner,
        out_of_sample=None if winner is None or oos is None else scored(oos),
    )


def _built(outcomes, **overrides) -> dict:
    spec = _spec()
    result = SearchResult(outcomes=tuple(outcomes))
    witness = build_witness(result, spec=spec, wfa_run_id="wfa-1")
    kwargs = {
        "spec": spec,
        "schedule_id": "example-2026",
        "wfa_run_id": "wfa-1",
        "fingerprint": witness_fingerprint(witness),
        "parameter_contracts": _CONTRACTS,
    }
    kwargs.update(overrides)
    return json.loads(build_schedule(result, **kwargs))


class TestCoverage:
    def test_the_engine_loads_what_the_search_produced(self) -> None:
        """The producer's output is the consumer's input, or it is nothing.

        Everything else here is about content; this is the one check that the
        document is a schedule at all.
        """

        document = _built([_outcome(0, {"fast": 5, "slow": 20})])

        schedule = load_parameter_schedule(json.dumps(document))

        assert schedule.strategy_id == "example"
        assert schedule.entries

    def test_the_intervals_leave_no_hole(self) -> None:
        """A hole is not empty: the run falls back to its configured values.

        A schedule carrying a defensive setting would silently stop carrying it
        exactly where the search had least to say.
        """

        document = _built(
            [
                _outcome(0, {"fast": 5, "slow": 20}),
                _outcome(1, None),
                _outcome(2, {"fast": 10, "slow": 40}),
            ]
        )
        entries = document["entries"]

        assert entries[0]["start"] == "2026-01-01T00:00:00Z"
        for earlier, later in zip(entries, entries[1:], strict=False):
            assert earlier["end"] == later["start"]

    def test_the_stretch_before_the_first_decision_carries_the_first_values(self) -> None:
        document = _built([_outcome(0, {"fast": 5, "slow": 20})])
        opening = document["entries"][0]

        assert opening["origin"] == "initial"
        assert opening["parameters"] == {"fast": 5, "slow": 20}
        assert opening["end"] == "2026-03-02T00:00:00Z"

    def test_a_window_that_decided_nothing_carries_the_previous_decision(self) -> None:
        """Never a later one, which would be reading the future."""

        document = _built(
            [
                _outcome(0, {"fast": 5, "slow": 20}),
                _outcome(1, None),
                _outcome(2, {"fast": 10, "slow": 40}),
            ]
        )
        by_origin = [(entry["origin"], entry["parameters"]) for entry in document["entries"]]

        assert ("carried", {"fast": 5, "slow": 20}) in by_origin
        assert ("carried", {"fast": 10, "slow": 40}) not in by_origin

    def test_a_decided_window_says_it_was_searched(self) -> None:
        document = _built([_outcome(0, {"fast": 5, "slow": 20})])
        searched = [entry for entry in document["entries"] if entry["origin"] == "searched"]

        assert len(searched) == 1
        assert searched[0]["start"] == "2026-03-02T00:00:00Z"

    def test_a_tail_cut_short_by_the_data_still_reaches_the_planned_end(self) -> None:
        """Extending after carrying would leave a carried row looking like a window.

        A reader inferring the window length from the last interval would then
        infer the wrong one.
        """

        truncated = _START + timedelta(days=95)
        document = _built([_outcome(0, {"fast": 5, "slow": 20}, truncated_to=truncated)])

        assert document["entries"][-1]["end"] == "2026-04-01T00:00:00Z"

    def test_a_coverage_end_past_the_last_window_is_carried_to(self) -> None:
        document = _built(
            [_outcome(0, {"fast": 5, "slow": 20})],
            coverage_end=_START + timedelta(days=200),
        )
        last = document["entries"][-1]

        assert last["origin"] == "carried"
        assert last["end"] == "2026-07-20T00:00:00Z"

    def test_a_gap_would_be_refused_rather_than_filled_by_the_run(self) -> None:
        # The coverage is total by construction, so a gap is a defect here --
        # and the document says the engine must not paper over one.
        document = _built([_outcome(0, {"fast": 5, "slow": 20})])

        assert document["gap_policy"] == "reject"
        assert document["after_end_policy"] == "use-base-parameters"


class TestParameters:
    def test_only_the_searched_parameters_are_scheduled(self) -> None:
        """A held value is already in the configuration and never changed.

        Scheduling it would repeat one value in every interval and read as a
        choice the search made.
        """

        document = _built([_outcome(0, {"fast": 5, "slow": 20})])

        for entry in document["entries"]:
            assert set(entry["parameters"]) == {"fast", "slow"}

    def test_the_effect_is_copied_from_the_strategys_own_declaration(self) -> None:
        # A search is not authority for what changing a parameter costs.
        document = _built([_outcome(0, {"fast": 5, "slow": 20})])

        assert document["entries"][0]["effects"] == {
            "fast": "recompute-indicators",
            "slow": "recompute-indicators",
        }

    def test_a_searched_parameter_the_strategy_never_declared_is_refused(self) -> None:
        with pytest.raises(SpecValidationError, match="no scheduling contract"):
            _built(
                [_outcome(0, {"fast": 5, "slow": 20})],
                parameter_contracts={"fast": _CONTRACTS["fast"]},
            )

    def test_a_searched_parameter_the_strategy_will_not_let_a_schedule_move_is_refused(
        self,
    ) -> None:
        contracts = {**_CONTRACTS, "slow": {**_CONTRACTS["slow"], "schedulable": False}}

        with pytest.raises(SpecValidationError, match="not schedulable"):
            _built([_outcome(0, {"fast": 5, "slow": 20})], parameter_contracts=contracts)


class TestRefusals:
    def test_a_search_that_decided_nothing_produces_no_schedule(self) -> None:
        # Every interval would be a guess with nothing behind it.
        with pytest.raises(SpecValidationError, match="no window decided"):
            _built([_outcome(0, None)])

    def test_a_fingerprint_that_is_not_a_digest_is_refused(self) -> None:
        with pytest.raises(SpecValidationError, match="sha256"):
            _built([_outcome(0, {"fast": 5, "slow": 20})], fingerprint="not-a-digest")


class TestCoverageBounds:
    def test_a_start_that_would_drop_a_searched_interval_is_refused(self) -> None:
        """Narrowing is a different operation, and silently ignoring it is worse.

        Every decided window is emitted whole, so a later start does not clip
        anything — the schedule would simply apply searched values outside the
        range that was asked for.
        """

        with pytest.raises(SpecValidationError, match="coverage_start is after"):
            _built(
                [_outcome(0, {"fast": 5, "slow": 20})],
                coverage_start=_START + timedelta(days=100),
            )

    def test_an_end_that_would_drop_a_searched_interval_is_refused(self) -> None:
        with pytest.raises(SpecValidationError, match="coverage_end is before"):
            _built(
                [_outcome(0, {"fast": 5, "slow": 20})],
                coverage_end=_START + timedelta(days=70),
            )


class TestWitness:
    def test_a_search_with_its_own_comparison_says_so(self) -> None:
        """A record naming a comparison that did not run is a false one.

        Fingerprinting it exactly makes it worse rather than better: the digest
        attests a document that misstates how its numbers were produced.
        """

        from ohlryn.wfa.schedule import CUSTOM_FITNESS

        witness = json.loads(
            build_witness(
                SearchResult(outcomes=(_outcome(0, {"fast": 5, "slow": 20}),)),
                spec=_spec(),
                wfa_run_id="wfa-1",
                fitness=CUSTOM_FITNESS,
            )
        )

        assert witness["fitness"] == "custom"

    def test_the_schedule_names_the_search_that_produced_it(self) -> None:
        spec = _spec()
        result = SearchResult(outcomes=(_outcome(0, {"fast": 5, "slow": 20}),))
        witness = build_witness(result, spec=spec, wfa_run_id="wfa-1")

        document = json.loads(
            build_schedule(
                result,
                spec=spec,
                schedule_id="example-2026",
                wfa_run_id="wfa-1",
                fingerprint=witness_fingerprint(witness),
                parameter_contracts=_CONTRACTS,
            )
        )

        assert document["provenance"]["wfa_run_id"] == "wfa-1"
        assert document["provenance"]["witness_fingerprint"] == witness_fingerprint(witness)
        # The search produced no single run artifact to name.
        assert "run_artifact_fingerprint" not in document["provenance"]

    def test_every_candidate_is_recorded_not_only_the_winner(self) -> None:
        """Only this says whether the winner won by a margin or by a hair."""

        witness = json.loads(
            build_witness(
                SearchResult(outcomes=(_outcome(0, {"fast": 5, "slow": 20}),)),
                spec=_spec(),
                wfa_run_id="wfa-1",
            )
        )

        assert len(witness["windows"][0]["candidates"]) == 4
        assert witness["windows"][0]["winner"] == {"fast": 5, "slow": 20, "stake": 100.0}

    def test_a_witness_carries_no_format_version(self) -> None:
        """The version was a constant mixed into every witness digest and never moved."""

        witness = json.loads(
            build_witness(
                SearchResult(outcomes=(_outcome(0, {"fast": 5, "slow": 20}),)),
                spec=_spec(),
                wfa_run_id="wfa-1",
            )
        )

        assert "schema_version" not in witness

    def test_a_different_search_gets_a_different_fingerprint(self) -> None:
        one = build_witness(
            SearchResult(outcomes=(_outcome(0, {"fast": 5, "slow": 20}),)),
            spec=_spec(),
            wfa_run_id="wfa-1",
        )
        other = build_witness(
            SearchResult(outcomes=(_outcome(0, {"fast": 10, "slow": 40}),)),
            spec=_spec(),
            wfa_run_id="wfa-1",
        )

        assert witness_fingerprint(one) != witness_fingerprint(other)

    def test_the_same_search_gets_the_same_fingerprint(self) -> None:
        def witness():
            return build_witness(
                SearchResult(outcomes=(_outcome(0, {"fast": 5, "slow": 20}),)),
                spec=_spec(),
                wfa_run_id="wfa-1",
            )

        assert witness_fingerprint(witness()) == witness_fingerprint(witness())


class TestDiagnostics:
    def test_values_that_jump_between_windows_show_up_as_spread(self) -> None:
        """The output is also a verdict on whether the strategy is trustworthy."""

        steady = diagnose(
            SearchResult(
                outcomes=(
                    _outcome(0, {"fast": 5, "slow": 20}),
                    _outcome(1, {"fast": 5, "slow": 20}),
                )
            ),
            spec=_spec(),
        )
        jumpy = diagnose(
            SearchResult(
                outcomes=(
                    _outcome(0, {"fast": 5, "slow": 20}),
                    _outcome(1, {"fast": 10, "slow": 40}),
                )
            ),
            spec=_spec(),
        )

        assert steady.parameter_variation == {"fast": 0.0, "slow": 0.0}
        assert jumpy.parameter_variation["fast"] > 0.3
        # A lookback that doubled and a lookback ten times its size that also
        # doubled moved by the same amount in the only sense that compares.
        # Reporting the raw spread would call the larger one four times as
        # unstable for having larger numbers.
        assert jumpy.parameter_variation["fast"] == pytest.approx(jumpy.parameter_variation["slow"])
        # Pinned, not incidental: a caller comparing against a threshold of its
        # own would see every number move if the spread changed definition.
        # Two windows at 5 and 10 have a mean of 7.5 and a spread of 2.5.
        assert jumpy.parameter_variation["fast"] == pytest.approx(1 / 3)

    def test_no_verdict_is_attached_to_the_spread(self) -> None:
        # Where a coefficient of variation stops being acceptable is a judgement
        # about a particular strategy, and this package does not make it.
        report = diagnose(
            SearchResult(outcomes=(_outcome(0, {"fast": 5, "slow": 20}),)), spec=_spec()
        )

        assert not hasattr(report, "verdict")
        assert not hasattr(report, "stability")

    def test_the_out_of_sample_record_counts_the_windows_that_lost(self) -> None:
        report = diagnose(
            SearchResult(
                outcomes=(
                    _outcome(0, {"fast": 5, "slow": 20}, oos=2.0),
                    _outcome(1, {"fast": 5, "slow": 20}, oos=-1.0),
                    _outcome(2, None),
                )
            ),
            spec=_spec(),
        )

        assert report.windows == 3
        assert report.decided == 2
        assert report.out_of_sample_negative == 1
        assert report.out_of_sample_mean == pytest.approx(0.5)


class TestPublishedScheduleSchema:
    """The published contract and the runtime must accept the same provenance."""

    @staticmethod
    def _validator():
        from importlib.resources import files

        from jsonschema import Draft202012Validator
        from referencing import Registry
        from referencing.jsonschema import DRAFT202012

        resources = []
        for name in ("shared-contracts.schema.json", "parameter-schedule.schema.json"):
            schema = json.loads(
                files("ohlryn")
                .joinpath("schemas", "shared", "v1", name)
                .read_text(encoding="utf-8")
            )
            resources.append((schema["$id"], DRAFT202012.create_resource(schema)))
        return Draft202012Validator(
            json.loads(
                files("ohlryn")
                .joinpath("schemas", "shared", "v1", "parameter-schedule.schema.json")
                .read_text(encoding="utf-8")
            ),
            registry=Registry().with_resources(resources),
        )

    def test_the_schema_accepts_what_the_search_produces(self) -> None:
        document = _built([_outcome(0, {"fast": 5, "slow": 20})])

        assert not list(self._validator().iter_errors(document))
        assert load_parameter_schedule(json.dumps(document))

    def test_both_halves_refuse_provenance_that_names_no_evidence(self) -> None:
        document = _built([_outcome(0, {"fast": 5, "slow": 20})])
        del document["provenance"]["witness_fingerprint"]

        assert list(self._validator().iter_errors(document))
        with pytest.raises(SpecValidationError, match="must name its evidence"):
            load_parameter_schedule(json.dumps(document))

    def test_both_halves_accept_a_run_artifact_instead(self) -> None:
        document = _built([_outcome(0, {"fast": 5, "slow": 20})])
        document["provenance"] = {
            "wfa_run_id": "wfa-1",
            "run_artifact_fingerprint": document["provenance"]["witness_fingerprint"],
        }

        assert not list(self._validator().iter_errors(document))
        assert load_parameter_schedule(json.dumps(document))
