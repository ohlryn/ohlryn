"""Publishing a finished allocation run, and reading it back.

Until this existed an allocation run printed its numbers and kept nothing:
`ohlryn report` had no artifact to open and no run could be pointed at
afterwards as evidence of how a strategy did.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ohlryn.backtest import ArtifactReader, DatasetState
from ohlryn.backtest.allocation.artifact import (
    AllocationArtifactError,
    publish_allocation_run,
)
from ohlryn.backtest.allocation.spec import AllocationSpec


def _published(tmp_path: Path, *, scenario: str = "weekly-close", run_id: str = "alloc-1"):
    from test_allocation_backtest import run_scenario

    run = run_scenario(scenario)
    universe = tuple(sorted({s for r in run.rebalances for s in r.target_weights}))
    engine = _engine_for(scenario, universe)
    spec = AllocationSpec(
        strategy="golden",
        universe=universe,
        initial_capital=10_000.0,
        commission_rate=0.001,
        slippage_rate=0.0,
        frequency="weekly",
        execution_mode="close",
        reporting_currency="USD",
    )
    return run, publish_allocation_run(
        engine,
        run,
        spec=spec,
        output_root=tmp_path / "runs",
        run_id=run_id,
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
    )


def _engine_for(scenario: str, universe: tuple[str, ...]):
    """The engine that produced the scenario, so provenance is read off it."""

    from test_allocation_backtest import scenario_engine

    engine = scenario_engine(scenario)
    engine.run()
    return engine


def test_a_published_run_is_read_back_by_this_repos_own_reader(tmp_path: Path) -> None:
    """Write-only is not published. The point is that `ohlryn report` can open it."""

    run, published = _published(tmp_path)

    model = ArtifactReader().read(published.artifact_path)

    assert model.source.run_id == "alloc-1"
    assert model.source.reporting_currency == "USD"
    assert model.equity_availability.state is DatasetState.PRESENT
    assert len(model.equity) == len(run.equity_curve)
    assert model.costs_availability.state is DatasetState.PRESENT
    assert len(model.costs) == len(run.rebalances)
    assert model.trades_availability.state is DatasetState.PRESENT
    assert model.trades, "this scenario closes round trips"


def test_a_run_published_inside_a_capsule_carries_its_build_attestation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OHLRYN_RUNTIME_CAPSULE_DIGEST", "c" * 64)
    monkeypatch.setenv("OHLRYN_RUNTIME_GIT_REF", "a" * 40)
    monkeypatch.setenv("OHLRYN_RUNTIME_WHEEL_SHA256", "d" * 64)

    _run, published = _published(tmp_path)

    manifest = json.loads((published.artifact_path / "manifest.json").read_text())
    assert manifest["build_attestation"] == {
        "capsule_digest": "c" * 64,
        "git_ref": "a" * 40,
        "wheel_sha256": "d" * 64,
    }


def test_a_run_published_with_a_partial_capsule_environment_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OHLRYN_RUNTIME_CAPSULE_DIGEST", raising=False)
    monkeypatch.setenv("OHLRYN_RUNTIME_GIT_REF", "a" * 40)
    monkeypatch.setenv("OHLRYN_RUNTIME_WHEEL_SHA256", "d" * 64)

    with pytest.raises(AllocationArtifactError, match="partial build attestation"):
        _published(tmp_path)


def test_the_axes_this_engine_does_not_have_are_declined(tmp_path: Path) -> None:
    """Declining and reporting zero are different answers."""

    _run, published = _published(tmp_path)

    model = ArtifactReader().read(published.artifact_path)

    assert model.orders_availability.state is DatasetState.NOT_APPLICABLE
    assert model.liquidations_availability.state is DatasetState.NOT_APPLICABLE
    assert "no order" in (model.orders_availability.reason or "")


def test_each_symbol_is_attested_by_its_own_prices(tmp_path: Path) -> None:
    """One digest for the whole universe would attest nothing about any symbol.

    A run that read a different history for one symbol has to produce a
    different artifact, or the manifest is claiming inputs it never had.
    """

    _run, published = _published(tmp_path)
    manifest = json.loads((published.artifact_path / "manifest.json").read_text(encoding="utf-8"))

    fingerprints = manifest["data_fingerprints"]
    assert len(fingerprints) > 1, "this scenario needs more than one symbol to be worth checking"
    assert len(set(fingerprints.values())) == len(fingerprints), (
        "two symbols were attested by the same digest"
    )
    assert set(fingerprints) == set(manifest["spec"]["universe"])


def test_a_run_with_no_equity_is_refused_rather_than_published(tmp_path: Path) -> None:
    """An artifact over an empty run would be stable and would prove nothing."""

    from types import SimpleNamespace

    import pandas as pd

    empty = SimpleNamespace(equity_curve=pd.DataFrame(), rebalances=())
    spec = AllocationSpec(
        strategy="golden",
        universe=("AAA",),
        initial_capital=1.0,
        commission_rate=0.0,
        slippage_rate=0.0,
        frequency="weekly",
        execution_mode="close",
        reporting_currency="USD",
    )

    with pytest.raises(AllocationArtifactError, match="equity observation"):
        publish_allocation_run(
            SimpleNamespace(_price_data={}, _strategy=object()),  # type: ignore[arg-type]
            empty,  # type: ignore[arg-type]
            spec=spec,
            output_root=tmp_path / "runs",
        )


def test_a_symbol_the_run_never_priced_cannot_be_attested(tmp_path: Path) -> None:
    """The manifest would otherwise name an input this run never read."""

    from test_allocation_backtest import run_scenario

    run = run_scenario("weekly-close")
    engine = _engine_for("weekly-close", ())
    spec = AllocationSpec(
        strategy="golden",
        universe=("NEVER-LOADED",),
        initial_capital=10_000.0,
        commission_rate=0.0,
        slippage_rate=0.0,
        frequency="weekly",
        execution_mode="close",
        reporting_currency="USD",
    )

    with pytest.raises(AllocationArtifactError, match="NEVER-LOADED"):
        publish_allocation_run(engine, run, spec=spec, output_root=tmp_path / "runs")


def test_the_trades_written_are_the_round_trips_the_run_closed(tmp_path: Path) -> None:
    """The dataset is the accounting, not an empty placeholder to satisfy v1."""

    from ohlryn.backtest.allocation.trades import round_trips

    run, published = _published(tmp_path)
    expected = round_trips(run.rebalances)

    from ohlryn.backtest.artifact_records import decode_records_parquet

    manifest = json.loads((published.artifact_path / "manifest.json").read_bytes())
    records = decode_records_parquet(
        (published.artifact_path / "data" / "trades.parquet").read_bytes(),
        row_count=manifest["datasets"]["trades"]["row_count"],
        label="trades",
    )

    assert len(records) == len(expected)
    assert [r["instrument_id"] for r in records] == [t.instrument_id for t in expected]
    assert records[0]["net_pnl"] == pytest.approx(expected[0].net_pnl)
    assert {r["side"] for r in records} == {"long"}


def test_the_strategy_is_attested_by_what_decided_the_weights(tmp_path: Path) -> None:
    """A name a document chose is not what ran."""

    _run, published = _published(tmp_path)
    manifest = json.loads((published.artifact_path / "manifest.json").read_text(encoding="utf-8"))

    digest = manifest["strategy_fingerprints"]["golden"]
    assert len(digest) == 64 and int(digest, 16) >= 0
    assert digest != hashlib.sha256(b"golden").hexdigest(), "the name was digested, not the source"
