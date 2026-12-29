"""Lock a candidate's runtime to the package versions its strategy project tested."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from ohlryn.application.live.candidate_progress import CandidateProgress
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.deployment.bootstrap import uv_environment

__all__ = [
    "ProjectLock",
    "lock_candidate_runtime",
    "read_project_lock",
    "require_project_versions",
]

ENGINE = "ohlryn"


@dataclass(frozen=True)
class ProjectLock:
    """The package versions a strategy project's ``uv.lock`` names.

    ``pins`` are those from a package index, as constraints for another
    resolution. ``elsewhere`` names the packages locked to a Git commit or a
    local path, which a candidate cannot install.
    """

    project: Path
    requires_python: str
    pins: tuple[str, ...]
    versions: frozenset[tuple[str, str]]
    elsewhere: frozenset[str]


def read_project_lock(project: Path) -> ProjectLock | None:
    """The project's lock, refused when stale; ``None`` for a project without one."""

    path = project / "uv.lock"
    if not path.exists():
        return None
    if not (project / "pyproject.toml").is_file():
        raise LiveConfigError(f"{path} has no pyproject.toml beside it to check it against")
    checked = _uv("lock", "--check", "--directory", str(project))
    if checked.returncode == 1 and "needs to be updated" in checked.stderr:
        raise LiveConfigError(
            f"uv.lock does not match pyproject.toml in {project}\n"
            "Run `uv lock` there, test the project with the updated lock and commit both files"
        )
    if checked.returncode:
        raise LiveConfigError(f"cannot check {path}:\n{checked.stderr.strip()}")
    document = tomllib.loads(path.read_text(encoding="utf-8"))
    packages = [item for item in document.get("package", []) if item["name"] != ENGINE]
    published = [item for item in packages if "registry" in item["source"]]
    return ProjectLock(
        project=project,
        requires_python=document["requires-python"],
        pins=tuple(_pin(item) for item in published),
        versions=frozenset((item["name"], item["version"]) for item in published),
        elsewhere=frozenset(item["name"] for item in packages if "registry" not in item["source"]),
    )


def lock_candidate_runtime(
    directory: Path,
    source: str,
    dependencies: tuple[str, ...],
    *,
    project_lock: ProjectLock | None = None,
    progress: CandidateProgress | None = None,
) -> Path:
    """Resolve an immutable dependency closure without changing the strategy project."""

    activity = (
        "Locking target dependencies to the project's uv.lock"
        if project_lock
        else "Choosing target dependency versions (project has no uv.lock)"
    )
    if progress:
        progress.event({"activity": activity, "status": "step"})
    else:
        print(f"candidate: {activity}", file=sys.stderr, flush=True)
    directory.mkdir()
    requirements = [f"{ENGINE}[deploy] @ {source}", *dependencies]
    requires_python = project_lock.requires_python if project_lock else ">=3.12"
    constraints = (
        f"\n[tool.uv]\nconstraint-dependencies = {_toml_array(project_lock.pins)}"
        if project_lock
        else ""
    )
    (directory / "pyproject.toml").write_text(
        '[project]\nname = "ohlryn-candidate-runtime"\nversion = "0.0.0"\n'
        f"requires-python = {json.dumps(requires_python)}\n"
        f"dependencies = {_toml_array(requirements)}{constraints}",
        encoding="utf-8",
    )
    locked = _uv("--no-config", "lock", "--directory", str(directory), environment=uv_environment())
    if progress:
        for line in locked.stderr.splitlines():
            progress.log(line)
    if locked.returncode:
        reason = locked.stderr.strip()
        if project_lock is None:
            raise LiveConfigError(f"cannot lock target dependencies:\n{reason}")
        raise LiveConfigError(
            f"the versions in {project_lock.project / 'uv.lock'} cannot run this candidate:\n"
            f"{reason}\n"
            "Pin the project's Ohlryn to the commit this candidate uses, run `uv lock`, "
            "test the project and commit both files"
        )
    return directory


def require_project_versions(
    project_lock: ProjectLock,
    capsules: Iterable[Mapping[str, Any]],
    *,
    runtime: Path,
    dependencies: Sequence[str],
) -> None:
    """Refuse capsules holding any package version the project's lock does not name."""

    graphs = [capsule["dependencies"] for capsule in capsules]
    supported = SpecifierSet(project_lock.requires_python)
    for python in sorted({graph["target"]["python_full_version"] for graph in graphs}):
        if not supported.contains(python, prereleases=True):
            raise LiveConfigError(
                f"uv.lock covers Python {project_lock.requires_python}, "
                f"but this candidate runs on Python {python}\n"
                "Change requires-python in pyproject.toml, run `uv lock`, "
                "test the project and commit both files"
            )
    needed = {
        (package["name"], package["version"].removeprefix("=="))
        for graph in graphs
        for package in graph["packages"]
    }
    unlocked = {name for name, _ in needed - project_lock.versions}
    elsewhere = unlocked & project_lock.elsewhere
    missing = unlocked - elsewhere
    problems = []
    if elsewhere:
        problems.append(
            "uv.lock takes these packages from Git or a local path, "
            f"but a candidate installs only published ones:\n{_names(elsewhere)}\n"
            "Lock a published version of each"
        )
    if missing:
        commands = _commands_adding(missing, runtime, dependencies)
        problems.append(
            f"uv.lock has no version for packages this candidate needs ({len(missing)}):\n"
            f"{_names(missing)}\n"
            f"Add them in {project_lock.project}, test the project "
            "and commit pyproject.toml and uv.lock:\n" + "\n".join(commands)
        )
    if problems:
        raise LiveConfigError("\n".join(problems))


def _commands_adding(missing: set[str], runtime: Path, dependencies: Sequence[str]) -> list[str]:
    packages = tomllib.loads((runtime / "uv.lock").read_text(encoding="utf-8"))["package"]
    for_engine = missing & _closure(packages, ENGINE)
    commands = []
    if for_engine:
        commands.append(
            f'uv add "{ENGINE}[deploy]"   '
            "(already there? pin the project's Ohlryn to the commit this candidate uses)"
        )
    for dependency in dependencies:
        name = canonicalize_name(Requirement(dependency).name)
        if (missing - for_engine) & _closure(packages, name) or name in missing:
            commands.append(f"uv add {json.dumps(dependency, ensure_ascii=False)}")
    return commands


def _closure(packages: Sequence[Mapping[str, Any]], root: str) -> set[str]:
    needs: dict[str, set[str]] = {}
    for package in packages:
        groups = [
            package.get("dependencies", []),
            *package.get("optional-dependencies", {}).values(),
        ]
        needs.setdefault(package["name"], set()).update(
            item["name"] for group in groups for item in group
        )
    reached: set[str] = set()
    pending = [root]
    while pending:
        name = pending.pop()
        if name not in reached:
            reached.add(name)
            pending.extend(needs.get(name, ()))
    return reached


def _pin(package: Mapping[str, Any]) -> str:
    pin = f"{package['name']}=={package['version']}"
    markers = package.get("resolution-markers")
    return f"{pin} ; {' or '.join(f'({marker})' for marker in markers)}" if markers else pin


def _names(names: Iterable[str]) -> str:
    return textwrap.fill(
        ", ".join(sorted(names)), width=88, break_long_words=False, break_on_hyphens=False
    )


def _toml_array(items: Iterable[str]) -> str:
    return "[\n" + "".join(f"  {json.dumps(item, ensure_ascii=False)},\n" for item in items) + "]\n"


def _uv(
    *arguments: str, environment: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["uv", *arguments], capture_output=True, text=True, env=environment, check=False
        )
    except FileNotFoundError as exc:
        raise LiveConfigError("candidate build needs uv to lock runtime dependencies") from exc
