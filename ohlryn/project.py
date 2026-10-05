"""Discover an authored Ohlryn project and resolve its paths once."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement


class ProjectSettingsError(ValueError):
    """An authored ohlryn.toml cannot be used as stated."""


#: Where a project keeps its Rust strategy crate unless ``[paths] rust`` says.
DEFAULT_RUST_CRATE = "crates/strategies"


@dataclass(frozen=True, slots=True)
class OhlrynProject:
    root: Path
    strategies: Path
    data: Path | None
    manifest: Path
    dependencies: tuple[str, ...]
    storage_root: Path | None = None
    #: The Rust strategy crate folder, which ``ohlryn init`` makes the
    #: provider's Python package too; ``rust_declared`` says whether
    #: ``[paths] rust`` named it or it is the default.
    rust: Path | None = None
    rust_declared: bool = False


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
            raise ProjectSettingsError(f"cannot read project settings {manifest}: {exc}") from exc
        if set(document) - {"schema_version", "paths", "runtime"}:
            raise ProjectSettingsError("ohlryn.toml has an unknown top-level field")
        paths = document.get("paths", {})
        if not isinstance(paths, dict) or set(paths) - {"strategies", "data", "root", "rust"}:
            raise ProjectSettingsError(
                "ohlryn.toml paths must contain only strategies, data, root and rust"
            )
        strategies = _path(root, paths.get("strategies", "strategies"), "strategies")
        if not strategies.is_relative_to(root):
            raise ProjectSettingsError("ohlryn.toml strategies must stay inside the project")
        if strategies == root:
            raise ProjectSettingsError(
                "ohlryn.toml strategies must name a directory inside the project"
            )
        rust = _path(root, paths.get("rust", DEFAULT_RUST_CRATE), "rust")
        if not rust.is_relative_to(root) or rust == root:
            raise ProjectSettingsError("ohlryn.toml rust must name a directory inside the project")
        data = _path(root, paths["data"], "data") if "data" in paths else None
        storage_root = _storage_root(paths["root"]) if "root" in paths else None
        runtime = document.get("runtime", {})
        if not isinstance(runtime, dict) or set(runtime) - {"dependencies"}:
            raise ProjectSettingsError("ohlryn.toml runtime must contain only dependencies")
        dependencies = runtime.get("dependencies", [])
        if not isinstance(dependencies, list) or any(
            not isinstance(item, str) for item in dependencies
        ):
            raise ProjectSettingsError(
                "ohlryn.toml runtime.dependencies must be an array of requirements"
            )
        try:
            parsed = [Requirement(item) for item in dependencies]
        except InvalidRequirement as exc:
            raise ProjectSettingsError(f"ohlryn.toml runtime dependency is invalid: {exc}") from exc
        if any(item.name.lower().replace("_", "-") == "ohlryn" or item.url for item in parsed):
            raise ProjectSettingsError(
                "ohlryn.toml runtime dependencies require index packages other than ohlryn"
            )
        return OhlrynProject(
            root,
            strategies,
            data,
            manifest,
            tuple(dependencies),
            storage_root,
            rust=rust,
            rust_declared="rust" in paths,
        )
    return None


def _path(root: Path, value: object, name: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ProjectSettingsError(f"ohlryn.toml paths.{name} must be a non-empty path")
    path = Path(value)
    if name in {"strategies", "rust"} and path.is_absolute():
        raise ProjectSettingsError(f"ohlryn.toml {name} must be relative to the project")
    return (root / path).resolve()


def _storage_root(value: object) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ProjectSettingsError("ohlryn.toml paths.root must be a non-empty absolute path")
    path = Path(value)
    resolved = path.resolve() if path.is_absolute() else path
    if not path.is_absolute() or resolved == Path(path.anchor):
        raise ProjectSettingsError(
            "ohlryn.toml paths.root must be an absolute path below the filesystem root"
        )
    return resolved
