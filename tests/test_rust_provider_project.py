"""A project `ohlryn init` creates installs, rebuilds and guards its Rust provider.

crates/strategies holds the provider package, built by ``ohlryn.provider_backend``
as a uv workspace member, so ``uv sync --locked`` compiles the Rust strategies
into the installed ``rust`` provider and ``uv run`` recompiles them after an
edit -- whether the project root is a package of its own or not. A provider
whose strategy sources changed without a rebuild refuses to load.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pandas as pd
import pytest

from ohlryn.cli import main

pytestmark = pytest.mark.integration


def _environment() -> dict[str, str]:
    # The project's own environment, not this suite's; and no Git state of ours.
    leaked = ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "PYTHONPATH", "GIT_DIR", "GIT_WORK_TREE")
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in leaked and not key.startswith("OHLRYN_")
    }
    for role in ("AUTHOR", "COMMITTER"):
        environment[f"GIT_{role}_NAME"] = "Ohlryn Test"
        environment[f"GIT_{role}_EMAIL"] = "test@example.invalid"
    return environment


def _run(project: Path, *command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command, cwd=project, env=_environment(), capture_output=True, text=True, check=False
    )


def _backtest(project: Path, runner: list[str], engine: str, output: str) -> pd.DataFrame:
    result = _run(
        project,
        *runner,
        "backtest",
        "--engine",
        engine,
        "--config",
        "configs/crossover-spot.json",
        "--output",
        output,
        "--no-report",
    )
    assert result.returncode == 0, result.stderr
    (run,) = [path for path in (project / output).iterdir() if path.is_dir()]
    return pd.read_parquet(run / "data" / "trades.parquet")


def _make_root_a_package(project: Path) -> None:
    """Turn the root into a hatchling package of its own, as a research repository is."""

    pyproject = project / "pyproject.toml"
    text = pyproject.read_text().replace("[tool.uv]\npackage = false\n\n", "")
    text += (
        '\n[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '\n[tool.hatch.build.targets.wheel]\npackages = ["research"]\n'
    )
    pyproject.write_text(text)
    (project / "research").mkdir()
    (project / "research" / "__init__.py").write_text('"""The repository\'s own package."""\n')


@pytest.mark.parametrize("root", ["virtual", "package"])
def test_the_initialized_project_installs_rebuilds_and_guards_its_provider(
    tmp_path, monkeypatch, root
):
    uv = shutil.which("uv")
    assert uv is not None, "the provider project is installed with uv"
    for key, value in _environment().items():
        monkeypatch.setenv(key, value)
    project = tmp_path / "strategies-project"
    assert main(["init", str(project)]) == 0
    if root == "package":
        _make_root_a_package(project)

    assert _run(project, uv, "lock").returncode == 0
    synced = _run(project, uv, "sync", "--locked")
    assert synced.returncode == 0, synced.stderr
    assert 'name = "strategies-project-strategies"' in (project / "uv.lock").read_text()
    tracked = _run(project, "git", "ls-files").stdout.split()
    assert "Cargo.lock" in tracked

    uv_run = [uv, "run", "ohlryn"]
    # Installed by the sync: nothing changed, so nothing is rebuilt before the run.
    unchanged = _run(project, uv, "run", "--locked", "python", "-c", "pass")
    assert "Building" not in unchanged.stderr, unchanged.stderr
    rust = _backtest(project, uv_run, "rust", "runs-rust")
    python = _backtest(project, uv_run, "python", "runs-python")
    assert len(rust) > 0
    columns = ["entry_time", "exit_time", "quantity", "net_pnl"]
    pd.testing.assert_frame_equal(rust[columns], python[columns], rtol=1e-9)

    lib = project / "crates" / "strategies" / "src" / "lib.rs"
    source = lib.read_text()
    assert source.count("Some(self.params().stake_amount)") == 1
    lib.write_text(
        source.replace("Some(self.params().stake_amount)", "Some(self.params().stake_amount / 2.0)")
    )

    # Run without uv: nothing rebuilds the provider, so it must refuse the old code.
    stale = _run(
        project,
        str(project / ".venv" / "bin" / "ohlryn"),
        "backtest",
        "--engine",
        "rust",
        "--config",
        "configs/crossover-spot.json",
        "--output",
        "runs-stale",
        "--no-report",
    )
    assert stale.returncode == 2
    assert "changed after this provider was built" in stale.stderr

    # uv sees the changed cache key, rebuilds the project and runs the new strategy.
    rebuilt = _backtest(project, uv_run, "rust", "runs-rebuilt")
    assert rebuilt["quantity"].tolist() == pytest.approx((rust["quantity"] / 2).tolist())
