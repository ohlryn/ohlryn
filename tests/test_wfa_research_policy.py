"""The CLI offers standard fitness and ordered installed window policies."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from ohlryn._validation import SpecValidationError
from ohlryn.backtest.artifacts import BackendIdentity
from ohlryn.backtest.backends import CandidateRun, CandidateTrade
from ohlryn.wfa.fitness import FitnessScore, scored, unscorable
from ohlryn.wfa.research_policy import (
    WindowAssessment,
    WindowCandidate,
    WindowContext,
    load_window_policy,
    score_window,
)


def _run(run_id: str, pnls: tuple[float, ...]) -> CandidateRun:
    return CandidateRun(
        "a" * 64,
        run_id,
        BackendIdentity("test.rust", "1"),
        tuple(
            CandidateTrade("BTC/USDT:USDT", datetime(2026, 1, 1, tzinfo=UTC), pnl, pnl)
            for pnl in pnls
        ),
        (1000.0, 1100.0, 1050.0),
        equity_timestamps=np.array(
            ["2026-01-01T00:00:00", "2026-01-02T00:00:00", "2026-01-03T00:00:00"],
            dtype="datetime64[ms]",
        ),
        min_equity=(1000.0, 1090.0, 1040.0),
    )


def _context(**options) -> WindowContext:
    return WindowContext(
        start=datetime(2026, 1, 1, tzinfo=UTC),
        end=datetime(2026, 1, 4, tzinfo=UTC),
        data_dir=Path("unused"),
        workspace_path=Path("unused"),
        document={"account": {"settlement_currency": "USDT"}},
        options=options,
    )


def test_builtin_sqn_uses_existing_fitness_function_and_no_alpha_options() -> None:
    candidates = (
        WindowCandidate({"fast": 5}, _run("first", (10.0, -5.0, 20.0))),
        WindowCandidate({"fast": 10}, _run("second", (5.0, -5.0, 5.0))),
    )
    scored_rows = score_window(candidates, _context(fitness="sqn"))
    assert len(scored_rows) == 2
    assert scored_rows[0].run_id == "first"
    assert scored_rows[0].score.scored
    assert scored_rows[0].score.value != scored_rows[1].score.value


@pytest.mark.parametrize("name", ["sqn", "sortino", "cagr", "calmar"])
def test_all_shipped_fitness_names_work_with_candidate_report(name: str) -> None:
    candidate = WindowCandidate({"fast": 5}, _run("first", (10.0, -5.0, 20.0)))
    (assessment,) = score_window((candidate,), _context(fitness=name))
    assert assessment.eligible
    assert assessment.score.scored


def test_opaque_window_policy_sees_all_candidates_and_options(monkeypatch) -> None:
    candidates = (
        WindowCandidate({"fast": 5}, _run("first", (1.0,))),
        WindowCandidate({"fast": 10}, _run("second", (1.0,))),
    )

    class Plugin:
        implementation_digest = "b" * 64

        def __call__(self, received, context):
            assert received == candidates
            assert context.options["selection_bias"] == 0.8
            return (
                WindowAssessment("first", scored(0.3)),
                WindowAssessment("second", unscorable("death"), False, "death"),
            )

    plugin = Plugin()
    ep = SimpleNamespace(load=lambda: plugin)
    monkeypatch.setattr(
        "ohlryn.wfa.research_policy.metadata.entry_points",
        lambda **kwargs: (ep,) if kwargs["name"] == "sample.rank" else (),
    )
    assert load_window_policy("sample.rank") is plugin
    rows = score_window(
        candidates, _context(window_policy="sample.rank", selection_bias=0.8), policy=plugin
    )
    assert rows[0].score == FitnessScore(value=0.3)
    assert rows[1].eligible is False


@pytest.mark.parametrize(
    "wrong", [(), (WindowAssessment("second", scored(1.0)), WindowAssessment("first", scored(0.0)))]
)
def test_policy_result_length_and_order_are_checked(wrong) -> None:
    candidates = (
        WindowCandidate({"fast": 5}, _run("first", (1.0,))),
        WindowCandidate({"fast": 10}, _run("second", (1.0,))),
    )
    with pytest.raises(SpecValidationError, match="count|order"):
        score_window(candidates, _context(window_policy="sample.rank"), policy=lambda *_: wrong)


@pytest.mark.parametrize(
    "assessment",
    [
        WindowAssessment("first", FitnessScore(value=float("nan"))),
        WindowAssessment("first", FitnessScore(value="bad")),
        WindowAssessment("first", FitnessScore(value=True)),
        WindowAssessment("first", unscorable("bad")),
        WindowAssessment("first", scored(1.0), False),
    ],
)
def test_policy_rejects_invalid_eligibility_or_score(assessment) -> None:
    candidate = WindowCandidate({"fast": 5}, _run("first", (1.0,)))
    with pytest.raises(SpecValidationError, match="score|eligible|reason"):
        score_window(
            (candidate,), _context(window_policy="sample.rank"), policy=lambda *_: (assessment,)
        )


def test_fitness_and_window_policy_cannot_be_declared_together() -> None:
    with pytest.raises(SpecValidationError, match="fitness.*window_policy"):
        score_window((), _context(fitness="sqn", window_policy="sample.rank"))


def test_standard_fitness_rejects_unhandled_policy_options() -> None:
    with pytest.raises(SpecValidationError, match="policy-specific option"):
        score_window((), _context(fitness="sqn", private_weight=1.0))


def test_plugin_failure_names_the_window_policy() -> None:
    def fail(_candidates, _context):
        raise RuntimeError("policy input unavailable")

    with pytest.raises(SpecValidationError, match="window_policy.*policy input unavailable"):
        score_window((), _context(window_policy="sample.rank"), policy=fail)


def test_plugin_cannot_mutate_host_parameters_or_config() -> None:
    parameters = {"weights": [1.0]}
    candidate = WindowCandidate(parameters, _run("first", (1.0,)))
    document = {"account": {"settlement_currency": "USDT"}}
    options = {"window_policy": "sample.rank", "weights": [0.5]}
    context = WindowContext(
        start=datetime(2026, 1, 1, tzinfo=UTC),
        end=datetime(2026, 1, 4, tzinfo=UTC),
        data_dir=Path("unused"),
        workspace_path=Path("unused"),
        document=document,
        options=options,
    )

    def mutate(received, policy_context):
        received[0].params["weights"].append(2.0)
        policy_context.document["account"]["settlement_currency"] = "BTC"
        policy_context.options["weights"].append(1.0)
        return (WindowAssessment("first", scored(1.0)),)

    score_window((candidate,), context, policy=mutate)
    assert parameters == {"weights": [1.0]}
    assert document == {"account": {"settlement_currency": "USDT"}}
    assert options == {"window_policy": "sample.rank", "weights": [0.5]}


def test_workspace_policy_file_loads_and_its_source_changes_digest(tmp_path: Path) -> None:
    source = tmp_path / "research" / "fitness.py"
    source.parent.mkdir()
    source.write_text(
        "from ohlryn.wfa.fitness import scored\n"
        "from ohlryn.wfa.research_policy import WindowAssessment\n"
        "def score_window(candidates, context):\n"
        "    return tuple(WindowAssessment(item.run.run_id, scored(1.0)) for item in candidates)\n"
    )
    first = load_window_policy("research/fitness.py:score_window", workspace_path=tmp_path)
    candidate = WindowCandidate({}, _run("first", (1.0,)))
    assert (
        score_window(
            (candidate,), _context(window_policy="research/fitness.py:score_window"), policy=first
        )[0].score.value
        == 1.0
    )
    original = source.read_text()
    timestamps = source.stat()
    source.write_text(original.replace("scored(1.0)", "scored(2.0)"))
    os.utime(source, ns=(timestamps.st_atime_ns, timestamps.st_mtime_ns))
    second = load_window_policy("research/fitness.py:score_window", workspace_path=tmp_path)
    assert first.implementation_digest != second.implementation_digest
    assert (
        score_window(
            (candidate,), _context(window_policy="research/fitness.py:score_window"), policy=second
        )[0].score.value
        == 2.0
    )


@pytest.mark.parametrize(
    "reference", ["../outside.py:score_window", "/tmp/outside.py:score_window"]
)
def test_workspace_policy_rejects_paths_outside_root(tmp_path: Path, reference: str) -> None:
    with pytest.raises(SpecValidationError, match="workspace|relative"):
        load_window_policy(reference, workspace_path=tmp_path)


def test_workspace_policy_rejects_symlink_escape(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside_policy.py"
    outside.write_text("def score_window(candidates, context): return ()\n")
    (tmp_path / "escape.py").symlink_to(outside)
    with pytest.raises(SpecValidationError, match="workspace"):
        load_window_policy("escape.py:score_window", workspace_path=tmp_path)
