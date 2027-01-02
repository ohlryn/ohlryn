"""A strategy project owns authored paths while Ohlryn owns generated state."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from ohlryn.application.live.bot_document import assemble_bot_document, publish_bot_document
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.deploy import load_deploy_manifest
from ohlryn.application.root import resolve_ohlryn_root
from ohlryn.backtest import ArtifactReader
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
    assert root.bot_state("demo") == project / ".ohlryn/demo"


def test_project_data_can_name_an_absolute_shared_directory(tmp_path: Path) -> None:
    shared = tmp_path / "shared-data"
    project = _project(tmp_path, data=str(shared))

    root = resolve_ohlryn_root("local", anchor=project / "configs/crossover.json", environment={})

    assert root.data == shared


def test_project_without_data_or_storage_root_keeps_project_data_default(tmp_path: Path) -> None:
    project = _project(tmp_path)
    (project / "ohlryn.toml").write_text('[paths]\nstrategies = "strategies"\n')

    root = resolve_ohlryn_root("local", anchor=project / "configs/crossover.json", environment={})

    assert root.path == project / ".ohlryn"
    assert root.data == project / "data"


def test_project_storage_root_keeps_data_and_backtest_results_outside_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    storage = tmp_path / "persistent-store"
    (project / "ohlryn.toml").write_text(
        f'[paths]\nstrategies = "strategies"\nroot = "{storage}"\n'
    )
    template = Path(__file__).parents[1] / "ohlryn/templates/deploy_starter"
    shutil.copyfile(template / "strategies/crossover.py", project / "strategies/crossover.py")
    shutil.copytree(template / "data", storage / "data")
    monkeypatch.delenv("OHLRYN_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)

    assert (
        main(
            [
                "backtest",
                "--config",
                str(project / "configs/crossover.json"),
                "--run-id",
                "project-root",
                "--no-report",
            ]
        )
        == 0
    )
    assert (storage / "runs/project-root/manifest.json").is_file()
    assert not (project / "runs").exists()


def test_doctor_uses_config_projects_storage_root_outside_project_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _project(tmp_path)
    storage = tmp_path / "persistent-store"
    (project / "ohlryn.toml").write_text(
        f'[paths]\nstrategies = "strategies"\nroot = "{storage}"\n'
    )
    template = Path(__file__).parents[1] / "ohlryn/templates/deploy_starter"
    shutil.copyfile(template / "strategies/crossover.py", project / "strategies/crossover.py")
    shutil.copytree(template / "data", storage / "data")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.delenv("OHLRYN_ROOT", raising=False)

    assert main(["doctor", "--config", str(project / "configs/crossover.json")]) == 0
    assert str(storage / "data") in capsys.readouterr().out


def test_backtest_output_flag_overrides_project_storage_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    storage = tmp_path / "persistent-store"
    (project / "ohlryn.toml").write_text(
        f'[paths]\nstrategies = "strategies"\nroot = "{storage}"\n'
    )
    template = Path(__file__).parents[1] / "ohlryn/templates/deploy_starter"
    shutil.copyfile(template / "strategies/crossover.py", project / "strategies/crossover.py")
    shutil.copytree(template / "data", storage / "data")
    explicit_output = tmp_path / "selected-runs"
    monkeypatch.setenv("OHLRYN_ROOT", "invalid-relative-root")

    assert (
        main(
            [
                "backtest",
                "--config",
                str(project / "configs/crossover.json"),
                "--data",
                str(storage / "data"),
                "--output",
                str(explicit_output),
                "--run-id",
                "explicit-output",
                "--no-report",
            ]
        )
        == 0
    )
    assert (explicit_output / "explicit-output/manifest.json").is_file()
    assert not (storage / "runs").exists()


def test_environment_root_overrides_project_storage_root_for_derived_paths(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    storage = tmp_path / "project-store"
    environment_store = tmp_path / "environment-store"
    (project / "ohlryn.toml").write_text(
        f'[paths]\nstrategies = "strategies"\nroot = "{storage}"\n'
    )

    root = resolve_ohlryn_root(
        "local",
        anchor=project / "configs/crossover.json",
        environment={"OHLRYN_ROOT": str(environment_store)},
    )

    assert root.path == environment_store
    assert root.data == environment_store / "data"
    assert root.runtime == environment_store / ".ohlryn/runtime"
    assert root.reference == environment_store / ".ohlryn/reference"
    assert root.bot_state("demo-bot") == environment_store / ".ohlryn/bots/demo-bot"
    assert root.candidates == environment_store / ".ohlryn/candidates"
    assert root.deploy_records == environment_store / ".ohlryn/deploy-records"


def test_explicit_project_data_path_still_overrides_storage_root(tmp_path: Path) -> None:
    project = _project(tmp_path, data="market-data")
    storage = tmp_path / "persistent-store"
    settings = project / "ohlryn.toml"
    settings.write_text(settings.read_text() + f'root = "{storage}"\n')

    root = resolve_ohlryn_root("local", anchor=project / "configs/crossover.json", environment={})

    assert root.path == storage
    assert root.data == project / "market-data"


@pytest.mark.parametrize("value", ['"relative"', '"/"', '"/.."', '""', "123", "false"])
def test_project_storage_root_requires_an_absolute_non_root_path(
    tmp_path: Path, value: str
) -> None:
    project = _project(tmp_path)
    (project / "ohlryn.toml").write_text(f"[paths]\nroot = {value}\n")

    with pytest.raises(ValueError, match="paths.root.*absolute path"):
        find_project(project)


def test_backtest_reports_invalid_project_root_as_a_cli_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _project(tmp_path)
    (project / "ohlryn.toml").write_text("[paths]\nroot = false\n")

    assert main(["backtest", "--config", str(project / "configs/crossover.json")]) == 2
    assert "backtest error: ohlryn.toml paths.root" in capsys.readouterr().err


def test_project_without_storage_root_keeps_cwd_backtest_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    template = Path(__file__).parents[1] / "ohlryn/templates/deploy_starter"
    shutil.copyfile(template / "strategies/crossover.py", project / "strategies/crossover.py")
    shutil.copytree(template / "data", project / "data")
    other_cwd = tmp_path / "other-cwd"
    other_cwd.mkdir()
    monkeypatch.delenv("OHLRYN_ROOT", raising=False)
    monkeypatch.chdir(other_cwd)

    assert (
        main(
            [
                "backtest",
                "--config",
                str(project / "configs/crossover.json"),
                "--run-id",
                "legacy-output",
                "--no-report",
            ]
        )
        == 0
    )
    assert (other_cwd / "runs/legacy-output/manifest.json").is_file()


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


@pytest.mark.parametrize("environment_override", [False, True])
@pytest.mark.parametrize("explicit_data", [False, True])
def test_project_root_nests_local_bot_document_runtime_and_candidate_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    environment_override: bool,
    explicit_data: bool,
) -> None:
    project = _project(tmp_path)
    storage = tmp_path / "persistent-store"
    shared_data = tmp_path / "shared-data"
    data_line = f'data = "{shared_data}"\n' if explicit_data else ""
    (project / "ohlryn.toml").write_text(
        f'[paths]\nstrategies = "strategies"\nroot = "{storage}"\n{data_line}'
    )
    template = Path(__file__).parents[1] / "ohlryn/templates/deploy_starter"
    shutil.copyfile(template / "strategies/crossover.py", project / "strategies/crossover.py")
    (project / "env").mkdir()
    environment = project / "env/demo.env"
    environment.write_text(
        "EXCHANGE=binance\nBINANCE_API_KEY=demo\nBINANCE_SECRET_KEY=demo\n"
        "WEB_USERNAME=demo\nWEB_PASSWORD=demo\n"
    )
    environment.chmod(0o600)
    (project / "deploy.toml").write_text(
        'repository = "."\n'
        '[monitor]\nhost = "127.0.0.1"\nallow_origin = "http://127.0.0.1:5173"\n'
        '[bots.demo_bot]\nserver = "local"\nstrategies = ["configs/crossover.json"]\n'
        'environment_file = "env/demo.env"\nmonitor_port = 8114\nnotifications = "none"\n'
    )
    effective_storage = tmp_path / "environment-store" if environment_override else storage
    expected_data = shared_data if explicit_data else effective_storage / "data"
    if environment_override:
        monkeypatch.setenv("OHLRYN_ROOT", str(effective_storage))
    else:
        monkeypatch.delenv("OHLRYN_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)

    bot = load_deploy_manifest(project / "deploy.toml").bot("demo_bot")
    document = assemble_bot_document(bot, server=None)
    state = effective_storage / ".ohlryn"

    assert bot.config == state / "bots/demo-bot/demo-bot.json"
    assert document["runtime"]["directory"] == str(state / "bots/demo-bot")
    assert bot.candidate_root == state / "candidates"
    publish_bot_document(bot.config, document)
    loaded = load_live_run_config(bot.config)
    assert loaded.runtime.directory == state / "bots/demo-bot"
    assert loaded.candle_store is not None
    if not explicit_data:
        assert loaded.candle_store.directory == expected_data
    generated_root = resolve_ohlryn_root("local", anchor=bot.config, environment={})
    assert generated_root.path == effective_storage
    assert generated_root.data == effective_storage / "data"
    assert generated_root.reference == state / "reference"
    for name, value in (
        ("EXCHANGE", "binance"),
        ("BINANCE_API_KEY", "demo"),
        ("BINANCE_SECRET_KEY", "demo"),
        ("WEB_USERNAME", "demo"),
        ("WEB_PASSWORD", "demo"),
    ):
        monkeypatch.setenv(name, value)
    assert (
        main(["live", "doctor", "--deploy", str(project / "deploy.toml"), "--bot", "demo_bot"]) == 1
    )
    assert "names no verified_run" in capsys.readouterr().out
    loaded = load_live_run_config(bot.config)
    assert loaded.workspace == project / "strategies"
    assert loaded.candle_store is not None
    assert loaded.candle_store.directory == expected_data
    assert main(["live", "doctor", "--config", str(bot.config)]) == 1
    assert "names no verified_run" in capsys.readouterr().out


def test_live_workspace_override_does_not_change_generated_bot_data_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    storage = tmp_path / "storage"
    project_data = tmp_path / "project-data"
    (project / "ohlryn.toml").write_text(
        f'[paths]\nroot = "{storage}"\nstrategies = "strategies"\ndata = "{project_data}"\n'
    )
    other = tmp_path / "other-project"
    other_strategies = other / "strategies"
    other_strategies.mkdir(parents=True)
    other_data = tmp_path / "other-data"
    (other / "ohlryn.toml").write_text(
        f'[paths]\nstrategies = "strategies"\ndata = "{other_data}"\n'
    )
    (project / "env").mkdir()
    environment = project / "env/demo.env"
    environment.write_text("EXCHANGE=binance\n")
    environment.chmod(0o600)
    (project / "deploy.toml").write_text(
        'repository = "."\n'
        '[monitor]\nhost = "127.0.0.1"\nallow_origin = "http://127.0.0.1:5173"\n'
        '[bots.demo]\nserver = "local"\nstrategies = ["configs/crossover.json"]\n'
        'environment_file = "env/demo.env"\nmonitor_port = 8114\nnotifications = "none"\n'
    )
    monkeypatch.delenv("OHLRYN_ROOT", raising=False)

    bot = load_deploy_manifest(project / "deploy.toml").bot("demo")
    document = assemble_bot_document(bot, server=None)
    document["workspace"]["path"] = str(project / "strategies")
    publish_bot_document(bot.config, document)

    loaded = load_live_run_config(bot.config, workspace=other_strategies)

    assert loaded.workspace == other_strategies
    assert loaded.candle_store is not None
    assert loaded.candle_store.directory == project_data


@pytest.mark.parametrize(
    "rust, message",
    [
        ('"../outside"', "rust must name a directory inside the project"),
        ('"."', "rust must name a directory inside the project"),
        ('"/abs/crate"', "rust must be relative to the project"),
    ],
)
def test_rust_crate_folder_stays_inside_the_project(tmp_path: Path, rust: str, message) -> None:
    project = _project(tmp_path)
    (project / "ohlryn.toml").write_text(f"[paths]\nrust = {rust}\n")

    with pytest.raises(ValueError, match=message):
        find_project(project)


def test_rust_crate_folder_defaults_to_crates_strategies(tmp_path: Path) -> None:
    project = _project(tmp_path)

    settings = find_project(project)
    assert settings is not None and not settings.rust_declared
    assert settings.rust == (project / "crates" / "strategies").resolve()


def _manifests(tmp_path: Path, monkeypatch, *, project: bool, operator: bool) -> Path:
    root = _project(tmp_path)
    home = tmp_path / "home"
    (home / ".config" / "ohlryn").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("OHLRYN_DEPLOY", raising=False)
    if project:
        (root / "deploy.toml").write_text('repository = "."\n')
    if operator:
        (home / ".config" / "ohlryn" / "deploy.toml").write_text('repository = "."\n')
    monkeypatch.chdir(root / "configs")
    return root


def test_a_project_deploy_manifest_is_the_default_inside_the_project(
    tmp_path: Path, monkeypatch
) -> None:
    from ohlryn.cli import _default_deploy_path

    root = _manifests(tmp_path, monkeypatch, project=True, operator=False)
    assert _default_deploy_path() == root / "deploy.toml"
    # Outside any project, and in a project without one, the operator's is.
    operator = tmp_path / "home" / ".config" / "ohlryn" / "deploy.toml"
    assert _default_deploy_path(tmp_path) == operator
    (root / "deploy.toml").unlink()
    assert _default_deploy_path() == operator
    monkeypatch.setenv("OHLRYN_DEPLOY", "named.toml")
    assert _default_deploy_path() == Path("named.toml")


def test_two_deploy_manifests_and_no_name_is_refused(tmp_path: Path, monkeypatch, capsys) -> None:
    from ohlryn.cli import DeployManifestAmbiguous, _default_deploy_path

    root = _manifests(tmp_path, monkeypatch, project=True, operator=True)
    with pytest.raises(DeployManifestAmbiguous, match="name one with --deploy or OHLRYN_DEPLOY"):
        _default_deploy_path()
    assert main(["deploy", "history"]) == 2
    assert "both" in capsys.readouterr().err
    assert main(["live", "doctor", "--bot", "demo"]) != 0
    assert "name one with --deploy" in capsys.readouterr().err
    # Naming one, either way, decides.
    monkeypatch.setenv("OHLRYN_DEPLOY", str(root / "deploy.toml"))
    assert _default_deploy_path() == root / "deploy.toml"


def test_doctor_names_a_runtime_dependency_this_environment_lacks(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    project = _project(tmp_path)
    (project / "ohlryn.toml").write_text(
        "[runtime]\n"
        'dependencies = ["numpy>=1", "numpy<1", "surely-not-installed-pkg", '
        "\"numpy<1; python_version < '3'\"]\n"
    )
    monkeypatch.chdir(project)

    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "runtime dependency surely-not-installed-pkg is not installed here" in out
    assert "runtime dependency numpy<1 is installed here as numpy" in out
    assert "numpy>=1" not in out
    assert "python_version" not in out


def test_backtest_config_path_alone_matches_explicit_config_and_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "sample"
    monkeypatch.delenv("OHLRYN_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    assert main(["init", str(project)]) == 0
    monkeypatch.chdir(project)
    config = "configs/crossover-spot.json"
    common = ["--no-report", "--created-at", "2026-07-01T00:00:00Z", "--run-id", "run"]

    assert main(["backtest", config, *common]) == 0
    explicit_inputs = ["--config", config, "--data", "./data", "--output", "explicit"]
    assert main(["backtest", *explicit_inputs, *common]) == 0

    direct = ArtifactReader().read(project / "runs/run")
    explicit = ArtifactReader().read(project / "explicit/run")
    assert len(direct.trades) > 0
    assert direct.trades == explicit.trades
    assert list(direct.equity) == list(explicit.equity)
    assert direct.costs == explicit.costs
    direct_manifest, explicit_manifest = (
        json.loads((project / root / "run/manifest.json").read_text())
        for root in ("runs", "explicit")
    )
    assert direct_manifest == explicit_manifest


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ([], "one of the arguments CONFIG --config is required"),
        (["configs/one.json", "--config", "configs/two.json"], "not allowed with argument CONFIG"),
    ],
)
def test_backtest_refuses_missing_or_competing_config_paths(
    arguments: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as refused:
        main(["backtest", *arguments])

    assert refused.value.code == 2
    assert message in capsys.readouterr().err
