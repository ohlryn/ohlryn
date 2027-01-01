"""Build a strategy project into its ``rust`` backtest provider.

A strategy project keeps its Rust strategies in one crate that depends on
``ohlryn-provider`` and declares ``pub const STRATEGIES: &[Strategy]``. The
crate folder is also the provider package: its ``pyproject.toml`` marks it
with::

    [tool.ohlryn.provider]
    name = "my-strategies"

and its ``[project]`` table is the provider's name, version and dependencies.
The project's ``ohlryn.toml`` names the folder (``[paths] rust``). Everything else -- the Python
extension crate, its maturin settings and the provider module -- is generated
here, in a directory of its own under the crate's Cargo target directory, for
one build. ``ohlryn.provider_backend`` builds it as the project's PEP 517
backend (``uv sync`` installs it), and ``ohlryn provider build`` builds it from
the CLI. The PyO3 and maturin versions are Ohlryn's. See docs/rust-providers.md.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit, urlunsplit

from packaging.version import InvalidVersion, Version

# The PyO3 the generated extension compiles against. It must be the one
# crates/ohlryn-provider/Cargo.toml requires, so that both share one PyO3.
PYO3_REQUIREMENT = "0.25"
MATURIN_REQUIREMENT = "maturin>=1.9,<2"
ENTRY_POINT_GROUP = "ohlryn.backtest.backends.v1"
_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
# `[project]` fields copied into the provider's metadata. A field that names a
# file (readme, license files) would not resolve from the generated directory.
_PROJECT_FIELDS = (
    "name",
    "version",
    "description",
    "requires-python",
    "license",
    "authors",
    "maintainers",
    "keywords",
    "classifiers",
    "urls",
    "dependencies",
    "optional-dependencies",
    "scripts",
    "gui-scripts",
    "entry-points",
)


class ProviderBuildError(Exception):
    """A provider build that cannot proceed, with what to change."""


@dataclass(frozen=True)
class ProviderSettings:
    """A provider crate folder's ``[project]`` and ``[tool.ohlryn.provider]``."""

    project: Path
    name: str
    crate: Path
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def distribution(self) -> str:
        return str(self.metadata["name"])

    @property
    def version(self) -> str:
        return str(self.metadata["version"])


@dataclass(frozen=True)
class StrategyCrate:
    """What Cargo resolves for the strategy crate."""

    package: str
    version: str
    manifest: Path
    workspace_root: Path
    target_directory: Path
    provider_dependency: dict[str, Any]
    # The Ohlryn whose crates the build compiles (``running_ohlryn_build`` form).
    ohlryn_build: str = ""
    # Every local package the build compiles besides Ohlryn's own.
    local_packages: tuple[Path, ...] = ()


def read_settings(project: Path) -> ProviderSettings:
    pyproject = project / "pyproject.toml"
    try:
        document = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ProviderBuildError(f"{pyproject} does not exist") from None
    except tomllib.TOMLDecodeError as exc:
        raise ProviderBuildError(f"{pyproject} is not valid TOML: {exc}") from exc
    table = document.get("tool", {}).get("ohlryn", {}).get("provider")
    if not isinstance(table, dict):
        raise ProviderBuildError(
            f"{pyproject} has no [tool.ohlryn.provider] table marking a provider crate"
        )
    unknown = set(table) - {"name"}
    if unknown:
        raise ProviderBuildError(f"[tool.ohlryn.provider] has unknown keys: {sorted(unknown)}")
    metadata = document.get("project")
    if not isinstance(metadata, dict) or metadata.get("dynamic"):
        raise ProviderBuildError(f"{pyproject} needs a static [project] table: the provider's")
    distribution, version = metadata.get("name"), metadata.get("version")
    if not isinstance(distribution, str) or not _NAME.fullmatch(distribution):
        raise ProviderBuildError("[project] name must be a package name")
    if not isinstance(version, str):
        raise ProviderBuildError("[project] version must be stated")
    try:
        Version(version)
    except InvalidVersion:
        raise ProviderBuildError(f"[project] version {version} is not a PEP 440 version") from None
    name = table.get("name", distribution)
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ProviderBuildError(
            "[tool.ohlryn.provider] name (default: [project] name) must be a package name"
        )
    # The provider package is the crate folder itself: nothing else names
    # where the crate is, so the two cannot disagree.
    crate_dir = project.resolve()
    if not (crate_dir / "Cargo.toml").is_file():
        raise ProviderBuildError(f"{crate_dir} has no Cargo.toml")
    copied = {key: metadata[key] for key in _PROJECT_FIELDS if key in metadata}
    return ProviderSettings(project=project.resolve(), name=name, crate=crate_dir, metadata=copied)


def _cargo_metadata(cargo: str, manifest: Path) -> dict[str, Any]:
    result = subprocess.run(
        [cargo, "metadata", "--format-version", "1", "--manifest-path", str(manifest)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise ProviderBuildError(f"cargo metadata failed for {manifest}:\n{result.stderr.strip()}")
    return json.loads(result.stdout)  # type: ignore[no-any-return]


_OHLRYN_PACKAGES = frozenset({"ohlryn-provider", "ohlryn-engine"})


def dependency_from_source(package: Mapping[str, Any]) -> dict[str, Any]:
    """A Cargo dependency on the ``ohlryn-provider`` the strategy crate resolved.

    The generated crate must link the same ``ohlryn-provider`` the strategy
    crate does, or the strategy types would come from two crates. Cargo tells
    two Git dependencies apart by how they are written, so the reference is
    copied as the strategy crate states it -- ``rev``, ``tag`` or ``branch`` --
    and the copied ``Cargo.lock`` keeps it on the same commit. A path source is
    named by its directory.
    """

    source = package.get("source")
    if source is None:
        return {"path": str(Path(package["manifest_path"]).parent)}
    if source.startswith("git+"):
        url = source[len("git+") :].partition("#")[0]
        parts = urlsplit(url)
        dependency: dict[str, Any] = {"git": urlunsplit(parts._replace(query="", fragment=""))}
        for key, values in parse_qs(parts.query).items():
            if key in {"rev", "tag", "branch"}:
                dependency[key] = values[0]
        return dependency
    if source.startswith(("registry+", "sparse+")):
        return {"version": f"={package['version']}"}
    raise ProviderBuildError(f"cannot depend on ohlryn-provider from source {source}")


def _package_files(directory: Path) -> list[Path]:
    """What Cargo compiles a package from: its manifest, build script and src tree."""

    files = [directory / "Cargo.toml"]
    if (directory / "build.rs").is_file():
        files.append(directory / "build.rs")
    files += sorted(path for path in (directory / "src").rglob("*") if path.is_file())
    return files


def _digest(prefix: bytes, root: Path, files: list[Path]) -> str:
    """SHA-256 of ``files`` by name and content; a file outside ``root`` (a path
    dependency beyond the workspace) is named by its absolute path."""

    def label(path: Path) -> str:
        return (path.relative_to(root) if path.is_relative_to(root) else path).as_posix()

    digest = hashlib.sha256(prefix)
    for name, path in sorted((label(path), path) for path in files):
        digest.update(name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def checkout_build(checkout: Path) -> str:
    """Which Ohlryn a checkout's Rust crates are: a digest of their sources.

    A checkout -- editable, or named by a path dependency -- has no commit that
    covers its working tree, so its engine and provider crate sources stand in.
    """

    files: list[Path] = []
    for crate in ("ohlryn-engine", "ohlryn-provider"):
        files += _package_files(checkout / "crates" / crate)
    return "source:" + _digest(b"ohlryn.native.crates.v1\0", checkout, files)


def package_build(package: Mapping[str, Any]) -> str:
    """Which Ohlryn a resolved ``ohlryn-provider`` or ``ohlryn-engine`` package is.

    A Git source by the commit Cargo resolved it to, a local one by the crate
    sources of the checkout holding it.
    """

    source = package.get("source")
    if source is None:
        # crates/<crate>/Cargo.toml inside the checkout.
        return checkout_build(Path(package["manifest_path"]).parent.parent.parent)
    if source.startswith("git+"):
        return "git:" + source.partition("#")[2]
    return f"version:{package['version']}"


def inspect_crate(crate_dir: Path, *, cargo: str = "cargo") -> StrategyCrate:
    manifest = (crate_dir / "Cargo.toml").resolve()
    metadata = _cargo_metadata(cargo, manifest)
    packages = metadata["packages"]
    own = [package for package in packages if Path(package["manifest_path"]) == manifest]
    if len(own) != 1:
        raise ProviderBuildError(f"cargo metadata does not list the package at {manifest}")
    (package,) = own
    if not any(
        "lib" in target["kind"] or "rlib" in target["kind"] for target in package["targets"]
    ):
        raise ProviderBuildError(f"{package['name']} has no library target to export STRATEGIES")
    depends = {dependency["name"] for dependency in package["dependencies"]}
    providers = [candidate for candidate in packages if candidate["name"] == "ohlryn-provider"]
    engines = [candidate for candidate in packages if candidate["name"] == "ohlryn-engine"]
    if "ohlryn-provider" not in depends or len(providers) != 1 or len(engines) != 1:
        raise ProviderBuildError(
            f"{package['name']} must depend on one ohlryn-provider to declare its STRATEGIES"
        )
    built, engine = package_build(providers[0]), package_build(engines[0])
    if built != engine:
        # A [patch] can swap the engine under a pinned provider: the provider
        # would then name an Ohlryn whose engine it does not run.
        raise ProviderBuildError(
            f"ohlryn-provider resolves to Ohlryn {describe_build(built)} but ohlryn-engine to "
            f"{describe_build(engine)}; build both from one Ohlryn"
        )
    local = tuple(
        sorted(
            Path(candidate["manifest_path"]).parent
            for candidate in packages
            if candidate.get("source") is None and candidate["name"] not in _OHLRYN_PACKAGES
        )
    )
    return StrategyCrate(
        package=package["name"],
        version=package["version"],
        manifest=manifest,
        workspace_root=Path(metadata["workspace_root"]),
        target_directory=Path(metadata["target_directory"]),
        provider_dependency=dependency_from_source(providers[0]),
        ohlryn_build=built,
        local_packages=local,
    )


def source_digest(packages: Sequence[Path], workspace_root: Path) -> str:
    """SHA-256 of the strategy sources a build compiles, and what decides how.

    Every local package's manifest, build script and src tree, and the
    workspace's ``Cargo.toml``, ``Cargo.lock`` and ``.cargo/config.toml``. The
    installed provider carries it, and refuses to load once these files no
    longer hash to it (``ohlryn.backtest.native_provider``).
    """

    files = [path for package in packages for path in _package_files(package)]
    for name in ("Cargo.toml", "Cargo.lock", ".cargo/config.toml"):
        path = workspace_root / name
        if path.is_file() and path not in files:
            files.append(path)
    return _digest(b"ohlryn.native.sources.v2\0", workspace_root, files)


def running_ohlryn_build() -> str | None:
    """Which Ohlryn this process runs, in the form ``package_build`` records.

    The commit a candidate capsule attests, else the commit a Git install
    records, else the crate sources of the editable checkout it runs from,
    else the commit recorded when its distribution was built.
    """

    from ohlryn.backtest.artifacts import current_build_attestation
    from ohlryn.project_init import (
        installed_editable_checkout,
        installed_engine,
        packaged_source_commit,
    )

    attestation = current_build_attestation()
    if attestation is not None:
        return f"git:{attestation.git_ref}"
    engine = installed_engine()
    if engine is not None:
        return f"git:{engine.rsplit('@', 1)[1]}"
    checkout = installed_editable_checkout()
    if checkout is not None:
        return (
            checkout_build(checkout) if (checkout / "crates" / "ohlryn-engine").is_dir() else None
        )
    commit = packaged_source_commit()
    return f"git:{commit}" if commit else None


def describe_build(build: str | None) -> str:
    kind, _, value = (build or "").partition(":")
    return {
        "git": f"commit {value[:12]}",
        "source": f"checkout crates {value[:12]}",
        "version": f"version {value}",
    }.get(kind, "an unknown build")


def _toml(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, int | float):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{json.dumps(k)} = {_toml(v)}" for k, v in value.items()) + " }"
    raise ProviderBuildError(f"cannot write {value!r} into a generated manifest")


def _workspace_patches(root: Path) -> dict[str, dict[str, Any]]:
    """The workspace's ``[patch]`` table, with relative paths made absolute.

    The generated crate is its own workspace, so a patch in the strategy
    workspace's manifest would otherwise stop applying. A patch in the user's
    ``.cargo/config.toml`` applies to it as to every build.
    """

    manifest = root / "Cargo.toml"
    if not manifest.is_file():
        return {}
    patches = tomllib.loads(manifest.read_text(encoding="utf-8")).get("patch", {})
    resolved: dict[str, dict[str, Any]] = {}
    for source, crates in patches.items():
        resolved[source] = {}
        for name, spec in crates.items():
            if isinstance(spec, dict) and "path" in spec:
                spec = {**spec, "path": str((root / spec["path"]).resolve())}
            resolved[source][name] = spec
    return resolved


def module_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", name).lower() + "_rust_provider"


def _project_table(settings: ProviderSettings, module: str) -> list[str]:
    metadata = dict(settings.metadata)
    entry_points = {
        group: dict(entries) for group, entries in metadata.pop("entry-points", {}).items()
    }
    declared = entry_points.setdefault(ENTRY_POINT_GROUP, {})
    if "rust" in declared:
        raise ProviderBuildError(
            f"[project.entry-points.{json.dumps(ENTRY_POINT_GROUP)}] rust is the generated "
            "provider's; remove it"
        )
    declared["rust"] = f"{module}.backend:Backend"
    lines = ["[project]"]
    tables: list[str] = []
    for key, value in metadata.items():
        if isinstance(value, dict) and key in {
            "urls",
            "optional-dependencies",
            "scripts",
            "gui-scripts",
        }:
            tables += ["", f"[project.{key}]"]
            tables += [f"{json.dumps(k)} = {_toml(v)}" for k, v in value.items()]
        else:
            lines.append(f"{key} = {_toml(value)}")
    for group, entries in entry_points.items():
        tables += ["", f"[project.entry-points.{json.dumps(group)}]"]
        tables += [f"{json.dumps(k)} = {_toml(v)}" for k, v in entries.items()]
    return lines + tables


def generate(settings: ProviderSettings, crate: StrategyCrate, directory: Path) -> str:
    """Write the extension crate and provider package; return the Python module name."""

    module = module_name(settings.name)
    if directory.exists():
        shutil.rmtree(directory)
    (directory / "src").mkdir(parents=True)
    (directory / "python" / module).mkdir(parents=True)
    provider = {**crate.provider_dependency, "features": ["python"]}
    lines = [
        "# Generated by Ohlryn for one provider build.",
        "[package]",
        f"name = {_toml(module.replace('_', '-'))}",
        f"version = {_toml(crate.version)}",
        'edition = "2024"',
        "publish = false",
        "",
        "[lib]",
        'name = "_native"',
        'crate-type = ["cdylib"]',
        "",
        "[dependencies]",
        f"strategies = {_toml({'package': crate.package, 'path': str(crate.manifest.parent)})}",
        f"ohlryn-provider = {_toml(provider)}",
        "pyo3 = " + _toml({"version": PYO3_REQUIREMENT, "features": ["extension-module"]}),
        "",
        "[workspace]",
    ]
    for source, crates in _workspace_patches(crate.workspace_root).items():
        lines += ["", f"[patch.{json.dumps(source)}]"]
        lines += [f"{json.dumps(name)} = {_toml(spec)}" for name, spec in crates.items()]
    (directory / "Cargo.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    lock = crate.workspace_root / "Cargo.lock"
    if lock.is_file():
        # Start from the strategy workspace's resolution, not whatever is newest.
        shutil.copyfile(lock, directory / "Cargo.lock")
    digest = json.dumps(source_digest(crate.local_packages, crate.workspace_root))
    ohlryn = json.dumps(crate.ohlryn_build)
    (directory / "src" / "lib.rs").write_text(
        "// Generated by Ohlryn for one provider build.\n"
        "use pyo3::prelude::*;\n\n"
        "#[pymodule]\n"
        "fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {\n"
        f"    ohlryn_provider::export(m, strategies::STRATEGIES, {digest}, {ohlryn})\n"
        "}\n",
        encoding="utf-8",
    )
    pyproject = [
        "# Generated by Ohlryn for one provider build.",
        "[build-system]",
        f"requires = [{_toml(MATURIN_REQUIREMENT)}]",
        'build-backend = "maturin"',
        "",
        *_project_table(settings, module),
        "",
        "[tool.maturin]",
        f"module-name = {_toml(f'{module}._native')}",
        'python-source = "python"',
    ]
    (directory / "pyproject.toml").write_text("\n".join(pyproject) + "\n", encoding="utf-8")
    (directory / "python" / module / "__init__.py").write_text(
        '"""Generated by Ohlryn: the `rust` backtest provider of this project."""\n',
        encoding="utf-8",
    )
    sources = {
        "workspace": str(crate.workspace_root),
        "packages": [str(path) for path in crate.local_packages],
    }
    (directory / "python" / module / "backend.py").write_text(
        '"""Generated by Ohlryn for one provider build."""\n\n'
        "from ohlryn.backtest.native_provider import NativeBackend\n\n"
        f"from {module} import _native\n\n"
        f"SOURCES = {sources!r}\n\n\n"
        "def Backend() -> NativeBackend:\n"
        f"    return NativeBackend(\n"
        f"        _native, name={settings.name!r}, version={settings.version!r}, sources=SOURCES\n"
        "    )\n",
        encoding="utf-8",
    )
    return module


@contextmanager
def generated_project(project: Path, *, cargo: str = "cargo") -> Iterator[tuple[Path, Path]]:
    """Generate the provider build for ``project``; yield it and the Cargo target directory.

    Each build writes its own directory, which is removed afterwards. Builds
    sharing a target directory still take turns: Cargo's lock covers only the
    compilation, and maturin then copies the extension to one fixed path under
    the target, where two builds would replace each other's file.
    """

    settings = read_settings(project)
    crate = inspect_crate(settings.crate, cargo=cargo)
    root = crate.target_directory / "ohlryn-provider"
    root.mkdir(parents=True, exist_ok=True)
    with _exclusive(root / ".build.lock"):
        directory = Path(tempfile.mkdtemp(prefix=f"{settings.name}-", dir=root))
        try:
            generate(settings, crate, directory / "crate")
            yield directory / "crate", crate.target_directory
        finally:
            shutil.rmtree(directory, ignore_errors=True)


@contextmanager
def _exclusive(path: Path) -> Iterator[None]:
    """Hold an exclusive lock on ``path`` for the block (POSIX ``flock``)."""

    import fcntl

    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _maturin() -> list[str]:
    beside = Path(sys.executable).parent / "maturin"
    if beside.is_file():
        return [str(beside)]
    found = shutil.which("maturin")
    if found:
        return [found]
    uvx = shutil.which("uvx")
    if uvx:
        return [uvx, "--from", MATURIN_REQUIREMENT, "maturin"]
    raise ProviderBuildError(
        f"maturin is not installed; install {MATURIN_REQUIREMENT!r} or uv (for uvx)"
    )


def _install(wheel: Path) -> None:
    uv = shutil.which("uv")
    if uv:
        command = [uv, "pip", "install", "--python", sys.executable, "--no-deps", "--reinstall"]
    else:
        command = [sys.executable, "-m", "pip", "install", "--no-deps", "--force-reinstall"]
    result = subprocess.run([*command, str(wheel)], check=False)
    if result.returncode != 0:
        raise ProviderBuildError(f"installing {wheel.name} failed")


def build(
    project: Path, *, install: bool = True, out: Path | None = None, cargo: str = "cargo"
) -> Path:
    """Build the project's provider wheel and, unless told not to, install it here.

    The same package the project's PEP 517 backend builds; this is for an
    environment that does not install the project itself, such as a global CLI.
    """

    settings = read_settings(project)
    with generated_project(project, cargo=cargo) as (directory, target):
        command = [
            *_maturin(),
            "build",
            "--release",
            "--manifest-path",
            str(directory / "Cargo.toml"),
            "--interpreter",
            sys.executable,
            "--out",
            str(directory.parent / "wheel"),
        ]
        result = subprocess.run(
            command, check=False, env={**os.environ, "CARGO_TARGET_DIR": str(target)}
        )
        if result.returncode != 0:
            raise ProviderBuildError("maturin could not build the provider; see its output above")
        built = list((directory.parent / "wheel").glob("*.whl"))
        if len(built) != 1:
            raise ProviderBuildError(f"maturin wrote {len(built)} wheels, expected one")
        dist = (out or target / "ohlryn-provider" / settings.name / "dist").resolve()
        dist.mkdir(parents=True, exist_ok=True)
        wheel = dist / built[0].name
        os.replace(built[0], wheel)
    if install:
        _install(wheel)
    return wheel


_OHLRYN_CRATES = frozenset({"ohlryn-provider", "ohlryn-engine"})


@dataclass(frozen=True)
class Pin:
    """Which Ohlryn a manifest names: a Git commit, a checkout path, or neither."""

    kind: str
    value: str

    def describe(self) -> str:
        return {"git": f"commit {self.value[:12]}", "path": f"checkout {self.value}"}.get(
            self.kind, self.value
        )


def _pin_of(spec: Mapping[str, Any], base: Path, *, crate: bool) -> Pin:
    if "git" in spec:
        revision = spec.get("rev")
        if isinstance(revision, str):
            return Pin("git", revision)
        moving = {key: spec[key] for key in ("tag", "branch") if key in spec}
        return Pin("other", f"git {moving or 'default branch'}")
    if "path" in spec:
        path = (base / spec["path"]).resolve()
        # A crate path names crates/<crate> inside the checkout.
        return Pin("path", str(path.parent.parent if crate else path))
    return Pin("other", "an unpinned version requirement")


def _document(directory: Path) -> dict[str, Any] | None:
    pyproject = directory / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        return tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError:
        return None


def _is_provider(directory: Path) -> bool:
    found = _document(directory) or {}
    return "provider" in found.get("tool", {}).get("ohlryn", {})


def _globbed(root: Path, patterns: Any) -> list[Path]:
    if not isinstance(patterns, list):
        return []
    found: list[Path] = []
    for pattern in patterns:
        if isinstance(pattern, str):
            found.extend(sorted(path.resolve() for path in root.glob(pattern) if path.is_dir()))
    return found


def provider_members(root: Path) -> list[Path]:
    """The provider crates a project installs: its uv workspace members and path sources
    whose pyproject declares ``[tool.ohlryn.provider]``."""

    document = _document(root) or {}
    uv = document.get("tool", {}).get("uv", {})
    candidates = _globbed(root, uv.get("workspace", {}).get("members"))
    for spec in uv.get("sources", {}).values():
        if isinstance(spec, dict) and "path" in spec:
            candidates.append((root / spec["path"]).resolve())
    members: list[Path] = []
    for candidate in candidates:
        if candidate != root.resolve() and candidate not in members and _is_provider(candidate):
            members.append(candidate)
    return members


def find_provider_workspace(start: Path) -> tuple[Path, list[Path]] | None:
    """The nearest project at or above ``start`` that installs provider crates, and those crates.

    A project with an ``ohlryn.toml`` names its crate there (``[paths] rust``,
    default ``crates/strategies``). A project without one, or whose default
    folder holds no provider, is read from its uv workspace members and path
    sources -- ``provider_layout_problems`` then says what to declare.
    """

    from ohlryn.project import find_project

    project = find_project(start)
    if project is not None and project.rust is not None:
        if project.rust_declared or _is_provider(project.rust):
            return project.root, [project.rust]
    for directory in (start.resolve(), *start.resolve().parents):
        members = provider_members(directory)
        if members:
            return directory, members
    return None


def provider_layout_problems(root: Path, crate: Path) -> list[str]:
    """Where the settings that name a provider crate folder disagree.

    ``ohlryn.toml`` names the folder; the project's uv workspace has to install
    it (its ``[tool.uv.sources]`` pin of Ohlryn reaches only a member's build)
    and its Cargo workspace has to compile it with the project's lock.
    """

    from ohlryn.project import find_project

    root, crate = root.resolve(), crate.resolve()
    shown = crate.relative_to(root).as_posix() if crate.is_relative_to(root) else str(crate)
    if not _is_provider(crate):
        return [
            f"{shown} has no provider settings ([tool.ohlryn.provider]); "
            f"run `ohlryn provider init --crate {shown}`"
        ]
    problems = []
    project = find_project(root)
    if project is not None and project.root == root and project.rust != crate:
        problems.append(f'ohlryn.toml does not name this crate; set rust = "{shown}" under [paths]')
    uv = (_document(root) or {}).get("tool", {}).get("uv", {})
    if crate not in _globbed(root, uv.get("workspace", {}).get("members")):
        problems.append(
            f'pyproject.toml [tool.uv.workspace] members does not include "{shown}"; '
            "the project's Ohlryn pin does not reach the provider's build"
        )
    cargo = root / "Cargo.toml"
    if crate != root and cargo.is_file():
        workspace = tomllib.loads(cargo.read_text(encoding="utf-8")).get("workspace")
        if isinstance(workspace, dict) and crate not in _globbed(root, workspace.get("members")):
            problems.append(f'Cargo.toml [workspace] members does not include "{shown}"')
    return problems


def _python_pin(project: Path) -> Pin | None:
    document = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
    source = document.get("tool", {}).get("uv", {}).get("sources", {}).get("ohlryn")
    # Only uv's sources pin the provider's build too: a direct URL among the
    # dependencies does not reach the crate's `ohlryn[provider]` requirement.
    if isinstance(source, dict):
        return _pin_of(source, project, crate=False)
    return None


def _same_commit(left: str, right: str) -> bool:
    """Whether two revisions name one commit: equal, or one abbreviating the other."""

    if left.lower() == right.lower():
        return True
    shorter, longer = sorted((left.lower(), right.lower()), key=len)
    return len(shorter) >= 7 and longer.startswith(shorter)


def _same_pin(left: Pin, right: Pin) -> bool:
    if left.kind == right.kind == "git":
        return _same_commit(left.value, right.value)
    return left == right


def _workspace_dependency(crate_dir: Path, name: str) -> tuple[Mapping[str, Any], Path] | None:
    for directory in crate_dir.parents:
        manifest = directory / "Cargo.toml"
        if manifest.is_file():
            document = tomllib.loads(manifest.read_text(encoding="utf-8"))
            if "workspace" in document:
                spec = document["workspace"].get("dependencies", {}).get(name)
                return (spec, directory) if isinstance(spec, dict) else None
    return None


def _rust_pins(crate_dir: Path) -> dict[str, Pin]:
    manifest = tomllib.loads((crate_dir / "Cargo.toml").read_text(encoding="utf-8"))
    pins: dict[str, Pin] = {}
    for name, spec in manifest.get("dependencies", {}).items():
        if not isinstance(spec, dict):
            continue
        base = crate_dir
        if spec.get("workspace") is True:
            inherited = _workspace_dependency(crate_dir, name)
            if inherited is None:
                continue
            spec, base = inherited
        if spec.get("package", name) in _OHLRYN_CRATES:
            pins[name] = _pin_of(spec, base, crate=True)
    return pins


def running_pin_problem(root: Path) -> str | None:
    """Whether the Ohlryn running this process differs from the one the project pins.

    Inside the project's own environment the two are the same install. A
    global CLI is another: a provider compiled against the project's pin does
    not load beside it, and a candidate it builds carries the CLI's Ohlryn.
    """

    python = _python_pin(root)
    running = running_ohlryn_build()
    if python is None or running is None:
        return None
    if python.kind == "git":
        kind, _, commit = running.partition(":")
        if kind == "git" and _same_commit(python.value, commit):
            return None
        pinned = f"git:{python.value}"
    elif python.kind == "path" and (Path(python.value) / "crates" / "ohlryn-engine").is_dir():
        pinned = checkout_build(Path(python.value))
    else:
        return None
    if pinned == running:
        return None
    return (
        f"this CLI runs Ohlryn {describe_build(running)}, but the project pins "
        f"{python.describe()}; a provider compiled for either does not load beside the other"
    )


def provider_pin_problems(
    root: Path, provider: Path, *, wheel_commit: str | None = None
) -> list[str]:
    """Where a project and its provider crate pin different Ohlryns.

    A provider compiled against another Ohlryn is refused at load; this names
    the cause before a build: the project's
    ``[tool.uv.sources]`` pin of ``ohlryn``, which uv applies to the provider's
    build too, and the strategy crate's ``ohlryn-provider`` and
    ``ohlryn-engine`` dependencies.
    """

    settings = read_settings(provider)
    python = Pin("git", wheel_commit) if wheel_commit else _python_pin(root)
    rust = _rust_pins(settings.crate)
    if python is None:
        return ["pyproject.toml pins no Ohlryn commit in [tool.uv.sources] ohlryn"]
    if not rust:
        return [f"{settings.crate / 'Cargo.toml'} does not depend on ohlryn-provider"]
    problems = []
    python_source = "the installed wheel" if wheel_commit else "[tool.uv.sources] ohlryn"
    for name, pin in sorted(rust.items()):
        if not _same_pin(pin, python):
            problems.append(
                f"crate dependency {name} pins Ohlryn {pin.describe()}, but "
                f"{python_source} pins {python.describe()}"
            )
    return problems
