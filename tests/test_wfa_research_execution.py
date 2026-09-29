"""A WFA training window hands all native candidates to one shared batch."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from ohlryn.backtest.artifacts import BackendIdentity
from ohlryn.backtest.backends import BackendError, CandidateRun, candidate_run_id
from ohlryn.config import parse_jsonc
from ohlryn.wfa.research import ResearchConfig
from ohlryn.wfa.research_run import (
    execute_research_candidates,
    require_replayable_research_grid,
)

EXAMPLE = Path(__file__).parents[1] / "examples" / "engine-backtest"


def test_rust_candidates_share_one_batch_with_no_resolved_live_schedule() -> None:
    document = parse_jsonc((EXAMPLE / "config.jsonc").read_text())
    strategy = document["strategies"][0]
    strategy["strategy_params"] = {"fast": 5}
    strategy["parameter_schedule"] = {"file": "live.schedule.json"}
    strategy["pair_params"] = {"EXAMPLE/USDT": {"fast": 3}}
    strategy["capital_weight"] = 0.25
    config = ResearchConfig(
        EXAMPLE / "config.jsonc", document, {"derived_params": {}}, {"fast": [5, 10]}
    )
    native_identity = BackendIdentity("test.rust", "1")

    class Native:
        identity = native_identity

        def __init__(self) -> None:
            self.calls = 0

        def run_batch(self, request, variants):
            self.calls += 1
            assert request.spec.data["end"] == "2026-01-31T23:59:59.999000Z"
            assert [variant["fast"] for variant in variants] == [5, 10]
            payload = request.spec.strategies[0].payload
            assert "parameter_schedule" not in payload
            assert "pair_params" not in payload
            assert payload["capital_weight"] == 1.0
            fingerprint = request.spec.fingerprint()
            return tuple(
                CandidateRun(
                    fingerprint,
                    candidate_run_id(fingerprint, request.run_id, index, variant),
                    native_identity,
                    (),
                    (1000.0, 1001.0),
                )
                for index, variant in enumerate(variants)
            )

    native = Native()
    result = execute_research_candidates(
        config,
        ({"fast": 5}, {"fast": 10}),
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 2, 1, tzinfo=UTC),
        engine="rust",
        data_dir=EXAMPLE / "data",
        workspace_path=EXAMPLE / "workspace",
        backend=native,
        prevalidated=True,
    )
    assert native.calls == 1
    assert len(result) == 2


def test_train_and_oos_boundary_candle_is_only_in_oos() -> None:
    document = parse_jsonc((EXAMPLE / "config.jsonc").read_text())
    config = ResearchConfig(EXAMPLE / "config.jsonc", document, {}, {"fast": [5]})
    identity = BackendIdentity("test.rust", "1")
    received = []

    class Native:
        def __init__(self):
            self.identity = identity

        def run_batch(self, request, variants):
            received.append(request.spec.data)
            fingerprint = request.spec.fingerprint()
            return (
                CandidateRun(
                    fingerprint,
                    candidate_run_id(fingerprint, request.run_id, 0, variants[0]),
                    identity,
                    (),
                    (1000.0,),
                ),
            )

    boundary = datetime(2026, 2, 1, tzinfo=UTC)
    native = Native()
    for start, end in (
        (datetime(2026, 1, 1, tzinfo=UTC), boundary),
        (boundary, datetime(2026, 3, 1, tzinfo=UTC)),
    ):
        execute_research_candidates(
            config,
            ({"fast": 5},),
            start,
            end,
            engine="rust",
            data_dir=EXAMPLE / "data",
            workspace_path=EXAMPLE / "workspace",
            backend=native,
            prevalidated=True,
        )
    assert received[0]["end"] == "2026-01-31T23:59:59.999000Z"
    assert received[1]["start"] == "2026-02-01T00:00:00Z"


def test_grid_rejects_python_and_native_unschedulable_keys_before_running() -> None:
    guide = Path(__file__).parents[1] / "examples" / "guide-walkthrough"
    document = parse_jsonc((guide / "config.jsonc").read_text())
    document["strategies"] = [
        strategy for strategy in document["strategies"] if strategy["id"] == "crossover-spot"
    ]
    document["strategies"][0].pop("parameter_schedule", None)
    workspace = guide / "workspace"
    invalid = ResearchConfig(
        guide / "config.jsonc", document, {"derived_params": {}}, {"unknown": [1]}
    )
    with pytest.raises(BackendError, match="unknown"):
        require_replayable_research_grid(invalid, workspace, engine="python")

    valid_python = ResearchConfig(
        guide / "config.jsonc", document, {"derived_params": {}}, {"fast": [5, 10]}
    )
    provider = SimpleNamespace(schedulable_keys=lambda _name, _fixed: ["slow"])
    with pytest.raises(BackendError, match="cannot replay.*fast"):
        require_replayable_research_grid(valid_python, workspace, engine="rust", backend=provider)

    def missing_native_keys(_name, _fixed):
        raise ValueError("unknown Rust strategy")

    with pytest.raises(BackendError, match="native strategy.*unknown Rust strategy"):
        require_replayable_research_grid(
            valid_python,
            workspace,
            engine="rust",
            backend=SimpleNamespace(schedulable_keys=missing_native_keys),
        )


def test_empty_prefix_replays_python_base_parameters_before_first_winner() -> None:
    from ohlryn.backtest.engine.assembly import build_engine
    from ohlryn.config import load_backtest_spec

    guide = Path(__file__).parents[1] / "examples" / "guide-walkthrough"
    document = parse_jsonc((guide / "config.jsonc").read_text())
    document["strategies"] = [
        strategy for strategy in document["strategies"] if strategy["id"] == "crossover-spot"
    ]
    document["data"] = {
        **document["data"],
        "start": "2026-01-01T00:00:00Z",
        "end": "2026-07-01T00:00:00Z",
    }
    base = parse_jsonc(json.dumps(document))
    base["strategies"][0].pop("parameter_schedule", None)
    scheduled = parse_jsonc(json.dumps(base))
    scheduled["strategies"][0]["parameter_schedule"] = [
        {
            "start": "2026-01-01T00:00:00Z",
            "end": "2026-04-01T00:00:00Z",
            "params": {},
            "source": "prefix",
        },
        {
            "start": "2026-04-01T00:00:00Z",
            "end": "2026-07-01T00:00:00Z",
            "params": {"fast": 5},
            "source": "wfa",
        },
    ]

    def run(payload):
        engine = build_engine(
            load_backtest_spec(json.dumps(payload)),
            config_root=guide,
            data_dir=guide / "data",
            workspace_path=guide / "workspace",
        )
        _, equity = engine.run()
        return equity["equity"]

    scheduled_equity = run(scheduled)
    base_equity = run(base)
    before = scheduled_equity.index < pd.Timestamp("2026-04-01", tz="UTC")
    pd.testing.assert_series_equal(scheduled_equity[before], base_equity[before])
