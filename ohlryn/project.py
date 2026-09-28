"""Discover an authored Ohlryn project and resolve its paths once."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement


@dataclass(frozen=True, slots=True)
class OhlrynProject:
    root: Path
    strategies: Path
    data: Path
    manifest: Path
    dependencies: tuple[str, ...]


def find_project(anchor: Path) -> OhlrynProject | None:
    """Use the nearest ohlryn.toml; relative paths belong to that file."""

    anchor = Path(anchor).resolve()
    directory = anchor if anchor.is_dir() else anchor.parent
    for root in (directory, *directory.parents):
        manifest = root / "ohlryn.toml"
        if not manifest.is_file():
            continue
        try:
            with manifest.open("rb") as stream:
                document = tomllib.load(stream)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ValueError(f"cannot read project settings {manifest}: {exc}") from exc
        if set(document) - {"schema_version", "paths", "runtime"}:
            raise ValueError("ohlryn.toml has an unknown top-level field")
        if type(document.get("schema_version")) is not int or document["schema_version"] != 1:
            raise ValueError("ohlryn.toml schema_version must be 1")
        paths = document.get("paths", {})
        if not isinstance(paths, dict) or set(paths) - {"strategies", "data"}:
            raise ValueError("ohlryn.toml paths must contain only strategies and data")
        strategies = _path(root, paths.get("strategies", "strategies"), "strategies")
        if not strategies.is_relative_to(root):
            raise ValueError("ohlryn.toml strategies must stay inside the project")
        if strategies == root:
            raise ValueError("ohlryn.toml strategies must name a directory inside the project")
        data = _path(root, paths.get("data", "data"), "data")
        runtime = document.get("runtime", {})
        if not isinstance(runtime, dict) or set(runtime) - {"dependencies"}:
            raise ValueError("ohlryn.toml runtime must contain only dependencies")
        dependencies = runtime.get("dependencies", [])
        if not isinstance(dependencies, list) or any(
            not isinstance(item, str) for item in dependencies
        ):
            raise ValueError("ohlryn.toml runtime.dependencies must be an array of requirements")
        try:
            parsed = [Requirement(item) for item in dependencies]
        except InvalidRequirement as exc:
            raise ValueError(f"ohlryn.toml runtime dependency is invalid: {exc}") from exc
        if any(item.name.lower().replace("_", "-") == "ohlryn" or item.url for item in parsed):
            raise ValueError(
                "ohlryn.toml runtime dependencies require index packages other than ohlryn"
            )
        return OhlrynProject(root, strategies, data, manifest, tuple(dependencies))
    return None


def _path(root: Path, value: object, name: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"ohlryn.toml paths.{name} must be a non-empty path")
    path = Path(value)
    if name == "strategies" and path.is_absolute():
        raise ValueError("ohlryn.toml strategies must be relative to the project")
    return (root / path).resolve()
