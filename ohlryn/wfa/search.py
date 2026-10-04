"""Running a parameter search over a window plan.

The shape is fixed by what the two axes cost. Windows run one after another
because a window's result is a measurement of its own interval and nothing about
it depends on another window. Candidates inside a window run at once because
they are the same run repeated with different values, and there are thousands of
them.

A candidate is evaluated by writing its values into the run's own configuration
and reading that configuration back. Patching a loaded specification instead
would let a search reach values a hand-written config could not: the loader
refuses a parameter a strategy did not declare or did not make configurable, and
a candidate that skipped it would run under a value the strategy never agreed to
take. The detour costs about a millisecond against a run measured in tenths of a
second.

That detour is also what lets the search cross a process boundary at all. A
resolved specification holds read-only mappings, which do not pickle; a document
is text, and text goes anywhere.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ohlryn._validation import SpecValidationError, _require_stable_key
from ohlryn.wfa.fitness import (
    FitnessFunction,
    FitnessObservation,
    FitnessScore,
    resolve_standard_fitness,
)
from ohlryn.wfa.space import ParameterCombination, ParameterSpaceSpec, expand
from ohlryn.wfa.windows import WalkForwardWindow, WalkForwardWindowSpec, generate_windows

# Worker startup dominates a batch of short tasks: a pool of sixteen given
# thirty-two runs of a quarter-second each finishes no sooner than a pool of
# eight, because most of the wall clock is spent importing pandas sixteen times.
# Handing each worker a batch amortizes that over the batch.
DEFAULT_CHUNK_SIZE = 8
# The engine keeps candles at the end of its data window; a walk-forward
# interval does not. This is the gap between the two.
_SMALLEST_STEP = timedelta(microseconds=1)


@dataclass(frozen=True, slots=True)
class WalkForwardSearchSpec:
    """What to search, over which windows, judged by which comparison."""

    windows: WalkForwardWindowSpec
    space: ParameterSpaceSpec
    strategy_id: str
    fitness: str = "sqn"

    def __post_init__(self) -> None:
        if not isinstance(self.windows, WalkForwardWindowSpec):
            raise SpecValidationError("walk-forward search requires a window spec")
        if not isinstance(self.space, ParameterSpaceSpec):
            raise SpecValidationError("walk-forward search requires a parameter space")
        object.__setattr__(
            self, "strategy_id", _require_stable_key(self.strategy_id, "walk-forward strategy_id")
        )
        resolve_standard_fitness(self.fitness)

    @property
    def run_count(self) -> int:
        """How many engine runs the search will perform.

        One per candidate per window to fit, plus one per window to measure the
        winner out of sample. This is the number that says whether a search is
        an afternoon or a coffee break.
        """

        windows = len(generate_windows(self.windows))
        return self.space.combination_count * windows + windows


@dataclass(frozen=True, slots=True)
class CandidateScore:
    """One candidate's result in one window."""

    combination: ParameterCombination
    score: FitnessScore


@dataclass(frozen=True, slots=True)
class WindowOutcome:
    """What one window decided, and everything it looked at deciding it.

    Every candidate's score is kept, not only the winner's. A schedule says
    which values a window chose; only the full table says what it chose them
    over, which is what a later reader needs to ask whether the choice was a
    margin or a coin toss.
    """

    window: WalkForwardWindow
    scores: tuple[CandidateScore, ...]
    winner: ParameterCombination | None
    out_of_sample: FitnessScore | None

    @property
    def decided(self) -> bool:
        return self.winner is not None


@dataclass(frozen=True, slots=True)
class SearchResult:
    """Every window's outcome, oldest first."""

    outcomes: tuple[WindowOutcome, ...]

    @property
    def undecided_windows(self) -> tuple[WalkForwardWindow, ...]:
        """Windows where no candidate could be scored at all.

        Not a rejection: every candidate ran, and none of them produced a result
        the comparison had an answer for -- too few trades to have a dispersion,
        most often. A schedule still has to cover the interval, so naming these
        is what lets a later stage cover it deliberately.
        """

        return tuple(outcome.window for outcome in self.outcomes if not outcome.decided)


@dataclass(frozen=True, slots=True)
class _Evaluation:
    """One candidate over one interval: the payload that crosses to a worker."""

    config_text: str
    config_root: str
    strategy_id: str
    fitness: str
    start: datetime
    end: datetime
    # A plain dict, not the candidate's own read-only mapping: this payload
    # crosses a process boundary and a mappingproxy does not pickle.
    values: dict[str, Any] = field(default_factory=dict)


def search(
    spec: WalkForwardSearchSpec,
    *,
    config_text: str,
    config_root: Path,
    config_path: Path | None = None,
    workers: int = 1,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    evaluate: FitnessFunction | None = None,
) -> SearchResult:
    """Fit every candidate on each window's training interval and measure the winner.

    Args:
        spec: what to search and how to judge it.
        config_text: the run's configuration document. Candidates are written
            into a copy of it, so what each one runs is a configuration in its
            own right rather than a patched object.
        config_root: the directory that document's relative locations resolve
            against.
        config_path: the document path, needed to discover its adjacent default
            schedule file. When supplied, preflight uses the public document
            resolver and refuses a search that would consume a schedule.
        workers: how many processes evaluate candidates at once. One runs them
            in this process, which is what a small search or a debugging session
            wants.
        chunk_size: how many candidates a worker is handed at a time.
        evaluate: an alternative candidate evaluator. It runs in this process,
            so a search using one is sequential whatever ``workers`` says.

    Returns:
        One outcome per window, oldest first.
    """

    if workers < 1:
        raise SpecValidationError("walk-forward search needs at least one worker")
    if evaluate is None:
        _require_importable_caller(workers)
    _preflight(config_text, spec, config_path=config_path)
    candidates = expand(spec.space)
    outcomes: list[WindowOutcome] = []
    for window in generate_windows(spec.windows):
        payloads = [
            _Evaluation(
                config_text=config_text,
                config_root=str(config_root),
                strategy_id=spec.strategy_id,
                fitness=spec.fitness,
                start=window.train_start,
                end=window.train_end,
                values=dict(candidate.values),
            )
            for candidate in candidates
        ]
        results = _evaluate_all(payloads, workers=workers, chunk_size=chunk_size, using=evaluate)
        scores = tuple(
            CandidateScore(combination=candidate, score=score)
            for candidate, score in zip(candidates, results, strict=True)
        )
        winner = _select(scores)
        measured = None
        if winner is not None:
            measured = _evaluate_all(
                [
                    _Evaluation(
                        config_text=config_text,
                        config_root=str(config_root),
                        strategy_id=spec.strategy_id,
                        fitness=spec.fitness,
                        start=window.test_start,
                        end=window.test_end,
                        values=dict(winner.values),
                    )
                ],
                workers=1,
                chunk_size=1,
                using=evaluate,
            )[0]
        outcomes.append(
            WindowOutcome(window=window, scores=scores, winner=winner, out_of_sample=measured)
        )
    return SearchResult(outcomes=tuple(outcomes))


def _preflight(
    config_text: str, spec: WalkForwardSearchSpec, *, config_path: Path | None = None
) -> None:
    """Refuse a configuration the search cannot answer for, before any run.

    **One strategy.** A run settles every strategy through one account, and a
    finished run is read whole: the trades are every strategy's and the equity
    path is the account's. Scoring a candidate against that measures what the
    account did, not what the candidate did, and a second strategy's good month
    can hand a window to the wrong values. The result looks ordinary, which is
    what makes it worth refusing rather than warning about.

    **The plan's timeframe is the strategy's.** The warm-up budget is a count of
    bars, so a plan counting hours while the strategy runs on days reserves a
    twenty-fourth of what it says it does.

    **The plan's warm-up is the strategy's.** How much history a strategy needs
    is its ``required_history_bars`` setting, and nowhere else. A plan
    reserving a different number would open the first window on less history
    than the strategy states it needs -- or spend data on more -- while both
    documents look settled.
    """

    from ohlryn.backtest.engine.assembly import declared_history_bars
    from ohlryn.config import parse_jsonc, resolve_backtest_document

    document = (
        resolve_backtest_document(config_path, text=config_text).document
        if config_path is not None
        else parse_jsonc(config_text)
    )
    if not isinstance(document, dict):
        raise SpecValidationError("walk-forward search config must be a JSON object")
    strategies = document.get("strategies")
    if not isinstance(strategies, list) or not strategies:
        raise SpecValidationError("walk-forward search config must declare strategies")
    if any(entry.get("parameter_schedule") for entry in strategies):
        raise SpecValidationError(
            "walk-forward search cannot search a strategy that declares a parameter_schedule"
        )
    if len(strategies) > 1:
        others = sorted(
            str(entry.get("id")) for entry in strategies if entry.get("id") != spec.strategy_id
        )
        raise SpecValidationError(
            "walk-forward search reads a whole run, so a config carrying more than one "
            f"strategy would score {spec.strategy_id!r} on the account's results; "
            f"remove {others[0]!r} or search it separately"
        )
    declared = strategies[0].get("timeframe")
    if declared != spec.windows.timeframe:
        raise SpecValidationError(
            f"walk-forward windows are planned on {spec.windows.timeframe!r} while "
            f"{spec.strategy_id!r} runs on {declared!r}; the warm-up budget counts bars, "
            "so the two have to be the same timeframe"
        )
    needed = declared_history_bars(strategies[0])[declared]
    if spec.windows.warmup_bars != needed:
        raise SpecValidationError(
            f"walk-forward windows reserve {spec.windows.warmup_bars} {declared} bars of "
            f"warm-up while {spec.strategy_id!r} states required_history_bars {needed} for "
            f"{declared}; the strategy's setting is the one budget, so set the plan's "
            f"warmup_bars to {needed}"
        )


def _select(scores: Sequence[CandidateScore]) -> ParameterCombination | None:
    """The highest score, with ties settled by the candidate itself.

    Nothing about a tie distinguishes the candidates that hold it, so something
    outside the comparison has to. Their own canonical form is available, total,
    and the same on every run -- unlike the order the search happened to visit
    them in, which depends on how the work was scheduled.
    """

    scored = [entry for entry in scores if entry.score.scored]
    if not scored:
        return None
    scored.sort(key=lambda entry: (-float(entry.score.value or 0.0), entry.combination.canonical))
    return scored[0].combination


def _require_importable_caller(workers: int) -> None:
    """Refuse a worker pool the interpreter cannot actually start.

    Where processes are spawned rather than forked -- macOS and Windows by
    default -- each worker re-imports the module that started the run. A session
    with no module to re-import (a REPL, a notebook, a script piped in on stdin)
    cannot satisfy that, and the pool dies with `BrokenProcessPool`: a message
    about a process that vanished, naming nothing that would let a caller work
    out that its own entry point was the problem.

    Saying so before the first candidate runs costs nothing and answers the
    question the failure would not have.
    """

    import multiprocessing
    import sys

    if workers == 1 or multiprocessing.get_start_method(allow_none=False) == "fork":
        return
    main = sys.modules.get("__main__")
    if getattr(main, "__file__", None):
        return
    raise SpecValidationError(
        "walk-forward search cannot start worker processes from a session with no "
        "importable entry point: this interpreter spawns workers, and each one "
        "re-imports the module the run started from. Run the search from a script "
        'guarded by `if __name__ == "__main__":`, or pass workers=1'
    )


def _evaluate_all(
    payloads: Sequence[_Evaluation],
    *,
    workers: int,
    chunk_size: int,
    using: FitnessFunction | None,
) -> list[FitnessScore]:
    if using is not None or workers == 1:
        return [_evaluate(payload, using=using) for payload in payloads]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(_evaluate, payloads, chunksize=max(chunk_size, 1)))


def _evaluate(payload: _Evaluation, *, using: FitnessFunction | None = None) -> FitnessScore:
    """Run one candidate over one interval and score what came back."""

    from ohlryn.backtest.engine.artifact import project_engine_run
    from ohlryn.backtest.engine.assembly import build_engine
    from ohlryn.config import load_backtest_spec

    spec = load_backtest_spec(_candidate_document(payload))
    engine = build_engine(spec, config_root=Path(payload.config_root))
    engine.run()
    model = project_engine_run(engine, spec=spec, run_id=_run_id(payload))
    fitness = using if using is not None else resolve_standard_fitness(payload.fitness)
    return fitness(FitnessObservation(report=model))


def _candidate_document(payload: _Evaluation) -> str:
    """The run's own document with this candidate's values and interval in it."""

    from ohlryn.config import parse_jsonc

    document = parse_jsonc(payload.config_text)
    if not isinstance(document, dict):
        raise SpecValidationError("walk-forward search config must be a JSON object")
    data = dict(document.get("data") or {})
    data["start"] = _instant(payload.start)
    # A window's intervals are half-open, and the engine's data window is not:
    # it keeps candles at `end`. Handing the boundary over unchanged would put
    # the first out-of-sample candle in the training data and score it twice --
    # a leak of exactly the kind walk-forward exists to prevent, and one that
    # shows up as a slightly better result rather than as a failure. Backing off
    # by the smallest representable amount keeps every candle strictly before
    # the boundary and no candle on it, whatever the timeframe.
    data["end"] = _instant(payload.end - _SMALLEST_STEP)
    document["data"] = data
    strategies = document.get("strategies")
    if not isinstance(strategies, list):
        raise SpecValidationError("walk-forward search config must declare strategies")
    matched = False
    rewritten = []
    for strategy in strategies:
        entry = dict(strategy)
        if entry.get("id") == payload.strategy_id:
            if entry.get("parameter_schedule"):
                # A schedule resolves per candle and wins over the values a run
                # was configured with, so a candidate written into a config that
                # already carries one would never be the values that ran. The
                # search is what produces a schedule; it cannot also consume one.
                raise SpecValidationError(
                    f"walk-forward search cannot search strategy {payload.strategy_id!r} "
                    "while it declares a parameter_schedule: the schedule would "
                    "override every candidate"
                )
            declared = dict(entry.get("strategy_params") or {})
            entry["strategy_params"] = {**declared, **payload.values}
            matched = True
        rewritten.append(entry)
    if not matched:
        raise SpecValidationError(
            f"walk-forward search config declares no strategy {payload.strategy_id!r}"
        )
    document["strategies"] = rewritten
    return json.dumps(document)


def _run_id(payload: _Evaluation) -> str:
    """Name the run after what produced it, so a projection is traceable.

    Nothing is published, so this is not an identity anything can be looked up
    by; it is what a failure message says when one candidate of thousands is
    the one that broke.
    """

    values = ",".join(f"{name}={value}" for name, value in sorted(payload.values.items()))
    return f"wfa/{_instant(payload.start)}/{_instant(payload.end)}/{values}"


def _instant(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


__all__ = [
    "DEFAULT_CHUNK_SIZE",
    "CandidateScore",
    "SearchResult",
    "WalkForwardSearchSpec",
    "WindowOutcome",
    "search",
]
