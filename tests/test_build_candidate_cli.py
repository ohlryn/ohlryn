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

from pathlib import Path

import pytest
from _deployment_fixtures import commit, project, run, wheel

from ohlryn.application.live.build_candidate import _resolve_engine, build_candidate_for_bot
from ohlryn.application.live.deploy import (
    BotDeployment,
    CapsuleBuildSettings,
    EngineBuildSettings,
)
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.deployment.builder import EngineWheel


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
        "candidate_digest": None,
        "capsule_build": None,
    }
    defaults.update(overrides)
    return BotDeployment(**defaults)


def test_build_candidate_refuses_a_bot_with_no_build_declaration(tmp_path: Path) -> None:
    bot = _bot(tmp_path, candidate_root=tmp_path / "store")

    with pytest.raises(LiveConfigError, match="no capsule_build"):
        build_candidate_for_bot(bot, server=None)


def test_build_candidate_refuses_a_bot_with_no_candidate_root(tmp_path: Path) -> None:
    build = CapsuleBuildSettings(
        project=tmp_path,
        source_roots=("src",),
        strategy_wheel=None,
        engine=EngineBuildSettings(
            repository=None, wheel=tmp_path / "ohlryn.whl", git_ref="a" * 40
        ),
    )
    bot = _bot(tmp_path, capsule_build=build)

    with pytest.raises(LiveConfigError, match="no candidate_root"):
        build_candidate_for_bot(bot, server=None)


def test_build_candidate_refuses_when_bot_config_disagrees_with_the_built_document(
    tmp_path: Path,
) -> None:
    """``build.project`` is not necessarily where ``bot.config``/``bot.live``
    live -- if the same-named document there disagrees, embedding it anyway
    would silently ship a document nobody reviewed under that name, exactly
    the wrong-account risk an earlier review already fixed once for the
    deploy side alone."""

    engine = EngineWheel.from_path(wheel(tmp_path / "engine"), git_ref="a" * 40)
    strategy = wheel(tmp_path / "strategy", "external", name="sample_strategy", version="1.0.0")
    build_project = project(tmp_path / "project", engine.path)
    # `project()` already writes strategy.json = {"fixture": true}.
    build = CapsuleBuildSettings(
        project=build_project,
        source_roots=(),
        strategy_wheel=strategy,
        engine=EngineBuildSettings(repository=None, wheel=engine.path, git_ref="a" * 40),
    )
    outside_config = tmp_path / "docs" / "strategy.json"
    outside_config.parent.mkdir()
    outside_config.write_text('{"different": true}\n', encoding="utf-8")
    bot = _bot(
        tmp_path,
        capsule_build=build,
        candidate_root=tmp_path / "store",
        config=outside_config,
    )

    with pytest.raises(LiveConfigError, match="strategy.json"):
        build_candidate_for_bot(bot, server=None)


def test_resolve_engine_reuses_an_existing_wheel(tmp_path: Path) -> None:
    wheel_path = wheel(tmp_path / "engine")
    settings = EngineBuildSettings(repository=None, wheel=wheel_path, git_ref="a" * 40)

    engine = _resolve_engine(settings, tmp_path / "unused")

    assert engine.path == wheel_path
    assert engine.git_ref == "a" * 40


def test_resolve_engine_builds_a_fresh_wheel_from_a_repository(tmp_path: Path) -> None:
    repository = tmp_path / "engine-repo"
    repository.mkdir()
    run("git", "init", "-q", repository)
    (repository / "pyproject.toml").write_text(
        '[project]\nname="ohlryn"\nversion="0.0.1a0"\nrequires-python=">=3.12"\n'
        '[build-system]\nrequires=["hatchling"]\nbuild-backend="hatchling.build"\n'
        '[tool.hatch.build.targets.wheel]\npackages=["ohlryn_stub"]\n'
    )
    (repository / "ohlryn_stub").mkdir()
    (repository / "ohlryn_stub" / "__init__.py").write_text("LABEL = 'engine-repo'\n")
    revision = commit(repository)

    engine = _resolve_engine(
        EngineBuildSettings(repository=repository, wheel=None, git_ref=revision),
        tmp_path / "built",
    )

    assert engine.git_ref == revision
    assert engine.path.name.startswith("ohlryn-0.0.1a0-")


def test_resolve_engine_refuses_when_neither_repository_nor_wheel_is_given() -> None:
    settings = EngineBuildSettings(repository=None, wheel=None, git_ref="a" * 40)

    with pytest.raises(AssertionError):
        _resolve_engine(settings, Path("/unused"))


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
