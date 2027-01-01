"""The installed CLI can create a reproducible deployment starter."""

from __future__ import annotations

import subprocess
import tomllib
from importlib.metadata import metadata
from pathlib import Path

import pytest

from ohlryn.application.live.deploy import load_deploy_manifest
from ohlryn.application.root import resolve_ohlryn_root
from ohlryn.cli import main
from ohlryn.project import find_project


def test_init_creates_committed_demo_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in (
        "EMAIL",
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    ):
        monkeypatch.delenv(key, raising=False)
    project = tmp_path / "sample"
    monkeypatch.chdir(tmp_path)

    assert main(["init", "sample"]) == 0

    assert capsys.readouterr().out == (
        "Created sample\n\n"
        "Next:\n"
        "  cd sample\n"
        "  ohlryn download --config configs/my-strategy.jsonc --start 2024-01-01 --end 2024-04-01\n"
        "  ohlryn backtest --config configs/my-strategy.jsonc --report\n"
        "Then edit strategies/my_strategy.py\n"
    )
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
    # ohlryn.toml names the Rust strategy crate like every other project path.
    settings = find_project(project)
    assert settings is not None and settings.rust_declared
    assert settings.rust == (project / "crates" / "strategies").resolve()
    # The project installs crates/strategies, its Rust provider, as a uv
    # workspace member; its one Ohlryn pin is this editable checkout.
    pyproject = tomllib.loads((project / "pyproject.toml").read_text())
    checkout = Path(__file__).resolve().parents[1]
    assert "build-system" not in pyproject
    assert pyproject["project"]["dependencies"] == ["ohlryn[deploy]", "sample-strategies"]
    assert pyproject["tool"]["uv"]["workspace"] == {"members": ["crates/strategies"]}
    sources = pyproject["tool"]["uv"]["sources"]
    assert sources == {
        "ohlryn": {"path": str(checkout), "editable": True},
        "sample-strategies": {"workspace": True},
    }
    provider = tomllib.loads((project / "crates/strategies/pyproject.toml").read_text())
    assert provider["build-system"] == {
        "requires": ["ohlryn[provider]"],
        "build-backend": "ohlryn.provider_backend",
    }
    assert provider["project"]["name"] == "sample-strategies"
    assert provider["tool"]["ohlryn"]["provider"] == {"name": "sample"}
    keys = [key["file"] for key in provider["tool"]["uv"]["cache-keys"]]
    for key in ("../../Cargo.toml", "../../uv.lock", "../../crates/**/src/**"):
        assert key in keys
    crate = tomllib.loads((project / "crates/strategies/Cargo.toml").read_text())
    assert crate["dependencies"]["ohlryn-provider"] == {
        "path": str(checkout / "crates" / "ohlryn-provider")
    }
    assert "pub const STRATEGIES" in (project / "crates/strategies/src/lib.rs").read_text()
    assert not (project / "uv.lock").exists()
    tracked = subprocess.check_output(
        ["git", "-C", str(project), "ls-files"], text=True
    ).splitlines()
    assert "ohlryn.toml" in tracked
    assert "deploy.toml" in tracked
    assert "env/demo.env.example" in tracked
    assert "env/demo.env" not in tracked
    assert {
        "README.md",
        "strategies/my_strategy.py",
        "configs/my-strategy.jsonc",
        "pyproject.toml",
        "Cargo.toml",
        "crates/strategies/pyproject.toml",
        "crates/strategies/src/lib.rs",
    } <= set(tracked)
    assert len((project / "configs/my-strategy.jsonc").read_text().splitlines()) == 24
    assert (
        subprocess.check_output(
            ["git", "-C", str(project), "log", "-1", "--format=%an <%ae>"], text=True
        ).strip()
        == "Ohlryn <ohlryn@example.invalid>"
    )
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


def _commit_as_tester(monkeypatch: pytest.MonkeyPatch) -> None:
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Ohlryn Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")


def test_init_pins_a_git_installed_ohlryn_to_its_commit_in_both_languages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ohlryn import project_init

    _commit_as_tester(monkeypatch)
    engine = "git+ssh://git@github.com/ohlryn/ohlryn.git@" + "a" * 40
    monkeypatch.setattr(project_init, "installed_engine", lambda: engine)
    monkeypatch.setattr(project_init, "installed_editable_checkout", lambda: None)

    assert main(["init", str(tmp_path / "my strategies")]) == 0

    project = tmp_path / "my strategies"
    pyproject = tomllib.loads((project / "pyproject.toml").read_text())
    assert pyproject["project"]["name"] == "my-strategies"
    assert pyproject["project"]["dependencies"] == ["ohlryn[deploy]", "my-strategies-strategies"]
    assert pyproject["tool"]["uv"]["sources"]["ohlryn"] == {
        "git": "ssh://git@github.com/ohlryn/ohlryn.git",
        "rev": "a" * 40,
    }
    crate = tomllib.loads((project / "crates/strategies/Cargo.toml").read_text())
    assert crate["dependencies"]["ohlryn-provider"] == {
        "git": "ssh://git@github.com/ohlryn/ohlryn.git",
        "rev": "a" * 40,
    }
    # Both halves pin one Ohlryn, so doctor finds nothing to warn about.
    from ohlryn.provider_build import provider_pin_problems

    assert provider_pin_problems(project, project / "crates" / "strategies") == []


def test_init_without_a_pinnable_ohlryn_leaves_out_the_rust_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    from ohlryn import project_init

    _commit_as_tester(monkeypatch)
    monkeypatch.setattr(project_init, "installed_engine", lambda: None)
    monkeypatch.setattr(project_init, "installed_editable_checkout", lambda: None)

    monkeypatch.setattr(project_init, "__version__", "0.1.0a1")

    assert main(["init", str(tmp_path / "sample")]) == 0

    project = tmp_path / "sample"
    pyproject = tomllib.loads((project / "pyproject.toml").read_text())
    assert pyproject["project"]["requires-python"] == metadata("ohlryn")["Requires-Python"]
    assert pyproject["project"]["dependencies"] == ["ohlryn[deploy]==0.1.0a1"]
    assert pyproject["tool"]["uv"] == {"package": False}
    assert (
        subprocess.check_output(
            ["git", "-C", str(project), "ls-files", "pyproject.toml"], text=True
        ).strip()
        == "pyproject.toml"
    )
    assert not (tmp_path / "sample" / "crates").exists()
    assert "No Rust provider setup" in capsys.readouterr().out


@pytest.mark.parametrize("version", ["0.1.0.dev1", "0.1.0a1+local", "0.1.0.dev1+local"])
def test_init_without_source_pin_skips_pyproject_for_unpublished_builds(
    version: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    from ohlryn import project_init

    _commit_as_tester(monkeypatch)
    monkeypatch.setattr(project_init, "installed_engine", lambda: None)
    monkeypatch.setattr(project_init, "installed_editable_checkout", lambda: None)
    monkeypatch.setattr(project_init, "__version__", version)
    project = tmp_path / "sample"

    assert main(["init", str(project)]) == 0

    assert not (project / "pyproject.toml").exists()
    assert (project / "configs/crossover-spot.json").is_file()
    output = capsys.readouterr().out
    assert f"No pyproject.toml: Ohlryn {version}" in output
    assert "Run the demo with this Ohlryn environment" in output


def test_the_starter_rust_port_is_the_shipped_example_port() -> None:
    """The starter and the example port the same Python strategy; only the header differs."""

    root = Path(__file__).resolve().parents[1]
    starter = root / "ohlryn/templates/deploy_starter/crates/strategies/src/lib.rs"
    example = root / "examples/rust-provider/strategies/src/lib.rs"

    def body(path: Path) -> str:
        text = path.read_text()
        return text[text.index("use std::sync::Mutex;") :]

    assert body(starter) == body(example)


def _existing_repository(tmp_path: Path, *, with_crate: bool) -> Path:
    repository = tmp_path / "research"
    repository.mkdir()
    (repository / "pyproject.toml").write_text(
        '[project]\nname = "research"\nversion = "1.0.0"\ndependencies = ["numpy"]\n'
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[tool.uv.sources]\nohlryn = { git = "ssh://git@github.com/ohlryn/ohlryn.git", '
        'rev = "' + "b" * 40 + '" }\n'
    )
    if with_crate:
        crate = repository / "crates" / "strategies"
        (crate / "src").mkdir(parents=True)
        (crate / "Cargo.toml").write_text('[package]\nname = "mine"\n')
        (crate / "src" / "lib.rs").write_text("// my strategies\n")
    return repository


def test_provider_init_adds_only_the_generated_settings_to_an_existing_crate(
    tmp_path: Path, capsys
) -> None:
    repository = _existing_repository(tmp_path, with_crate=True)

    assert main(["provider", "init", "--project", str(repository)]) == 0

    crate = repository / "crates" / "strategies"
    assert (crate / "Cargo.toml").read_text() == '[package]\nname = "mine"\n'
    assert (crate / "src" / "lib.rs").read_text() == "// my strategies\n"
    settings = tomllib.loads((crate / "pyproject.toml").read_text())
    assert settings["project"]["name"] == "research-strategies"
    assert settings["tool"]["ohlryn"]["provider"] == {"name": "research"}
    out = capsys.readouterr().out
    assert 'members = ["crates/strategies"]' in out
    assert 'add "research-strategies"' in out
    assert "research-strategies = { workspace = true }" in out
    # The repository's own files are reported on, never edited.
    assert "[tool.uv.workspace]" not in (repository / "pyproject.toml").read_text()

    # Generated settings are Ohlryn's to rewrite.
    assert main(["provider", "init", "--project", str(repository)]) == 0


def test_provider_init_starts_a_crate_pinned_to_the_repository_ohlryn(tmp_path: Path) -> None:
    repository = _existing_repository(tmp_path, with_crate=False)

    assert main(["provider", "init", "--project", str(repository)]) == 0

    crate = repository / "crates" / "strategies"
    cargo = tomllib.loads((crate / "Cargo.toml").read_text())
    assert cargo["dependencies"]["ohlryn-provider"] == {
        "git": "ssh://git@github.com/ohlryn/ohlryn.git",
        "rev": "b" * 40,
    }
    assert "pub const STRATEGIES" in (crate / "src" / "lib.rs").read_text()


def test_provider_init_never_replaces_settings_it_did_not_write(tmp_path: Path, capsys) -> None:
    repository = _existing_repository(tmp_path, with_crate=True)
    mine = repository / "crates" / "strategies" / "pyproject.toml"
    mine.write_text('[project]\nname = "mine"\n')

    assert main(["provider", "init", "--project", str(repository)]) == 1

    assert mine.read_text() == '[project]\nname = "mine"\n'
    assert "is not one Ohlryn wrote" in capsys.readouterr().err


def test_provider_init_keeps_a_relative_ohlryn_path_relative(tmp_path: Path) -> None:
    repository = _existing_repository(tmp_path, with_crate=False)
    pyproject = repository / "pyproject.toml"
    text = pyproject.read_text()
    start = text.index("ohlryn = {")
    pyproject.write_text(text[:start] + 'ohlryn = { path = "../ohlryn", editable = true }\n')

    assert main(["provider", "init", "--project", str(repository)]) == 0

    cargo = tomllib.loads((repository / "crates/strategies/Cargo.toml").read_text())
    assert cargo["dependencies"]["ohlryn-provider"] == {
        "path": "../../../ohlryn/crates/ohlryn-provider"
    }


def test_provider_init_sets_up_the_crate_folder_ohlryn_toml_names(tmp_path: Path, capsys) -> None:
    repository = _existing_repository(tmp_path, with_crate=False)
    (repository / "ohlryn.toml").write_text('[paths]\nrust = "rust/mine"\n')

    assert main(["provider", "init", "--project", str(repository)]) == 0

    assert (repository / "rust" / "mine" / "pyproject.toml").is_file()
    out = capsys.readouterr().out
    assert 'members = ["rust/mine"]' in out
    assert "ohlryn.toml" not in out


def test_provider_init_elsewhere_says_ohlryn_toml_must_name_the_folder(
    tmp_path: Path, capsys
) -> None:
    repository = _existing_repository(tmp_path, with_crate=False)
    (repository / "ohlryn.toml").write_text("[paths]\n")

    assert main(["provider", "init", "--project", str(repository), "--crate", "rust/mine"]) == 0

    assert 'ohlryn.toml [paths] still needs rust = "rust/mine"' in capsys.readouterr().out
