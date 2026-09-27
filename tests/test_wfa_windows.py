"""Walk-forward window boundaries: what the plan names, and what it refuses."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from ohlryn._validation import SpecValidationError
from ohlryn.data import parse_timeframe
from ohlryn.wfa import (
    WalkForwardWindowSpec,
    generate_windows,
    load_walk_forward_window_spec,
)

_MIDNIGHT = datetime(2024, 1, 1, tzinfo=UTC)


def _spec(**overrides) -> WalkForwardWindowSpec:
    fields = {
        "data_start": _MIDNIGHT,
        "data_end": _MIDNIGHT + timedelta(days=365),
        "timeframe": "1h",
        "warmup_bars": 0,
        "train_days": 60,
        "test_days": 30,
    }
    fields.update(overrides)
    return WalkForwardWindowSpec(**fields)


def _document(**overrides) -> str:
    payload = {
        "data_start": "2024-01-01T00:00:00Z",
        "data_end": "2024-12-31T00:00:00Z",  # 365 days after a leap-year start
        "timeframe": "1h",
        "warmup_bars": 0,
        "train_days": 60,
        "test_days": 30,
    }
    payload.update(overrides)
    return json.dumps(payload)


class TestBoundaries:
    def test_test_intervals_tile_the_range_end_to_end(self) -> None:
        """The measured stretches touch and never overlap.

        This is the property a later stage turns into one continuous parameter
        schedule. A step longer than the test length would leave stretches no
        window measured; a shorter one would score the same stretch twice.
        """

        windows = generate_windows(_spec())

        for earlier, later in zip(windows, windows[1:], strict=False):
            assert earlier.planned_test_end == later.test_start

    def test_training_rolls_forward_with_the_test_interval(self) -> None:
        # Rolling rather than anchored: the fit sees a fixed span of recent
        # history, not everything since the beginning.
        windows = generate_windows(_spec())

        for window in windows:
            assert window.train_end - window.train_start == timedelta(days=60)
        assert windows[1].train_start > windows[0].train_start

    def test_the_fit_ends_exactly_where_the_measurement_begins(self) -> None:
        # Half-open intervals meeting at one moment is what keeps the candle
        # that closed the fit out of the measurement.
        for window in generate_windows(_spec()):
            assert window.train_end == window.test_start

    def test_every_boundary_lands_on_midnight_even_when_the_data_does_not(self) -> None:
        """A 07:00 first candle must not make 07:00 boundaries.

        Schedule intervals are read as days. Boundaries carried over from an
        instrument's first candle put a sub-day interval at every step, so the
        origin is rounded up to midnight and the whole-day step keeps it there.
        """

        windows = generate_windows(_spec(data_start=_MIDNIGHT + timedelta(hours=7)))

        assert windows
        for window in windows:
            for moment in (
                window.train_start,
                window.train_end,
                window.test_start,
                window.planned_test_end,
            ):
                assert moment.time() == datetime.min.time()

    def test_rounding_to_midnight_never_reaches_back_before_the_data(self) -> None:
        """Rounding down would plan over candles that do not exist.

        A first candle at 07:00 rounded *down* lands at the preceding midnight —
        seven hours no store can serve. With a budget declared it is the warm-up
        that pays for them, which is the one thing the budget exists to prevent.
        """

        for warmup_bars in (0, 200):
            spec = _spec(
                data_start=_MIDNIGHT + timedelta(hours=7),
                timeframe="1d",
                warmup_bars=warmup_bars,
            )
            assert generate_windows(spec)[0].train_start >= spec.data_start + spec.warmup_span

    def test_the_same_spec_always_names_the_same_windows(self) -> None:
        # Nothing here reads a clock or a store, so a plan is reproducible from
        # its document alone.
        assert generate_windows(_spec()) == generate_windows(_spec())


class TestWarmup:
    def test_the_first_window_opens_past_the_warmup_budget(self) -> None:
        """Otherwise the first window alone begins on NaN indicators.

        The engine pulls warm-up candles from before a run's start. A window
        starting at the first candle has nothing to pull, so it would be fit
        under conditions no other window faces -- silently, and in the tool that
        decides which parameters win.
        """

        warm = _spec(timeframe="1d", warmup_bars=200)

        assert generate_windows(warm)[0].train_start >= warm.data_start + timedelta(days=200)

    def test_no_warmup_opens_the_first_window_at_the_data(self) -> None:
        assert generate_windows(_spec())[0].train_start == _MIDNIGHT

    def test_the_budget_is_bars_of_the_timeframe_the_run_uses(self) -> None:
        """The same two numbers the engine multiplies.

        Stating the budget in days instead would let the plan reserve one
        duration while the engine pulls another, and the gap would show up only
        as indicators that were not ready.
        """

        for timeframe, bars in (("15m", 200), ("1h", 200), ("1d", 30)):
            spec = _spec(timeframe=timeframe, warmup_bars=bars)
            assert spec.warmup_span == bars * parse_timeframe(timeframe)

    def test_a_deeper_warmup_costs_windows(self) -> None:
        # The budget comes out of the same range the windows do; a plan that
        # kept the window count while reserving more history would be reserving
        # nothing.
        shallow = generate_windows(_spec(timeframe="1d", warmup_bars=1))
        deep = generate_windows(_spec(timeframe="1d", warmup_bars=120))

        assert len(deep) < len(shallow)
        assert deep[0].train_start > shallow[0].train_start

    def test_a_range_that_cannot_hold_warmup_plus_one_window_is_refused(self) -> None:
        """Refusing beats planning around it.

        A plan that quietly dropped the warm-up, or came back with no windows at
        all, would read as an answer.
        """

        with pytest.raises(SpecValidationError, match="too short for warmup"):
            _spec(
                timeframe="1d",
                warmup_bars=300,
                data_end=_MIDNIGHT + timedelta(days=365),
            )

    def test_a_range_too_short_for_one_window_is_refused_without_any_warmup(self) -> None:
        with pytest.raises(SpecValidationError, match="too short for warmup"):
            _spec(data_end=_MIDNIGHT + timedelta(days=89))

    def test_a_range_holding_exactly_one_window_is_accepted(self) -> None:
        # The boundary case the refusal is written against: 60 + 30 fits in 90.
        assert len(generate_windows(_spec(data_end=_MIDNIGHT + timedelta(days=90)))) == 1


class TestTail:
    def test_a_test_interval_cut_short_by_the_data_says_so(self) -> None:
        """A short measurement must not look like a full one.

        The window carries both the end it reached and the end the plan asked
        for, so a later stage can extend to the planned end instead of inferring
        a window length from a truncated one.
        """

        windows = generate_windows(_spec(data_end=_MIDNIGHT + timedelta(days=100)))
        last = windows[-1]

        assert last.test_end == _MIDNIGHT + timedelta(days=100)
        assert last.planned_test_end == _MIDNIGHT + timedelta(days=120)
        assert not last.oos_complete

    def test_a_truncated_tail_still_carries_a_whole_training_interval(self) -> None:
        # Only the measurement is cut. A fit on less history than the others had
        # would not be comparable with them.
        last = generate_windows(_spec(data_end=_MIDNIGHT + timedelta(days=100)))[-1]

        assert last.train_end - last.train_start == timedelta(days=60)

    def test_windows_that_reach_the_planned_end_are_marked_complete(self) -> None:
        windows = generate_windows(_spec(data_end=_MIDNIGHT + timedelta(days=120)))

        assert [window.oos_complete for window in windows] == [True, True]


class TestDocument:
    def test_a_valid_document_loads_to_the_spec_it_states(self) -> None:
        loaded = load_walk_forward_window_spec(_document(warmup_bars=200, timeframe="15m"))

        assert loaded == _spec(warmup_bars=200, timeframe="15m")

    @pytest.mark.parametrize("version", [1, 2, True])
    def test_a_plan_written_with_the_old_version_field_loads_the_same(self, version) -> None:
        """Earlier plans carried ``schema_version``; it is accepted and never read."""

        assert load_walk_forward_window_spec(_document(schema_version=version)) == _spec()

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ({"data_start": "2024-01-01"}, "data_start must be an RFC 3339 UTC instant"),
            ({"data_end": "2024-12-31T00:00:00+09:00"}, "data_end must be an RFC 3339 UTC"),
            ({"timeframe": "1 hour"}, "timeframe must use a positive integer"),
            ({"warmup_bars": -1}, "warmup_bars must be an integer of at least 0"),
            ({"train_days": 0}, "train_days must be an integer of at least 1"),
            ({"test_days": True}, "test_days must be an integer"),
            ({"train_days": 60.0}, "train_days must be an integer"),
        ],
    )
    def test_a_document_outside_the_published_shape_is_refused(
        self, overrides: dict[str, object], message: str
    ) -> None:
        with pytest.raises(SpecValidationError, match=message):
            load_walk_forward_window_spec(_document(**overrides))

    def test_an_inverted_range_is_named_as_such_rather_than_as_a_short_one(self) -> None:
        # A range running backwards is also too short to hold a window, so both
        # refusals are correct and only one of them names what to fix.
        with pytest.raises(SpecValidationError, match="data_start must precede data_end"):
            load_walk_forward_window_spec(_document(data_end="2023-01-01T00:00:00Z"))

    def test_an_unknown_field_is_refused_rather_than_ignored(self) -> None:
        # A misspelled field that loaded would plan windows the document did not
        # ask for, and would report success doing it.
        with pytest.raises(SpecValidationError, match="unknown field: step_days"):
            load_walk_forward_window_spec(_document(step_days=30))

    def test_a_missing_field_is_named(self) -> None:
        payload = json.loads(_document())
        del payload["warmup_bars"]

        with pytest.raises(SpecValidationError, match="requires warmup_bars"):
            load_walk_forward_window_spec(json.dumps(payload))

    def test_text_that_is_not_an_object_is_refused(self) -> None:
        with pytest.raises(SpecValidationError, match="must be a JSON object"):
            load_walk_forward_window_spec("[]")

    def test_text_that_is_not_json_is_refused(self) -> None:
        with pytest.raises(SpecValidationError, match="not valid JSONC"):
            load_walk_forward_window_spec("{")


class TestPublishedSchema:
    """The published contract and the runtime must reject the same documents."""

    @staticmethod
    def _validator() -> Draft202012Validator:
        resources = []
        for filename in ("shared-contracts.schema.json", "walk-forward-windows.schema.json"):
            schema = json.loads(
                files("ohlryn")
                .joinpath("schemas", "shared", "v1", filename)
                .read_text(encoding="utf-8")
            )
            resources.append((schema["$id"], DRAFT202012.create_resource(schema)))
        window_schema = json.loads(
            files("ohlryn")
            .joinpath("schemas", "shared", "v1", "walk-forward-windows.schema.json")
            .read_text(encoding="utf-8")
        )
        return Draft202012Validator(window_schema, registry=Registry().with_resources(resources))

    def test_the_schema_is_a_valid_draft_2020_12_resource(self) -> None:
        Draft202012Validator.check_schema(
            json.loads(
                files("ohlryn")
                .joinpath("schemas", "shared", "v1", "walk-forward-windows.schema.json")
                .read_text(encoding="utf-8")
            )
        )

    def test_the_schema_accepts_what_the_runtime_accepts(self) -> None:
        payload = json.loads(_document(warmup_bars=200, timeframe="15m"))

        assert not list(self._validator().iter_errors(payload))
        assert load_walk_forward_window_spec(json.dumps(payload))

    def test_the_schema_accepts_an_old_plan_that_still_carries_its_version(self) -> None:
        payload = json.loads(_document(schema_version=1))

        assert not list(self._validator().iter_errors(payload))
        assert load_walk_forward_window_spec(json.dumps(payload)) == _spec()

    @pytest.mark.parametrize(
        "overrides",
        [
            {"data_start": "2024-01-01"},
            {"warmup_bars": -1},
            {"train_days": 0},
            {"test_days": 0},
            {"timeframe": "1 hour"},
            {"step_days": 30},
        ],
    )
    def test_the_schema_refuses_what_the_runtime_refuses(
        self, overrides: dict[str, object]
    ) -> None:
        payload = json.loads(_document(**overrides))

        assert list(self._validator().iter_errors(payload))
        with pytest.raises(SpecValidationError):
            load_walk_forward_window_spec(json.dumps(payload))

    def test_a_missing_field_fails_both_halves(self) -> None:
        payload = json.loads(_document())
        del payload["test_days"]

        assert list(self._validator().iter_errors(payload))
        with pytest.raises(SpecValidationError):
            load_walk_forward_window_spec(json.dumps(payload))


class TestDeclaredContract:
    """The manifest and the guide say what this package now produces."""

    @staticmethod
    def _guide(name: str) -> str:
        return (Path(__file__).parents[1] / "docs" / "guide" / name).read_text(encoding="utf-8")

    def test_the_window_rule_is_declared_supported(self) -> None:
        from ohlryn.strategy.capabilities import CapabilityState, load_capability_manifest

        windows = load_capability_manifest().capabilities["wfa.windows"]

        assert windows.state is CapabilityState.SUPPORTED
        for statement in (
            "deterministic function",
            "warm-up budget",
            "midnight-aligned",
            "is refused",
            "separate capabilities",
        ):
            assert statement in windows.notes

    def test_the_search_that_fills_the_windows_is_declared_too(self) -> None:
        """The loop closes: the engine no longer only consumes a schedule.

        What the note still refuses to claim is authority over what a parameter
        means. A search copies the effect a strategy declares; it does not
        decide one.
        """

        from ohlryn.strategy.capabilities import CapabilityState, load_capability_manifest

        manifest = load_capability_manifest()
        orchestration = manifest.capabilities["wfa.orchestration"]

        assert orchestration.state is CapabilityState.SUPPORTED
        for statement in (
            "fitted on each window's training interval",
            "searched or carried forward",
            "refused rather than searched",
            "not authority for parameter behavior",
        ):
            assert statement in orchestration.notes
        assert manifest.capabilities["wfa.fitness.standard"].state is CapabilityState.SUPPORTED

    def test_the_private_extension_still_owns_its_own_fitness(self) -> None:
        # The seam exists so this stays true rather than becoming a fork.
        from ohlryn.strategy.capabilities import CapabilityState, load_capability_manifest

        manifest = load_capability_manifest()

        for capability in ("wfa.fitness.ess", "wfa.neighbor_selection"):
            assert manifest.capabilities[capability].state is CapabilityState.PRIVATE_EXTENSION

    def test_the_guide_no_longer_sends_the_reader_outside_for_production(self) -> None:
        english = self._guide("parameter-schedule.md")
        korean = self._guide("parameter-schedule.ko.md")

        assert "not a public capability of this package" not in english
        assert "이 패키지의 공개 기능이 아닙니다" not in korean
        # The reader is sent to both halves rather than out of the package.
        for text in (english, korean):
            assert "../wfa-windows.md" in text
            assert "../wfa-search.md" in text
        assert "unsupported" not in english
