"""Fresh no-index wheel receipt for the shipped backtest command.

An installed wheel run from an unrelated working directory is the only way to
see what a user sees: that the command resolves its own package, reads a config
by path, and publishes an artifact without the repository being anywhere near.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import venv
import zipfile
from pathlib import Path

import pandas as pd
import pytest


# Building the wheel fetches the build backend from the public index.
@pytest.mark.network
@pytest.mark.integration
def test_wheel_declares_dataframe_dependency_and_external_cwd_preserves_identity(
    tmp_path: Path,
) -> None:
    repository = Path(__file__).parents[1]
    wheel_dir = tmp_path / "wheel"
    subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(wheel_dir), str(repository)],
        check=True,
        capture_output=True,
        text=True,
    )
    wheel = next(wheel_dir.glob("ohlryn-*.whl"))
    with zipfile.ZipFile(wheel) as archive:
        metadata_name = next(name for name in archive.namelist() if name.endswith("METADATA"))
        metadata = archive.read(metadata_name).decode("utf-8")
    assert "Requires-Dist: pandas!=3.0.4,<4,>=3" in metadata
    assert "Requires-Dist: pyarrow<22,>=21" in metadata
    assert pd.__version__.startswith("3.")

    environment_root = tmp_path / "venv"
    venv.EnvBuilder(with_pip=True).create(environment_root)
    executable = environment_root / "bin" / "python"
    cli = environment_root / "bin" / "ohlryn"
    subprocess.run(
        [
            str(executable),
            "-m",
            "pip",
            "install",
            "--no-index",
            "--no-deps",
            str(wheel),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    site_packages = subprocess.run(
        [str(executable), "-c", "import site; print(site.getsitepackages()[0])"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    runtime_dependencies = Path(pd.__file__).resolve().parents[1]
    (Path(site_packages) / "pandas-runtime.pth").write_text(
        f"{runtime_dependencies}\n",
        encoding="utf-8",
    )

    fixture = tmp_path / "external-inputs"
    shutil.copytree(repository / "examples" / "engine-backtest", fixture)
    external_cwd = tmp_path / "unrelated-cwd"
    external_cwd.mkdir()
    output = tmp_path / "artifact-output"
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    environment["PYTHONNOUSERSITE"] = "1"
    probe = subprocess.run(
        [
            str(cli),
            "backtest",
            "--config",
            str(fixture / "config.jsonc"),
            "--output",
            str(output),
            "--data",
            str(fixture / "data"),
            "--run-id",
            "example-run",
            "--created-at",
            "2026-01-02T00:00:00Z",
        ],
        cwd=external_cwd,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    assert probe.returncode == 0, probe.stderr
    for expected in (fixture / "expected").rglob("*"):
        if expected.is_file():
            relative_path = expected.relative_to(fixture / "expected")
            assert (output / "example-run" / relative_path).read_bytes() == expected.read_bytes()

    identity = subprocess.run(
        [
            str(executable),
            "-c",
            (
                "import sys, pandas; "
                "assert pandas.__version__.startswith('3.'); "
                "import ohlryn; "
                "assert ohlryn.__file__.startswith(sys.prefix); "
                "from ohlryn.strategy import IStrategy, StrategyLoader, WorkspaceStrategySource; "
                "catalog=StrategyLoader(IStrategy).load(WorkspaceStrategySource(sys.argv[1])); "
                "selected=catalog.select('ExampleStrategy'); "
                "assert selected.__mro__[1] is IStrategy"
            ),
            str(fixture / "workspace"),
        ],
        cwd=external_cwd,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    assert identity.returncode == 0, identity.stderr
