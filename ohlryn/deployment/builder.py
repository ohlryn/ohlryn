"""Operator-side capsule construction from exact engine and tracked project bytes."""

from __future__ import annotations

import hashlib
import io
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
import zipfile
from dataclasses import dataclass
from email.parser import BytesParser
from pathlib import Path

from .bootstrap import bootstrap_bytes, uv_environment
from .contract import seal, verify_payload
from .dependencies import dependency_identity
from .integrity import canonical_bytes, relative_path


@dataclass(frozen=True)
class EngineWheel:
    """Reviewed engine build identity; use build_engine_wheel for a local Git build."""

    path: Path
    git_ref: str
    sha256: str

    @classmethod
    def from_path(cls, path: Path, *, git_ref: str) -> EngineWheel:
        if not re.fullmatch(r"[0-9a-f]{40}", git_ref):
            raise ValueError("engine requires a full Git commit")
        path = path.resolve(strict=True)
        if _wheel_name(path) != "ohlryn":
            raise ValueError("engine wheel must be the ohlryn distribution")
        return cls(path, git_ref, _sha(path.read_bytes()))


def _run(*args: object, cwd: Path | None = None) -> str:
    return subprocess.check_output(
        [str(arg) for arg in args], cwd=cwd, env=uv_environment(), text=True
    ).strip()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _wheel_name(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        metadata = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        if len(metadata) != 1:
            raise ValueError("wheel must contain one distribution")
        name = BytesParser().parsebytes(archive.read(metadata[0]))["Name"]
    if not name:
        raise ValueError("wheel metadata requires a distribution name")
    return re.sub(r"[-_.]+", "-", name).lower()


def _archive(project: Path, revision: str, roots: list[str]) -> dict[str, bytes]:
    for root in roots:
        relative_path(root)
        if root.startswith(":"):
            raise ValueError("literal source roots required")
    staged = _run("git", "-C", project, "--literal-pathspecs", "ls-files", "--stage", "--", *roots)
    if any(line.startswith("160000 ") for line in staged.splitlines()):
        raise ValueError("submodules are not a source closure")
    data = subprocess.check_output(
        ["git", "-C", str(project), "--literal-pathspecs", "archive", revision, "--", *roots]
    )
    result = {}
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for member in archive:
            if member.isdir():
                continue
            relative_path(member.name)
            if not member.isfile():
                raise ValueError("source closure permits only regular tracked files")
            stream = archive.extractfile(member)
            assert stream is not None
            result[member.name] = stream.read()
    return result


def _clean_project(project: Path, roots: list[str]) -> str:
    if _run("git", "-C", project, "rev-parse", "--show-toplevel") != str(project):
        raise ValueError("source must name the Git project root")
    if _run("git", "-C", project, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("source project must be clean, with no untracked files")
    for root in roots:
        relative_path(root)
        if _run("git", "-C", project, "--literal-pathspecs", "ls-files", "--others", "--", root):
            raise ValueError("untracked or ignored files in declared inputs")
    return _run("git", "-C", project, "rev-parse", "HEAD")


def _write(root: Path, name: str, data: bytes) -> str:
    relative_path(name)
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(data)
    return _sha(data)


def _engine_lock(project: Path, lock_bytes: bytes, engine: EngineWheel) -> None:
    packages = [p for p in tomllib.loads(lock_bytes.decode())["package"] if p["name"] == "ohlryn"]
    if len(packages) != 1:
        raise ValueError("lock must identify one exact engine source")
    package = packages[0]
    source = package["source"]
    if "path" in source:
        locked = (project / source["path"]).resolve(strict=True)
        matches = locked.is_file() and _sha(locked.read_bytes()) == engine.sha256
    elif "git" in source:
        matches = source["git"].rsplit("#", 1)[-1] == engine.git_ref
    else:
        matches = any(
            wheel.get("hash") == "sha256:" + engine.sha256 for wheel in package.get("wheels", [])
        )
    if not matches:
        raise ValueError("engine wheel differs from the locked engine source")


def build_engine_wheel(
    repository: Path, revision: str, output: Path, *, uv: str = "uv"
) -> EngineWheel:
    """Build archived tracked bytes of a full commit; never build the working tree."""
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("engine requires a full Git commit")
    output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="ohlryn-engine-") as temporary:
        source = Path(temporary)
        # Empty pathspec means all tracked files at that revision, not ignored build inputs.
        for name, data in _archive(repository, revision, []).items():
            _write(source, name, data)
        built = source / ".built"
        _run(uv, "--no-config", "build", "--wheel", "--out-dir", built, source)
        wheels = list(built.glob("*.whl"))
        if len(wheels) != 1:
            raise ValueError("engine build must produce one wheel")
        wheel = output / wheels[0].name
        shutil.copyfile(wheels[0], wheel)
    return EngineWheel.from_path(wheel, git_ref=revision)


def build_capsule(
    project: Path,
    output: Path,
    *,
    engine: EngineWheel,
    target: dict[str, str],
    source_roots: list[str],
    documents: list[str],
    extras: tuple[str, ...] = (),
    strategy_wheel: Path | None = None,
    uv: str = "uv",
    uv_version: str = "0.10.3",
) -> dict:
    """Prepare a v1 capsule; neither mutate the source lock nor install on the operator."""
    project = project.resolve(strict=True)
    output = output.absolute()
    if output.exists() or output.is_symlink():
        raise ValueError("capsule output must not exist")
    if output.is_relative_to(project):
        raise ValueError("capsule output must be outside the source project")
    if bool(source_roots) == (strategy_wheel is not None):
        raise ValueError("choose declared source roots or a strategy wheel")
    if _run(uv, "--version").split()[1] != uv_version:
        raise ValueError("operator uv version differs from requested toolchain")
    if _sha(engine.path.read_bytes()) != engine.sha256:
        raise ValueError("engine wheel changed after review")
    roots = sorted(set(source_roots))
    inputs = sorted({*roots, *documents, "pyproject.toml", "uv.lock"})
    revision = _clean_project(project, inputs)
    tracked = _archive(project, revision, inputs)
    _engine_lock(project, tracked["uv.lock"], engine)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ohlryn-capsule-", dir=output.parent) as temporary:
        staging = Path(temporary)
        export = [
            uv,
            "--no-config",
            "export",
            "--locked",
            "--no-dev",
            "--no-emit-project",
            "--no-emit-package",
            "ohlryn",
            "--no-header",
            "--no-annotate",
        ]
        if strategy_wheel is not None:
            export.extend(["--no-emit-package", _wheel_name(strategy_wheel)])
        for extra in sorted(set(extras)):
            export.extend(["--extra", extra])
        # uv locks local wheel paths relative to the original project. Export there
        # with --locked, then recheck its tracked inputs; never relocate the lock.
        requirements = _run(*export, cwd=project) + "\n"
        graph = dependency_identity(
            _run(*export, "--no-hashes", cwd=project), target=target, extras=extras
        )
        if _clean_project(project, inputs) != revision:
            raise ValueError("source revision changed during export")
        if any(package["source"] != "https://pypi.org/simple" for package in graph["packages"]):
            raise ValueError("Q1 materialization requires index binary dependencies")
        capsule_dir = staging / "capsule"
        payload = capsule_dir / "payload"
        engine_path = "engine/" + engine.path.name
        _write(payload, engine_path, engine.path.read_bytes())
        if strategy_wheel is not None:
            path = "strategy/" + strategy_wheel.name
            source = {
                "kind": "wheel",
                "wheel": {
                    "path": path,
                    "sha256": _write(payload, path, strategy_wheel.read_bytes()),
                },
            }
        else:
            source_files = {
                name: _write(payload, name, data)
                for name, data in tracked.items()
                if any(name == root or name.startswith(root + "/") for root in roots)
            }
            source = {"kind": "git", "git_ref": revision, "roots": roots, "files": source_files}
        docs = {
            name: _write(payload, name, tracked[name])
            for name in sorted({*documents, "pyproject.toml"})
        }
        lock_sha = _write(payload, "uv.lock", tracked["uv.lock"])
        export_sha = _write(payload, "requirements.txt", requirements.encode())
        bootstrap_sha = _write(payload, "bootstrap/host.pyz", bootstrap_bytes())
        manifest = seal(
            {
                "kind": "runtime-capsule",
                "schema_version": 1,
                "engine": {
                    "git_ref": engine.git_ref,
                    "wheel": {"path": engine_path, "sha256": engine.sha256},
                },
                "dependencies": {
                    **graph,
                    "uv_version": uv_version,
                    "lock": {"path": "uv.lock", "sha256": lock_sha},
                    "export": {"path": "requirements.txt", "sha256": export_sha},
                },
                "source": source,
                "documents": docs,
                "bootstrap": {"bootstrap/host.pyz": bootstrap_sha},
            }
        )
        verify_payload(manifest, payload)
        (capsule_dir / "capsule.json").write_bytes(canonical_bytes(manifest))
        capsule_dir.rename(output)
    return manifest
