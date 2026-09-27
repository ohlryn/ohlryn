import json
import subprocess

from _deployment_fixtures import project, wheel


def capsule(tmp_path, label="first"):
    from ohlryn.deployment import EngineWheel, build_capsule, runtime_target

    engine = EngineWheel.from_path(
        wheel(tmp_path / ("engine-" + label), label),
        git_ref=("a" if label == "first" else "b") * 40,
    )
    source = project(tmp_path / ("project-" + label), engine.path)
    output = tmp_path / ("capsule-" + label)
    manifest = build_capsule(
        source,
        output,
        engine=engine,
        target=runtime_target(),
        source_roots=["workspace"],
        documents=["strategy.json"],
    )
    return output, manifest


def test_cold_host_installs_and_runs_exact_wheel_without_existing_ohlryn(tmp_path):
    from ohlryn.deployment import inspect_materialization, materialize_capsule

    source, manifest = capsule(tmp_path)
    result = materialize_capsule(source, tmp_path / "runtime", expected_digest=manifest["digest"])
    assert result["receipt"]["capsule_digest"] == manifest["digest"]
    assert result["receipt"]["engine"] == manifest["engine"]
    probe = subprocess.check_output(
        [
            result["python"],
            "-c",
            "import json,ohlryn,sys;print(json.dumps([ohlryn.LABEL,ohlryn.__file__,sys.prefix]))",
        ],
        text=True,
    )
    label, origin, prefix = json.loads(probe)
    assert label == "first"
    assert origin.startswith(str(tmp_path / "runtime/wheels"))
    assert prefix == result["dependency_environment"]
    assert subprocess.check_output([result["ohlryn"]], text=True).strip() == "first"
    assert inspect_materialization(result["release"])["receipt"] == result["receipt"]


def test_warm_install_and_engine_only_update_reuse_dependencies(tmp_path):
    from pathlib import Path

    from ohlryn.deployment import materialize_capsule

    source, first = capsule(tmp_path)
    root = tmp_path / "runtime"
    before = materialize_capsule(source, root, expected_digest=first["digest"])
    inode = Path(before["dependency_environment"]).stat().st_ino
    warm = materialize_capsule(source, root, expected_digest=first["digest"])
    assert warm["dependency_cache_hit"] is True
    second_source, second = capsule(tmp_path, "second")
    after = materialize_capsule(second_source, root, expected_digest=second["digest"])
    assert after["dependency_environment"] == before["dependency_environment"]
    assert Path(after["dependency_environment"]).stat().st_ino == inode
    assert after["dependency_cache_hit"] is True
    for result, label in [(before, "first"), (after, "second")]:
        assert subprocess.check_output([result["ohlryn"]], text=True).strip() == label


def test_a_root_and_release_written_with_old_format_versions_keep_working(tmp_path):
    """서버의 runtime root에는 schema_version을 품은 owner marker와 receipt가 이미 있다.

    새 엔진은 그 root를 소유로 인정하고(덮어쓰지 않고), 그 release를 자기 receipt로 검증하고,
    같은 root 위에 다음 release를 올릴 수 있어야 한다.
    """

    from pathlib import Path

    from ohlryn.deployment import digest, inspect_materialization, materialize_capsule
    from ohlryn.deployment.integrity import canonical_bytes

    source, first = capsule(tmp_path)
    root = tmp_path / "runtime"
    before = materialize_capsule(source, root, expected_digest=first["digest"])
    assert "schema_version" not in before["receipt"]
    # Put the root and the release back the way an earlier release left them.
    old_marker = canonical_bytes({"kind": "ohlryn-runtime-root", "schema_version": 1})
    (root / ".owner.json").unlink()
    (root / ".owner.json").write_bytes(old_marker)
    receipt_path = Path(before["release"]) / "receipt.json"
    receipt = {k: v for k, v in before["receipt"].items() if k != "digest"}
    receipt = {**receipt, "schema_version": 1}
    receipt_path.unlink()
    receipt_path.write_bytes(canonical_bytes(receipt | {"digest": digest(receipt)}))
    receipt_path.chmod(0o644)
    # The release's completion inventory, as that earlier release sealed it.
    from ohlryn.deployment._host import _inventory

    completion = Path(before["release"]) / ".complete.json"
    completion.unlink()
    completion.write_bytes(
        canonical_bytes(
            {
                "identity": {"capsule_digest": first["digest"]},
                "files": _inventory(Path(before["release"])),
            }
        )
    )

    assert inspect_materialization(before["release"])["receipt"]["schema_version"] == 1
    again = materialize_capsule(source, root, expected_digest=first["digest"])
    assert again["receipt"]["schema_version"] == 1
    second_source, second = capsule(tmp_path, "second")
    after = materialize_capsule(second_source, root, expected_digest=second["digest"])
    assert "schema_version" not in after["receipt"]
    assert (root / ".owner.json").read_bytes() == old_marker
    assert subprocess.check_output([before["ohlryn"]], text=True).strip() == "first"
    assert subprocess.check_output([after["ohlryn"]], text=True).strip() == "second"


def test_interrupted_install_recovers_only_owned_unpublished_environment(tmp_path):
    import shutil
    from pathlib import Path

    import pytest

    from ohlryn.deployment import materialize_capsule

    source, manifest = capsule(tmp_path)
    root = tmp_path / "runtime"
    uv = shutil.which("uv")
    wrapper = tmp_path / "interrupted-uv"
    marker = tmp_path / "failed-once"
    wrapper.write_text(
        "#!/bin/sh\n"
        f'if [ "$2 $3" = "pip sync" ] && [ ! -e "{marker}" ]; then\n'
        f'  touch "{marker}"\n  exit 37\nfi\nexec "{uv}" "$@"\n'
    )
    wrapper.chmod(0o755)
    with pytest.raises(subprocess.CalledProcessError):
        materialize_capsule(source, root, expected_digest=manifest["digest"], uv=str(wrapper))
    assert not list((root / "releases").glob("*/bin/python"))
    incomplete = next((root / "dependencies").iterdir())
    assert not (incomplete / ".complete.json").exists()
    restored = materialize_capsule(
        source, root, expected_digest=manifest["digest"], uv=str(wrapper)
    )
    assert Path(restored["python"]).exists()
    assert subprocess.check_output([restored["ohlryn"]], text=True).strip() == "first"


def test_unowned_and_referenced_incomplete_environments_are_never_deleted(tmp_path):
    from pathlib import Path

    import pytest

    from ohlryn.deployment import materialize_capsule

    source, manifest = capsule(tmp_path)
    root = tmp_path / "runtime"
    result = materialize_capsule(source, root, expected_digest=manifest["digest"])
    venv = Path(result["dependency_environment"])
    completion = (venv / ".complete.json").read_bytes()
    (venv / ".complete.json").unlink()
    sentinel = venv / "keep"
    sentinel.write_text("preserve referenced environment")
    with pytest.raises(subprocess.CalledProcessError):
        materialize_capsule(source, root, expected_digest=manifest["digest"])
    assert sentinel.read_text() == "preserve referenced environment"
    # No ownership marker must never be interpreted as an interrupted owned install.
    (venv / ".owner.json").unlink()
    with pytest.raises(subprocess.CalledProcessError):
        materialize_capsule(source, root, expected_digest=manifest["digest"])
    assert sentinel.exists()
    assert completion


def test_unmanaged_root_is_preserved(tmp_path):
    import pytest

    from ohlryn.deployment import materialize_capsule

    source, manifest = capsule(tmp_path)
    root = tmp_path / "runtime"
    root.mkdir()
    (root / "user-file").write_text("preserve")
    with pytest.raises(subprocess.CalledProcessError):
        materialize_capsule(source, root, expected_digest=manifest["digest"])
    assert list(root.iterdir()) == [root / "user-file"]


def test_reuse_refuses_mutated_wheel_without_repair(tmp_path):
    from pathlib import Path

    import pytest

    from ohlryn.deployment import inspect_materialization, materialize_capsule

    source, manifest = capsule(tmp_path)
    root = tmp_path / "runtime"
    result = materialize_capsule(source, root, expected_digest=manifest["digest"])
    changed = root / "wheels" / manifest["engine"]["wheel"]["sha256"] / "site/ohlryn/cli.py"
    changed.write_text("raise AssertionError('tampered')")
    for operation in [
        lambda: inspect_materialization(result["release"]),
        lambda: materialize_capsule(source, root, expected_digest=manifest["digest"]),
    ]:
        with pytest.raises(subprocess.CalledProcessError):
            operation()
    assert changed.read_text() == "raise AssertionError('tampered')"
    failed = subprocess.run([result["ohlryn"]], capture_output=True, text=True)
    assert failed.returncode != 0 and "immutable runtime layer differs" in failed.stderr
    assert "AssertionError" not in failed.stderr
    assert Path(result["release"]).exists()


def test_strategy_wheel_is_on_launcher_path_and_is_verified(tmp_path):
    from ohlryn.deployment import EngineWheel, build_capsule, materialize_capsule, runtime_target

    engine = EngineWheel.from_path(wheel(tmp_path / "engine"), git_ref="a" * 40)
    strategy = wheel(tmp_path / "strategy", "external", name="sample_strategy", version="1.0.0")
    source = project(tmp_path / "project", engine.path)
    directory = tmp_path / "capsule"
    manifest = build_capsule(
        source,
        directory,
        engine=engine,
        target=runtime_target(),
        source_roots=[],
        strategy_wheel=strategy,
        documents=["strategy.json"],
    )
    result = materialize_capsule(
        directory, tmp_path / "runtime", expected_digest=manifest["digest"]
    )
    assert (
        subprocess.check_output(
            [result["python"], "-c", "import sample_strategy;print(sample_strategy.LABEL)"],
            text=True,
        ).strip()
        == "external"
    )
    installed = (
        tmp_path
        / "runtime/wheels"
        / manifest["source"]["wheel"]["sha256"]
        / "site/sample_strategy/__init__.py"
    )
    installed.write_text("raise AssertionError('changed strategy')")
    failed = subprocess.run(
        [result["python"], "-c", "import sample_strategy"], capture_output=True, text=True
    )
    assert failed.returncode != 0 and "immutable runtime layer differs" in failed.stderr
    assert "AssertionError" not in failed.stderr


def test_launch_rejects_changed_source_dependencies_and_bootstrap(tmp_path):
    from pathlib import Path

    from ohlryn.deployment import materialize_capsule

    source, manifest = capsule(tmp_path)
    result = materialize_capsule(source, tmp_path / "runtime", expected_digest=manifest["digest"])
    release = Path(result["release"])
    dependency = next(
        Path(result["dependency_environment"]).glob(
            "lib/python*/site-packages/packaging/__init__.py"
        )
    )
    for path in [
        release / "payload/workspace/strategies/sample.py",
        dependency,
        release / "receipt.json",
        release / "payload/bootstrap/host.pyz",
    ]:
        original = path.read_bytes()
        path.write_bytes(original + b"\n# changed\n")
        failed = subprocess.run(
            [result["python"], "-c", "print('executed')"], capture_output=True, text=True
        )
        assert failed.returncode != 0 and "executed" not in failed.stdout
        path.write_bytes(original)
    assert subprocess.check_output([result["ohlryn"]], text=True).strip() == "first"


def test_target_drift_and_wheel_tampering_fail_before_runtime_root_is_created(tmp_path):
    import pytest

    from ohlryn.deployment import canonical_bytes, digest, materialize_capsule, seal

    source, original = capsule(tmp_path)
    changed = json.loads(json.dumps(original))
    changed.pop("digest")
    deps = changed["dependencies"]
    deps["target"]["abi"] = "other-abi"
    deps["dependency_digest"] = digest({k: deps[k] for k in ("target", "extras", "packages")})
    changed = seal(changed)
    (source / "capsule.json").write_bytes(canonical_bytes(changed))
    with pytest.raises(subprocess.CalledProcessError):
        materialize_capsule(source, tmp_path / "runtime", expected_digest=changed["digest"])
    assert not (tmp_path / "runtime").exists()
    (source / "capsule.json").write_bytes(canonical_bytes(original))
    (source / "payload" / original["engine"]["wheel"]["path"]).write_bytes(b"tampered wheel")
    with pytest.raises(ValueError, match="digest mismatch"):
        materialize_capsule(source, tmp_path / "runtime", expected_digest=original["digest"])
    assert not (tmp_path / "runtime").exists()


def test_installed_graph_mismatch_cannot_publish_completion_or_launcher(tmp_path):
    import pytest

    from ohlryn.deployment import canonical_bytes, digest, materialize_capsule, seal

    source, manifest = capsule(tmp_path)
    manifest.pop("digest")
    deps = manifest["dependencies"]
    deps["packages"][0]["version"] = "==25.0"  # Export still installs the hashed packaging 26.0.
    deps["dependency_digest"] = digest({k: deps[k] for k in ("target", "extras", "packages")})
    manifest = seal(manifest)
    (source / "capsule.json").write_bytes(canonical_bytes(manifest))
    root = tmp_path / "runtime"
    with pytest.raises(subprocess.CalledProcessError):
        materialize_capsule(source, root, expected_digest=manifest["digest"])
    assert not list((root / "releases").iterdir())
    assert not list((root / "dependencies").glob("*/.complete.json"))


def test_ambient_pythonpath_cannot_replace_capsule_engine(tmp_path):
    import os

    from ohlryn.deployment import materialize_capsule

    source, manifest = capsule(tmp_path)
    result = materialize_capsule(source, tmp_path / "runtime", expected_digest=manifest["digest"])
    ambient = tmp_path / "ambient"
    (ambient / "ohlryn").mkdir(parents=True)
    (ambient / "ohlryn/__init__.py").write_text("raise AssertionError('ambient')")
    output = subprocess.check_output(
        [result["python"], "-c", "import ohlryn;print(ohlryn.LABEL)"],
        env=os.environ | {"PYTHONPATH": str(ambient)},
        cwd=ambient,
        text=True,
    )
    assert output.strip() == "first"


def test_dependency_startup_hooks_never_execute_before_verification(tmp_path):
    from pathlib import Path

    from ohlryn.deployment import materialize_capsule

    source, manifest = capsule(tmp_path)
    result = materialize_capsule(source, tmp_path / "runtime", expected_digest=manifest["digest"])
    site = next(Path(result["dependency_environment"]).glob("lib/python*/site-packages"))
    marker = tmp_path / "executed"
    hook = f"import pathlib; pathlib.Path({str(marker)!r}).touch()\n"
    (site / "sitecustomize.py").write_text(hook)
    (site / "injected.pth").write_text(hook)
    failed = subprocess.run([result["ohlryn"]], capture_output=True, text=True)
    assert failed.returncode != 0
    assert not marker.exists(), "Python startup hooks ran before layer verification"


def test_incompatible_strategy_python_requirement_prevents_publication(tmp_path):
    import pytest

    from ohlryn.deployment import EngineWheel, build_capsule, materialize_capsule, runtime_target

    engine = EngineWheel.from_path(wheel(tmp_path / "engine"), git_ref="a" * 40)
    strategy = wheel(tmp_path / "strategy", name="sample_strategy", requires_python=">=99")
    source = project(tmp_path / "project", engine.path)
    directory = tmp_path / "capsule"
    manifest = build_capsule(
        source,
        directory,
        engine=engine,
        target=runtime_target(),
        source_roots=[],
        strategy_wheel=strategy,
        documents=["strategy.json"],
    )
    root = tmp_path / "runtime"
    with pytest.raises(subprocess.CalledProcessError):
        materialize_capsule(directory, root, expected_digest=manifest["digest"])
    assert not list((root / "releases").glob("*/bin/python"))
    assert not list((root / "dependencies").glob("*/.complete.json"))
