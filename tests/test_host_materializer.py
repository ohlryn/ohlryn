import json
import subprocess
from functools import partial

import pytest
from _deployment_fixtures import INDEX_DEPENDENCY, project, reused_capsule
from _deployment_fixtures import wheel as _wheel

# A materialized environment is checked from inside itself with `packaging`, as
# every real engine depends on it. Installing that dependency is what these
# tests are about, and it comes from the public index.
pytestmark = [pytest.mark.network, pytest.mark.integration]
wheel = partial(_wheel, dependencies=(INDEX_DEPENDENCY,))


def _host_with_target(result, changes, *arguments):
    """Run the shipped, byte-checked bootstrap with a different OS probe."""
    import shlex
    from pathlib import Path

    command = shlex.split(Path(result["python"]).read_text().split("\n", 1)[1])[1:-1]
    code = command.index("-c") + 1
    command[code] = (
        "import sys;sys.path.insert(0,sys.argv[1]);import bootstrap.target as target;"
        "original=target.runtime_target;"
        f"target.runtime_target=lambda:original() | {changes!r};\n" + command[code]
    )
    command = command[: command.index("launch")] + list(arguments)
    return subprocess.run(command, capture_output=True, text=True)


def test_kernel_drift_restarts_and_inspects_existing_release_without_rewriting_it(tmp_path):
    from pathlib import Path

    from ohlryn.deployment import materialize_capsule

    source, manifest = capsule(tmp_path)
    root = tmp_path / "runtime"
    result = materialize_capsule(source, root, expected_digest=manifest["digest"])
    release = Path(result["release"])
    before = {name: (release / name).read_bytes() for name in ("capsule.json", "receipt.json")}
    changes = {"platform_release": "new-kernel", "platform_version": "new-build"}
    for arguments in (
        (
            "launch",
            "--release",
            str(release),
            "--digest",
            manifest["digest"],
            "--kind",
            "python",
            "--",
            "-c",
            "import ohlryn;print(ohlryn.LABEL)",
        ),
        ("inspect", "--release", str(release), "--digest", manifest["digest"]),
        (
            "materialize",
            "--capsule",
            str(source),
            "--root",
            str(root),
            "--digest",
            manifest["digest"],
            "--uv",
            "uv",
        ),
    ):
        restarted = _host_with_target(result, changes, *arguments)
        assert restarted.returncode == 0, restarted.stderr
        assert "kernel" in restarted.stderr
        for field, value in changes.items():
            assert field in restarted.stderr
            assert manifest["dependencies"]["target"][field] in restarted.stderr
            assert value in restarted.stderr
        assert "release integrity check failed" not in restarted.stderr
    assert {name: (release / name).read_bytes() for name in before} == before
    cold = _host_with_target(
        result,
        changes,
        "materialize",
        "--capsule",
        str(source),
        "--root",
        str(tmp_path / "cold"),
        "--digest",
        manifest["digest"],
        "--uv",
        "uv",
    )
    assert cold.returncode == 0, cold.stderr
    assert json.loads(cold.stdout)["receipt"]["target"] == manifest["dependencies"]["target"]
    clean = subprocess.run([result["python"], "-c", "pass"], capture_output=True, text=True)
    assert clean.returncode == 0 and clean.stderr == ""


def test_restart_rejects_every_non_kernel_target_change_and_unknown_fields(tmp_path):
    from ohlryn.deployment import materialize_capsule

    source, manifest = capsule(tmp_path)
    result = materialize_capsule(source, tmp_path / "runtime", expected_digest=manifest["digest"])
    target = manifest["dependencies"]["target"]
    for field in [*(target.keys() - {"platform_release", "platform_version"}), "unknown"]:
        failed = _host_with_target(
            result,
            {field: "incompatible"},
            "launch",
            "--release",
            result["release"],
            "--digest",
            manifest["digest"],
            "--kind",
            "python",
            "--",
            "-c",
            "print('executed')",
        )
        assert failed.returncode != 0, field
        assert "target interpreter/ABI/platform differs" in failed.stderr
        assert "executed" not in failed.stdout


def capsule(tmp_path, label="first"):
    from ohlryn.deployment import EngineWheel, build_capsule, read_artifact, runtime_target

    def build(root):
        engine = EngineWheel.from_path(
            wheel(root / ("engine-" + label), label),
            git_ref=("a" if label == "first" else "b") * 40,
        )
        build_capsule(
            project(root / ("project-" + label), engine.path),
            root / ("capsule-" + label),
            engine=engine,
            target=runtime_target(),
            source_roots=["workspace"],
            documents=["strategy.json"],
        )
        return root / ("capsule-" + label)

    output = reused_capsule(tmp_path / ("capsule-" + label), ("host", label), build)
    return output, read_artifact(output / "capsule.json")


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


def test_builds_materializing_into_one_root_at_once_share_its_environment(tmp_path):
    """Two candidate builds can start together against the store's one verify
    runtime: the root lock lets one install while the other waits, then reuses."""
    from concurrent.futures import ThreadPoolExecutor

    from ohlryn.deployment import materialize_capsule

    capsules = [capsule(tmp_path, "first"), capsule(tmp_path, "second")]
    root = tmp_path / "runtime"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda built: materialize_capsule(
                    built[0], root, expected_digest=built[1]["digest"]
                ),
                capsules,
            )
        )

    assert results[0]["dependency_environment"] == results[1]["dependency_environment"]
    assert sorted(result["dependency_cache_hit"] for result in results) == [False, True]
    assert len(list((root / "dependencies").iterdir())) == 1
    for result, label in zip(results, ["first", "second"], strict=True):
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
    # Put the root and the release back the way an earlier release left them:
    # unsealed, with the old version field.
    from ohlryn.deployment._host import _unseal

    _unseal(Path(before["release"]))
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
    from ohlryn.deployment._host import _unseal

    _unseal(venv)  # An environment interrupted before it was published was never sealed.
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
    # A restart is not a new deployment: it reports the difference and runs.
    restarted = subprocess.run([result["ohlryn"]], capture_output=True, text=True)
    assert "release integrity check failed" in restarted.stderr
    assert "changed site/ohlryn/cli.py" in restarted.stderr
    assert "AssertionError('tampered')" in restarted.stderr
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
    installed.chmod(0o644)
    installed.write_text("LABEL = 'changed strategy'")
    restarted = subprocess.run(
        [result["python"], "-c", "import sample_strategy;print(sample_strategy.LABEL)"],
        capture_output=True,
        text=True,
    )
    assert restarted.stdout.strip() == "changed strategy"
    assert "immutable runtime layer differs" in restarted.stderr


def test_launch_warns_on_changed_layers_but_rejects_changed_bootstrap(tmp_path):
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
    probe = "import os;print(os.environ.get('OHLRYN_RUNTIME_INTEGRITY_WARNING', ''))"
    for path in [
        release / "payload/workspace/strategies/sample.py",
        dependency,
        release / "receipt.json",
    ]:
        original = path.read_bytes()
        path.write_bytes(original + b"\n# changed\n")
        restarted = subprocess.run([result["python"], "-c", probe], capture_output=True, text=True)
        assert restarted.returncode == 0
        assert "release integrity check failed" in restarted.stderr
        assert restarted.stdout.strip(), "the running process was not told"
        path.write_bytes(original)
    # The bootstrap is the code doing the checking; it stays strict.
    bootstrap = release / "payload/bootstrap/host.pyz"
    original = bootstrap.read_bytes()
    bootstrap.write_bytes(original + b"\n# changed\n")
    failed = subprocess.run(
        [result["python"], "-c", "print('executed')"], capture_output=True, text=True
    )
    assert failed.returncode != 0 and "executed" not in failed.stdout
    bootstrap.write_bytes(original)
    clean = subprocess.run([result["python"], "-c", probe], capture_output=True, text=True)
    assert clean.stdout.strip() == "" and clean.stderr == ""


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
    site.chmod(0o755)
    (site / "sitecustomize.py").write_text(hook)
    (site / "injected.pth").write_text(hook)
    restarted = subprocess.run([result["ohlryn"]], capture_output=True, text=True)
    assert "added" in restarted.stderr and "injected.pth" in restarted.stderr
    assert not marker.exists(), "Python startup hooks ran in the runtime interpreter"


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


def test_published_layers_are_sealed_against_new_files(tmp_path):
    import os
    import stat
    from pathlib import Path

    from ohlryn.deployment import inspect_materialization, materialize_capsule

    source, manifest = capsule(tmp_path)
    root = tmp_path / "runtime"
    result = materialize_capsule(source, root, expected_digest=manifest["digest"])
    layers = [
        Path(result["release"]),
        Path(result["dependency_environment"]),
        root / "wheels" / manifest["engine"]["wheel"]["sha256"],
    ]
    for layer in layers:
        for directory, _, _ in os.walk(layer):
            if not Path(directory).is_symlink():
                assert not stat.S_IMODE(Path(directory).stat().st_mode) & 0o222, directory
    # Directory modes are not part of the record, so sealing never trips the check.
    assert inspect_materialization(result["release"])["receipt"] == result["receipt"]
    # And a second deployment of the same capsule still reuses everything.
    assert materialize_capsule(source, root, expected_digest=manifest["digest"])[
        "dependency_cache_hit"
    ]


def test_a_bytecode_cache_left_in_a_layer_is_not_a_difference(tmp_path):
    from pathlib import Path

    from ohlryn.deployment import inspect_materialization, materialize_capsule

    source, manifest = capsule(tmp_path)
    result = materialize_capsule(source, tmp_path / "runtime", expected_digest=manifest["digest"])
    site = next(Path(result["dependency_environment"]).glob("lib/python*/site-packages/packaging"))
    cache = site / "__pycache__"
    recorded = sorted(cache.iterdir())  # compiled when the environment was installed
    cache.chmod(0o755)
    stray = cache / "stray.cpython-312.pyc"
    stray.write_bytes(b"stale")
    cache.chmod(0o555)
    assert inspect_materialization(result["release"])["receipt"] == result["receipt"]
    assert not stray.exists()
    assert sorted(cache.iterdir()) == recorded
    clean = subprocess.run([result["ohlryn"]], capture_output=True, text=True)
    assert clean.stdout.strip() == "first" and clean.stderr == ""
    # Anything that is not a bytecode cache is still a difference.
    site.chmod(0o755)
    (site / "stray.py").write_text("")
    import pytest

    with pytest.raises(subprocess.CalledProcessError):
        inspect_materialization(result["release"])


def test_launched_children_inherit_no_bytecode_writes(tmp_path):
    from ohlryn.deployment import materialize_capsule

    source, manifest = capsule(tmp_path)
    result = materialize_capsule(source, tmp_path / "runtime", expected_digest=manifest["digest"])
    output = subprocess.check_output(
        [result["python"], "-c", "import os;print(os.environ['PYTHONDONTWRITEBYTECODE'])"],
        text=True,
    )
    assert output.strip() == "1"


def test_launch_still_refuses_a_release_outside_its_managed_root(tmp_path):
    from pathlib import Path

    from ohlryn.deployment import materialize_capsule

    source, manifest = capsule(tmp_path)
    root = tmp_path / "runtime"
    result = materialize_capsule(source, root, expected_digest=manifest["digest"])
    owner = root / ".owner.json"
    original = owner.read_bytes()
    owner.unlink()
    owner.write_text('{"kind": "someone-else"}')
    failed = subprocess.run(
        [result["python"], "-c", "print('executed')"], capture_output=True, text=True
    )
    assert failed.returncode != 0 and "executed" not in failed.stdout
    assert "unmanaged runtime root" in failed.stderr
    owner.unlink()
    owner.write_bytes(original)
    assert Path(result["release"]).exists()


def test_the_dependency_environment_is_compiled_once_and_its_bytecode_recorded(tmp_path):
    from pathlib import Path

    from ohlryn.deployment import inspect_materialization, materialize_capsule

    source, manifest = capsule(tmp_path)
    result = materialize_capsule(source, tmp_path / "runtime", expected_digest=manifest["digest"])
    environment = Path(result["dependency_environment"])
    recorded = json.loads((environment / ".complete.json").read_bytes())["files"]
    compiled = [name for name in recorded if "/packaging/__pycache__/" in name]
    assert compiled and all(name.endswith(".pyc") for name in compiled)
    # A launch reads them and leaves them in place: they are part of the layer.
    assert subprocess.check_output([result["ohlryn"]], text=True).strip() == "first"
    assert inspect_materialization(result["release"])["receipt"] == result["receipt"]
    assert all((environment / name).is_file() for name in compiled)


def test_a_check_leases_its_release_and_releasing_keeps_it_for_the_next_build(tmp_path):
    import shutil
    import sys
    from pathlib import Path

    from ohlryn.deployment.materialize import bootstrap_command

    source, manifest = capsule(tmp_path)
    root = tmp_path / "verify-runtime"
    lease = "c" * 32

    def bootstrap(*arguments):
        command = bootstrap_command(
            source, expected_digest=manifest["digest"], python=sys.executable, arguments=arguments
        )
        return json.loads(subprocess.check_output(command, text=True, stderr=subprocess.PIPE))

    uv = shutil.which("uv")
    materialized = bootstrap(
        "materialize", "--capsule", str(source), "--root", str(root),
        "--digest", manifest["digest"], "--uv", uv, "--lease", lease,
    )  # fmt: skip
    leased = json.loads((root / "leases" / f"{lease}.json").read_bytes())
    assert leased == {"capsule_digest": manifest["digest"]}

    released = bootstrap("release", "--root", str(root), "--lease", lease)

    assert released["removed"] == {"releases": 0, "wheels": 0, "dependencies": 0}
    assert not (root / "leases" / f"{lease}.json").exists()
    assert Path(materialized["release"]).is_dir()
    again = bootstrap(
        "materialize", "--capsule", str(source), "--root", str(root),
        "--digest", manifest["digest"], "--uv", uv, "--lease", "d" * 32,
    )  # fmt: skip
    assert again["dependency_cache_hit"] is True


def test_a_release_whose_layer_was_removed_is_materialized_again_not_just_inspected(tmp_path):
    import shutil
    from pathlib import Path

    from ohlryn.deployment import inspect_materialization, materialize_capsule
    from ohlryn.deployment._host import _unseal

    source, manifest = capsule(tmp_path)
    root = tmp_path / "runtime"
    first = materialize_capsule(source, root, expected_digest=manifest["digest"])
    wheel = root / "wheels" / manifest["engine"]["wheel"]["sha256"]
    _unseal(wheel)
    shutil.rmtree(wheel)

    again = materialize_capsule(source, root, expected_digest=manifest["digest"])

    assert again["receipt"] == first["receipt"]
    assert (wheel / ".complete.json").is_file()
    assert inspect_materialization(again["release"])["receipt"] == first["receipt"]
    assert Path(again["release"]).is_dir()


def _built_before_bytecode(source, output):
    """The same capsule as a CLI before the bytecode marker would have sealed it."""
    import shutil

    from ohlryn.deployment import read_artifact, seal
    from ohlryn.deployment.integrity import canonical_bytes

    shutil.copytree(source, output)
    capsule = read_artifact(source / "capsule.json")
    unsigned = {key: value for key, value in capsule.items() if key != "digest"}
    dependencies = {k: v for k, v in capsule["dependencies"].items() if k != "bytecode"}
    old = seal({**unsigned, "dependencies": dependencies})
    (output / "capsule.json").write_bytes(canonical_bytes(old))
    return output, old


def test_a_new_capsule_gets_its_own_compiled_environment_beside_an_old_one(tmp_path):
    from pathlib import Path

    from ohlryn.deployment import collect_garbage, inspect_materialization, materialize_capsule

    source, marked = capsule(tmp_path)
    assert marked["dependencies"]["bytecode"] == "compiled"
    old_source, old = _built_before_bytecode(source, tmp_path / "old-capsule")
    root = tmp_path / "runtime"

    before = materialize_capsule(old_source, root, expected_digest=old["digest"])
    old_environment = Path(before["dependency_environment"])
    old_record = (old_environment / ".complete.json").read_bytes()

    after = materialize_capsule(source, root, expected_digest=marked["digest"])
    new_environment = Path(after["dependency_environment"])

    # Installed once for the marked capsule, not taken over from the old one.
    assert new_environment != old_environment
    assert after["dependency_cache_hit"] is False
    recorded = json.loads((new_environment / ".complete.json").read_bytes())["files"]
    assert any(name.endswith(".pyc") for name in recorded)
    # The old environment and its release are exactly as they were.
    assert (old_environment / ".complete.json").read_bytes() == old_record
    assert inspect_materialization(before["release"])["receipt"] == before["receipt"]
    assert subprocess.check_output([before["ohlryn"]], text=True).strip() == "first"
    assert subprocess.check_output([after["ohlryn"]], text=True).strip() == "first"

    # Collection protects each release's own environment by its own key.
    collect_garbage(root, min_age_seconds=0, protected_capsules=frozenset({marked["digest"]}))
    assert not Path(before["release"]).exists() and not old_environment.exists()
    assert new_environment.is_dir()
    assert inspect_materialization(after["release"])["receipt"] == after["receipt"]
