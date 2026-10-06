"""Installed-wheel regression for bundled public resources."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


# `pip wheel` builds in isolation, fetching the build backend from the public index.
@pytest.mark.network
@pytest.mark.integration
def test_built_wheel_exposes_the_validated_public_resources(tmp_path):
    repository = Path(__file__).parents[1]
    wheel_dir = tmp_path / "wheel"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            str(repository),
            "--no-deps",
            "--disable-pip-version-check",
            "--wheel-dir",
            str(wheel_dir),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    wheel = next(wheel_dir.glob("ohlryn-*.whl"))
    workspace = tmp_path / "external-workspace"
    shutil.copytree(repository / "tests" / "fixtures" / "external_workspace", workspace)
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(wheel)
    environment["PYTHONNOUSERSITE"] = "1"

    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from ohlryn.strategy.capabilities import load_capability_manifest; "
                "from ohlryn.application import CandleQueryService; "
                "from ohlryn.data import (DataFrameCandleSource, HistoricalCandleProvider, "
                "LiveCandleProvider, LocalJsonCandleSource, reaggregate_candles); "
                "from ohlryn.strategy import (IStrategy, ParameterContract, StrategyLoader, "
                "WorkspaceStrategySource); "
                "from ohlryn.allocation import (AccountSnapshot, AllocationContext, "
                "HoldingSnapshot, IAllocationStrategy, PlanStatus, build_dry_run_plan, "
                "compute_allocation_signal); "
                "from importlib.resources import files; "
                "import json, sys; "
                "from ohlryn.backtest.report_session import ReportSession; "
                "report_assets = files('ohlryn.backtest').joinpath('report_static'); "
                "assert report_assets.joinpath('index.html').is_file(); "
                "assert any(p.name.endswith('.js') "
                "for p in report_assets.joinpath('assets').iterdir()); "
                "assert 'vector_backtester' not in sys.modules; "
                "from datetime import UTC, datetime; "
                "from decimal import Decimal; "
                "from ohlryn import config; "
                "from ohlryn.calendar import (CalendarId, get_calendar, "
                "is_order_eligible, next_open); "
                "from ohlryn.backtest.candle_adapter import filter_calendar_overlaps; "
                "from ohlryn.backtest import (ArtifactReader, build_generic_summary, "
                "CandleFrame, ExecutionPolicySpec, "
                "CostEvent, CostLedger, ExecutionStage, calculate_fill_cost, "
                "calculate_funding_cost, LiquidationPolicySpec, MarkPolicy, "
                "MarkPolicySpec, LocalRunArtifactStore, RunArtifact, RunManifest, "
                "derive_child_seed, resolve_execution_stage_order, "
                "resolve_isolated_liquidation_price, spec); "
                "assert load_capability_manifest().capabilities; "
                "assert ParameterContract.__required_keys__ == "
                "frozenset({'kind', 'schedulable', 'effect'}); "
                "catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(sys.argv[1])); "
                "assert catalog.names == ('WheelExampleStrategy',); "
                "assert catalog.select('WheelExampleStrategy').__name__ == 'WheelExampleStrategy'; "
                "schema_root = files('ohlryn').joinpath('schemas', 'backtest', 'v1'); "
                "schema_names = ('common.schema.json', 'complete-config.schema.json'); "
                "assert all(json.loads(schema_root.joinpath(name).read_text())"
                "['$id'].endswith(name) "
                "for name in schema_names); "
                "shared_root = files('ohlryn').joinpath('schemas', 'shared', 'v1'); "
                "shared_names = ('shared-contracts.schema.json', "
                "'parameter-schedule.schema.json', "
                "'walk-forward-windows.schema.json'); "
                "assert all(json.loads(shared_root.joinpath(name).read_text())"
                "['$id'].endswith(name) "
                "for name in shared_names); "
                "parameter_contracts = json.loads(shared_root.joinpath("
                "'shared-contracts.schema.json').read_text())['$defs']['parameterContracts']; "
                "assert parameter_contracts['type'] == 'object'; "
                "assert parameter_contracts['additionalProperties']['$ref'] == "
                "'#/$defs/parameterContract'; "
                "assert config.BacktestSpec is spec.BacktestSpec; "
                "assert config.ExecutionPolicySpec is spec.ExecutionPolicySpec; "
                "calendar = get_calendar(CalendarId.ALWAYS_OPEN); "
                "assert calendar.__class__.__module__ == 'ohlryn.calendar'; "
                "assert is_order_eligible(calendar, datetime(2026, 1, 1, tzinfo=UTC)); "
                "assert next_open(calendar, datetime(2026, 1, 1, tzinfo=UTC)) == "
                "datetime(2026, 1, 1, tzinfo=UTC); "
                "assert callable(filter_calendar_overlaps); "
                "assert callable(reaggregate_candles); "
                "assert all(value is not None for value in "
                "(CandleQueryService, DataFrameCandleSource, HistoricalCandleProvider, "
                "LiveCandleProvider, LocalJsonCandleSource)); "
                "assert config.MarkPolicySpec is spec.MarkPolicySpec; "
                "assert MarkPolicySpec('position_worst').policy is MarkPolicy.POSITION_WORST; "
                "assert LiquidationPolicySpec(0).maintenance_margin_rate == 0; "
                "assert callable(resolve_isolated_liquidation_price); "
                "assert RunManifest.__module__ == 'ohlryn.backtest.artifacts'; "
                "assert RunArtifact.__module__ == 'ohlryn.backtest.artifacts'; "
                "assert LocalRunArtifactStore.__module__ == 'ohlryn.backtest.artifacts'; "
                "assert ArtifactReader.__module__ == 'ohlryn.backtest.reporting'; "
                "assert callable(build_generic_summary); "
                "assert derive_child_seed(7, 'strategy/alpha') == 8913009126410928067; "
                "assert CandleFrame.__module__ == 'ohlryn.data.candles'; "
                "ledger = CostLedger(); "
                "ledger.record(CostEvent(datetime(2026, 1, 1, tzinfo=UTC), "
                "'wheel:commission', 'commission', 1)); "
                "assert ledger.snapshot().cash_delta == -1; "
                "assert callable(calculate_fill_cost); "
                "assert callable(calculate_funding_cost); "
                "allocation_snapshot = AccountSnapshot('wheel:account', Decimal('100')); "
                "assert allocation_snapshot.account_nav == Decimal('100'); "
                "assert AllocationContext.__module__ == 'ohlryn.allocation.context'; "
                "assert IAllocationStrategy.__module__ == 'ohlryn.allocation.context'; "
                "assert PlanStatus.BLOCKED.value == 'blocked'; "
                "assert callable(build_dry_run_plan); "
                "assert callable(compute_allocation_signal); "
                "assert HoldingSnapshot.__module__ == 'ohlryn.allocation.models'; "
                "assert resolve_execution_stage_order(['stop_loss', 'entry'], "
                "ExecutionPolicySpec('candle_event_order_v1')) == "
                "(ExecutionStage.STOP_LOSS, ExecutionStage.ENTRY)"
            ),
            str(workspace),
        ],
        cwd=tmp_path,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )

    assert probe.returncode == 0, probe.stderr
