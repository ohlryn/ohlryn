from pathlib import Path

from _deployment_fixtures import project, wheel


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
    assert manifest["dependencies"]["packages"] == [
        {"name": "packaging", "version": "==26.0", "source": "https://pypi.org/simple"}
    ]
    assert "bootstrap/host.pyz" in manifest["bootstrap"]
    assert isinstance(engine.path, Path)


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


def test_builder_refuses_dirty_untracked_and_ignored_source(tmp_path):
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
    for name in ["extra.py", "extra.ignored", "strategies/sample.py"]:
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
