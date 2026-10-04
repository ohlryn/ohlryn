"""``ohlryn build-candidate``: builds, verifies and seals -- never deploys.

Guard clauses and engine resolution are tested directly against real inputs
(no mocking of build_capsule/materialize_capsule, matching this session's
own convention). A full end-to-end run -- a real backtest executing inside a
materialized release's own isolated launcher -- needs the actual ``ohlryn``
distribution installed with its real runtime dependencies inside that
release, which is a much heavier build than every other fixture in this
suite (those all install a stub "ohlryn" wheel with no real dependencies, to
keep materialize tests fast and offline). That full path is exercised
manually, not by this file -- see the follow-up note this change's commit
message carries.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest
from _deployment_fixtures import INDEX_DEPENDENCY, commit, project, run, wheel

import ohlryn.project_init as project_init
from ohlryn.application.live.build_candidate import (
    _lock_candidate_runtime,
    _resolve_installed_engine,
    _resolve_project_engine,
    build_candidate_for_bot,
)
from ohlryn.application.live.deploy import BotDeployment
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.deployment import EngineWheel, build_capsule, materialize_capsule
from ohlryn.deployment.target import runtime_target


def _bot(tmp_path: Path, **overrides) -> BotDeployment:
    defaults = {
        "name": "bot-a",
        "config": tmp_path / "strategy-run.jsonc",
        "live": None,
        "server": None,
        "serving": None,
        "log_level": None,
        "enabled": True,
        "env_files": (),
        "unit_name": "ohlryn-bot-a.service",
        "sources": (),
        "candidate_root": None,
    }
    defaults.update(overrides)
    return BotDeployment(**defaults)


def test_build_candidate_refuses_a_bot_with_no_repository(tmp_path: Path) -> None:
    bot = _bot(tmp_path, candidate_root=tmp_path / "store")

    with pytest.raises(LiveConfigError, match="no repository"):
        build_candidate_for_bot(bot, server=None)


def test_build_candidate_refuses_a_bot_with_no_candidate_root(tmp_path: Path) -> None:
    bot = _bot(tmp_path, repository=tmp_path)

    with pytest.raises(LiveConfigError, match="no candidate_root"):
        build_candidate_for_bot(bot, server=None)


def test_resolve_project_engine_builds_the_exact_git_revision_from_uv_lock(
    tmp_path: Path,
) -> None:
    repository = tmp_path / "engine-repo"
    repository.mkdir()
    run("git", "init", "-q", repository)
    (repository / "pyproject.toml").write_text(
        '[project]\nname="ohlryn"\nversion="0.0.1a0"\nrequires-python=">=3.12"\n'
        '[build-system]\nrequires=["hatchling"]\nbuild-backend="hatchling.build"\n'
        '[tool.hatch.build.targets.wheel]\npackages=["ohlryn_stub"]\n'
    )
    (repository / "ohlryn_stub").mkdir()
    (repository / "ohlryn_stub" / "__init__.py").write_text("LABEL = 'locked-engine'\n")
    revision = commit(repository)
    project_root = tmp_path / "project"
    project_root.mkdir()
    (project_root / "uv.lock").write_text(
        'version = 1\nrevision = 3\nrequires-python = ">=3.12"\n\n'
        '[[package]]\nname = "ohlryn"\nversion = "0.0.1a0"\n'
        f'source = {{ git = "file://{repository}#{revision}" }}\n',
        encoding="utf-8",
    )

    engine = _resolve_project_engine(project_root, tmp_path / "built")

    assert engine.git_ref == revision
    assert engine.path.name.startswith("ohlryn-0.0.1a0-")


def test_resolve_project_engine_requires_a_full_commit_pin(tmp_path: Path) -> None:
    (tmp_path / "uv.lock").write_text(
        '[[package]]\nname = "ohlryn"\nversion = "0.0.1a0"\n'
        'source = { git = "https://example.invalid/ohlryn.git#main" }\n',
        encoding="utf-8",
    )

    with pytest.raises(LiveConfigError, match="full Git commit"):
        _resolve_project_engine(tmp_path, tmp_path / "built")


def test_editable_install_builds_the_local_commit_without_a_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = tmp_path / "engine-repo"
    repository.mkdir()
    run("git", "init", "-q", repository)
    (repository / "pyproject.toml").write_text(
        '[project]\nname="ohlryn"\nversion="0.0.1a0"\nrequires-python=">=3.12"\n'
        '[build-system]\nrequires=["hatchling"]\nbuild-backend="hatchling.build"\n'
        '[tool.hatch.build.targets.wheel]\npackages=["ohlryn"]\n'
    )
    package = repository / "ohlryn"
    package.mkdir()
    (package / "__init__.py").write_text("LABEL = 'local-commit'\n")
    (package / "project_init.py").write_text("# installed module path\n")
    revision = commit(repository)

    class EditableDistribution:
        def read_text(self, name: str) -> str | None:
            assert name == "direct_url.json"
            return json.dumps({"url": repository.as_uri(), "dir_info": {"editable": True}})

    monkeypatch.setattr(project_init.metadata, "distribution", lambda name: EditableDistribution())
    monkeypatch.setattr(project_init, "__file__", str(package / "project_init.py"))

    engine, source = _resolve_installed_engine(tmp_path / "built")

    assert engine.git_ref == revision
    assert source == engine.path.as_uri()
    assert engine.path.is_file()

    (package / "__init__.py").write_text("LABEL = 'uncommitted'\n")
    with pytest.raises(LiveConfigError, match="uncommitted changes"):
        _resolve_installed_engine(tmp_path / "dirty-build")


@pytest.mark.network
@pytest.mark.integration
def test_editable_engine_wheel_seals_a_capsule_without_git_source(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    engine_path = wheel(tmp_path / "wheel", dependencies=(INDEX_DEPENDENCY,))
    engine = EngineWheel.from_path(engine_path, git_ref="a" * 40)
    dependency_project = _lock_candidate_runtime(
        tmp_path / "dependencies", engine_path.as_uri(), ()
    )
    runtime_project = tomllib.loads((dependency_project / "pyproject.toml").read_text())
    assert runtime_project["project"]["dependencies"] == [
        f"ohlryn[deploy] @ {engine_path.as_uri()}"
    ]
    lock = tomllib.loads((dependency_project / "uv.lock").read_text())
    locked_engine = next(package for package in lock["package"] if package["name"] == "ohlryn")
    assert "git" not in locked_engine["source"]

    strategy_project = project(tmp_path / "strategy", engine_path)
    capsule = build_capsule(
        strategy_project,
        tmp_path / "capsule",
        engine=engine,
        target=runtime_target(),
        source_roots=["workspace"],
        documents=["strategy.json"],
        dependency_project=dependency_project,
    )

    assert capsule["engine"]["git_ref"] == "a" * 40
    engine_path.unlink()
    materialized = materialize_capsule(
        tmp_path / "capsule",
        tmp_path / "runtime",
        expected_digest=capsule["digest"],
        show_install_details=False,
    )
    assert "Creating virtual environment" not in capfd.readouterr().err
    assert run(materialized["python"], "-c", "import ohlryn; print(ohlryn.LABEL)") == "first"


def test_only_run_directory_ignores_the_backtest_artifact_lock_file(tmp_path: Path) -> None:
    """``ohlryn backtest --output`` leaves its own ``.ohlryn-run-artifacts.lock``
    beside the run directory it publishes. Picking the first ``iterdir()``
    entry -- the bug this guards against, found rehearsing a real ssh-backed
    verification run -- can return that lock file instead of the run,
    depending on filesystem enumeration order."""

    from ohlryn.application.live.build_candidate import _only_run_directory

    run_output = tmp_path / "runs"
    run_output.mkdir()
    (run_output / ".ohlryn-run-artifacts.lock").write_text("")
    run_directory = run_output / "run-abc123"
    run_directory.mkdir()

    assert _only_run_directory(run_output) == run_directory


def test_only_run_directory_refuses_when_the_count_is_not_exactly_one(tmp_path: Path) -> None:
    from ohlryn.application.live.build_candidate import _only_run_directory

    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(LiveConfigError, match="found 0"):
        _only_run_directory(empty)

    two = tmp_path / "two"
    two.mkdir()
    (two / "run-a").mkdir()
    (two / "run-b").mkdir()
    with pytest.raises(LiveConfigError, match="found 2"):
        _only_run_directory(two)
