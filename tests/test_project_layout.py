"""A strategy project owns authored paths while Ohlryn owns generated state."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from ohlryn.application.live.deploy import load_deploy_manifest
from ohlryn.application.root import resolve_ohlryn_root
from ohlryn.cli import main
from ohlryn.config import load_backtest_spec_file
from ohlryn.project import find_project


def _project(tmp_path: Path, *, data: str = "data") -> Path:
    project = tmp_path / "project"
    (project / "configs").mkdir(parents=True)
    (project / "strategies").mkdir()
    (project / "ohlryn.toml").write_text(f'[paths]\nstrategies = "strategies"\ndata = "{data}"\n')
    source = (
        Path(__file__).parents[1] / "ohlryn/templates/deploy_starter/configs/crossover-spot.json"
    )
    shutil.copyfile(source, project / "configs/crossover.json")
    return project


def test_project_settings_load_without_schema_version(tmp_path: Path) -> None:
    project = _project(tmp_path)
    settings = project / "ohlryn.toml"
    assert "schema_version" not in settings.read_text(encoding="utf-8")

    resolved = find_project(project)

    assert resolved is not None
    assert resolved.strategies == project / "strategies"


@pytest.mark.parametrize("old_value", ["2", "false", '"obsolete"', "[1, 2]"])
def test_project_settings_ignore_legacy_schema_version_value(
    tmp_path: Path, old_value: str
) -> None:
    project = _project(tmp_path)
    settings = project / "ohlryn.toml"
    settings.write_text(
        f"schema_version = {old_value}\n" + settings.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    assert find_project(project) is not None


def test_project_settings_still_reject_unknown_top_level_fields(tmp_path: Path) -> None:
    project = _project(tmp_path)
    settings = project / "ohlryn.toml"
    settings.write_text('unexpected = true\n[paths]\nstrategies = "strategies"\n')

    with pytest.raises(ValueError, match="unknown top-level field"):
        find_project(project)


def test_project_strategy_directory_and_data_are_resolved_from_config_path(tmp_path: Path) -> None:
    project = _project(tmp_path)

    spec = load_backtest_spec_file(project / "configs/crossover.json")
    root = resolve_ohlryn_root("local", anchor=project / "configs/crossover.json", environment={})

    assert spec.workspace["path"] == "../strategies"
    assert spec.workspace["layout"] == "direct"
    assert root.path == project / ".ohlryn"
    assert root.data == project / "data"


def test_project_data_can_name_an_absolute_shared_directory(tmp_path: Path) -> None:
    shared = tmp_path / "shared-data"
    project = _project(tmp_path, data=str(shared))

    root = resolve_ohlryn_root("local", anchor=project / "configs/crossover.json", environment={})

    assert root.data == shared


def test_explicit_workspace_in_strategy_config_wins(tmp_path: Path) -> None:
    project = _project(tmp_path)
    config = project / "configs/crossover.json"
    (project / "other").mkdir()
    document = json.loads(config.read_text())
    document["workspace"] = {"source": "external", "path": "../other"}
    config.write_text(json.dumps(document))

    spec = load_backtest_spec_file(config)

    assert spec.workspace["path"] == "../other"
    assert spec.workspace["layout"] == "direct"


def test_backtest_loads_strategy_from_document_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    config = project / "configs/crossover.json"
    alternate = project / "other"
    alternate.mkdir()
    template = Path(__file__).parents[1] / "ohlryn/templates/deploy_starter"
    shutil.copyfile(template / "strategies/crossover.py", alternate / "crossover.py")
    shutil.copytree(template / "data", project / "data")
    document = json.loads(config.read_text())
    document["workspace"] = {"source": "external", "path": "../other"}
    config.write_text(json.dumps(document))
    monkeypatch.chdir(tmp_path)

    assert (
        main(
            [
                "backtest",
                "--config",
                str(config),
                "--output",
                str(tmp_path / "runs"),
                "--no-report",
            ]
        )
        == 0
    )


def test_strategy_directory_cannot_escape_project(tmp_path: Path) -> None:
    project = _project(tmp_path)
    (project / "ohlryn.toml").write_text('[paths]\nstrategies = "../outside"\ndata = "data"\n')

    with pytest.raises(ValueError, match="strategies.*inside the project"):
        load_backtest_spec_file(project / "configs/crossover.json")


def test_backtest_uses_project_strategy_and_data_paths_from_outside_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    template = Path(__file__).parents[1] / "ohlryn/templates/deploy_starter"
    shutil.copyfile(template / "strategies/crossover.py", project / "strategies/crossover.py")
    shutil.copytree(template / "data", project / "data")
    monkeypatch.chdir(tmp_path)

    assert (
        main(
            [
                "backtest",
                "--config",
                str(project / "configs/crossover.json"),
                "--output",
                str(tmp_path / "runs"),
                "--no-report",
            ]
        )
        == 0
    )


def test_deploy_manifest_uses_project_local_candidate_store_from_outside_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    (project / "env").mkdir()
    environment = project / "env/demo.env"
    environment.write_text(
        "EXCHANGE=binance\nBINANCE_API_KEY=demo\nBINANCE_SECRET_KEY=demo\nWEB_USERNAME=demo\nWEB_PASSWORD=demo\n"
    )
    environment.chmod(0o600)
    (project / "deploy.toml").write_text(
        'repository = "."\n'
        '[monitor]\nhost = "127.0.0.1"\nallow_origin = "http://127.0.0.1:5173"\n'
        '[bots.demo]\nserver = "local"\nstrategies = ["configs/crossover.json"]\n'
        'environment_file = "env/demo.env"\nmonitor_port = 8114\nnotifications = "none"\n'
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OHLRYN_ROOT", raising=False)

    manifest = load_deploy_manifest(project / "deploy.toml")

    assert manifest.bot("demo").candidate_root == project / ".ohlryn/candidates"
