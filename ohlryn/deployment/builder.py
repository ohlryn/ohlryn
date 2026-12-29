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
from collections.abc import Mapping
from dataclasses import dataclass
from email.parser import BytesParser
from pathlib import Path

from ._host import BYTECODE_COMPILED, UV_VERSION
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
    try:
        return subprocess.check_output(
            [str(arg) for arg in args],
            cwd=cwd,
            env=uv_environment(),
            text=True,
            stderr=subprocess.PIPE,
        ).strip()
    except subprocess.CalledProcessError as exc:
        reason = (exc.stderr or "").strip().splitlines()
        raise ValueError(f"{args[0]} failed: {reason[-1] if reason else exc}") from exc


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
    # A partial clone fetches blobs as the archive reads them, and git reports
    # that fetch on stderr; it is kept off the operator's terminal and named
    # only if the archive fails.
    archived = subprocess.run(
        ["git", "-C", str(project), "--literal-pathspecs", "archive", revision, "--", *roots],
        capture_output=True,
        check=False,
    )
    if archived.returncode:
        reason = archived.stderr.decode(errors="replace").strip().splitlines()
        raise ValueError(f"git archive failed: {reason[-1] if reason else archived.returncode}")
    data = archived.stdout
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
    """Git-verify exactly the declared source closure, not the whole project.

    Only ``source_roots`` needs this: a directory closure has no other way to
    prove nothing extra slipped in, since ``git ls-files`` is what enumerates
    "everything really tracked under here" at all. A capsule's documents and
    lock files are pinned by their own bytes instead (``_read_project_files``),
    so they no longer widen what this has to keep clean -- an unrelated dirty
    file elsewhere in the project is none of this function's business.
    """
    if _run("git", "-C", project, "rev-parse", "--show-toplevel") != str(project):
        raise ValueError("source must name the Git project root")
    for root in roots:
        relative_path(root)
    if roots and _run(
        "git",
        "-C",
        project,
        "--literal-pathspecs",
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--",
        *roots,
    ):
        raise ValueError("source project must be clean, with no untracked files")
    # Files Git ignores (bytecode caches, desktop metadata) are left alone: the
    # capsule is archived from the commit, so they cannot reach it, and the
    # verification backtest runs on the capsule, so they cannot change what is
    # verified. An untracked file that is not ignored is still refused above --
    # that is a source someone forgot to commit.
    return _run("git", "-C", project, "rev-parse", "HEAD")


def _read_project_files(project: Path, names: list[str]) -> dict[str, bytes]:
    """Read named files directly off disk, hashed but never Git-required.

    Unlike ``_archive``, this proves nothing about history or a clean tree --
    it embeds exactly the bytes on disk right now, the same trust a strategy
    wheel already gets. What used to make these Git-tracked bought an audit
    trail (``git log`` on the document) this repository does not otherwise
    need: a deployed capsule's own digest, recorded wherever candidates and
    releases are tracked, already answers "what exactly was deployed and
    when" without requiring the document that produced it to have been a
    Git commit in this project first.
    """
    result: dict[str, bytes] = {}
    for name in names:
        relative_path(name)
        path = project / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"capsule document is not a regular file: {name}")
        result[name] = path.read_bytes()
    return result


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
        # The enclosing candidate progress renderer owns the terminal. uv's
        # routine stderr would otherwise remain after its temporary stage ends.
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
    document_bytes: Mapping[str, bytes] | None = None,
    dependency_project: Path | None = None,
    extras: tuple[str, ...] = (),
    strategy_wheel: Path | None = None,
    uv: str = "uv",
    uv_version: str = UV_VERSION,
) -> dict:
    """Prepare a v1 capsule; neither mutate the source lock nor install on the operator."""
    project = project.resolve(strict=True)
    dependency_project = (
        project if dependency_project is None else dependency_project.resolve(strict=True)
    )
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
    supplied_documents = dict(document_bytes or {})
    overlap = sorted(set(documents) & set(supplied_documents))
    if overlap:
        raise ValueError(f"document supplied by path and bytes: {overlap[0]}")
    for name in supplied_documents:
        relative_path(name)
    if set(documents) & {"pyproject.toml", "uv.lock"} and dependency_project != project:
        raise ValueError("dependency project owns pyproject.toml and uv.lock")
    if roots:
        revision = _clean_project(project, roots)
        tracked = _archive(project, revision, roots)
    else:
        revision = None
        tracked = {}
    source_docs = _read_project_files(project, sorted(set(documents)))
    dependency_docs = _read_project_files(dependency_project, ["pyproject.toml", "uv.lock"])
    docs_read = {**source_docs, **dependency_docs}
    _engine_lock(dependency_project, dependency_docs["uv.lock"], engine)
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
        requirements = _run(*export, cwd=dependency_project) + "\n"
        graph = dependency_identity(
            _run(*export, "--no-hashes", cwd=dependency_project), target=target, extras=extras
        )
        if roots and _clean_project(project, roots) != revision:
            raise ValueError("source revision changed during export")
        if (
            _read_project_files(project, sorted(set(documents))) != source_docs
            or _read_project_files(dependency_project, ["pyproject.toml", "uv.lock"])
            != dependency_docs
        ):
            raise ValueError("project documents changed during export")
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
            assert revision is not None  # noqa: S101 - guaranteed by the roots/wheel XOR above
            source_files = {name: _write(payload, name, data) for name, data in tracked.items()}
            source = {"kind": "git", "git_ref": revision, "roots": roots, "files": source_files}
        docs = {
            name: _write(payload, name, docs_read[name])
            for name in sorted({*documents, "pyproject.toml"})
        }
        docs.update(
            {name: _write(payload, name, data) for name, data in sorted(supplied_documents.items())}
        )
        lock_sha = _write(payload, "uv.lock", docs_read["uv.lock"])
        export_sha = _write(payload, "requirements.txt", requirements.encode())
        bootstrap_sha = _write(payload, "bootstrap/host.pyz", bootstrap_bytes())
        manifest = seal(
            {
                "kind": "runtime-capsule",
                "engine": {
                    "git_ref": engine.git_ref,
                    "wheel": {"path": engine_path, "sha256": engine.sha256},
                },
                "dependencies": {
                    **graph,
                    "bytecode": BYTECODE_COMPILED,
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
