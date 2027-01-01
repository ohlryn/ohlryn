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
    _resolve_installed_engine,
    _resolve_project_engine,
    build_candidate_for_bot,
)
from ohlryn.application.live.candidate_lock import lock_candidate_runtime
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

    engine, how = _resolve_project_engine(project_root, tmp_path / "built", tmp_path / "store")

    assert engine.git_ref == revision
    assert how == "built"
    assert engine.path.name.startswith("ohlryn-0.0.1a0-")


def _locked_engine_project(tmp_path: Path) -> tuple[Path, str]:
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
    return project_root, revision


def _refuse_to_build(monkeypatch: pytest.MonkeyPatch) -> None:
    import ohlryn.application.live.build_candidate as build_candidate

    def refuse(*_args, **_kwargs):
        raise AssertionError("the engine was cloned and built again")

    monkeypatch.setattr(build_candidate, "build_engine_wheel", refuse)


def test_a_second_build_of_the_same_engine_commit_reuses_its_wheel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, revision = _locked_engine_project(tmp_path)
    store = tmp_path / "store"
    first, first_how = _resolve_project_engine(project_root, tmp_path / "first" / "engine", store)

    _refuse_to_build(monkeypatch)
    second, how = _resolve_project_engine(project_root, tmp_path / "second" / "engine", store)

    assert (second.git_ref, second.sha256) == (revision, first.sha256)
    assert (first_how, how) == ("built", "reused")
    assert second.path.read_bytes() == first.path.read_bytes()


@pytest.mark.parametrize("damage", ["bytes", "record", "cut-short"])
def test_a_kept_engine_wheel_the_store_cannot_vouch_for_is_built_again(
    tmp_path: Path, damage: str
) -> None:
    project_root, revision = _locked_engine_project(tmp_path)
    store = tmp_path / "store"
    first, _ = _resolve_project_engine(project_root, tmp_path / "first" / "engine", store)
    (entry,) = (store / "engine-builds").iterdir()
    if damage == "bytes":
        wheel = entry / first.path.name
        wheel.write_bytes(wheel.read_bytes()[:-10] + b"0123456789")
    elif damage == "record":
        record = json.loads((entry / "build.json").read_text())
        (entry / "build.json").write_text(json.dumps({**record, "sha256": "0" * 64}))
    else:
        (entry / "build.json").unlink()

    again, how = _resolve_project_engine(project_root, tmp_path / "again" / "engine", store)

    assert (again.git_ref, again.sha256) == (revision, first.sha256)
    assert how == "built"
    assert [path.name for path in (store / "engine-builds").iterdir()] == [entry.name]
    assert json.loads((entry / "build.json").read_text())["sha256"] == first.sha256


def test_resolve_project_engine_requires_a_full_commit_pin(tmp_path: Path) -> None:
    (tmp_path / "uv.lock").write_text(
        '[[package]]\nname = "ohlryn"\nversion = "0.0.1a0"\n'
        'source = { git = "https://example.invalid/ohlryn.git#main" }\n',
        encoding="utf-8",
    )

    with pytest.raises(LiveConfigError, match="full Git commit"):
        _resolve_project_engine(tmp_path, tmp_path / "built", tmp_path / "store")


def test_resolve_project_engine_refuses_a_wheel_with_a_different_locked_hash(
    tmp_path: Path,
) -> None:
    artifact = wheel(tmp_path / "index")
    (tmp_path / "uv.lock").write_text(
        '[[package]]\nname = "ohlryn"\nversion = "0.0.1a0"\n'
        'source = { registry = "https://example.invalid/simple" }\n'
        f'wheels = [{{ url = "{artifact.as_uri()}", hash = "sha256:{"0" * 64}" }}]\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="wheel SHA-256 differs from uv.lock"):
        _resolve_project_engine(tmp_path, tmp_path / "built", tmp_path / "store")

    assert not (tmp_path / "built").exists()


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

    engine, source, how = _resolve_installed_engine(tmp_path / "built", tmp_path / "store")

    assert engine.git_ref == revision
    assert source == engine.path.as_uri()
    assert how == "built-editable"
    assert engine.path.is_file()

    (package / "__init__.py").write_text("LABEL = 'uncommitted'\n")
    with pytest.raises(LiveConfigError, match="uncommitted changes"):
        _resolve_installed_engine(tmp_path / "dirty-build", tmp_path / "store")


@pytest.mark.network
@pytest.mark.integration
def test_editable_engine_wheel_seals_a_capsule_without_git_source(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    engine_path = wheel(tmp_path / "wheel", dependencies=(INDEX_DEPENDENCY,))
    engine = EngineWheel.from_path(engine_path, git_ref="a" * 40)
    dependency_project = lock_candidate_runtime(tmp_path / "dependencies", engine_path.as_uri(), ())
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


def test_build_candidate_refuses_rust_without_an_installed_provider(tmp_path: Path) -> None:
    store = tmp_path / "store"
    bot = _bot(tmp_path, repository=tmp_path, candidate_root=store)

    with pytest.raises(LiveConfigError, match="--engine rust.*not fall back to python"):
        build_candidate_for_bot(bot, server=None, backend="rust")

    assert not store.exists()


def test_build_candidate_refuses_an_unknown_backend(tmp_path: Path) -> None:
    bot = _bot(tmp_path, repository=tmp_path, candidate_root=tmp_path / "store")

    with pytest.raises(LiveConfigError, match="--engine must be python or rust"):
        build_candidate_for_bot(bot, server=None, backend="java")


def test_engine_source_requires_an_exact_commit_before_building(tmp_path: Path) -> None:
    (tmp_path / "ohlryn.toml").write_text("[paths]\n", encoding="utf-8")
    store = tmp_path / "store"
    bot = _bot(tmp_path, repository=tmp_path, candidate_root=store)

    with pytest.raises(LiveConfigError, match="--engine-source requires git\\+URL@FULL"):
        build_candidate_for_bot(
            bot, server=None, engine_source="git+https://example.com/ohlryn.git@main"
        )

    assert not store.exists()


def test_engine_source_is_refused_outside_an_ohlryn_project(tmp_path: Path) -> None:
    bot = _bot(tmp_path, repository=tmp_path, candidate_root=tmp_path / "store")

    with pytest.raises(LiveConfigError, match="--engine-source is only valid"):
        build_candidate_for_bot(
            bot, server=None, engine_source=f"git+https://example.com/ohlryn.git@{'a' * 40}"
        )


_FAKE_PROVIDER = """
from dataclasses import replace

from ohlryn.backtest.backends import BackendIdentity, PythonBackend


class Backend:
    identity = BackendIdentity("test.rust", "0.1.0")

    def run(self, request):
        artifact = PythonBackend().run(request)
        # Leave the capsule unattested, as a native provider does; the host stamps it.
        manifest = replace(artifact.manifest, backend=self.identity, build_attestation=None)
        return replace(artifact, manifest=manifest)
"""


def install_fake_rust_provider(site: Path, *, editable: str | None = None) -> list[Path]:
    """A built ``rust`` provider distribution installed in ``site``.

    Pure Python, so it runs anywhere; it is the built-in engine under another name.
    ``editable="path"`` leaves the package in a source tree a .pth names, as
    maturin does; ``editable="hook"`` writes a setuptools-style import-hook .pth.
    Returns what site processing would put on sys.path, for the caller to prepend.
    """

    source = site.parent / "provider-source" if editable == "path" else site
    package = source / "fake_rust_provider"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(_FAKE_PROVIDER, encoding="utf-8")
    dist = site / "fake_rust_provider-0.1.0.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: fake-rust-provider\nVersion: 0.1.0\n", encoding="utf-8"
    )
    (dist / "entry_points.txt").write_text(
        "[ohlryn.backtest.backends.v1]\nrust = fake_rust_provider:Backend\n", encoding="utf-8"
    )
    records = [
        "fake_rust_provider-0.1.0.dist-info/METADATA,,",
        "fake_rust_provider-0.1.0.dist-info/entry_points.txt,,",
        "fake_rust_provider-0.1.0.dist-info/RECORD,,",
        "../../bin/fake-rust-provider,,",
    ]
    if editable is None:
        records.append("fake_rust_provider/__init__.py,,")
    else:
        line = f"{source}\n" if editable == "path" else "import _fake_editable_finder\n"
        (site / "fake_rust_provider.pth").write_text(line, encoding="utf-8")
        records.append("fake_rust_provider.pth,,")
    (dist / "RECORD").write_text("\n".join(records) + "\n", encoding="utf-8")
    return [site] if source == site else [site, source]


def test_installed_provider_stages_only_its_own_distribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ohlryn.application.live.build_candidate import _installed_provider

    for path in install_fake_rust_provider(tmp_path / "site"):
        monkeypatch.syspath_prepend(str(path))

    provider = _installed_provider("rust")
    staged, *sources = provider.stage(tmp_path / "staged")

    assert provider.identity == {"name": "test.rust", "version": "0.1.0"}
    assert sources == []
    files = (path for path in staged.rglob("*") if path.is_file())
    assert sorted(path.relative_to(staged).as_posix() for path in files) == [
        "fake_rust_provider-0.1.0.dist-info/METADATA",
        "fake_rust_provider-0.1.0.dist-info/RECORD",
        "fake_rust_provider-0.1.0.dist-info/entry_points.txt",
        "fake_rust_provider/__init__.py",
    ]


def test_editable_provider_carries_the_source_tree_its_pth_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ohlryn.application.live.build_candidate import _installed_provider

    for path in install_fake_rust_provider(tmp_path / "site", editable="path"):
        monkeypatch.syspath_prepend(str(path))

    staged, *sources = _installed_provider("rust").stage(tmp_path / "staged")

    assert sources == [(tmp_path / "provider-source").resolve()]
    assert (staged / "fake_rust_provider.pth").is_file()
    assert not (staged / "fake_rust_provider").exists()


def test_installed_provider_refuses_an_import_hook_editable_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for path in install_fake_rust_provider(tmp_path / "site", editable="hook"):
        monkeypatch.syspath_prepend(str(path))
    store = tmp_path / "store"
    bot = _bot(tmp_path, repository=tmp_path, candidate_root=store)

    with pytest.raises(LiveConfigError, match="editable install uses an import hook"):
        build_candidate_for_bot(bot, server=None, backend="rust")

    assert not store.exists()


def test_two_builds_keeping_one_engine_commit_share_one_entry(tmp_path: Path) -> None:
    import os

    from ohlryn.deployment import local_store

    source = "git+file:///engine@" + "a" * 40
    first = EngineWheel.from_path(wheel(tmp_path / "first"), git_ref="a" * 40)
    second = EngineWheel.from_path(wheel(tmp_path / "second"), git_ref="a" * 40)
    store = tmp_path / "store"
    builds = store / "engine-builds"
    builds.mkdir(parents=True)
    # A build that died long ago, and one still writing right now.
    entry_name = local_store._engine_build_directory(store, source).name
    dead = builds / f".{entry_name}.staging-1-dead"
    dead.mkdir()
    os.utime(dead, (0, 0))
    live = builds / f".{entry_name}.staging-2-live"
    live.mkdir()

    kept = local_store.publish_engine_build(store, source, first)
    again = local_store.publish_engine_build(store, source, second)

    assert kept.sha256 == first.sha256
    assert again.sha256 == first.sha256  # whichever landed first is the kept one
    assert again.path == kept.path
    assert not dead.exists()
    assert live.exists()
    assert local_store.read_engine_build(store, source).sha256 == first.sha256
