from __future__ import annotations

import importlib.abc
import importlib.util
import json
import os
import py_compile
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest


class _ConstantModuleLoader(importlib.abc.Loader):
    def __init__(self, execution_marker: Path) -> None:
        self.execution_marker = execution_marker

    def exec_module(self, module) -> None:
        self.execution_marker.write_text("executed", encoding="utf-8")
        module.EXIT_AT = 2


class _ConstantModuleFinder(importlib.abc.MetaPathFinder):
    def __init__(self, module_name: str, execution_marker: Path) -> None:
        self.module_name = module_name
        self.loader = _ConstantModuleLoader(execution_marker)

    def find_spec(self, fullname, path=None, target=None):
        if fullname != self.module_name:
            return None
        return importlib.util.spec_from_loader(fullname, self.loader)


class _ConstantPackageLoader(importlib.abc.Loader):
    def __init__(self, package_name: str, execution_marker: Path) -> None:
        self.package_name = package_name
        self.execution_marker = execution_marker

    def exec_module(self, module) -> None:
        if module.__name__ != self.package_name:
            self.execution_marker.write_text("executed", encoding="utf-8")
            module.EXIT_AT = 2


class _ConstantPackageFinder(importlib.abc.MetaPathFinder):
    def __init__(self, package_name: str, execution_marker: Path) -> None:
        self.package_name = package_name
        self.module_name = f"{package_name}.custom_helper"
        self.loader = _ConstantPackageLoader(package_name, execution_marker)

    def find_spec(self, fullname, path=None, target=None):
        if fullname not in {self.package_name, self.module_name}:
            return None
        return importlib.util.spec_from_loader(
            fullname,
            self.loader,
            is_package=fullname == self.package_name,
        )


def _write_inputs(tmp_path: Path) -> dict[str, Path]:
    workspace = tmp_path / "workspace"
    strategies = workspace / "strategies"
    strategies.mkdir(parents=True)
    (strategies / "toy.py").write_text(
        """
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [position + 1 == (1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == (3) for position in range(len(rows))]
        return rows
""".lstrip(),
        encoding="utf-8",
    )
    config = {
        "schema_version": 1,
        "account": {
            "settlement_currency": "USDT",
            "initial_cash": 1000,
            "margin": {
                "policy": "cash",
                "leverage": 1,
                "borrow_enabled": False,
                "naked_short_enabled": False,
            },
        },
        "instruments": [
            {
                "id": "TOY-USDT",
                "currency": "TOY",
                "settlement_currency": "USDT",
                "type": "spot",
                "multiplier": 1,
                "tick_size": 0.01,
                "quantity_step": 0.01,
            }
        ],
        "cost_model": {
            "commission": {"enabled": True, "model": "proportional", "rate": 0.001},
            "slippage": {"enabled": False, "model": "none", "rate": 0},
            "funding": {"enabled": False, "model": "none", "rate": 0},
        },
        "calendar": {
            "id": "always_open",
            "kind": "always_open",
            "version": "1",
            "timezone": "UTC",
        },
        "execution_policy": {"event_order": "candle_event_order_v1"},
        "mark_policy": {"policy": "position_worst"},
        "liquidation_policy": {"maintenance_margin_rate": 0},
        "data": {"format": "ohlryn-candle-frame-json-v1"},
        "workspace": {"source": "external"},
        "report": {"format": "run-artifact-v1"},
        "strategies": [
            {
                "id": "toy",
                "class_name": "ToyStrategy",
                "instrument_ids": ["TOY-USDT"],
                "timeframe": "1h",
                "direction": "long_only",
                "stake_amount": 99,
            }
        ],
    }
    config_path = tmp_path / "config.jsonc"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    data = {
        "schema_version": 1,
        "instrument_id": "TOY-USDT",
        "timeframe": "1h",
        "candles": [
            {
                "open_time": f"2026-01-01T0{hour}:00:00Z",
                "open": price,
                "high": price + 2,
                "low": price - 1,
                "close": price + 1,
                "volume": 10,
            }
            for hour, price in enumerate((10, 11, 12, 14))
        ],
    }
    data_path = tmp_path / "candles.json"
    data_path.write_text(json.dumps(data), encoding="utf-8")
    return {"workspace": workspace, "config": config_path, "data": data_path}


def _inputs(tmp_path: Path):
    from ohlryn.backtest import BacktestRunInputs

    paths = _write_inputs(tmp_path)
    return BacktestRunInputs(
        config_path=paths["config"],
        workspace_path=paths["workspace"],
        strategy_class_name="ToyStrategy",
        data_path=paths["data"],
        output_root=tmp_path / "output",
        run_id="toy-run",
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
        build_version="test-build",
        seed=7,
    )


def _cli_arguments(inputs) -> list[str]:
    return [
        "backtest",
        "--config",
        str(inputs.config_path),
        "--workspace",
        str(inputs.workspace_path),
        "--strategy-class",
        inputs.strategy_class_name,
        "--data",
        str(inputs.data_path),
        "--output",
        str(inputs.output_root),
        "--run-id",
        inputs.run_id,
        "--created-at",
        "2026-01-02T00:00:00Z",
        "--build-version",
        inputs.build_version,
        "--seed",
        str(inputs.seed),
    ]


def _write_callback_marker_strategy(inputs, callback_marker: Path) -> None:
    (inputs.workspace_path / "strategies" / "toy.py").write_text(
        f"""
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    async def bot_start(self):
        with open({str(callback_marker)!r}, "w", encoding="utf-8") as handle:
            handle.write("called")

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [position + 1 == (1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == (3) for position in range(len(rows))]
        return rows
""".lstrip(),
        encoding="utf-8",
    )


def _write_helper_exit_strategy(inputs, helper_import: str) -> None:
    (inputs.workspace_path / "strategies" / "toy.py").write_text(
        f"""
from ohlryn.strategy import IStrategy
{helper_import}

class ToyStrategy(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [position + 1 == (1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == (EXIT_AT) for position in range(len(rows))]
        return rows
""".lstrip(),
        encoding="utf-8",
    )


def _write_importing_callback_marker_strategy(
    inputs, callback_marker: Path, helper_import: str
) -> None:
    (inputs.workspace_path / "strategies" / "toy.py").write_text(
        f"""
from ohlryn.strategy import IStrategy
{helper_import}

class ToyStrategy(IStrategy):
    can_short = False

    async def bot_start(self):
        with open({str(callback_marker)!r}, "w", encoding="utf-8") as handle:
            handle.write("called")

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [position + 1 == (1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == (EXIT_AT) for position in range(len(rows))]
        return rows
""".lstrip(),
        encoding="utf-8",
    )


def _write_packaged_importing_callback_marker_strategy(
    inputs,
    package_name: str,
    callback_marker: Path,
    helper_import: str,
) -> None:
    strategies = inputs.workspace_path / "strategies"
    (strategies / "toy.py").unlink()
    package = strategies / package_name
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "strategy.py").write_text(
        f"""
from ohlryn.strategy import IStrategy
{helper_import}

class ToyStrategy(IStrategy):
    can_short = False

    async def bot_start(self):
        with open({str(callback_marker)!r}, "w", encoding="utf-8") as handle:
            handle.write("called")

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [position + 1 == (1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == (EXIT_AT) for position in range(len(rows))]
        return rows
""".lstrip(),
        encoding="utf-8",
    )


def test_explicit_inputs_reject_a_second_timeframe_across_strategies(tmp_path: Path) -> None:
    """Candle storage holds one document per instrument, so one timeframe."""

    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
    config["strategies"].append(
        dict(config["strategies"][0], id="second", timeframe="4h")
    )
    inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(BacktestRunError, match="one timeframe across all strategies"):
        run_backtest(inputs)


def test_toy_runner_rejects_a_noncanonical_always_open_calendar_id(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
    config["calendar"]["id"] = "legacy-always"
    inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(BacktestRunError, match="unknown trading calendar"):
        run_backtest(inputs)


def test_cash_entry_rejects_quantity_that_violates_instrument_step(tmp_path: Path) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
    config["strategies"][0]["stake_amount"] = 100
    inputs.config_path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(BacktestRunError, match="quantity_step"):
        run_backtest(inputs)


def test_run_inputs_require_absolute_paths(tmp_path: Path) -> None:
    from ohlryn.backtest import BacktestRunError, BacktestRunInputs

    paths = _write_inputs(tmp_path)
    with pytest.raises(BacktestRunError, match="config_path.*absolute"):
        BacktestRunInputs(
            config_path=Path("config.jsonc"),
            workspace_path=paths["workspace"],
            strategy_class_name="ToyStrategy",
            data_path=paths["data"],
            output_root=tmp_path / "output",
            run_id="toy-run",
            created_at=datetime(2026, 1, 2, tzinfo=UTC),
            build_version="test-build",
            seed=7,
        )


def test_invalid_explicit_run_identity_fails_with_public_error_before_execution(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    with pytest.raises(BacktestRunError, match="run_id"):
        run_backtest(replace(_inputs(tmp_path), run_id="../escape"))


@pytest.mark.parametrize("strategy_id", [{}, [], 7, "", " surrounding "])
def test_invalid_nested_strategy_identity_is_a_public_run_error(
    tmp_path: Path, strategy_id: object
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
    config["strategies"][0]["id"] = strategy_id
    inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(BacktestRunError, match="strategy.*id"):
        run_backtest(inputs)
    assert not inputs.output_root.exists()


def test_real_cli_normalizes_object_strategy_identity_to_exit_two(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
    config["strategies"][0]["id"] = {"nested": "identity"}
    inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-m", "ohlryn.cli", *_cli_arguments(inputs)],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "backtest error:" in result.stderr
    assert "strategy" in result.stderr and "id" in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    "case",
    [
        "huge_stake",
        "huge_timeframe",
        "invalid_config_utf8",
        "invalid_data_utf8",
        "recursive_data",
        "nonfinite_json_number",
        "huge_data_integer",
        "arithmetic_overflow",
    ],
)
def test_parser_and_numeric_failures_are_bounded_public_errors(tmp_path: Path, case: str) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
    data = json.loads(inputs.data_path.read_text(encoding="utf-8"))
    if case == "huge_stake":
        config["strategies"][0]["stake_amount"] = int("9" * 512)
        inputs.config_path.write_text(json.dumps(config), encoding="utf-8")
    elif case == "huge_timeframe":
        timeframe = f"{'9' * 100}d"
        config["strategies"][0]["timeframe"] = timeframe
        data["timeframe"] = timeframe
        inputs.config_path.write_text(json.dumps(config), encoding="utf-8")
        inputs.data_path.write_text(json.dumps(data), encoding="utf-8")
    elif case == "invalid_config_utf8":
        inputs.config_path.write_bytes(b"\xff")
    elif case == "invalid_data_utf8":
        inputs.data_path.write_bytes(b"\xff")
    elif case == "recursive_data":
        inputs.data_path.write_text("[" * 2000 + "0" + "]" * 2000, encoding="utf-8")
    elif case == "nonfinite_json_number":
        raw = inputs.data_path.read_text(encoding="utf-8")
        inputs.data_path.write_text(raw.replace('"open": 10', '"open": 1e309', 1))
    elif case == "huge_data_integer":
        raw = inputs.data_path.read_text(encoding="utf-8")
        inputs.data_path.write_text(raw.replace('"open": 10', f'"open": {"9" * 513}', 1))
    else:
        config["account"]["initial_cash"] = 1e308
        config["strategies"][0]["stake_amount"] = 1e308
        config["instruments"][0]["multiplier"] = 1e-308
        inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(BacktestRunError) as error:
        run_backtest(inputs)
    assert str(error.value).strip()


def test_cli_normalizes_invalid_utf8_to_exit_two(tmp_path: Path, capsys) -> None:
    from ohlryn.cli import main

    inputs = _inputs(tmp_path)
    inputs.data_path.write_bytes(b"\xff")

    assert main(_cli_arguments(inputs)) == 2
    assert "backtest error:" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda config: config["instruments"].append(
                dict(config["instruments"][0], id="OTHER-USDT", currency="OTHER")
            ),
            "referenced by no strategy",
        ),
        (
            lambda config: config["strategies"][0].update(direction="short"),
            "long_only",
        ),
        (
            lambda config: config["cost_model"]["funding"].update(
                enabled=True, model="fixed_rate", rate=0.001
            ),
            "funding application",
        ),
        (
            lambda config: config["calendar"].update(kind="exchange"),
            "always_open calendar",
        ),
        (
            lambda config: config["data"].update(format="reaggregate"),
            "ohlryn-candle-frame-json-v1",
        ),
    ],
)
def test_unsupported_config_scope_fails_closed(tmp_path: Path, mutate, message: str) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
    mutate(config)
    inputs.config_path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(BacktestRunError, match=message):
        run_backtest(inputs)


def test_always_open_non_utc_calendar_fails_closed_before_callbacks(tmp_path: Path) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    callback_marker = tmp_path / "callback-marker.txt"
    strategy_path = inputs.workspace_path / "strategies" / "toy.py"
    source = strategy_path.read_text(encoding="utf-8")
    strategy_path.write_text(
        source.replace(
            "    async def calculate_indicators",
            f"""    async def bot_start(self):
        with open({str(callback_marker)!r}, "a", encoding="utf-8") as handle:
            handle.write("bot_start\\n")

    async def calculate_indicators""",
        ),
        encoding="utf-8",
    )
    config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
    config["calendar"]["timezone"] = "Asia/Seoul"
    inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(BacktestRunError, match="timezone.*UTC"):
        run_backtest(inputs)

    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


def test_cash_account_leverage_must_be_exactly_one(tmp_path: Path) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
    config["account"]["margin"]["leverage"] = 0.5
    inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(BacktestRunError, match="cash.*leverage.*exactly 1"):
        run_backtest(inputs)
    assert not inputs.output_root.exists()


def test_cash_leverage_fails_before_lifecycle_callbacks(tmp_path: Path) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    callback_marker = tmp_path / "callback-marker.txt"
    strategy_path = inputs.workspace_path / "strategies" / "toy.py"
    source = strategy_path.read_text(encoding="utf-8")
    strategy_path.write_text(
        source.replace(
            "    async def calculate_indicators",
            f"""    async def bot_start(self):
        with open({str(callback_marker)!r}, "a", encoding="utf-8") as handle:
            handle.write("bot_start\\n")

    async def calculate_indicators""",
        ),
        encoding="utf-8",
    )
    config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
    config["account"]["margin"]["leverage"] = 0.5
    inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(BacktestRunError, match="cash.*leverage.*exactly 1"):
        run_backtest(inputs)

    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


def test_real_cli_cash_leverage_failure_exits_two(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
    config["account"]["margin"]["leverage"] = 0.5
    inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-m", "ohlryn.cli", *_cli_arguments(inputs)],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "backtest error:" in result.stderr
    assert "cash" in result.stderr and "leverage" in result.stderr
    assert "Traceback" not in result.stderr


def test_external_fx_conversion_fails_closed_instead_of_skipping_application(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
    config["instruments"][0]["settlement_currency"] = "USD"
    config["account"]["fx_conversion"] = {
        "model": "external_series",
        "rates": [{"from_currency": "USD", "to_currency": "USDT", "series": "usd-usdt"}],
    }
    inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(BacktestRunError, match="external FX conversion.*unsupported"):
        run_backtest(inputs)
    assert not inputs.output_root.exists()


@pytest.mark.parametrize(
    "feature",
    [
        "position_adjustment_enable = True",
        "async def get_entry_order(self, *args, **kwargs):\n        return None",
        "async def custom_stop_loss(self, *args, **kwargs):\n        return None",
        "async def grid_entries(self, *args, **kwargs):\n        return []",
        "async def rank_candidates(self, *args, **kwargs):\n        return []",
    ],
)
def test_unsupported_strategy_execution_features_fail_preflight(
    tmp_path: Path, feature: str
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    indented = feature.replace("\n", "\n    ")
    (inputs.workspace_path / "strategies" / "toy.py").write_text(
        f"""
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False
    {indented}

    async def calculate_indicators(self, pair, dataframe):
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        return dataframe
""".lstrip(),
        encoding="utf-8",
    )
    with pytest.raises(BacktestRunError, match="unsupported toy capability"):
        run_backtest(inputs)


@pytest.mark.parametrize(
    "declaration",
    [
        "None",
        "[]",
        "{'strategy.callback.grid': True}",
        "'strategy.callback.grid'",
        "frozenset({None})",
    ],
)
def test_malformed_class_required_capabilities_are_public_preflight_errors(
    tmp_path: Path, declaration: str
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    callback_marker = tmp_path / "callback-marker.txt"
    strategy_path = inputs.workspace_path / "strategies" / "toy.py"
    source = strategy_path.read_text(encoding="utf-8")
    strategy_path.write_text(
        source.replace(
            "    can_short = False\n",
            (
                "    can_short = False\n"
                f"    required_capabilities = {declaration}\n"
                f"    callback_marker = {str(callback_marker)!r}\n"
                "\n"
                "    async def bot_start(self):\n"
                "        with open(self.callback_marker, 'w', encoding='utf-8') as handle:\n"
                "            handle.write('called')\n"
            ),
        ),
        encoding="utf-8",
    )

    with pytest.raises(BacktestRunError, match="required_capabilities"):
        run_backtest(inputs)
    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


@pytest.mark.parametrize("constructor_injected", [False, True])
def test_real_cli_normalizes_malformed_required_capabilities_to_exit_two(
    tmp_path: Path, constructor_injected: bool
) -> None:
    inputs = _inputs(tmp_path)
    strategy_path = inputs.workspace_path / "strategies" / "toy.py"
    source = strategy_path.read_text(encoding="utf-8")
    declaration = "    required_capabilities = None\n"
    if constructor_injected:
        declaration = (
            "    def __init__(self, timeframe, trade_executor, data_provider, repository):\n"
            "        super().__init__(timeframe, trade_executor, data_provider, repository)\n"
            "        self.required_capabilities = None\n"
        )
    strategy_path.write_text(
        source.replace(
            "    can_short = False\n",
            "    can_short = False\n" + declaration,
        ),
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, "-m", "ohlryn.cli", *_cli_arguments(inputs)],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "backtest error:" in result.stderr
    assert "required_capabilities" in result.stderr
    assert "Traceback" not in result.stderr
    assert not inputs.output_root.exists()


@pytest.mark.parametrize(
    ("declaration", "attribute"),
    [
        ("custom_leverage = 2", "custom_leverage"),
        ("exit_profit_only = True", "exit_profit_only"),
        ("warmup_bars = 1", "warmup_bars"),
        ("param_schedule = [{'start': '2026-01-01'}]", "param_schedule"),
    ],
)
def test_non_neutral_toy_strategy_metadata_fails_closed(
    tmp_path: Path, declaration: str, attribute: str
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    strategy_path = inputs.workspace_path / "strategies" / "toy.py"
    source = strategy_path.read_text(encoding="utf-8")
    strategy_path.write_text(
        source.replace("    can_short = False\n", f"    can_short = False\n    {declaration}\n"),
        encoding="utf-8",
    )

    with pytest.raises(BacktestRunError, match=attribute):
        run_backtest(inputs)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("self.can_short = True", "can_short"),
        ("self.custom_leverage = 2", "custom_leverage"),
        ("self.position_adjustment_enable = True", "position_adjustment_enable"),
        ("self.max_position_adjustments = 1", "max_position_adjustments"),
        ("self.exit_profit_only = True", "exit_profit_only"),
        ("self.max_open_trades = 2", "max_open_trades"),
        ("self.warmup_bars = 1", "warmup_bars"),
        ("self.param_schedule = [{'start': '2026-01-01'}]", "param_schedule"),
        ("self.parameter_contracts = {'window': {}}", "parameter contract window"),
        ("self.indicator_param_keys = ['window']", "indicator_param_keys"),
        ("self.charts = {'main': {}}", "charts"),
        ("self.filters = [('legacy', 'long_enter')]", "strategy.filters"),
        (
            "self.adjust_trade_position = lambda *args, **kwargs: None",
            "strategy.callback.position_adjustment",
        ),
        (
            "self.custom_exit = lambda *args, **kwargs: None",
            "strategy.callback.risk_exit",
        ),
        (
            "self.rank_candidates = lambda *args, **kwargs: []",
            "strategy.callback.ranking",
        ),
        (
            "self.required_capabilities = frozenset({'strategy.callback.grid'})",
            "strategy.callback.grid",
        ),
        ("self.required_capabilities = None", "required_capabilities"),
        (
            "self.required_capabilities = ['strategy.callback.grid']",
            "required_capabilities",
        ),
        ("self.required_capabilities = frozenset({None})", "required_capabilities"),
    ],
)
def test_constructor_injected_toy_semantics_fail_before_callbacks(
    tmp_path: Path, mutation: str, message: str
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    callback_marker = tmp_path / "callback-marker.txt"
    (inputs.workspace_path / "strategies" / "toy.py").write_text(
        f"""
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    def __init__(self, timeframe, trade_executor, data_provider, repository, filters=None):
        super().__init__(
            timeframe,
            trade_executor,
            data_provider,
            repository,
        )
        {mutation}

    def record_callback(self, name):
        with open({str(callback_marker)!r}, "a", encoding="utf-8") as handle:
            handle.write(name + "\\n")

    async def bot_start(self):
        self.record_callback("bot_start")

    async def bot_end(self):
        self.record_callback("bot_end")

    async def calculate_indicators(self, pair, dataframe):
        self.record_callback("calculate_indicators")
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [position + 1 == (1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == (3) for position in range(len(rows))]
        return rows
""".lstrip(),
        encoding="utf-8",
    )

    with pytest.raises(BacktestRunError, match=message):
        run_backtest(inputs)

    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


def test_strategy_callbacks_and_provider_use_dataframes_for_vectorized_signals(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import run_backtest

    inputs = _inputs(tmp_path)
    (inputs.workspace_path / "strategies" / "toy.py").write_text(
        """
import pandas as pd

from ohlryn.strategy import IStrategy


class ToyStrategy(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        assert isinstance(dataframe, pd.DataFrame)
        raw = self.dp.load_ohlcv_data(pair, self.timeframe)
        assert isinstance(raw, pd.DataFrame)
        assert isinstance(
            self.dp.get_analyzed_dataframe(pair, self.timeframe), pd.DataFrame
        )
        assert dataframe.index.equals(pd.DatetimeIndex(dataframe["date"]))
        raw.loc[:, "close"] = -1
        assert self.dp.load_ohlcv_data(pair, self.timeframe)["close"].iloc[-1] > 0
        dataframe["rolling_close"] = dataframe["close"].rolling(2, min_periods=1).mean()
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        assert isinstance(dataframe, pd.DataFrame)
        dataframe["enter_long"] = dataframe.index == dataframe.index[0]
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        assert isinstance(dataframe, pd.DataFrame)
        dataframe["exit_long"] = False
        if len(dataframe) >= 3:
            dataframe.loc[dataframe.index[2], "exit_long"] = True
        return dataframe
""".lstrip(),
        encoding="utf-8",
    )

    result = run_backtest(inputs)

    assert result.report["trade_count"] == 1
    assert result.artifact.trades.records[0]["entry_signal_time"] == "2026-01-01T00:00:00.000000Z"
    assert result.artifact.trades.records[0]["exit_signal_time"] == "2026-01-01T02:00:00.000000Z"


def test_list_of_dict_callback_return_is_rejected_as_a_public_contract_error(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    strategy_path = inputs.workspace_path / "strategies" / "toy.py"
    source = strategy_path.read_text(encoding="utf-8")
    strategy_path.write_text(
        source.replace(
            "        return dataframe.copy()\n",
            '        return dataframe.to_dict("records")\n',
            1,
        ),
        encoding="utf-8",
    )

    with pytest.raises(BacktestRunError, match="calculate_indicators.*pandas DataFrame"):
        run_backtest(inputs)

    assert not inputs.output_root.exists()


def test_signal_sees_only_current_prefix_and_fills_at_next_open(tmp_path: Path) -> None:
    from ohlryn.backtest import run_backtest

    result = run_backtest(_inputs(tmp_path))

    trade = result.artifact.trades.records[0]
    assert trade["entry_signal_time"] == "2026-01-01T00:00:00.000000Z"
    assert trade["entry_time"] == "2026-01-01T01:00:00.000000Z"
    assert trade["entry_reference_price"] == 11
    assert trade["exit_signal_time"] == "2026-01-01T02:00:00.000000Z"
    assert trade["exit_time"] == "2026-01-01T03:00:00.000000Z"
    assert trade["exit_reference_price"] == 14


def test_data_provider_bot_start_exposes_no_market_time_or_data(tmp_path: Path) -> None:
    from ohlryn.backtest import run_backtest

    inputs = _inputs(tmp_path)
    observations = tmp_path / "provider-observations.json"
    (inputs.workspace_path / "strategies" / "toy.py").write_text(
        f"""
import json
from datetime import UTC, datetime
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    async def bot_start(self):
        payload = {{
            "ohlcv": self.dp.load_ohlcv_data("TOY-USDT", "1h").to_dict("records"),
            "analyzed": self.dp.get_analyzed_dataframe(
                "TOY-USDT", "1h"
            ).to_dict("records"),
            "latest": self.dp.get_latest_bar(
                "TOY-USDT", "1h", datetime(2099, 1, 1, tzinfo=UTC)
            ),
        }}
        with open({str(observations)!r}, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [position + 1 == (1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == (3) for position in range(len(rows))]
        return rows
""".lstrip(),
        encoding="utf-8",
    )

    run_backtest(inputs)

    assert json.loads(observations.read_text(encoding="utf-8")) == {
        "ohlcv": [],
        "analyzed": [],
        "latest": None,
    }


def test_data_provider_serves_one_frame_wide_pass_then_cleanup(tmp_path: Path) -> None:
    """Callbacks run once over the whole timeline; an explicit as-of still bounds.

    This replaces a per-candle contract. Indicators and signals used to be
    recomputed on a growing prefix once per candle, which made a run quadratic
    in its own length, so the pass now happens once over the whole frame and the
    loop reads the row it has reached. Causality is no longer a property of the
    frame a callback receives -- it is the clock that bounds the loop's own read,
    plus the frame-wide pass agreeing with a per-candle recomputation, which
    ``test_indicator_pipeline_causality`` pins directly.
    """

    from ohlryn.backtest import run_backtest

    inputs = _inputs(tmp_path)
    observations = tmp_path / "provider-observations.jsonl"
    (inputs.workspace_path / "strategies" / "toy.py").write_text(
        f"""
import json
from datetime import UTC, datetime
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    def record_provider(self, stage, pair="TOY-USDT"):
        raw = self.dp.load_ohlcv_data(pair, self.timeframe)
        analyzed = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        latest = self.dp.get_latest_bar(pair, self.timeframe, datetime(2099, 1, 1, tzinfo=UTC))
        as_of = datetime(2026, 1, 1, 1, tzinfo=UTC)
        analyzed_as_of = self.dp.get_analyzed_dataframe(pair, self.timeframe, as_of)
        latest_as_of = self.dp.get_latest_bar(pair, self.timeframe, as_of)
        payload = {{
            "stage": stage,
            "raw_times": [value.isoformat() for value in raw["date"]],
            "analyzed_times": [value.isoformat() for value in analyzed["date"]],
            "latest_time": latest["date"].isoformat() if latest else None,
            "analyzed_as_of_times": [
                value.isoformat() for value in analyzed_as_of["date"]
            ],
            "latest_as_of_time": latest_as_of["date"].isoformat() if latest_as_of else None,
            "wrong_pair_raw_count": len(
                self.dp.load_ohlcv_data("OTHER-USDT", self.timeframe)
            ),
            "wrong_pair_analyzed_count": len(
                self.dp.get_analyzed_dataframe("OTHER-USDT", self.timeframe)
            ),
            "wrong_pair_has_latest": self.dp.get_latest_bar(
                "OTHER-USDT", self.timeframe, datetime(2099, 1, 1, tzinfo=UTC)
            ) is not None,
            "wrong_timeframe_raw_count": len(self.dp.load_ohlcv_data(pair, "5m")),
            "wrong_timeframe_analyzed_count": len(
                self.dp.get_analyzed_dataframe(pair, "5m")
            ),
            "wrong_timeframe_has_latest": self.dp.get_latest_bar(
                pair, "5m", datetime(2099, 1, 1, tzinfo=UTC)
            ) is not None,
        }}
        with open({str(observations)!r}, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True) + "\\n")

    async def bot_loop_start(self):
        self.record_provider("bot_loop_start")

    async def bot_end(self):
        self.record_provider("bot_end")

    async def calculate_indicators(self, pair, dataframe):
        self.record_provider(f"indicators-{{len(dataframe)}}", pair)
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        self.record_provider(f"entry-{{len(dataframe)}}", pair)
        rows = dataframe.copy()
        rows["enter_long"] = [position + 1 == (1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        self.record_provider(f"exit-{{len(dataframe)}}", pair)
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == (3) for position in range(len(rows))]
        return rows
""".lstrip(),
        encoding="utf-8",
    )

    result = run_backtest(inputs)
    records = [json.loads(line) for line in observations.read_text(encoding="utf-8").splitlines()]

    assert "bot_loop_start" not in {record["stage"] for record in records}
    pass_records = records[:-1]
    assert [record["stage"] for record in pass_records] == ["indicators-4", "entry-4", "exit-4"]
    first_time = "2026-01-01T00:00:00+00:00"
    last_time = "2026-01-01T03:00:00+00:00"
    for record in pass_records:
        assert len(record["raw_times"]) == 4
        assert len(record["analyzed_times"]) == 4
        assert record["raw_times"][-1] == last_time
        assert record["analyzed_times"][-1] == last_time
        assert record["latest_time"] == last_time
    assert records[-1]["stage"] == "bot_end"
    assert len(records[-1]["raw_times"]) == len(result.artifact.equity.records) == 4
    assert len(records[-1]["analyzed_times"]) == len(records[-1]["raw_times"])
    for record in records:
        assert record["analyzed_as_of_times"] == [first_time]
        assert record["latest_as_of_time"] == first_time
        assert record["wrong_pair_raw_count"] == 0
        assert record["wrong_pair_analyzed_count"] == 0
        assert record["wrong_pair_has_latest"] is False
        assert record["wrong_timeframe_raw_count"] == 0
        assert record["wrong_timeframe_analyzed_count"] == 0
        assert record["wrong_timeframe_has_latest"] is False


def test_callback_cannot_collapse_canonical_times_into_as_of_lookahead(tmp_path: Path) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    lifecycle_path = tmp_path / "lifecycle.txt"
    (inputs.workspace_path / "strategies" / "toy.py").write_text(
        f"""
from datetime import UTC, datetime
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    async def bot_start(self):
        with open({str(lifecycle_path)!r}, "a", encoding="utf-8") as handle:
            handle.write("start\\n")

    async def bot_end(self):
        visible = self.dp.get_analyzed_dataframe(
            "TOY-USDT", "1h", datetime(2026, 1, 1, tzinfo=UTC)
        )
        raw = self.dp.load_ohlcv_data("TOY-USDT", "1h")
        with open({str(lifecycle_path)!r}, "a", encoding="utf-8") as handle:
            handle.write(f"end:{{len(raw)}}:{{len(visible)}}\\n")

    async def calculate_indicators(self, pair, dataframe):
        rows = dataframe
        rows.loc[:, "date"] = rows.iloc[0]["date"]
        return rows

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [position + 1 == (1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == (3) for position in range(len(rows))]
        return rows
""".lstrip(),
        encoding="utf-8",
    )

    with pytest.raises(
        BacktestRunError,
        match="calculate_indicators.*date",
    ):
        run_backtest(inputs)

    assert lifecycle_path.read_text(encoding="utf-8").splitlines() == [
        "start",
        "end:0:0",
    ]
    assert not inputs.output_root.exists()


@pytest.mark.parametrize(
    ("stage", "mutation", "error"),
    [
        (
            "indicators",
            'rows.loc[rows.index[-1], "close"] += 1',
            r"calculate_indicators.*close",
        ),
        (
            "indicators",
            'rows["close"] = rows["close"].astype(float)',
            r"calculate_indicators.*close",
        ),
        (
            "entry",
            'rows.loc[rows.index[-1], "volume"] += 1',
            r"calculate_entry.*volume",
        ),
        (
            "entry",
            "rows.loc[len(rows)] = rows.iloc[-1]",
            r"calculate_entry.*published frame length",
        ),
        (
            "exit",
            "rows = rows.iloc[::-1].reset_index(drop=True) if len(rows) > 1 else rows",
            r"calculate_exit.*index",
        ),
    ],
)
def test_each_callback_preserves_canonical_ohlcv_and_order(
    tmp_path: Path, stage: str, mutation: str, error: str
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    lifecycle_path = tmp_path / "lifecycle.txt"
    (inputs.workspace_path / "strategies" / "toy.py").write_text(
        f"""
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    def mutate(self, stage, dataframe):
        rows = dataframe
        if stage == {stage!r}:
            {mutation}
        return rows

    async def bot_start(self):
        with open({str(lifecycle_path)!r}, "a", encoding="utf-8") as handle:
            handle.write("start\\n")

    async def bot_end(self):
        with open({str(lifecycle_path)!r}, "a", encoding="utf-8") as handle:
            handle.write("end\\n")

    async def calculate_indicators(self, pair, dataframe):
        return self.mutate("indicators", dataframe)

    async def calculate_entry_trend(self, pair, dataframe):
        rows = self.mutate("entry", dataframe)
        rows["enter_long"] = [position + 1 == (1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = self.mutate("exit", dataframe)
        rows["exit_long"] = [position + 1 == (3) for position in range(len(rows))]
        return rows
""".lstrip(),
        encoding="utf-8",
    )

    with pytest.raises(BacktestRunError, match=error):
        run_backtest(inputs)

    assert lifecycle_path.read_text(encoding="utf-8").splitlines() == ["start", "end"]
    assert not inputs.output_root.exists()


@pytest.mark.parametrize(
    ("stage", "mutation", "field"),
    [
        (
            "indicators",
            'dataframe.loc[dataframe.index[-1], "close"] += 1',
            "close",
        ),
        (
            "entry",
            'dataframe.loc[dataframe.index[-1], "date"] = dataframe.iloc[0]["date"]',
            "date",
        ),
        ("exit", 'dataframe.loc[dataframe.index[-1], "close"] += 1', "close"),
    ],
)
def test_real_cli_rejects_in_place_canonical_mutation_from_each_callback(
    tmp_path: Path, stage: str, mutation: str, field: str
) -> None:
    inputs = _inputs(tmp_path)
    (inputs.workspace_path / "strategies" / "toy.py").write_text(
        f"""
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    def mutate(self, stage, dataframe):
        if stage == {stage!r}:
            {mutation}
        return dataframe

    async def calculate_indicators(self, pair, dataframe):
        return self.mutate("indicators", dataframe)

    async def calculate_entry_trend(self, pair, dataframe):
        rows = self.mutate("entry", dataframe)
        rows["enter_long"] = [position + 1 == (1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = self.mutate("exit", dataframe)
        rows["exit_long"] = [position + 1 == (3) for position in range(len(rows))]
        return rows
""".lstrip(),
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, "-m", "ohlryn.cli", *_cli_arguments(inputs)],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert f"calculate_{stage}" in result.stderr
    assert field in result.stderr
    assert "Traceback" not in result.stderr
    assert not inputs.output_root.exists()


def test_second_entry_exit_cycle_fails_closed_without_overwriting_first_trade(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    baseline = run_backtest(inputs)
    baseline_trade_bytes = baseline.artifact.serialized_files()["data/trades.jsonl"]
    trade = baseline.artifact.trades.records[0]
    assert baseline.report["trade_count"] == len(baseline.artifact.trades.records) == 1
    assert baseline.report["net_profit"] == trade["net_pnl"]
    assert baseline.report["final_cash"] == pytest.approx(
        baseline.report["initial_cash"] + trade["net_pnl"]
    )

    (inputs.workspace_path / "strategies" / "toy.py").write_text(
        """
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [position + 1 in {1, 5} for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 in {3, 7} for position in range(len(rows))]
        return rows
""".lstrip(),
        encoding="utf-8",
    )
    data = json.loads(inputs.data_path.read_text(encoding="utf-8"))
    for hour, price in enumerate((15, 11, 12, 14), start=4):
        data["candles"].append(
            {
                "open_time": f"2026-01-01T0{hour}:00:00Z",
                "open": price,
                "high": price + 2,
                "low": price - 1,
                "close": price + 1,
                "volume": 10,
            }
        )
    inputs.data_path.write_text(json.dumps(data), encoding="utf-8")
    second_output = tmp_path / "second-output"

    with pytest.raises(BacktestRunError, match="second entry.*unsupported"):
        run_backtest(replace(inputs, output_root=second_output, run_id="second-cycle"))

    assert (
        baseline.artifact.serialized_files()["data/trades.jsonl"]
        == baseline_trade_bytes
    )
    assert not second_output.exists()


def test_bot_end_runs_once_after_strategy_callback_failure(tmp_path: Path) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    lifecycle_path = tmp_path / "lifecycle.txt"
    (inputs.workspace_path / "strategies" / "toy.py").write_text(
        f"""
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    async def bot_start(self):
        with open({str(lifecycle_path)!r}, "a", encoding="utf-8") as handle:
            handle.write("start\\n")

    async def bot_end(self):
        with open({str(lifecycle_path)!r}, "a", encoding="utf-8") as handle:
            handle.write(
                f"end:{{len(self.dp.load_ohlcv_data('TOY-USDT', '1h'))}}:"
                f"{{len(self.dp.get_analyzed_dataframe('TOY-USDT', '1h'))}}:"
                f"{{len(self.dp.get_analyzed_dataframe('OTHER-USDT', '1h'))}}\\n"
            )

    async def calculate_indicators(self, pair, dataframe):
        raise RuntimeError("deliberate callback failure")

    async def calculate_entry_trend(self, pair, dataframe):
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        return dataframe
""".lstrip(),
        encoding="utf-8",
    )

    with pytest.raises(BacktestRunError, match="strategy callback failed.*deliberate"):
        run_backtest(inputs)

    # The frame-wide callback pass runs before the loop reaches a candle, and it
    # restores the clock it borrowed on the way out, so cleanup after a failed
    # pass observes a run that never advanced rather than a partial first step.
    assert lifecycle_path.read_text(encoding="utf-8").splitlines() == [
        "start",
        "end:0:0:0",
    ]
    assert not inputs.output_root.exists()


def test_entry_exit_accounting_composes_cost_and_cash_risk_kernels(tmp_path: Path) -> None:
    from ohlryn.backtest import run_backtest

    result = run_backtest(_inputs(tmp_path))
    trade = result.artifact.trades.records[0]
    report = result.report

    assert trade["quantity"] == 9
    assert trade["gross_pnl"] == 27
    assert trade["net_pnl"] == pytest.approx(
        trade["gross_pnl"] - trade["entry_commission"] - trade["exit_commission"]
    )
    assert report["commission_total"] == pytest.approx(
        trade["entry_commission"] + trade["exit_commission"]
    )
    assert report["slippage_total"] == 0
    assert report["final_cash"] == pytest.approx(1000 + trade["net_pnl"])
    assert [row["equity"] for row in result.artifact.equity.records] == pytest.approx(
        [1000, 1008.901, 1017.901, 1026.775]
    )


def test_the_equity_stream_records_realized_capital_beside_the_mark(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import run_backtest

    result = run_backtest(_inputs(tmp_path))
    rows = result.artifact.equity.records
    trade = result.artifact.trades.records[0]

    # While the position is open the marked account moves and the banked one
    # does not: it is the opening cash less the entry commission already paid.
    assert [row["realized_equity"] for row in rows] == pytest.approx(
        [
            1000,
            1000 - trade["entry_commission"],
            1000 - trade["entry_commission"],
            1000 + trade["net_pnl"],
        ]
    )
    assert rows[1]["equity"] > rows[1]["realized_equity"]


def test_the_equity_stream_marks_intrabar_at_the_close_until_extremes_are_supplied(
    tmp_path: Path,
) -> None:
    """Recorded, and currently equal to the close mark by construction.

    The observation loop marks at closes only, so the ledger's intrabar bound
    falls back to the close-marked equity — the right answer for close-only
    marking, and the reason a report reading it will find the intrabar drawdown
    equal to the mark-to-market one on this path. Feeding candle extremes in
    changes what the account is worth at every observation, so it is a separate
    decision from persisting the field, and this test says which of the two
    currently holds.
    """

    from ohlryn.backtest import run_backtest

    result = run_backtest(_inputs(tmp_path))

    assert all(
        row["min_equity"] == row["equity"] for row in result.artifact.equity.records
    )


def test_a_trade_without_a_declared_stop_records_a_null_one(tmp_path: Path) -> None:
    from ohlryn.backtest import run_backtest

    result = run_backtest(_inputs(tmp_path))

    # Null, not missing: this trade had no stated risk, which is an answer, and
    # an omitted key would be indistinguishable from a producer that never
    # recorded stops.
    assert result.artifact.trades.records[0]["initial_stop_loss"] is None


def test_same_explicit_inputs_publish_byte_identical_atomic_artifacts(tmp_path: Path) -> None:
    from ohlryn.backtest import run_backtest

    inputs = _inputs(tmp_path)
    first = run_backtest(inputs)
    second = run_backtest(replace(inputs, output_root=tmp_path / "other-output"))

    assert first.report["run_id"] == "toy-run"
    assert first.artifact.serialized_files() == second.artifact.serialized_files()
    assert first.artifact_path == inputs.output_root / "toy-run"
    assert sorted(path.name for path in first.artifact_path.iterdir()) == [
        "data",
        "manifest.json",
    ]


def test_regular_package_helper_changes_enter_strategy_provenance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ohlryn.backtest import run_backtest

    inputs = _inputs(tmp_path)
    strategies = inputs.workspace_path / "strategies"
    helper_path = strategies / "regular_helper" / "__init__.py"
    helper_path.parent.mkdir()
    helper_import = "from regular_helper import EXIT_AT"
    helper_path.write_text("EXIT_AT = 3\n", encoding="utf-8")
    _write_helper_exit_strategy(inputs, helper_import)

    first = run_backtest(inputs)
    helper_path.write_text("EXIT_AT = 2\n# behavior changed\n", encoding="utf-8")
    second = run_backtest(replace(inputs, output_root=tmp_path / "second-output"))

    assert first.artifact.trades.records[0]["exit_time"] == "2026-01-01T03:00:00.000000Z"
    assert second.artifact.trades.records[0]["exit_time"] == "2026-01-01T02:00:00.000000Z"
    assert (
        first.artifact.manifest.strategy_fingerprints["toy"]
        != second.artifact.manifest.strategy_fingerprints["toy"]
    )
    assert (
        first.artifact.serialized_files()["manifest.json"]
        != second.artifact.serialized_files()["manifest.json"]
    )

    cache = strategies / "__pycache__"
    cache.mkdir(exist_ok=True)
    (cache / "ignored.pyc").write_bytes(b"ignored cache bytes")
    (strategies / "metadata.json").write_text('{"artifact": true}', encoding="utf-8")
    (strategies / "notes.txt").write_text("unused notes", encoding="utf-8")
    (strategies / "opaque.bin").write_bytes(b"unused binary")
    for ignored_dir in ("build", "dist"):
        artifact_root = strategies / ignored_dir
        artifact_root.mkdir()
        (artifact_root / "metadata.json").write_text(
            json.dumps({"artifact": ignored_dir}), encoding="utf-8"
        )
        (artifact_root / f"ignored-{ignored_dir}.whl").write_bytes(b"wheel bytes")
    unrelated_cwd = tmp_path / "unrelated-cwd"
    unrelated_cwd.mkdir()
    monkeypatch.chdir(unrelated_cwd)
    third = run_backtest(replace(inputs, output_root=tmp_path / "third-output"))

    assert second.artifact.serialized_files() == third.artifact.serialized_files()


def test_imported_build_package_behavior_change_enters_strategy_provenance(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import run_backtest

    inputs = _inputs(tmp_path)
    strategies = inputs.workspace_path / "strategies"
    build_source = strategies / "build" / "__init__.py"
    build_source.parent.mkdir()
    build_source.write_text("EXIT_AT = 3\n", encoding="utf-8")
    _write_helper_exit_strategy(inputs, "from build import EXIT_AT")

    first = run_backtest(inputs)
    build_source.write_text("EXIT_AT = 2\n# behavior changed\n", encoding="utf-8")
    second = run_backtest(replace(inputs, output_root=tmp_path / "second-output"))

    assert first.artifact.trades.records[0]["exit_time"] == "2026-01-01T03:00:00.000000Z"
    assert second.artifact.trades.records[0]["exit_time"] == "2026-01-01T02:00:00.000000Z"
    assert (
        first.artifact.manifest.strategy_fingerprints["toy"]
        != second.artifact.manifest.strategy_fingerprints["toy"]
    )
    assert (
        first.artifact.serialized_files()["manifest.json"]
        != second.artifact.serialized_files()["manifest.json"]
    )


def test_strict_attested_profile_allows_stdlib_without_local_collision(tmp_path: Path) -> None:
    from ohlryn.backtest import run_backtest

    inputs = _inputs(tmp_path)
    _write_helper_exit_strategy(inputs, 'from json import loads\nEXIT_AT = loads("2")')

    result = run_backtest(inputs)

    assert result.artifact.trades.records[0]["exit_time"] == "2026-01-01T02:00:00.000000Z"


def test_strict_attested_profile_allows_top_level_source_helper_without_strategy(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import run_backtest

    inputs = _inputs(tmp_path)
    module_name = "ordinary_source_helper"
    strategies = inputs.workspace_path / "strategies"
    (strategies / f"{module_name}.py").write_text("EXIT_AT = 2\n", encoding="utf-8")
    _write_helper_exit_strategy(inputs, f"from {module_name} import EXIT_AT")

    result = run_backtest(inputs)

    assert result.artifact.trades.records[0]["exit_time"] == "2026-01-01T02:00:00.000000Z"
    assert module_name not in sys.modules


def test_real_cli_allows_top_level_source_helper_without_strategy(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    module_name = "ordinary_cli_source_helper"
    strategies = inputs.workspace_path / "strategies"
    (strategies / f"{module_name}.py").write_text("EXIT_AT = 2\n", encoding="utf-8")
    _write_helper_exit_strategy(inputs, f"from {module_name} import EXIT_AT")

    result = subprocess.run(
        [sys.executable, "-m", "ohlryn.cli", *_cli_arguments(inputs)],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert "Traceback" not in result.stderr
    trade = json.loads(
        (inputs.output_root / inputs.run_id / "data" / "trades.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )
    assert trade["exit_time"] == "2026-01-01T02:00:00.000000Z"


def test_nonstandard_local_candidate_cannot_reach_preexisting_import_finder(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    strategies = inputs.workspace_path / "strategies"
    module_name = "custom_helper"
    (strategies / f"{module_name}.xyz").write_text("test fixture", encoding="utf-8")
    finder_marker = tmp_path / "finder-marker"
    callback_marker = tmp_path / "callback-marker"
    _write_importing_callback_marker_strategy(
        inputs,
        callback_marker,
        f"from {module_name} import EXIT_AT",
    )
    finder = _ConstantModuleFinder(module_name, finder_marker)
    sys.meta_path.insert(0, finder)
    transaction_meta_path = list(sys.meta_path)
    try:
        with pytest.raises(
            BacktestRunError,
            match=r"Local import 'custom_helper' could not be resolved inside attested",
        ):
            run_backtest(inputs)
        assert sys.meta_path == transaction_meta_path
    finally:
        sys.meta_path.remove(finder)

    assert not finder_marker.exists()
    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


def test_nested_nonstandard_local_candidate_cannot_reach_preexisting_import_finder(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    package_name = "regular_custom_package"
    module_name = f"{package_name}.custom_helper"
    package = inputs.workspace_path / "strategies" / package_name
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "custom_helper.xyz").write_text("test fixture", encoding="utf-8")
    finder_marker = tmp_path / "finder-marker"
    callback_marker = tmp_path / "callback-marker"
    _write_importing_callback_marker_strategy(
        inputs,
        callback_marker,
        f"from {module_name} import EXIT_AT",
    )
    finder = _ConstantModuleFinder(module_name, finder_marker)
    sys.meta_path.insert(0, finder)
    try:
        with pytest.raises(
            BacktestRunError,
            match=r"Local import 'regular_custom_package.custom_helper'.*attested",
        ):
            run_backtest(inputs)
    finally:
        sys.meta_path.remove(finder)

    assert not finder_marker.exists()
    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


def test_packaged_strategy_owns_qualified_nonstandard_local_candidate(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    package_name = "nested_pkg"
    module_name = f"{package_name}.custom_helper"
    callback_marker = tmp_path / "callback-marker"
    finder_marker = tmp_path / "finder-marker"
    _write_packaged_importing_callback_marker_strategy(
        inputs,
        package_name,
        callback_marker,
        f"from {module_name} import EXIT_AT",
    )
    package = inputs.workspace_path / "strategies" / package_name
    (package / "custom_helper.xyz").write_text("test fixture", encoding="utf-8")
    finder = _ConstantPackageFinder(package_name, finder_marker)
    preloaded_package = ModuleType(package_name)
    preloaded_package.__path__ = []
    sys.modules[package_name] = preloaded_package
    original_sys_path = list(sys.path)
    sys.meta_path.insert(0, finder)
    transaction_meta_path = list(sys.meta_path)
    try:
        with pytest.raises(
            BacktestRunError,
            match=r"Local import 'nested_pkg.custom_helper'.*attested",
        ):
            run_backtest(inputs)
        assert sys.modules[package_name] is preloaded_package
        assert module_name not in sys.modules
        assert sys.path == original_sys_path
        assert sys.meta_path == transaction_meta_path
    finally:
        sys.meta_path.remove(finder)
        for name in tuple(sys.modules):
            if name == package_name or name.startswith(f"{package_name}."):
                sys.modules.pop(name, None)

    assert not finder_marker.exists()
    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


def test_real_cli_packaged_strategy_rejects_qualified_nonstandard_candidate(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path)
    package_name = "nested_cli_pkg"
    module_name = f"{package_name}.custom_helper"
    callback_marker = tmp_path / "callback-marker"
    finder_marker = tmp_path / "finder-marker"
    _write_packaged_importing_callback_marker_strategy(
        inputs,
        package_name,
        callback_marker,
        f"from {module_name} import EXIT_AT",
    )
    package = inputs.workspace_path / "strategies" / package_name
    (package / "custom_helper.xyz").write_text("test fixture", encoding="utf-8")
    startup = tmp_path / "startup"
    startup.mkdir()
    (startup / "sitecustomize.py").write_text(
        f"""
import importlib.abc
import importlib.util
import sys
from pathlib import Path

PACKAGE = {package_name!r}
MODULE = {module_name!r}

class Loader(importlib.abc.Loader):
    def exec_module(self, module):
        if module.__name__ == MODULE:
            Path({str(finder_marker)!r}).write_text("executed", encoding="utf-8")
            module.EXIT_AT = 2

class Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname not in {{PACKAGE, MODULE}}:
            return None
        return importlib.util.spec_from_loader(
            fullname, Loader(), is_package=fullname == PACKAGE
        )

sys.meta_path.insert(0, Finder())
""".lstrip(),
        encoding="utf-8",
    )
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(startup)

    result = subprocess.run(
        [sys.executable, "-m", "ohlryn.cli", *_cli_arguments(inputs)],
        cwd=Path(__file__).parents[1],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert module_name in result.stderr
    assert "attested strategy source tree" in result.stderr
    assert "Traceback" not in result.stderr
    assert not finder_marker.exists()
    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


def test_packaged_strategy_imports_qualified_attested_source_helper(tmp_path: Path) -> None:
    from ohlryn.backtest import run_backtest

    inputs = _inputs(tmp_path)
    package_name = "nested_source_pkg"
    module_name = f"{package_name}.custom_helper"
    callback_marker = tmp_path / "callback-marker"
    _write_packaged_importing_callback_marker_strategy(
        inputs,
        package_name,
        callback_marker,
        f"from {module_name} import EXIT_AT",
    )
    package = inputs.workspace_path / "strategies" / package_name
    (package / "custom_helper.py").write_text("EXIT_AT = 2\n", encoding="utf-8")

    result = run_backtest(inputs)

    assert result.artifact.trades.records[0]["exit_time"] == "2026-01-01T02:00:00.000000Z"
    assert callback_marker.read_text(encoding="utf-8") == "called"
    assert not any(
        name == package_name or name.startswith(f"{package_name}.") for name in sys.modules
    )


def test_preloaded_originless_local_candidate_is_displaced_and_restored(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    module_name = "preloaded_custom_helper"
    strategies = inputs.workspace_path / "strategies"
    (strategies / f"{module_name}.xyz").write_text("test fixture", encoding="utf-8")
    callback_marker = tmp_path / "callback-marker"
    _write_importing_callback_marker_strategy(
        inputs,
        callback_marker,
        f"from {module_name} import EXIT_AT",
    )
    preload_marker = tmp_path / "preload-marker"
    preloaded_loader = _ConstantModuleLoader(preload_marker)
    preloaded = ModuleType(module_name)
    preloaded.EXIT_AT = 2
    preloaded.__loader__ = preloaded_loader
    preloaded.__spec__ = importlib.util.spec_from_loader(module_name, preloaded_loader)
    sys.modules[module_name] = preloaded
    original_sys_path = list(sys.path)
    original_meta_path = list(sys.meta_path)
    try:
        with pytest.raises(
            BacktestRunError,
            match=r"Local import 'preloaded_custom_helper'.*attested",
        ):
            run_backtest(inputs)
        assert sys.modules[module_name] is preloaded
        assert sys.path == original_sys_path
        assert sys.meta_path == original_meta_path
    finally:
        sys.modules.pop(module_name, None)

    assert not callback_marker.exists()
    assert not preload_marker.exists()
    assert not inputs.output_root.exists()


def test_real_cli_rejects_nonstandard_local_candidate_before_external_finder(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path)
    module_name = "custom_cli_helper"
    strategies = inputs.workspace_path / "strategies"
    (strategies / f"{module_name}.xyz").write_text("test fixture", encoding="utf-8")
    callback_marker = tmp_path / "callback-marker"
    finder_marker = tmp_path / "finder-marker"
    _write_importing_callback_marker_strategy(
        inputs,
        callback_marker,
        f"from {module_name} import EXIT_AT",
    )
    startup = tmp_path / "startup"
    startup.mkdir()
    (startup / "sitecustomize.py").write_text(
        f"""
import importlib.abc
import importlib.util
import sys
from pathlib import Path

class Loader(importlib.abc.Loader):
    def exec_module(self, module):
        Path({str(finder_marker)!r}).write_text("executed", encoding="utf-8")
        module.EXIT_AT = 2

class Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname != {module_name!r}:
            return None
        return importlib.util.spec_from_loader(fullname, Loader())

sys.meta_path.insert(0, Finder())
""".lstrip(),
        encoding="utf-8",
    )
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(startup)

    result = subprocess.run(
        [sys.executable, "-m", "ohlryn.cli", *_cli_arguments(inputs)],
        cwd=Path(__file__).parents[1],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "custom_cli_helper" in result.stderr
    assert "attested strategy source tree" in result.stderr
    assert "Traceback" not in result.stderr
    assert not finder_marker.exists()
    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


def test_same_size_same_mtime_regular_helper_edit_executes_attested_source(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import run_backtest

    inputs = _inputs(tmp_path)
    strategies = inputs.workspace_path / "strategies"
    helper_source = strategies / "regular_helper" / "__init__.py"
    helper_source.parent.mkdir()
    imported_source = helper_source
    helper_import = "from regular_helper import EXIT_AT"
    helper_source.write_text("EXIT_AT = 3\n", encoding="utf-8")
    _write_helper_exit_strategy(inputs, helper_import)

    helper_cache = Path(py_compile.compile(str(imported_source), doraise=True))
    assert helper_cache.is_file()
    cached_bytes = helper_cache.read_bytes()
    first = run_backtest(inputs)
    original_stat = helper_source.stat()

    helper_source.write_text("EXIT_AT = 2\n", encoding="utf-8")
    os.utime(
        helper_source,
        ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
    )
    edited_stat = helper_source.stat()
    assert edited_stat.st_size == original_stat.st_size
    assert edited_stat.st_mtime_ns == original_stat.st_mtime_ns

    second = run_backtest(replace(inputs, output_root=tmp_path / "second-output"))

    assert first.artifact.trades.records[0]["exit_time"] == "2026-01-01T03:00:00.000000Z"
    assert second.artifact.trades.records[0]["exit_time"] == "2026-01-01T02:00:00.000000Z"
    assert (
        first.artifact.manifest.strategy_fingerprints["toy"]
        != second.artifact.manifest.strategy_fingerprints["toy"]
    )
    assert (
        first.artifact.serialized_files()["manifest.json"]
        != second.artifact.serialized_files()["manifest.json"]
    )
    assert helper_cache.read_bytes() == cached_bytes


def test_real_cli_executes_same_size_same_mtime_helper_source_not_stale_pyc(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path)
    strategies = inputs.workspace_path / "strategies"
    helper_source = strategies / "regular_helper" / "__init__.py"
    helper_source.parent.mkdir()
    helper_source.write_text("EXIT_AT = 3\n", encoding="utf-8")
    _write_helper_exit_strategy(inputs, "from regular_helper import EXIT_AT")
    helper_cache = Path(py_compile.compile(str(helper_source), doraise=True))
    cached_bytes = helper_cache.read_bytes()

    first = subprocess.run(
        [sys.executable, "-m", "ohlryn.cli", *_cli_arguments(inputs)],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        check=False,
    )
    original_stat = helper_source.stat()
    helper_source.write_text("EXIT_AT = 2\n", encoding="utf-8")
    os.utime(
        helper_source,
        ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
    )
    second_inputs = replace(inputs, output_root=tmp_path / "second-output")
    second = subprocess.run(
        [sys.executable, "-m", "ohlryn.cli", *_cli_arguments(second_inputs)],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        check=False,
    )

    assert first.returncode == second.returncode == 0
    assert "Traceback" not in first.stderr + second.stderr
    first_trade = json.loads(
        (inputs.output_root / inputs.run_id / "data" / "trades.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )
    second_trade = json.loads(
        (second_inputs.output_root / second_inputs.run_id / "data" / "trades.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )
    first_manifest = (inputs.output_root / inputs.run_id / "manifest.json").read_bytes()
    second_manifest = (
        second_inputs.output_root / second_inputs.run_id / "manifest.json"
    ).read_bytes()
    assert first_trade["exit_time"] == "2026-01-01T03:00:00.000000Z"
    assert second_trade["exit_time"] == "2026-01-01T02:00:00.000000Z"
    assert first_manifest != second_manifest
    assert helper_cache.read_bytes() == cached_bytes


def test_ambient_split_namespace_source_fails_before_callbacks_and_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib

    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    callback_marker = tmp_path / "callback-marker.txt"
    package_name = "ambient_split_namespace"
    local_package = inputs.workspace_path / "strategies" / package_name
    local_package.mkdir()
    ambient_package = tmp_path / "ambient" / package_name
    ambient_package.mkdir(parents=True)
    (ambient_package / "exit_signal.py").write_text("EXIT_AT = 2\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(ambient_package.parent))
    importlib.invalidate_caches()
    _write_importing_callback_marker_strategy(
        inputs,
        callback_marker,
        f"from {package_name}.exit_signal import EXIT_AT",
    )

    with pytest.raises(
        BacktestRunError,
        match=r"unsupported namespace package.*requires regular packages",
    ):
        run_backtest(inputs)

    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


def test_real_cli_rejects_ambient_split_namespace_source(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    callback_marker = tmp_path / "callback-marker.txt"
    package_name = "ambient_split_namespace"
    (inputs.workspace_path / "strategies" / package_name).mkdir()
    ambient_package = tmp_path / "ambient" / package_name
    ambient_package.mkdir(parents=True)
    (ambient_package / "exit_signal.py").write_text("EXIT_AT = 2\n", encoding="utf-8")
    _write_importing_callback_marker_strategy(
        inputs,
        callback_marker,
        f"from {package_name}.exit_signal import EXIT_AT",
    )
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(ambient_package.parent)

    result = subprocess.run(
        [sys.executable, "-m", "ohlryn.cli", *_cli_arguments(inputs)],
        cwd=Path(__file__).parents[1],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "unsupported namespace package" in result.stderr
    assert "requires regular packages" in result.stderr
    assert "Traceback" not in result.stderr
    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


def test_local_sourceless_bytecode_fails_before_callbacks_and_artifact(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    callback_marker = tmp_path / "callback-marker.txt"
    package_name = "sourceless_exit_helper"
    package_root = inputs.workspace_path / "strategies" / package_name
    package_root.mkdir()
    bytecode_source = tmp_path / "bytecode-source.py"
    bytecode_source.write_text("EXIT_AT = 2\n", encoding="utf-8")
    py_compile.compile(
        str(bytecode_source),
        cfile=str(package_root / "__init__.pyc"),
        doraise=True,
    )
    _write_importing_callback_marker_strategy(
        inputs,
        callback_marker,
        f"from {package_name} import EXIT_AT",
    )

    with pytest.raises(
        BacktestRunError,
        match=r"unsupported local strategy import candidate.*__init__\.pyc",
    ):
        run_backtest(inputs)

    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


def test_top_level_sourceless_candidate_fails_strict_attested_preflight(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    callback_marker = tmp_path / "callback-marker"
    strategies = inputs.workspace_path / "strategies"
    helper_source = strategies / "top_level_sourceless.py"
    helper_bytecode = strategies / "top_level_sourceless.pyc"
    helper_source.write_text("EXIT_AT = 2\n", encoding="utf-8")
    py_compile.compile(str(helper_source), cfile=str(helper_bytecode), doraise=True)
    helper_source.unlink()
    _write_importing_callback_marker_strategy(
        inputs,
        callback_marker,
        "from top_level_sourceless import EXIT_AT",
    )

    with pytest.raises(
        BacktestRunError,
        match=r"unsupported local strategy import candidate.*top_level_sourceless\.pyc",
    ):
        run_backtest(inputs)

    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


def test_local_namespace_helper_fails_strict_attested_preflight(tmp_path: Path) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    callback_marker = tmp_path / "callback-marker"
    namespace_helper = inputs.workspace_path / "strategies" / "namespace_helper"
    namespace_helper.mkdir()
    (namespace_helper / "signals.py").write_text("EXIT_AT = 2\n", encoding="utf-8")
    _write_importing_callback_marker_strategy(
        inputs,
        callback_marker,
        "from namespace_helper.signals import EXIT_AT",
    )

    with pytest.raises(
        BacktestRunError,
        match=r"namespace package is unsupported.*namespace_helper",
    ):
        run_backtest(inputs)

    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


def test_symlinked_workspace_root_fails_strict_attested_preflight(tmp_path: Path) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    callback_marker = tmp_path / "callback-marker"
    _write_callback_marker_strategy(inputs, callback_marker)
    workspace_alias = tmp_path / "workspace-alias"
    workspace_alias.symlink_to(inputs.workspace_path, target_is_directory=True)
    aliased_inputs = replace(inputs, workspace_path=workspace_alias)

    with pytest.raises(
        BacktestRunError,
        match=r"workspace_path must be a canonical non-symlink directory.*workspace-alias",
    ):
        run_backtest(aliased_inputs)

    assert not callback_marker.exists()
    assert not aliased_inputs.output_root.exists()


def test_physical_workspace_beneath_symlinked_parent_remains_supported(tmp_path: Path) -> None:
    from ohlryn.backtest import run_backtest

    inputs = _inputs(tmp_path)
    parent_alias = tmp_path.parent / f"{tmp_path.name}-parent-alias"
    parent_alias.symlink_to(tmp_path, target_is_directory=True)
    aliased_inputs = replace(
        inputs,
        workspace_path=parent_alias / "workspace",
        output_root=tmp_path / "aliased-parent-output",
    )
    try:
        result = run_backtest(aliased_inputs)
    finally:
        parent_alias.unlink()

    assert result.report["trade_count"] == 1


def test_symlinked_local_helper_fails_strict_attested_preflight(tmp_path: Path) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    callback_marker = tmp_path / "callback-marker"
    helper_source = tmp_path / "outside" / "symlinked_helper.py"
    helper_source.parent.mkdir()
    helper_source.write_text("EXIT_AT = 2\n", encoding="utf-8")
    local_helper = inputs.workspace_path / "strategies" / "symlinked_helper.py"
    local_helper.symlink_to(helper_source)
    _write_importing_callback_marker_strategy(
        inputs,
        callback_marker,
        "from symlinked_helper import EXIT_AT",
    )

    with pytest.raises(
        BacktestRunError,
        match=r"symlinked strategy source is unsupported.*symlinked_helper\.py",
    ):
        run_backtest(inputs)

    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


@pytest.mark.parametrize(
    ("shape", "error"),
    [
        ("top-level-bytecode", "unsupported local strategy import candidate"),
        ("namespace", "namespace package is unsupported"),
        ("workspace-symlink", "workspace_path must be a canonical non-symlink directory"),
        ("helper-symlink", "symlinked strategy source is unsupported"),
    ],
)
def test_real_cli_rejects_strict_attested_source_shapes(
    tmp_path: Path,
    shape: str,
    error: str,
) -> None:
    inputs = _inputs(tmp_path)
    callback_marker = tmp_path / "callback-marker"
    strategies = inputs.workspace_path / "strategies"
    if shape == "top-level-bytecode":
        helper_source = strategies / "strict_cli_helper.py"
        helper_bytecode = strategies / "strict_cli_helper.pyc"
        helper_source.write_text("EXIT_AT = 2\n", encoding="utf-8")
        py_compile.compile(str(helper_source), cfile=str(helper_bytecode), doraise=True)
        helper_source.unlink()
        _write_importing_callback_marker_strategy(
            inputs,
            callback_marker,
            "from strict_cli_helper import EXIT_AT",
        )
    elif shape == "namespace":
        helper = strategies / "strict_cli_helper"
        helper.mkdir()
        (helper / "signals.py").write_text("EXIT_AT = 2\n", encoding="utf-8")
        _write_importing_callback_marker_strategy(
            inputs,
            callback_marker,
            "from strict_cli_helper.signals import EXIT_AT",
        )
    elif shape == "workspace-symlink":
        _write_callback_marker_strategy(inputs, callback_marker)
        workspace_alias = tmp_path / "workspace-alias"
        workspace_alias.symlink_to(inputs.workspace_path, target_is_directory=True)
        inputs = replace(inputs, workspace_path=workspace_alias)
    else:
        outside_helper = tmp_path / "outside" / "strict_cli_helper.py"
        outside_helper.parent.mkdir()
        outside_helper.write_text("EXIT_AT = 2\n", encoding="utf-8")
        (strategies / "strict_cli_helper.py").symlink_to(outside_helper)
        _write_importing_callback_marker_strategy(
            inputs,
            callback_marker,
            "from strict_cli_helper import EXIT_AT",
        )

    result = subprocess.run(
        [sys.executable, "-m", "ohlryn.cli", *_cli_arguments(inputs)],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert error in result.stderr
    assert "Traceback" not in result.stderr
    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


def test_real_cli_rejects_local_sourceless_bytecode(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    callback_marker = tmp_path / "callback-marker.txt"
    package_name = "sourceless_exit_helper"
    package_root = inputs.workspace_path / "strategies" / package_name
    package_root.mkdir()
    bytecode_source = tmp_path / "bytecode-source.py"
    bytecode_source.write_text("EXIT_AT = 2\n", encoding="utf-8")
    py_compile.compile(
        str(bytecode_source),
        cfile=str(package_root / "__init__.pyc"),
        doraise=True,
    )
    _write_importing_callback_marker_strategy(
        inputs,
        callback_marker,
        f"from {package_name} import EXIT_AT",
    )

    result = subprocess.run(
        [sys.executable, "-m", "ohlryn.cli", *_cli_arguments(inputs)],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "unsupported local strategy import candidate" in result.stderr
    assert "__init__.pyc" in result.stderr
    assert "Traceback" not in result.stderr
    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


def test_strategy_provenance_symlink_cycle_fails_closed(tmp_path: Path) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    strategies = inputs.workspace_path / "strategies"
    (strategies / "cycle").symlink_to(strategies, target_is_directory=True)

    with pytest.raises(BacktestRunError, match="symlinked strategy source is unsupported"):
        run_backtest(inputs)
    assert not inputs.output_root.exists()


def test_strategy_provenance_broken_symlink_fails_closed(tmp_path: Path) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    strategies = inputs.workspace_path / "strategies"
    (strategies / "broken-helper.py").symlink_to(tmp_path / "missing-helper.py")

    with pytest.raises(
        BacktestRunError,
        match=r"symlinked strategy source is unsupported.*broken-helper\.py",
    ):
        run_backtest(inputs)
    assert not inputs.output_root.exists()


def test_strategy_provenance_dangling_directory_symlink_fails_before_callbacks(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    callback_marker = tmp_path / "callback-marker.txt"
    _write_callback_marker_strategy(inputs, callback_marker)
    strategies = inputs.workspace_path / "strategies"
    (strategies / "missing-package").symlink_to(
        tmp_path / "missing-package", target_is_directory=True
    )

    with pytest.raises(
        BacktestRunError,
        match=r"symlinked strategy source is unsupported.*missing-package",
    ):
        run_backtest(inputs)

    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


def test_real_cli_rejects_dangling_directory_symlink_before_callbacks(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path)
    callback_marker = tmp_path / "callback-marker.txt"
    _write_callback_marker_strategy(inputs, callback_marker)
    strategies = inputs.workspace_path / "strategies"
    (strategies / "missing-package").symlink_to(
        tmp_path / "missing-package", target_is_directory=True
    )

    result = subprocess.run(
        [sys.executable, "-m", "ohlryn.cli", *_cli_arguments(inputs)],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "symlinked strategy source is unsupported" in result.stderr
    assert "missing-package" in result.stderr
    assert "Traceback" not in result.stderr
    assert not callback_marker.exists()
    assert not inputs.output_root.exists()


@pytest.mark.parametrize("failure", ["traversal", "read"])
def test_strategy_provenance_io_errors_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    source_dir = inputs.workspace_path / "strategies" / "helper"
    source_dir.mkdir()
    source = source_dir / "__init__.py"
    source.write_text("EXIT_AT = 3\n", encoding="utf-8")
    if failure == "traversal":
        original = Path.iterdir

        def fail_iterdir(path: Path):
            if path == source_dir:
                raise OSError("deliberate traversal failure")
            return original(path)

        monkeypatch.setattr(Path, "iterdir", fail_iterdir)
        error = "cannot traverse strategy provenance source"
    else:
        original_read = Path.read_bytes

        def fail_read(path: Path):
            if path == source:
                raise OSError("deliberate read failure")
            return original_read(path)

        monkeypatch.setattr(Path, "read_bytes", fail_read)
        error = "cannot read strategy provenance source"

    with pytest.raises(BacktestRunError, match=error):
        run_backtest(inputs)
    assert not inputs.output_root.exists()


def test_cli_runs_external_workspace_config_data_and_output(tmp_path: Path, capsys) -> None:
    from ohlryn.cli import main

    inputs = _inputs(tmp_path)
    assert main(_cli_arguments(inputs)) == 0
    assert capsys.readouterr().out.splitlines() == [
        "run_id: toy-run",
        "status: completed",
        "trades: 1",
        "final_cash: 1026.7749999999999",
        f"artifact: {inputs.output_root / 'toy-run'}",
    ]


def _write_tabular_candles(inputs, root: Path, storage_format: str) -> Path:
    """Rewrite the JSON fixture candles as one tabular file and declare it."""

    from ohlryn.data import LocalJsonCandleSource, to_strategy_frame

    frame = LocalJsonCandleSource(inputs.data_path).load_candles()
    table = to_strategy_frame(frame).reset_index(drop=True)
    data_path = root / f"candles.{storage_format}"
    getattr(table, f"to_{storage_format}")(data_path)
    config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
    config["data"] = {"format": f"ohlryn-candle-frame-{storage_format}-v1"}
    inputs.config_path.write_text(json.dumps(config), encoding="utf-8")
    return data_path


@pytest.mark.parametrize("storage_format", ["feather", "parquet"])
def test_tabular_storage_formats_run_identically_to_the_json_document(
    tmp_path: Path, storage_format: str
) -> None:
    from ohlryn.backtest import run_backtest

    baseline = run_backtest(_inputs(tmp_path / "json"))
    root = tmp_path / storage_format
    inputs = _inputs(root)
    data_path = _write_tabular_candles(inputs, root, storage_format)

    result = run_backtest(replace(inputs, data_path=data_path))

    assert result.artifact.manifest.data_fingerprints == (
        baseline.artifact.manifest.data_fingerprints
    )
    assert result.report == baseline.report
    baseline_files = baseline.artifact.serialized_files()
    for name, payload in result.artifact.serialized_files().items():
        if name == "manifest.json":
            continue
        assert payload == baseline_files[name], name


def test_a_tabular_declaration_rejects_the_json_document_it_cannot_read(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _inputs(tmp_path)
    config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
    config["data"] = {"format": "ohlryn-candle-frame-parquet-v1"}
    inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(BacktestRunError, match="invalid local candle data"):
        run_backtest(inputs)


def test_committed_public_toy_fixture_matches_expected_artifact(tmp_path: Path) -> None:
    from ohlryn.backtest import BacktestRunInputs, run_backtest

    root = Path(__file__).parents[1] / "examples" / "event-driven-toy"
    result = run_backtest(
        BacktestRunInputs(
            config_path=root / "config.jsonc",
            workspace_path=root / "workspace",
            strategy_class_name="PublicToyStrategy",
            data_path=root / "candles.json",
            output_root=tmp_path / "output",
            run_id="public-toy-run",
            created_at=datetime(2026, 1, 2, tzinfo=UTC),
            build_version="docs-example",
            seed=7,
        )
    )

    for name, payload in result.artifact.serialized_files().items():
        assert payload == (root / "expected" / name).read_bytes()
