"""CLI startup should not load the backtest's numeric stack for every command."""

import subprocess
import sys
from pathlib import Path


def test_importing_cli_does_not_load_numeric_backtest_dependencies() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import ohlryn.cli; "
            "assert 'pandas' not in sys.modules; "
            "assert 'numpy' not in sys.modules; "
            "assert 'pyarrow' not in sys.modules",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_public_backtest_contracts_remain_importable() -> None:
    import ohlryn.backtest as backtest

    assert set(backtest.__all__) <= set(dir(backtest))
    for name in backtest.__all__:
        assert getattr(backtest, name) is not None, name


def test_other_public_package_contracts_remain_importable() -> None:
    import ohlryn.acquisition as acquisition
    import ohlryn.application as application
    import ohlryn.application.live as live

    for package in (acquisition, application, live):
        assert set(package.__all__) <= set(dir(package))
        for name in package.__all__:
            assert getattr(package, name) is not None, f"{package.__name__}.{name}"


def test_existing_candidate_inputs_do_not_load_numeric_backtest_dependencies() -> None:
    root = Path(__file__).parents[1] / "examples" / "guide-walkthrough"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from pathlib import Path; "
            "from ohlryn.application.live.candidate_data import prepare_candidate_data; "
            "prepare_candidate_data(Path(sys.argv[1]), data_dir=Path(sys.argv[2]), acquire=False); "
            "assert 'pandas' not in sys.modules; "
            "assert 'numpy' not in sys.modules; "
            "assert 'pyarrow' not in sys.modules",
            str(root / "config.jsonc"),
            str(root / "data"),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_candidate_data_cli_does_not_load_numeric_backtest_dependencies() -> None:
    root = Path(__file__).parents[1] / "examples" / "guide-walkthrough"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from ohlryn.cli import main; "
            "assert main(['candidate-data', '--config', sys.argv[1], "
            "'--data', sys.argv[2], '--no-download']) == 0; "
            "assert 'pandas' not in sys.modules; "
            "assert 'numpy' not in sys.modules; "
            "assert 'pyarrow' not in sys.modules",
            str(root / "config.jsonc"),
            str(root / "data"),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
