from pathlib import Path

import pytest
from _deployment_fixtures import INDEX_DEPENDENCY, commit, project, run, wheel


def _ungoverned_project(root: Path, engine_wheel: Path) -> Path:
    """A project with no Git repository at all -- not even ``git init``.

    Only a wheel-source capsule can be built from this: documents,
    ``pyproject.toml`` and ``uv.lock`` are read directly off disk now, and a
    strategy wheel never needed Git either. ``source_roots`` still would --
    that path is what ``_clean_project`` continues to guard.
    """

    root.mkdir()
    (root / "strategy.json").write_text('{"fixture":true}\n')
    (root / "pyproject.toml").write_text(
        '[project]\nname="external-sample"\nversion="0.1.0"\nrequires-python=">=3.12,<3.13"\n'
        'dependencies=["ohlryn"]\n[tool.uv.sources]\n'
        f'ohlryn={{path="{engine_wheel}"}}\n'
    )
    run("uv", "lock", "--directory", root)
    return root


def test_capsule_contains_only_declared_tracked_source_and_locked_payload(tmp_path):
    from ohlryn.deployment import (
        EngineWheel,
        build_capsule,
        read_artifact,
        runtime_target,
        verify_payload,
    )

    engine = EngineWheel.from_path(wheel(tmp_path / "engine"), git_ref="a" * 40)
    source = project(tmp_path / "project", engine.path)
    output = tmp_path / "capsule"
    manifest = build_capsule(
        source,
        output,
        engine=engine,
        target=runtime_target(),
        source_roots=["workspace"],
        documents=["strategy.json"],
    )
    assert read_artifact(output / "capsule.json") == manifest
    verify_payload(manifest, output / "payload")
    assert manifest["source"]["roots"] == ["workspace"]
    assert (
        (output / "payload/workspace/strategies/sample.py").read_text().startswith("import ohlryn")
    )
    assert not (output / "payload/.git").exists()
    # The fixture engine has no dependencies; recording one is checked below.
    assert manifest["dependencies"]["packages"] == []
    assert "bootstrap/host.pyz" in manifest["bootstrap"]
    assert "schema_version" not in manifest
    assert "schema_version" not in manifest["dependencies"]
    assert isinstance(engine.path, Path)


def test_capsule_can_seal_a_generated_dependency_lock_for_a_plain_strategy_project(tmp_path):
    from ohlryn.deployment import EngineWheel, build_capsule, runtime_target, verify_payload

    engine = EngineWheel.from_path(wheel(tmp_path / "engine"), git_ref="a" * 40)
    strategy = tmp_path / "plain-project"
    strategy.mkdir()
    run("git", "init", "-q", strategy)
    (strategy / "strategies").mkdir()
    (strategy / "strategies/sample.py").write_text("import ohlryn\n")
    (strategy / "ohlryn.toml").write_text(
        'schema_version = 1\n[paths]\nstrategies = "strategies"\n'
    )
    commit(strategy)
    dependencies = _ungoverned_project(tmp_path / "dependencies", engine.path)

    manifest = build_capsule(
        strategy,
        tmp_path / "capsule",
        engine=engine,
        target=runtime_target(),
        source_roots=["strategies"],
        documents=["ohlryn.toml"],
        dependency_project=dependencies,
    )

    assert manifest["source"]["roots"] == ["strategies"]
    assert "ohlryn.toml" in manifest["documents"]
    assert "pyproject.toml" in manifest["documents"]
    assert not (strategy / "uv.lock").exists()
    verify_payload(manifest, tmp_path / "capsule/payload")


def test_rebuilding_same_inputs_preserves_capsule_identity(tmp_path):
    from ohlryn.deployment import EngineWheel, build_capsule, runtime_target

    engine = EngineWheel.from_path(wheel(tmp_path / "engine"), git_ref="a" * 40)
    source = project(tmp_path / "project", engine.path)
    args = {
        "engine": engine,
        "target": runtime_target(),
        "source_roots": ["workspace"],
        "documents": ["strategy.json"],
    }
    first = build_capsule(source, tmp_path / "first", **args)
    second = build_capsule(source, tmp_path / "second", **args)
    assert first == second


def test_engine_wheel_must_match_the_project_lock_source(tmp_path):
    import pytest

    from ohlryn.deployment import EngineWheel, build_capsule, runtime_target

    original = wheel(tmp_path / "engine-a", "a")
    other = EngineWheel.from_path(wheel(tmp_path / "engine-b", "b"), git_ref="b" * 40)
    source = project(tmp_path / "project", original)
    with pytest.raises(ValueError, match="engine.*lock|lock.*engine"):
        build_capsule(
            source,
            tmp_path / "capsule",
            engine=other,
            target=runtime_target(),
            source_roots=["workspace"],
            documents=["strategy.json"],
        )
    assert not (tmp_path / "capsule").exists()


def test_builder_refuses_dirty_and_untracked_source(tmp_path):
    import pytest
    from _deployment_fixtures import commit

    from ohlryn.deployment import EngineWheel, build_capsule, runtime_target

    engine = EngineWheel.from_path(wheel(tmp_path / "engine"), git_ref="a" * 40)
    source = project(tmp_path / "project", engine.path)
    (source / ".gitignore").write_text("*.ignored\n")
    commit(source)
    args = {
        "engine": engine,
        "target": runtime_target(),
        "source_roots": ["workspace"],
        "documents": ["strategy.json"],
    }
    for name in ["extra.py", "strategies/sample.py"]:
        path = source / "workspace" / name
        original = path.read_bytes() if path.exists() else None
        path.write_text("# unrecorded source")
        with pytest.raises(ValueError, match="clean|untracked"):
            build_capsule(source, tmp_path / "capsule", **args)
        assert not (tmp_path / "capsule").exists()
        if original is None:
            path.unlink()
        else:
            path.write_bytes(original)


def test_builder_ignores_files_git_ignores_and_leaves_them_out(tmp_path):
    """Bytecode caches and desktop metadata reappear on every run of a working
    checkout. The capsule is built from the commit, so they cannot reach it --
    and the verification backtest runs on the capsule, so they cannot change
    what is verified either. Refusing them only broke ordinary builds."""

    from _deployment_fixtures import commit

    from ohlryn.deployment import EngineWheel, build_capsule, runtime_target

    engine = EngineWheel.from_path(wheel(tmp_path / "engine"), git_ref="a" * 40)
    source = project(tmp_path / "project", engine.path)
    (source / ".gitignore").write_text("__pycache__/\n.DS_Store\n.mypy_cache/\n")
    commit(source)
    ignored = [
        "workspace/strategies/__pycache__/sample.cpython-312.pyc",
        "workspace/.DS_Store",
        "workspace/.mypy_cache/3.12/cache.db",
    ]
    for name in ignored:
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_bytes(b"generated")

    manifest = build_capsule(
        source,
        tmp_path / "capsule",
        engine=engine,
        target=runtime_target(),
        source_roots=["workspace"],
        documents=["strategy.json"],
    )

    for name in ignored:
        assert not (tmp_path / "capsule" / "payload" / name).exists()
        assert name not in manifest["source"].get("files", {})


def test_wheel_mode_documents_need_not_be_committed_to_git(tmp_path):
    """A capsule's documents are pinned by their own bytes now, not by Git --
    the same trust a strategy wheel already got."""

    from ohlryn.deployment import EngineWheel, build_capsule, read_artifact, runtime_target

    engine = EngineWheel.from_path(wheel(tmp_path / "engine"), git_ref="a" * 40)
    strategy = wheel(tmp_path / "strategy", "external", name="sample_strategy", version="1.0.0")
    source = project(tmp_path / "project", engine.path)
    # Uncommitted change to the very file that must not need a commit.
    (source / "strategy.json").write_text('{"fixture":true,"uncommitted":true}\n')

    manifest = build_capsule(
        source,
        tmp_path / "capsule",
        engine=engine,
        target=runtime_target(),
        source_roots=[],
        strategy_wheel=strategy,
        documents=["strategy.json"],
    )

    assert read_artifact(tmp_path / "capsule" / "capsule.json") == manifest
    assert (
        tmp_path / "capsule/payload/strategy.json"
    ).read_text() == '{"fixture":true,"uncommitted":true}\n'


def test_wheel_mode_does_not_require_a_git_repository_at_all(tmp_path):
    from ohlryn.deployment import EngineWheel, build_capsule, runtime_target

    engine = EngineWheel.from_path(wheel(tmp_path / "engine"), git_ref="a" * 40)
    strategy = wheel(tmp_path / "strategy", "external", name="sample_strategy", version="1.0.0")
    source = _ungoverned_project(tmp_path / "project", engine.path)
    assert not (source / ".git").exists()

    manifest = build_capsule(
        source,
        tmp_path / "capsule",
        engine=engine,
        target=runtime_target(),
        source_roots=[],
        strategy_wheel=strategy,
        documents=["strategy.json"],
    )

    assert manifest["source"]["kind"] == "wheel"


def test_git_mode_documents_need_not_be_committed_either(tmp_path):
    """Only the declared source_roots closure needs Git; documents are read
    directly off disk in both source modes now."""

    from ohlryn.deployment import EngineWheel, build_capsule, runtime_target

    engine = EngineWheel.from_path(wheel(tmp_path / "engine"), git_ref="a" * 40)
    source = project(tmp_path / "project", engine.path)
    (source / "strategy.json").write_text('{"fixture":true,"uncommitted":true}\n')

    manifest = build_capsule(
        source,
        tmp_path / "capsule",
        engine=engine,
        target=runtime_target(),
        source_roots=["workspace"],
        documents=["strategy.json"],
    )

    assert manifest["source"]["kind"] == "git"
    assert (
        tmp_path / "capsule/payload/strategy.json"
    ).read_text() == '{"fixture":true,"uncommitted":true}\n'


def test_dirty_source_roots_are_still_refused_even_with_clean_documents(tmp_path):
    """The narrowing is one-directional: source_roots is still Git-strict."""

    import pytest

    from ohlryn.deployment import EngineWheel, build_capsule, runtime_target

    engine = EngineWheel.from_path(wheel(tmp_path / "engine"), git_ref="a" * 40)
    source = project(tmp_path / "project", engine.path)
    (source / "workspace" / "extra.py").write_text("# unrecorded source")

    with pytest.raises(ValueError, match="clean|untracked"):
        build_capsule(
            source,
            tmp_path / "capsule",
            engine=engine,
            target=runtime_target(),
            source_roots=["workspace"],
            documents=["strategy.json"],
        )
    assert not (tmp_path / "capsule").exists()


@pytest.mark.network
def test_capsule_records_each_index_dependency_with_its_source(tmp_path):
    """A binary dependency is pinned by name, exact version and the index it comes from."""

    from ohlryn.deployment import EngineWheel, build_capsule, runtime_target

    engine = EngineWheel.from_path(
        wheel(tmp_path / "engine", dependencies=(INDEX_DEPENDENCY,)), git_ref="a" * 40
    )
    manifest = build_capsule(
        project(tmp_path / "project", engine.path),
        tmp_path / "capsule",
        engine=engine,
        target=runtime_target(),
        source_roots=["workspace"],
        documents=["strategy.json"],
    )

    assert manifest["dependencies"]["packages"] == [
        {"name": "packaging", "version": "==26.0", "source": "https://pypi.org/simple"}
    ]
