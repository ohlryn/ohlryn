"""Installed-wheel regression for bundled public resources."""

import json
import os
import shutil
import subprocess
import sys
import textwrap
from email import message_from_bytes
from pathlib import Path
from zipfile import ZipFile

import pytest
from packaging.requirements import Requirement


@pytest.mark.network
@pytest.mark.integration
def test_default_wheel_installs_download_runtime_without_extras(tmp_path):
    repository = Path(__file__).parents[1]
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    environment.pop("PYTHONHOME", None)
    environment["PYTHONNOUSERSITE"] = "1"
    uv = shutil.which("uv")
    assert uv is not None

    def run(*command):
        result = subprocess.run(
            command, cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=180
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result

    wheel_dir = tmp_path / "wheel"
    run(
        sys.executable,
        "-m",
        "pip",
        "wheel",
        str(repository),
        "--no-deps",
        "--disable-pip-version-check",
        "--wheel-dir",
        str(wheel_dir),
    )
    wheel = next(wheel_dir.glob("ohlryn-*.whl"))
    with ZipFile(wheel) as archive:
        metadata_path = next(name for name in archive.namelist() if name.endswith("/METADATA"))
        metadata = message_from_bytes(archive.read(metadata_path))
    requirements = [Requirement(value) for value in metadata.get_all("Requires-Dist", [])]
    httpx = [requirement for requirement in requirements if requirement.name == "httpx"]
    assert len(httpx) == 1
    assert httpx[0].marker is None
    assert str(httpx[0].specifier) == "<1,>=0.28"
    assert "download" not in metadata.get_all("Provides-Extra", [])

    isolated = tmp_path / "isolated"
    run(uv, "--no-config", "venv", "--python", sys.executable, str(isolated))
    python = isolated / "bin" / "python"
    run(
        str(python), "-c", "import importlib.util; assert importlib.util.find_spec('httpx') is None"
    )
    run(uv, "--no-config", "pip", "install", "--python", str(python), str(wheel))
    deploy = run(
        uv,
        "--no-config",
        "pip",
        "install",
        "--dry-run",
        "--python",
        str(python),
        f"{wheel}[deploy]",
    )
    assert "does not have an extra" not in deploy.stderr

    probe = tmp_path / "probe.py"
    probe.write_text(
        textwrap.dedent("""
        import json
        import sys
        from pathlib import Path
        from unittest.mock import patch

        import httpx
        import ohlryn
        import pandas as pd
        from ohlryn.acquisition.transfer import TransferPolicy, open_client, require_httpx
        from ohlryn.cli import main

        assert Path(ohlryn.__file__).is_relative_to(Path(sys.prefix))
        assert require_httpx() is httpx
        with open_client(TransferPolicy()) as client:
            assert isinstance(client, httpx.Client)
        rows = json.loads(Path(sys.argv[1]).read_text())
        requests = []
        def respond(request):
            requests.append(request)
            return httpx.Response(200, json=rows)
        def client(policy):
            return httpx.Client(transport=httpx.MockTransport(respond))
        with patch("ohlryn.acquisition.hyperliquid.open_client", client):
            assert main(["download", "--source", "hyperliquid", "--pair", "BTC/USDC:USDC",
                         "--timeframe", "1d", "--start", "2025-03-01", "--end", "2025-03-03",
                         "--data", "data"]) == 0
        assert requests
        candle_file, = Path("data").rglob("*.feather")
        assert len(pd.read_feather(candle_file)) == 3
        print(json.dumps({"httpx": httpx.__version__, "candles": 3, "requests": len(requests)}))
    """),
        encoding="utf-8",
    )
    fixture = (
        repository / "tests" / "fixtures" / "venue_rest" / "hyperliquid-candle-snapshot-1d.json"
    )
    result = run(str(python), str(probe), str(fixture))
    assert json.loads(result.stdout.splitlines()[-1])["candles"] == 3
    help_result = run(str(isolated / "bin" / "ohlryn"), "download", "--help")
    assert "optional download" not in help_result.stdout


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
