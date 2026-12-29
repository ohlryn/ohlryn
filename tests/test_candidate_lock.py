from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path

import pytest
from _deployment_fixtures import wheel

from ohlryn.application.live.candidate_lock import (
    ProjectLock,
    lock_candidate_runtime,
    read_project_lock,
    require_project_versions,
)
from ohlryn.application.live.errors import LiveConfigError


def _strategy_project(root: Path, dependencies: str, *, sources: str = "") -> Path:
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '[project]\nname = "sample"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'
        f"dependencies = {dependencies}\n[tool.uv]\npackage = false\n{sources}"
    )
    subprocess.run(["uv", "lock", "--directory", str(root)], check=True, capture_output=True)
    return root


def _capsule(packages: dict[str, str], *, python: str = "3.12.9") -> dict:
    return {
        "dependencies": {
            "target": {"python_full_version": python},
            "packages": [
                {"name": name, "version": f"=={version}"} for name, version in packages.items()
            ],
        }
    }


def _project_lock(tmp_path: Path, versions: dict[str, str], *, elsewhere=()) -> ProjectLock:
    return ProjectLock(
        project=tmp_path,
        requires_python=">=3.12,<3.14",
        pins=(),
        versions=frozenset(versions.items()),
        elsewhere=frozenset(elsewhere),
    )


def _resolved_runtime(directory: Path) -> Path:
    directory.mkdir()
    (directory / "uv.lock").write_text(
        '[[package]]\nname = "ohlryn"\ndependencies = [{ name = "shared" }]\n'
        '[package.optional-dependencies]\ndeploy = [{ name = "socket" }]\n'
        '[[package]]\nname = "shared"\n'
        '[[package]]\nname = "socket"\ndependencies = [{ name = "frames" }]\n'
        '[[package]]\nname = "frames"\n'
        '[[package]]\nname = "signals"\ndependencies = [{ name = "waves" }]\n'
        '[[package]]\nname = "waves"\n'
    )
    return directory


def test_a_project_without_a_lock_has_no_versions_to_follow(tmp_path: Path) -> None:
    assert read_project_lock(tmp_path) is None


def test_a_lock_that_no_longer_matches_pyproject_is_refused(tmp_path: Path) -> None:
    project = _strategy_project(tmp_path / "project", "[]")
    assert read_project_lock(project) is not None
    engine = wheel(tmp_path / "wheel")
    declared = (project / "pyproject.toml").read_text()
    (project / "pyproject.toml").write_text(
        declared.replace("dependencies = []", f'dependencies = ["ohlryn @ {engine.as_uri()}"]')
    )
    locked = (project / "uv.lock").read_bytes()

    with pytest.raises(LiveConfigError, match="uv.lock does not match pyproject.toml"):
        read_project_lock(project)

    assert (project / "uv.lock").read_bytes() == locked


def test_every_missing_package_and_how_to_add_it_are_reported_at_once(tmp_path: Path) -> None:
    lock = _project_lock(tmp_path, {"shared": "1.0"})
    server = _capsule({"shared": "1.0", "socket": "2.0", "frames": "3.0"})
    local = _capsule({"shared": "1.0", "socket": "2.0", "signals": "4.0", "waves": "5.0"})

    with pytest.raises(LiveConfigError) as refusal:
        require_project_versions(
            lock,
            (server, local),
            runtime=_resolved_runtime(tmp_path / "runtime"),
            dependencies=("Signals>=4",),
        )

    message = str(refusal.value)
    assert "frames, signals, socket, waves" in message
    assert 'uv add "ohlryn[deploy]"' in message
    assert 'uv add "Signals>=4"' in message


def test_a_package_the_project_takes_from_git_is_not_replaced_by_a_published_one(
    tmp_path: Path,
) -> None:
    lock = _project_lock(tmp_path, {}, elsewhere=("signals",))

    with pytest.raises(LiveConfigError, match="Git or a local path.*\nsignals\n"):
        require_project_versions(
            lock,
            (_capsule({"signals": "4.0"}),),
            runtime=_resolved_runtime(tmp_path / "runtime"),
            dependencies=("signals",),
        )


def test_a_target_python_the_lock_does_not_cover_is_refused(tmp_path: Path) -> None:
    with pytest.raises(LiveConfigError, match="runs on Python 3.14.1"):
        require_project_versions(
            _project_lock(tmp_path, {}),
            (_capsule({}), _capsule({}, python="3.14.1")),
            runtime=_resolved_runtime(tmp_path / "runtime"),
            dependencies=(),
        )


@pytest.mark.network
@pytest.mark.integration
def test_a_candidate_takes_the_older_version_the_project_locked(tmp_path: Path) -> None:
    engine = wheel(tmp_path / "wheel", dependencies=("packaging>=24",))
    project = _strategy_project(
        tmp_path / "project",
        '["ohlryn", "packaging==24.1"]',
        sources=f'[tool.uv.sources]\nohlryn = {{ path = "{engine}" }}\n',
    )

    runtime = lock_candidate_runtime(
        tmp_path / "runtime", engine.as_uri(), (), project_lock=read_project_lock(project)
    )

    packages = tomllib.loads((runtime / "uv.lock").read_text())["package"]
    assert [item["version"] for item in packages if item["name"] == "packaging"] == ["24.1"]
