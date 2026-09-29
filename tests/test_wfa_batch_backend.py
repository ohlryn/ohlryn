"""Native research batches return only score inputs and preserve request identity."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest

from ohlryn.backtest.artifacts import BackendIdentity
from ohlryn.backtest.backends import (
    BackendError,
    BacktestRequest,
    CandidateRun,
    CandidateTrade,
    candidate_run_id,
    run_research_batch,
)
from ohlryn.config import load_backtest_spec

EXAMPLE = Path(__file__).parents[1] / "examples" / "engine-backtest"


def _request() -> BacktestRequest:
    return BacktestRequest(
        spec=load_backtest_spec((EXAMPLE / "config.jsonc").read_text()),
        data_dir=(EXAMPLE / "data").resolve(),
        workspace_path=(EXAMPLE / "workspace").resolve(),
        run_id="wfa-1",
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
    )


def test_batch_runs_once_and_keeps_ordered_spec_identity() -> None:
    request = _request()
    variants = ({"fast": 5}, {"fast": 10})
    identity = BackendIdentity("test.rust", "1")

    class Native:
        def __init__(self) -> None:
            self.calls = 0
            self.identity = identity

        def run_batch(self, received, values):
            self.calls += 1
            assert received is request
            assert values == variants
            return tuple(
                CandidateRun(
                    spec_fingerprint=received.spec.fingerprint(),
                    run_id=candidate_run_id(
                        received.spec.fingerprint(), received.run_id, index, value
                    ),
                    backend=identity,
                    trades=(
                        CandidateTrade("BTC/USDT:USDT", datetime(2026, 1, 1, tzinfo=UTC), 4.0, 0.4),
                    ),
                    equity=(1000.0, 1004.0),
                )
                for index, value in enumerate(values)
            )

    native = Native()
    outcomes = run_research_batch(request, variants, backend=native)
    assert native.calls == 1
    assert [outcome.run_id for outcome in outcomes] == [
        candidate_run_id(request.spec.fingerprint(), request.run_id, index, value)
        for index, value in enumerate(variants)
    ]


def test_batch_rejects_result_for_a_different_candidate() -> None:
    request = _request()
    native_identity = BackendIdentity("test.rust", "1")

    class WrongNative:
        identity = native_identity

        def run_batch(self, received, values):
            return (
                CandidateRun(
                    spec_fingerprint="0" * 64,
                    run_id=request.run_id,
                    backend=native_identity,
                    trades=(),
                    equity=(1000.0,),
                ),
            )

    with pytest.raises(BackendError, match="different run or specification"):
        run_research_batch(request, ({"fast": 5},), backend=WrongNative())


def test_batch_rejects_reordered_candidate_results() -> None:
    request = _request()
    variants = ({"fast": 5}, {"fast": 10})
    native_identity = BackendIdentity("test.rust", "1")

    class ReorderedNative:
        identity = native_identity

        def run_batch(self, received, values):
            return tuple(
                CandidateRun(
                    received.spec.fingerprint(),
                    candidate_run_id(received.spec.fingerprint(), received.run_id, index, value),
                    native_identity,
                    (),
                    (1000.0,),
                )
                for index, value in reversed(tuple(enumerate(values)))
            )

    with pytest.raises(BackendError, match="different run or specification"):
        run_research_batch(request, variants, backend=ReorderedNative())


def test_batch_refuses_provider_without_native_batch() -> None:
    class SingleOnly:
        identity = BackendIdentity("test.rust", "1")

    with pytest.raises(BackendError, match="native research batch"):
        run_research_batch(_request(), ({"fast": 5},), backend=SingleOnly())


@pytest.mark.parametrize(
    ("timestamps", "minimum", "error"),
    [
        (np.array(["2026-01-01"], dtype="datetime64[ms]"), None, "timestamps"),
        (None, np.array([1000.0]), "min equity"),
    ],
)
def test_batch_rejects_misaligned_report_columns(timestamps, minimum, error) -> None:
    request = _request()
    variant = {"fast": 5}
    identity = BackendIdentity("test.rust", "1")

    class Native:
        def __init__(self):
            self.identity = identity

        def run_batch(self, received, _values):
            fingerprint = received.spec.fingerprint()
            return (
                CandidateRun(
                    fingerprint,
                    candidate_run_id(fingerprint, received.run_id, 0, variant),
                    identity,
                    (),
                    (1000.0, 1001.0),
                    equity_timestamps=timestamps,
                    min_equity=minimum,
                ),
            )

    with pytest.raises(BackendError, match=error):
        run_research_batch(request, (variant,), backend=Native())
