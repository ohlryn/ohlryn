"""The installed CLI can create a reproducible deployment starter."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from ohlryn.application.live.deploy import load_deploy_manifest
from ohlryn.application.root import resolve_ohlryn_root
from ohlryn.cli import main
from ohlryn.project import find_project


def test_init_creates_committed_demo_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Ohlryn Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Ohlryn Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.invalid")
    project = tmp_path / "sample"
    monkeypatch.chdir(tmp_path)

    assert main(["init", "sample"]) == 0

    assert (project / "strategies/crossover.py").is_file()
    assert (project / "configs/crossover-spot.json").is_file()
    assert (project / "configs/crossover-oi.json").is_file()
    assert 'strategies = "strategies"' in (project / "ohlryn.toml").read_text()
    assert f'root = "{project.resolve()}"' in (project / "ohlryn.toml").read_text()
    assert "data = " not in (project / "ohlryn.toml").read_text()
    assert '"workspace"' not in (project / "configs/crossover-spot.json").read_text()
    assert (project / "data/binance/futures/DEMOPERP_USDT_USDT-1d-futures.feather").is_file()
    assert (project / "env/demo.env").is_file()
    assert (project / "env/demo.env.example").is_file()
    assert (project / "deploy.toml").is_file()
    assert "schema_version" not in (project / "deploy.toml").read_text(encoding="utf-8")
    assert "schema_version" not in (project / "ohlryn.toml").read_text(encoding="utf-8")
    assert load_deploy_manifest(project / "deploy.toml").bot("demo").server == "local"
    assert find_project(project) is not None
    local_root = resolve_ohlryn_root("local", anchor=project, environment={})
    assert local_root.path == project
    assert local_root.data == project / "data"
    assert not (project / "pyproject.toml").exists()
    assert not (project / "uv.lock").exists()
    tracked = subprocess.check_output(
        ["git", "-C", str(project), "ls-files"], text=True
    ).splitlines()
    assert "ohlryn.toml" in tracked
    assert "deploy.toml" in tracked
    assert "env/demo.env.example" in tracked
    assert "env/demo.env" not in tracked
    assert "data/binance/futures/DEMOPERP_USDT_USDT-1d-futures.feather" in tracked
    assert not subprocess.check_output(
        ["git", "-C", str(project), "status", "--porcelain"], text=True
    ).strip()


def test_init_refuses_existing_directory(tmp_path: Path, capsys) -> None:
    project = tmp_path / "sample"
    project.mkdir()
    (project / "keep.txt").write_text("preserve me")

    assert main(["init", str(project)]) == 1

    assert (project / "keep.txt").read_text() == "preserve me"
    assert "already exists" in capsys.readouterr().err


def test_init_refuses_existing_symlink(tmp_path: Path, capsys) -> None:
    project = tmp_path / "sample"
    project.symlink_to(tmp_path / "missing")

    assert main(["init", str(project)]) == 1

    assert project.is_symlink()
    assert "already exists" in capsys.readouterr().err
