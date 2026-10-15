"""Fitting candidates window by window over a real configuration."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ohlryn._validation import SpecValidationError
from ohlryn.config import parse_jsonc
from ohlryn.wfa.fitness import scored, unscorable
from ohlryn.wfa.search import WalkForwardSearchSpec, search, strategy_warmup
from ohlryn.wfa.space import ParameterSpaceSpec
from ohlryn.wfa.windows import WalkForwardWindowSpec, generate_windows

_EXAMPLE = Path(__file__).parents[1] / "examples" / "guide-walkthrough"
_DATA_START = datetime(2026, 1, 1, tzinfo=UTC)
_DATA_END = datetime(2026, 6, 30, tzinfo=UTC)


def _config_text(*, drop_schedule: bool = True, only_spot: bool = True) -> str:
    """The shipped walkthrough config, narrowed to what a search may run over."""

    document = parse_jsonc((_EXAMPLE / "config.jsonc").read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    strategies = []
    for strategy in document["strategies"]:
        entry = dict(strategy)
        if only_spot and entry["id"] != "crossover-spot":
            continue
        if drop_schedule:
            entry.pop("parameter_schedule", None)
        # The walkthrough states no history, which serves it the engine's
        # default of a thousand days -- more than this range holds -- so these
        # searches state none.
        entry.setdefault("required_history_bars", 0)
        strategies.append(entry)
    document["strategies"] = strategies
    return json.dumps(document)


def _windows() -> WalkForwardWindowSpec:
    return WalkForwardWindowSpec(
        data_start=_DATA_START, data_end=_DATA_END, train_days=90, test_days=45
    )


def _spec(**overrides) -> WalkForwardSearchSpec:
    fields = {
        "windows": _windows(),
        "space": ParameterSpaceSpec(grid={"fast": [5, 10], "slow": [20, 40]}),
        "strategy_id": "crossover-spot",
        "fitness": "sqn",
    }
    fields.update(overrides)
    return WalkForwardSearchSpec(**fields)


@pytest.fixture
def importable_main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A `__main__` backed by a file, as a script run would have.

    Spawned workers re-import the module the run started from. Whether the test
    runner's own `__main__` is such a file depends on how it was started --
    under a parallel runner it is not -- so a test that needs one makes its own.
    """

    import sys
    import types

    script = tmp_path / "entry_point.py"
    script.write_text('if __name__ == "__main__":\n    pass\n', encoding="utf-8")
    main = types.ModuleType("__main__")
    main.__file__ = str(script)
    monkeypatch.setitem(sys.modules, "__main__", main)


class TestSearch:
    def test_search_uses_the_shared_strategy_timeframe(self) -> None:
        document = json.loads(_config_text())
        strategy = document["strategies"][0]
        strategy["required_history_bars"] = 10
        result = search(
            _spec(),
            config_text=json.dumps(document),
            config_root=_EXAMPLE,
        )

        assert any(outcome.decided for outcome in result.outcomes)

    def test_the_first_window_opens_past_the_history_the_strategy_states(self) -> None:
        document = json.loads(_config_text())
        document["strategies"][0]["required_history_bars"] = 40
        spec = _spec()

        result = search(spec, config_text=json.dumps(document), config_root=_EXAMPLE)

        assert result.outcomes[0].window.train_start == datetime(2026, 2, 10, tzinfo=UTC)

    def test_every_window_reports_a_score_for_every_candidate(self) -> None:
        result = search(_spec(), config_text=_config_text(), config_root=_EXAMPLE)

        assert result.outcomes
        for outcome in result.outcomes:
            assert len(outcome.scores) == 4
            assert {entry.combination.canonical for entry in outcome.scores} == {
                (("fast", "int", fast), ("slow", "int", slow))
                for fast in (5, 10)
                for slow in (20, 40)
            }

    def test_a_decided_window_measures_its_winner_out_of_sample(self) -> None:
        """The training score chose; the test score is what it is worth.

        Reporting only the training score would report the number the search
        maximised, which is the one number that cannot say whether it overfit.
        """

        result = search(_spec(), config_text=_config_text(), config_root=_EXAMPLE)
        decided = [outcome for outcome in result.outcomes if outcome.decided]

        assert decided
        for outcome in decided:
            assert outcome.out_of_sample is not None
            assert outcome.winner in {entry.combination for entry in outcome.scores}

    def test_the_same_search_twice_decides_the_same_way(self) -> None:
        one = search(_spec(), config_text=_config_text(), config_root=_EXAMPLE)
        other = search(_spec(), config_text=_config_text(), config_root=_EXAMPLE)

        assert [outcome.winner for outcome in one.outcomes] == [
            outcome.winner for outcome in other.outcomes
        ]

    def test_the_run_count_is_known_before_the_search_starts(self) -> None:
        """Whether a search is a coffee break or an afternoon, answered up front."""

        spec = _spec()
        warmup = strategy_warmup(json.loads(_config_text())["strategies"][0])
        windows = len(generate_windows(spec.windows, warmup=warmup))

        # Four candidates fitted on each window, plus one measurement per window.
        assert spec.run_count(warmup) == 4 * windows + windows

    @pytest.mark.usefixtures("importable_main")
    def test_candidates_evaluated_in_worker_processes_reach_the_same_answer(self) -> None:
        """A resolved specification holds read-only mappings, which do not pickle.

        What crosses the boundary is the configuration document, so a worker
        rebuilds the run from the same declaration this process would have. If
        that were not so, the parallel path would be a second implementation of
        the search and free to disagree with the sequential one.
        """

        sequential = search(_spec(), config_text=_config_text(), config_root=_EXAMPLE)
        pooled = search(
            _spec(), config_text=_config_text(), config_root=_EXAMPLE, workers=2, chunk_size=2
        )

        assert [outcome.winner for outcome in pooled.outcomes] == [
            outcome.winner for outcome in sequential.outcomes
        ]
        assert [entry.score for outcome in pooled.outcomes for entry in outcome.scores] == [
            entry.score for outcome in sequential.outcomes for entry in outcome.scores
        ]


class TestSelection:
    def test_a_tie_is_settled_by_the_candidate_not_by_the_visit_order(self) -> None:
        """Nothing about a tie distinguishes its candidates, so something must.

        The values are declared largest first, so the candidate the search
        reaches first is not the one its canonical form ranks first. A stable
        sort with no tie-break would keep the visit order and answer `fast=10`.
        """

        descending = _spec(space=ParameterSpaceSpec(grid={"fast": [10, 5], "slow": [40, 20]}))
        flat = search(
            descending,
            config_text=_config_text(),
            config_root=_EXAMPLE,
            evaluate=lambda observation: scored(1.0),
        )

        for outcome in flat.outcomes:
            assert outcome.winner is not None
            assert outcome.scores[0].combination.canonical == (
                ("fast", "int", 10),
                ("slow", "int", 40),
            )
            assert outcome.winner.canonical == (("fast", "int", 5), ("slow", "int", 20))

    def test_the_winner_is_the_highest_training_score(self) -> None:
        # The whole point of the comparison, and the one thing a constant-score
        # fixture cannot check.
        result = search(_spec(), config_text=_config_text(), config_root=_EXAMPLE)

        for outcome in result.outcomes:
            if not outcome.decided:
                continue
            best = max(
                entry.score.value
                for entry in outcome.scores
                if entry.score.scored and entry.score.value is not None
            )
            chosen = next(entry for entry in outcome.scores if entry.combination == outcome.winner)
            assert chosen.score.value == best

    def test_the_candidates_values_reach_the_run(self) -> None:
        """Otherwise every candidate is the same run and the search decides nothing.

        Writing the values into the document is the whole mechanism; if it were
        dropped, every candidate would score identically and a tie-break would
        still produce a plausible-looking winner.
        """

        result = search(_spec(), config_text=_config_text(), config_root=_EXAMPLE)

        distinct = {
            entry.score.value
            for outcome in result.outcomes
            for entry in outcome.scores
            if entry.score.scored
        }
        assert len(distinct) > 1

    def test_the_winner_is_measured_over_the_test_interval(self) -> None:
        """The fit and the measurement must not read the same candles.

        A measurement taken over the interval the values were chosen on is the
        training score again under another name -- the one number that cannot
        say whether the choice generalised.
        """

        spans: list[tuple[datetime, datetime]] = []

        def record(observation):
            equity = observation.report.equity
            spans.append((equity[0].timestamp, equity[-1].timestamp))
            return scored(1.0)

        result = search(_spec(), config_text=_config_text(), config_root=_EXAMPLE, evaluate=record)

        first = result.outcomes[0]
        # Four candidates fitted, then the winner measured.
        fitted, measured = spans[:4], spans[4]
        for opened, _closed in fitted:
            assert opened >= first.window.train_start
            assert opened < first.window.train_end
        assert measured[0] >= first.window.test_start
        assert measured[0] < first.window.test_end

    def test_a_window_no_candidate_could_score_decides_nothing(self) -> None:
        """Not a rejection: every candidate ran and none had a comparable result.

        A schedule still has to cover the interval, so the result names these
        rather than dropping them.
        """

        blank = search(
            _spec(),
            config_text=_config_text(),
            config_root=_EXAMPLE,
            evaluate=lambda observation: unscorable("nothing to compare"),
        )

        assert blank.undecided_windows == tuple(outcome.window for outcome in blank.outcomes)
        for outcome in blank.outcomes:
            assert outcome.winner is None
            assert outcome.out_of_sample is None


class TestLeakage:
    def test_training_and_measurement_never_read_the_same_candle(self) -> None:
        """The engine's data window keeps its end candle; a window's does not.

        Handing the boundary over unchanged puts the first out-of-sample candle
        in the training data and scores it twice. It leaks in the direction that
        flatters the result, so it shows up as a slightly better number rather
        than as a failure.
        """

        seen: list[tuple[datetime, datetime]] = []

        def record(observation):
            equity = observation.report.equity
            seen.append((equity[0].timestamp, equity[-1].timestamp))
            return scored(1.0)

        result = search(_spec(), config_text=_config_text(), config_root=_EXAMPLE, evaluate=record)
        window = result.outcomes[0].window
        fitted, measured = seen[:4], seen[4]

        for _opened, closed in fitted:
            assert closed < window.test_start
        assert measured[0] >= window.test_start


class TestConfiguration:
    def test_a_config_carrying_a_second_strategy_is_refused(self) -> None:
        """A finished run is read whole: the trades and the equity are the account's.

        Scoring a candidate against that measures what the account did, and a
        second strategy's good month can hand a window to the wrong values --
        producing an ordinary-looking schedule from a contaminated comparison.
        """

        with pytest.raises(SpecValidationError, match="more than one strategy"):
            search(
                _spec(),
                config_text=_config_text(only_spot=False),
                config_root=_EXAMPLE,
            )

    @pytest.mark.parametrize(
        ("declared", "warmup"),
        [
            # Nothing stated: the engine's default, a thousand of the strategy's days.
            (None, timedelta(days=1000)),
            ({"required_history_bars": 0}, timedelta(0)),
            ({"required_history_bars": 40}, timedelta(days=40)),
            ({"required_history_bars": {"1d": 40}}, timedelta(days=40)),
        ],
    )
    def test_the_warmup_is_the_strategy_setting(self, declared, warmup) -> None:
        strategy = json.loads(_config_text())["strategies"][0]
        if declared is None:
            del strategy["required_history_bars"]
        else:
            strategy.update(declared)

        assert strategy_warmup(strategy) == warmup

    def test_the_deepest_timeframe_decides_the_warmup(self) -> None:
        # The engine reaches back to the deepest start any timeframe asks for;
        # planning after the primary's alone would open the first window on an
        # informative series that has not warmed up.
        strategy = {
            "timeframe": "1h",
            "informative_timeframes": ["1d"],
            "required_history_bars": {"1h": 200, "1d": 30},
        }

        assert strategy_warmup(strategy) == timedelta(days=30)

    def test_a_strategy_whose_history_the_range_cannot_hold_is_refused(self) -> None:
        # Nothing stated asks for a thousand days, and the range holds about 180.
        document = json.loads(_config_text())
        del document["strategies"][0]["required_history_bars"]

        with pytest.raises(SpecValidationError, match="too short for warmup"):
            search(_spec(), config_text=json.dumps(document), config_root=_EXAMPLE)

    def test_a_strategy_still_declaring_warmup_bars_is_refused_as_everywhere_else(
        self, tmp_path: Path
    ) -> None:
        # The search runs candidates through the same engine assembly a backtest
        # does, so it refuses with the backtest's own words rather than fitting
        # windows on a number the engine no longer reads.
        import shutil

        from ohlryn.strategy.capabilities import RetiredDeclarationError

        shutil.copytree(_EXAMPLE, tmp_path, dirs_exist_ok=True)
        source = tmp_path / "workspace" / "strategies" / "crossover.py"
        text = source.read_text(encoding="utf-8")
        source.write_text(
            text.replace(
                "    can_short = False\n", "    can_short = False\n    warmup_bars = 40\n", 1
            ),
            encoding="utf-8",
        )

        with pytest.raises(RetiredDeclarationError, match="warmup_bars = 40"):
            search(_spec(), config_text=_config_text(), config_root=tmp_path)

    def test_searching_a_strategy_that_already_has_a_schedule_is_refused(self) -> None:
        """The schedule would win over every candidate, silently.

        A schedule resolves per candle and overrides the values a run was
        configured with, so the search would be measuring the schedule.
        """

        with pytest.raises(SpecValidationError, match="declares a parameter_schedule"):
            search(
                _spec(),
                config_text=_config_text(drop_schedule=False),
                config_root=_EXAMPLE,
            )

    def test_searching_a_document_with_a_default_schedule_file_is_refused(
        self, tmp_path: Path
    ) -> None:
        config_path = tmp_path / "search.jsonc"
        (tmp_path / "search.schedule.json").write_text(
            json.dumps(
                [
                    {
                        "start": "2026-01-01T00:00:00Z",
                        "end": "2026-04-01T00:00:00Z",
                        "params": {"fast": 5},
                    }
                ]
            ),
            encoding="utf-8",
        )

        with pytest.raises(SpecValidationError, match="declares a parameter_schedule"):
            search(
                _spec(),
                config_text=_config_text(),
                config_root=_EXAMPLE,
                config_path=config_path,
            )

    def test_a_strategy_the_config_does_not_declare_is_refused(self) -> None:
        with pytest.raises(SpecValidationError, match="no strategy 'absent'"):
            search(
                _spec(strategy_id="absent"),
                config_text=_config_text(),
                config_root=_EXAMPLE,
            )

    def test_a_fitness_outside_the_vocabulary_is_refused_before_any_run(self) -> None:
        with pytest.raises(SpecValidationError, match="must be one of"):
            _spec(fitness="sharpe")


def test_a_real_search_produces_a_schedule_the_engine_accepts() -> None:
    """The whole point, end to end: what comes out is what the engine consumes.

    Every other check here is about one stage. This one is the seam the series
    was for -- a search over real candles, projected into the parameter schedule
    format that was already being consumed, read back by the consumer.
    """

    from ohlryn.backtest.schedule import load_parameter_schedule
    from ohlryn.wfa.schedule import build_schedule, build_witness, witness_fingerprint

    spec = _spec()
    result = search(spec, config_text=_config_text(), config_root=_EXAMPLE)
    witness = build_witness(result, spec=spec, wfa_run_id="walkthrough-1")
    contracts = {
        "fast": {"kind": "number", "schedulable": True, "effect": "recompute-indicators"},
        "slow": {"kind": "number", "schedulable": True, "effect": "recompute-indicators"},
    }

    document = build_schedule(
        result,
        spec=spec,
        schedule_id="walkthrough-2026",
        wfa_run_id="walkthrough-1",
        fingerprint=witness_fingerprint(witness),
        parameter_contracts=contracts,
    )
    schedule = load_parameter_schedule(document.decode("utf-8"))

    assert schedule.strategy_id == "crossover-spot"
    assert schedule.scheduled_keys == {"fast", "slow"}
    assert schedule.recomputed_keys == {"fast", "slow"}
    # Every moment the plan covers has an owner, and each says how it got one.
    assert {entry.origin for entry in schedule.entries} <= {"initial", "searched", "carried"}
    for earlier, later in zip(schedule.entries, schedule.entries[1:], strict=False):
        assert earlier.end == later.start


class TestWorkerPool:
    """A pool the interpreter cannot start is refused before the first candidate."""

    @staticmethod
    def _guard():
        from ohlryn.wfa.search import _require_importable_caller

        return _require_importable_caller

    def test_a_session_with_no_entry_point_to_re_import_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`BrokenProcessPool` names a vanished process, not the actual cause.

        A REPL, a notebook or a piped script has no module for a spawned worker
        to re-import. Saying so before anything runs answers the question the
        failure would not have.
        """

        import sys
        import types

        monkeypatch.setattr("multiprocessing.get_start_method", lambda **_: "spawn")
        monkeypatch.setitem(sys.modules, "__main__", types.ModuleType("__main__"))

        with pytest.raises(SpecValidationError, match="importable entry point"):
            self._guard()(4)

    def test_one_worker_needs_nothing_to_re_import(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import sys
        import types

        monkeypatch.setattr("multiprocessing.get_start_method", lambda **_: "spawn")
        monkeypatch.setitem(sys.modules, "__main__", types.ModuleType("__main__"))

        self._guard()(1)

    def test_a_forking_interpreter_re_imports_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import sys
        import types

        monkeypatch.setattr("multiprocessing.get_start_method", lambda **_: "fork")
        monkeypatch.setitem(sys.modules, "__main__", types.ModuleType("__main__"))

        self._guard()(4)

    @pytest.mark.usefixtures("importable_main")
    def test_a_script_with_an_entry_point_is_allowed(self) -> None:
        self._guard()(4)
