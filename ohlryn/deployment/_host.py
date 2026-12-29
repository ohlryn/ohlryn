"""Standalone POSIX host materialization; no preinstalled Ohlryn dependencies.

The operator validates the full v1 schema and independently supplies its digest.
This bootstrap checks those approved bytes, the target and installed environment.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import os
import re
import runpy
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from contextlib import contextmanager
from email.parser import BytesParser
from pathlib import Path

from .integrity import (
    BOOTSTRAP_GUARD,
    canonical_bytes,
    dependency_graph,
    digest,
    payload_files,
    read_json,
    relative_path,
    verify_file_map,
)
from .target import runtime_target

OWNER = {"kind": "ohlryn-runtime-root"}
#: Documents written before the deployment formats dropped their version still
#: carry it, and they live on hosts: the owner marker, every capsule's
#: dependency graph, every release receipt. It never changed, so it is read
#: past rather than checked -- but where it is part of what a stored digest
#: covers, it stays in, so an old document still verifies as itself.
_LEGACY_VERSION_FIELD = "schema_version"
#: The one uv release a capsule is built and materialized with. Defined here,
#: in the file shipped to hosts, so the host check and the builder's default
#: cannot name two releases.
UV_VERSION = "0.12.18"
#: Set by the launcher when the release it started no longer matches its
#: record, so the running process can tell a person.
INTEGRITY_WARNING_ENV = "OHLRYN_RUNTIME_INTEGRITY_WARNING"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(path: Path, *, create: bool = False) -> Path:
    if not path.is_absolute() or path.resolve() != path or path.is_symlink():
        raise ValueError(f"non-canonical managed directory: {path}")
    if create:
        path.mkdir(parents=True, exist_ok=True)
    if not path.is_dir():
        raise ValueError(f"missing managed directory: {path}")
    return path


def _environment() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("UV_", "PYTHON", "PIP_")) and key != "VIRTUAL_ENV"
    } | {
        "UV_NO_CONFIG": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_DEFAULT_INDEX": "https://pypi.org/simple",
    }


def _run(*args: object) -> str:
    return subprocess.check_output(
        [str(arg) for arg in args], env=_environment(), text=True
    ).strip()


def _publish(path: Path, contents: bytes, *, mode: int = 0o644) -> None:
    """No overwrite: publish complete bytes using an atomic link."""
    _canonical(path.parent, create=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(contents)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        temporary.chmod(mode)
        try:
            os.link(temporary, path)
        except FileExistsError:
            if path.is_symlink() or not path.is_file() or path.read_bytes() != contents:
                raise ValueError(f"immutable artifact differs: {path}") from None
    finally:
        temporary.unlink()


def _load_capsule(
    directory: Path, expected_digest: str, *, verify_payload: bool = True, warn_kernel: bool = True
) -> dict:
    _canonical(directory)
    if not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
        raise ValueError("expected capsule digest is required")
    manifest = directory / "capsule.json"
    if manifest.is_symlink():
        raise ValueError("capsule manifest cannot be a symlink")
    capsule = read_json(manifest)
    if (
        capsule.get("kind") != "runtime-capsule"
        or capsule.get("digest") != expected_digest
        or digest({k: v for k, v in capsule.items() if k != "digest"}) != expected_digest
    ):
        raise ValueError("capsule differs from reviewed identity")
    dependencies = capsule["dependencies"]
    if digest(dependency_graph(dependencies)) != dependencies["dependency_digest"]:
        raise ValueError("dependency graph digest differs")
    recorded, current = dependencies["target"], runtime_target()
    kernel_fields = {"platform_release", "platform_version"}
    if (
        not isinstance(recorded, dict)
        or recorded.keys() != current.keys()
        or any(not isinstance(value, str) or not value for value in recorded.values())
        or any(recorded[key] != current[key] for key in current.keys() - kernel_fields)
    ):
        raise ValueError("target interpreter/ABI/platform differs from capsule")
    drift = {
        key: (recorded[key], current[key])
        for key in sorted(kernel_fields)
        if recorded[key] != current[key]
    }
    if drift and warn_kernel:
        print(f"ohlryn runtime: WARNING kernel observations changed: {drift}", file=sys.stderr)
    if dependencies["uv_version"] != UV_VERSION:
        raise ValueError("unsupported uv toolchain")
    if dependencies.get("bytecode", BYTECODE_COMPILED) != BYTECODE_COMPILED:
        raise ValueError("unsupported dependency bytecode layout")
    if any(p["source"] != "https://pypi.org/simple" for p in dependencies["packages"]):
        raise ValueError("Q1 requires index binary dependencies")
    if verify_payload:
        verify_file_map(payload_files(capsule), directory / "payload")
    return capsule


def _is_owner_marker(document: object) -> bool:
    return (
        isinstance(document, dict)
        and {key: value for key, value in document.items() if key != _LEGACY_VERSION_FIELD} == OWNER
    )


#: What some capsules promise about their dependency environment: its imports
#: were compiled to bytecode when it was installed. Capsules are no longer built
#: with it: a launcher checks every file of the environment on every start, and
#: the compiled files cost that check about as much as they saved importing.
#: Capsules that carry it are still deployed, so it still names their own
#: environment, apart from the uncompiled one -- which is never rewritten in
#: place, since running releases and their launchers check it file by file.
BYTECODE_COMPILED = "compiled"


def _dependency_key(capsule: dict) -> str:
    """The name of the dependency environment one capsule runs from.

    A capsule without ``bytecode`` -- every one built before it existed, and
    every one built since it was dropped -- keeps exactly the key it always had,
    so its releases, their launchers, collection and recovery all still find the
    environment they were installed with.
    """
    deps = capsule["dependencies"]
    identity = {
        "graph": deps["dependency_digest"],
        "uv": deps["uv_version"],
        "export": deps["export"]["sha256"],
    }
    if "bytecode" in deps:
        identity["bytecode"] = deps["bytecode"]
    return digest(identity)


def _is_owned_root(root: Path) -> bool:
    owner = root / ".owner.json"
    if not owner.is_symlink() and not owner.exists():
        return False
    if owner.is_symlink() or not owner.is_file() or not _is_owner_marker(read_json(owner)):
        raise ValueError(f"immutable artifact differs: {owner}")
    return True


@contextmanager
def _directory_lock(directory: Path):
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _adopt_empty_root(root: Path) -> None:
    with _directory_lock(root):
        if _is_owned_root(root):
            return
        if any(root.iterdir()):
            raise ValueError("refuse unmanaged runtime root")
        _publish(root / ".owner.json", canonical_bytes(OWNER))


@contextmanager
def _root_lock(root: Path):
    _canonical(root, create=True)
    if not _is_owned_root(root):
        _adopt_empty_root(root)
    descriptor = os.open(root / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        for name in ("dependencies", "wheels", "releases"):
            _canonical(root / name, create=True)
        yield


def _inventory(root: Path, *, venv: bool = False) -> dict:
    result: dict[str, dict] = {}
    for path in root.rglob("*"):
        name = path.relative_to(root).as_posix()
        if name == ".complete.json":
            continue
        if path.is_symlink():
            allowed = venv and (
                re.fullmatch(r"bin/python(?:3(?:\.\d+)?)?", name) or name == "lib64"
            )
            if not allowed:
                raise ValueError(f"unexpected layer symlink: {name}")
            result[name] = {"link": os.readlink(path)}
        elif path.is_file():
            result[name] = {
                "sha256": _sha(path.read_bytes()),
                "mode": stat.S_IMODE(path.stat().st_mode),
            }
        elif not path.is_dir():
            raise ValueError(f"non-regular layer file: {name}")
    return result


def _finish(path: Path, identity: dict, *, venv: bool = False) -> None:
    _publish(
        path / ".complete.json",
        canonical_bytes({"identity": identity, "files": _inventory(path, venv=venv)}),
    )


@contextmanager
def _writable(directory: Path):
    """Owner write on one sealed directory, for exactly as long as it is needed."""
    mode = stat.S_IMODE(directory.stat().st_mode)
    if mode & stat.S_IWUSR:
        yield
        return
    directory.chmod(mode | stat.S_IWUSR)
    try:
        yield
    finally:
        directory.chmod(mode)


def _seal(path: Path) -> None:
    """Make a published layer's directories read-only.

    Only directories: file modes are part of the recorded inventory, and a
    read-only directory is already enough to stop an interpreter (or anything
    else) from adding a bytecode cache beside the recorded files.
    """
    for directory, _, _ in os.walk(path):
        current = Path(directory)
        if current.is_symlink():
            continue
        mode = stat.S_IMODE(current.stat().st_mode)
        if mode & 0o222:
            current.chmod(mode & ~0o222)


def _unseal(path: Path) -> None:
    """Give a sealed layer back owner write so it can be deleted."""
    for directory, _, _ in os.walk(path):
        current = Path(directory)
        if not current.is_symlink():
            current.chmod(stat.S_IMODE(current.stat().st_mode) | stat.S_IWUSR)


def _drop_bytecode(path: Path, recorded: object) -> None:
    """Remove bytecode caches an interpreter left in a layer after it was recorded.

    A ``__pycache__/*.pyc`` the layer did not publish is not a code change: the
    interpreter rebuilds it from the recorded source. Left in place it would
    still make every later check of the layer fail.
    """
    files = recorded.get("files") if isinstance(recorded, dict) else None
    known = files if isinstance(files, dict) else {}
    for cached in path.rglob("__pycache__/*.pyc"):
        if cached.relative_to(path).as_posix() in known or cached.is_symlink():
            continue
        cache = cached.parent
        if cache.is_symlink() or not cached.is_file():
            continue
        try:
            with _writable(cache):
                cached.unlink(missing_ok=True)
            if not any(cache.iterdir()):
                with _writable(cache.parent):
                    cache.rmdir()
        except OSError:
            continue  # Not ours to remove; the inventory comparison reports it.


def _differences(recorded: object, actual: dict) -> str:
    if not isinstance(recorded, dict) or recorded.get("identity") != actual["identity"]:
        return "identity"
    files = recorded.get("files")
    before: dict = files if isinstance(files, dict) else {}
    after = actual["files"]
    parts = []
    for label, names in (
        ("changed", [name for name in after if name in before and before[name] != after[name]]),
        ("added", [name for name in after if name not in before]),
        ("removed", [name for name in before if name not in after]),
    ):
        if names:
            shown = ", ".join(sorted(names)[:5])
            more = f" (+{len(names) - 5})" if len(names) > 5 else ""
            parts.append(f"{label} {shown}{more}")
    return "; ".join(parts)


def _check_layer(path: Path, identity: dict, *, venv: bool = False) -> None:
    _canonical(path)
    marker = path / ".complete.json"
    if marker.is_symlink() or not marker.is_file():
        raise ValueError(f"incomplete runtime layer: {path}")
    recorded = read_json(marker)
    _drop_bytecode(path, recorded)
    actual = {"identity": identity, "files": _inventory(path, venv=venv)}
    if recorded != actual:
        raise ValueError(
            f"immutable runtime layer differs: {path} ({_differences(recorded, actual)})"
        )


def _wheel_files(data: bytes) -> tuple[str, dict[str, bytes]]:
    result = {}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for entry in archive.infolist():
            if entry.is_dir():
                continue
            relative_path(entry.filename)
            if (
                entry.filename in result
                or stat.S_ISLNK(entry.external_attr >> 16)
                or any(part.endswith(".data") for part in Path(entry.filename).parts)
                or entry.filename.endswith(".pth")
            ):
                raise ValueError("unsupported wheel layout")
            result[entry.filename] = archive.read(entry)
    metadata = [name for name in result if name.endswith(".dist-info/METADATA")]
    wheel = [name for name in result if name.endswith(".dist-info/WHEEL")]
    if len(metadata) != 1 or len(wheel) != 1:
        raise ValueError("wheel must contain exactly one distribution")
    wheel_metadata = BytesParser().parsebytes(result[wheel[0]])
    if wheel_metadata.get("Root-Is-Purelib", "").lower() != "true":
        raise ValueError("Q1 requires pure Python engine/strategy wheels")
    if "py3-none-any" not in wheel_metadata.get_all("Tag", []):
        raise ValueError("Q1 requires a py3-none-any wheel")
    name = BytesParser().parsebytes(result[metadata[0]])["Name"]
    if not name:
        raise ValueError("wheel metadata requires a distribution name")
    return re.sub(r"[-_.]+", "-", name).lower(), result


def _wheel_layer(root: Path, data: bytes, expected_name: str | None = None) -> tuple[Path, str]:
    name, contents = _wheel_files(data)
    if expected_name and name != expected_name:
        raise ValueError("unexpected engine distribution")
    sha = _sha(data)
    path = root / "wheels" / sha
    identity = {"wheel_sha256": sha}
    if (path / ".complete.json").exists():
        _check_layer(path, identity)
    else:
        if path.exists() or path.is_symlink():
            raise ValueError("refuse unowned/incomplete wheel layer")
        with tempfile.TemporaryDirectory(prefix=".pending-", dir=root / "wheels") as temporary:
            staged = Path(temporary) / "wheel"
            _publish(staged / "wheel.whl", data)
            for filename, contents_bytes in contents.items():
                _publish(staged / "site" / filename, contents_bytes)
            _finish(staged, identity)
            staged.rename(path)
    _seal(path)
    # Compare extracted bytes to the independently pinned wheel, not just local metadata.
    verify_file_map({key: _sha(value) for key, value in contents.items()}, path / "site")
    if (path / "wheel.whl").read_bytes() != data:
        raise ValueError("cached wheel bytes differ")
    return path, name


def _recover_dependency(root: Path, venv: Path, identity: dict) -> None:
    """Remove exactly this owned incomplete environment while holding the root lock."""
    _canonical(venv)
    owner = venv / ".owner.json"
    if (
        owner.is_symlink()
        or not owner.is_file()
        or read_json(owner) != identity
        or (venv / ".complete.json").is_symlink()
    ):
        raise ValueError("refuse unowned/incomplete dependency environment")
    _inventory(venv, venv=True)  # Refuse unexpected links/special files before cleanup.
    for release in (root / "releases").iterdir():
        if release.name.startswith(".pending-") and not release.is_symlink():
            continue  # These temporary directories have never published a launcher.
        _canonical(release)
        manifest = release / "capsule.json"
        if manifest.is_symlink() or not manifest.is_file():
            raise ValueError("unresolved release; defer incomplete environment recovery")
        if _dependency_key(read_json(manifest)) == identity["dependency_key"]:
            raise ValueError("incomplete dependency environment is referenced by a release")
    _unseal(venv)
    shutil.rmtree(venv)


def _dependency_site(venv: Path) -> Path:
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    return venv / "lib" / f"python{version}" / "site-packages"


def _inspect_graph(
    venv: Path,
    wheel: Path,
    capsule: dict,
    strategy: Path | None = None,
    strategy_name: str | None = None,
) -> list:
    request = {
        "dependency_environment": str(venv),
        "dependency_site": str(_dependency_site(venv)),
        "engine_site": str(wheel / "site"),
        "target": capsule["dependencies"]["target"],
        "packages": capsule["dependencies"]["packages"],
        "strategy_site": str(strategy / "site") if strategy else None,
        "strategy_name": strategy_name,
    }
    with zipfile.ZipFile(Path(sys.argv[0])) as archive:
        inspector = archive.read("bootstrap/_inspect.py").decode()
    return json.loads(
        _run(venv / "bin/python", "-I", "-S", "-B", "-c", inspector, json.dumps(request))
    )


def _paths(root: Path, capsule: dict) -> tuple[Path, Path, Path]:
    return (
        root / "dependencies" / _dependency_key(capsule),
        root / "wheels" / capsule["engine"]["wheel"]["sha256"],
        root / "releases" / capsule["digest"],
    )


def _launcher(release: Path, venv: Path, capsule: dict, kind: str) -> bytes:
    args = [
        str(venv / "bin/python"),
        "-I",
        "-S",
        "-B",
        "-c",
        BOOTSTRAP_GUARD,
        str(release / "payload/bootstrap/host.pyz"),
        capsule["bootstrap"]["bootstrap/host.pyz"],
        "launch",
        "--release",
        str(release),
        "--digest",
        capsule["digest"],
        "--kind",
        kind,
        "--",
    ]
    return ("#!/bin/sh\nexec " + shlex.join(args) + ' "$@"\n').encode()


def _receipt(
    release: Path, venv: Path, capsule: dict, installed: list, *, legacy: dict | None = None
) -> dict:
    """The receipt a release must hold; ``legacy`` carries an old receipt's
    version field back in, so a release materialized before it was dropped
    is compared against what it was actually given."""

    result = {
        **(legacy or {}),
        "kind": "materialization-receipt",
        "capsule_digest": capsule["digest"],
        "dependency_digest": capsule["dependencies"]["dependency_digest"],
        "engine": capsule["engine"],
        # The receipt attests the immutable capsule, including its original
        # kernel observations. Execution compatibility is checked separately.
        "target": capsule["dependencies"]["target"],
        "installed": installed,
        "launcher_sha256": _sha(_launcher(release, venv, capsule, "python")),
    }
    return result | {"digest": digest(result)}


def _result(root: Path, capsule: dict, receipt: dict, cache_hit: bool) -> dict:
    venv, _, release = _paths(root, capsule)
    return {
        "release": str(release),
        "dependency_environment": str(venv),
        "python": str(release / "bin/python"),
        "ohlryn": str(release / "bin/ohlryn"),
        "receipt": receipt,
        "dependency_cache_hit": cache_hit,
    }


#: How long a candidate check's runtime root keeps a release, wheel or
#: dependency layer no build has used: long enough that the next build with the
#: same dependencies reuses the environment instead of installing it again.
VERIFY_KEEP_SECONDS = 7 * 86400
#: A lease this old belongs to a build that died without releasing it.
_STALE_LEASE_SECONDS = 86400


def _lease_path(root: Path, lease: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", lease):
        raise ValueError("lease must be 32 lowercase hex characters")
    return root / "leases" / f"{lease}.json"


def _take_lease(root: Path, lease: str, capsule: dict) -> None:
    """Record, under the held root lock, which release this build is using.

    A sweep (``release_lease``) never removes a release a live lease names,
    and the layers it was used with are marked used now -- the ``.complete``
    marker's time is the last use, which is what the sweep keeps by.
    """
    path = _lease_path(root, lease)
    _canonical(path.parent, create=True)
    if path.is_symlink():
        raise ValueError(f"refuse a symlinked lease: {path}")
    path.write_bytes(canonical_bytes({"capsule_digest": capsule["digest"]}))
    for layer in _layers(root, capsule):
        os.utime(layer / ".complete.json")


def _layers(root: Path, capsule: dict) -> list[Path]:
    """Every layer one capsule's release runs from, the release included."""
    venv, wheel, release = _paths(root, capsule)
    layers = [venv, wheel, release]
    if capsule["source"]["kind"] == "wheel":
        layers.append(root / "wheels" / capsule["source"]["wheel"]["sha256"])
    return layers


def _protect_layers(capsule: dict, wheels: set[str], dependency_keys: set[str]) -> None:
    wheels.add(capsule["engine"]["wheel"]["sha256"])
    if capsule["source"]["kind"] == "wheel":
        wheels.add(capsule["source"]["wheel"]["sha256"])
    dependency_keys.add(_dependency_key(capsule))


def _is_transient(path: Path) -> bool:
    """A staging or trash sibling that never was, or no longer is, a layer.

    ``materialize()`` and ``_wheel_layer`` both stage new layers under a
    ``.pending-*`` ``TemporaryDirectory`` before the atomic rename that
    publishes them; a killed process can leave one behind. ``_recover_dependency``
    already treats a non-symlinked ``.pending-*`` entry as never having
    published anything reachable, for the same reason: it cannot be what any
    release or registry entry names. A ``.trash-*`` sibling is the same story
    at the other end -- ``_remove_layer`` renamed something out of the way and
    a crash stopped it before ``rmtree`` finished. Neither is a real layer to
    classify, protect or defer.
    """
    return not path.is_symlink() and path.name.startswith((".pending-", ".trash-"))


def _remove_layer(path: Path) -> None:
    """Rename out of the canonical name before deleting.

    A crash mid-``rmtree`` then never leaves a half-deleted directory under the
    name anything on this root could resolve back to; it leaves an orphaned
    ``.trash-*`` sibling, which the next sweep removes first.
    """
    trash = path.with_name(f".trash-{uuid.uuid4().hex}")
    path.rename(trash)
    _unseal(trash)  # Published layers are read-only directories.
    shutil.rmtree(trash)


def release_lease(root: Path, lease: str, *, keep_seconds: float = VERIFY_KEEP_SECONDS) -> dict:
    """End one build's use of a candidate-check root, and sweep what nothing uses.

    Only for the root candidate checks run in, never a deployment's: nothing
    there is registered, so "in use" is exactly a live lease, and everything
    else is a cache kept for ``keep_seconds`` after its last use. A release no
    live lease names and nobody used within that time goes, then every wheel and
    dependency layer no remaining release needs and nobody used within it. A
    release this cannot classify stops the layer sweep, as garbage collection
    of a deployment's root does. Staging and trash siblings are debris here:
    materializing holds the same lock for as long as it stages anything.
    """
    if not root.is_dir():
        return {"removed": {}}
    now = time.time()
    with _root_lock(root):
        _lease_path(root, lease).unlink(missing_ok=True)
        leased: set[str] = set()
        leases = root / "leases"
        if leases.is_dir() and not leases.is_symlink():
            for path in leases.iterdir():
                if path.is_symlink() or not path.is_file():
                    continue
                if now - path.stat().st_mtime >= _STALE_LEASE_SECONDS:
                    path.unlink()
                    continue
                try:
                    leased.add(read_json(path)["capsule_digest"])
                except (OSError, ValueError, KeyError, TypeError):
                    continue
        removed = {"releases": 0, "wheels": 0, "dependencies": 0}
        wheels: set[str] = set()
        dependencies: set[str] = set()
        resolved = True
        for path in sorted((root / "releases").iterdir()):
            if _is_transient(path):
                _unseal(path)
                shutil.rmtree(path)
                continue
            marker = path / ".complete.json"
            if path.is_symlink() or marker.is_symlink() or not marker.is_file():
                resolved = False
                continue
            capsule = read_json(path / "capsule.json")
            if capsule.get("digest") != path.name:
                resolved = False
                continue
            if path.name in leased or now - marker.stat().st_mtime < keep_seconds:
                _protect_layers(capsule, wheels, dependencies)
                continue
            _remove_layer(path)
            removed["releases"] += 1
        if resolved:
            for kind, kept in (("wheels", wheels), ("dependencies", dependencies)):
                for path in sorted((root / kind).iterdir()):
                    if _is_transient(path):
                        _unseal(path)
                        shutil.rmtree(path)
                        continue
                    marker = path / ".complete.json"
                    if path.is_symlink() or marker.is_symlink() or not marker.is_file():
                        continue  # An interrupted install is recovered by the next one.
                    if path.name in kept or now - marker.stat().st_mtime < keep_seconds:
                        continue
                    _remove_layer(path)
                    removed[kind] += 1
        return {"removed": removed}


def materialize(
    directory: Path, root: Path, *, expected_digest: str, uv: str, lease: str | None = None
) -> dict:
    capsule = _load_capsule(directory, expected_digest)
    if lease is not None:
        _lease_path(root, lease)  # Refuse a malformed lease before installing anything.
    if _run(uv, "--version").split()[1] != capsule["dependencies"]["uv_version"]:
        raise ValueError("host uv version differs from capsule")
    payload = directory / "payload"
    engine_data = (payload / capsule["engine"]["wheel"]["path"]).read_bytes()
    if _wheel_files(engine_data)[0] != "ohlryn":
        raise ValueError("engine wheel must be ohlryn")
    with _root_lock(root):
        venv, _, release = _paths(root, capsule)
        identity = {"dependency_key": _dependency_key(capsule)}
        cache_hit = (venv / ".complete.json").exists()
        layers = _layers(root, capsule)
        if release.exists() and all((layer / ".complete.json").exists() for layer in layers):
            # Everything this capsule needs is already here. Inspecting the
            # release checks every one of those layers, the installed graph,
            # the receipt and the launchers; checking the environment and
            # graph first as well would only do the same work twice.
            result = inspect_release(release, expected_digest=expected_digest)
            for layer in layers:
                _seal(layer)
            if lease is not None:
                _take_lease(root, lease, capsule)
            return result
        if cache_hit:
            _check_layer(venv, identity, venv=True)
        else:
            if venv.exists() or venv.is_symlink():
                _recover_dependency(root, venv, identity)
            _canonical(venv, create=True)
            _publish(venv / ".owner.json", canonical_bytes(identity))
            _run(uv, "--no-config", "venv", "--python", sys.executable, venv, "--allow-existing")
            # Only a capsule that promises bytecode gets it compiled, and is
            # recorded with the layer; see BYTECODE_COMPILED.
            compiled = capsule["dependencies"].get("bytecode") == BYTECODE_COMPILED
            _run(
                uv,
                "--no-config",
                "pip",
                "sync",
                "--python",
                venv / "bin/python",
                "--require-hashes",
                "--only-binary",
                ":all:",
                "--link-mode",
                "copy",
                *(("--compile-bytecode",) if compiled else ()),
                payload / capsule["dependencies"]["export"]["path"],
            )
        wheel, _ = _wheel_layer(root, engine_data, "ohlryn")
        strategy, strategy_name = None, None
        if capsule["source"]["kind"] == "wheel":
            strategy, strategy_name = _wheel_layer(
                root, (payload / capsule["source"]["wheel"]["path"]).read_bytes()
            )
        installed = _inspect_graph(venv, wheel, capsule, strategy, strategy_name)
        if not cache_hit:
            _finish(venv, identity, venv=True)
        _seal(venv)
        if release.exists():
            result = inspect_release(release, expected_digest=expected_digest)
            _seal(release)
            if lease is not None:
                _take_lease(root, lease, capsule)
            return {**result, "dependency_cache_hit": cache_hit}
        with tempfile.TemporaryDirectory(prefix=".pending-", dir=root / "releases") as temporary:
            staged = Path(temporary) / "release"
            shutil.copytree(payload, staged / "payload")
            _publish(staged / "capsule.json", canonical_bytes(capsule))
            for kind in ("python", "ohlryn"):
                _publish(staged / "bin" / kind, _launcher(release, venv, capsule, kind), mode=0o755)
            receipt = _receipt(release, venv, capsule, installed)
            _publish(staged / "receipt.json", canonical_bytes(receipt))
            _finish(staged, {"capsule_digest": capsule["digest"]})
            # Sealed only once published: moving a directory to a new parent
            # needs write on the directory itself.
            staged.rename(release)
        _seal(release)
        if lease is not None:
            _take_lease(root, lease, capsule)
        return _result(root, capsule, receipt, cache_hit)


def _managed_release(release: Path, capsule: dict) -> Path:
    """The runtime root this release belongs to; it must be the one it names."""
    root = release.parent.parent
    _canonical(root)
    if not _is_owner_marker(read_json(root / ".owner.json")):
        raise ValueError("unmanaged runtime root")
    if release != _paths(root, capsule)[2]:
        raise ValueError("release path differs from capsule")
    return root


def inspect_release(release: Path, *, expected_digest: str) -> dict:
    capsule = _load_capsule(release, expected_digest)
    root = _managed_release(release, capsule)
    venv, wheel, _ = _paths(root, capsule)
    _check_layer(release, {"capsule_digest": capsule["digest"]})
    _check_layer(venv, {"dependency_key": _dependency_key(capsule)}, venv=True)
    _check_layer(wheel, {"wheel_sha256": capsule["engine"]["wheel"]["sha256"]})
    raw = (release / "payload" / capsule["engine"]["wheel"]["path"]).read_bytes()
    _, contents = _wheel_files(raw)
    verify_file_map({name: _sha(data) for name, data in contents.items()}, wheel / "site")
    strategy, strategy_name = None, None
    if capsule["source"]["kind"] == "wheel":
        source = capsule["source"]["wheel"]
        strategy = root / "wheels" / source["sha256"]
        _check_layer(strategy, {"wheel_sha256": source["sha256"]})
        strategy_name, strategy_files = _wheel_files(
            (release / "payload" / source["path"]).read_bytes()
        )
        verify_file_map(
            {name: _sha(data) for name, data in strategy_files.items()}, strategy / "site"
        )
    installed = _inspect_graph(venv, wheel, capsule, strategy, strategy_name)
    receipt = read_json(release / "receipt.json")
    legacy = (
        {_LEGACY_VERSION_FIELD: receipt[_LEGACY_VERSION_FIELD]}
        if isinstance(receipt, dict) and _LEGACY_VERSION_FIELD in receipt
        else None
    )
    if receipt != _receipt(release, venv, capsule, installed, legacy=legacy):
        raise ValueError("receipt differs from capsule")
    for kind in ("python", "ohlryn"):
        if (release / "bin" / kind).read_bytes() != _launcher(release, venv, capsule, kind):
            raise ValueError("launcher differs from capsule")
    return _result(root, capsule, receipt, True)


def _launch(release: Path, expected_digest: str, kind: str, arguments: list[str]) -> None:
    # A new deployment refuses a layer that no longer matches its record
    # (``materialize``/``inspect``). A restart of one already deployed does not:
    # a bot that will not come back up is the larger risk, so the difference is
    # reported loudly and carried to the process, and the run goes ahead. Which
    # release it is stays strict -- that is not drift, it is the wrong program.
    capsule = _load_capsule(release, expected_digest, verify_payload=False, warn_kernel=False)
    root = _managed_release(release, capsule)
    warning = None
    try:
        inspect_release(release, expected_digest=expected_digest)
    except Exception as exc:  # Any failure to confirm the record is drift here.
        warning = str(exc) if isinstance(exc, ValueError) else f"{type(exc).__name__}: {exc}"
        print(f"ohlryn runtime: ERROR release integrity check failed: {warning}", file=sys.stderr)
    venv, wheel, _ = _paths(root, capsule)
    sys.prefix = sys.exec_prefix = str(venv)
    sys.path.extend([str(_dependency_site(venv)), str(wheel / "site"), str(release / "payload")])
    if capsule["source"]["kind"] == "wheel":
        sys.path.append(str(root / "wheels" / capsule["source"]["wheel"]["sha256"] / "site"))
    sys.dont_write_bytecode = True
    for name in list(os.environ):
        if name.startswith("PYTHON") or name == INTEGRITY_WARNING_ENV:
            os.environ.pop(name)
    os.environ.update(
        {
            # ``-B`` is not inherited; children started without it would
            # otherwise write caches into the shared layers.
            "PYTHONDONTWRITEBYTECODE": "1",
            "OHLRYN_RUNTIME_CAPSULE_DIGEST": capsule["digest"],
            "OHLRYN_RUNTIME_GIT_REF": capsule["engine"]["git_ref"],
            "OHLRYN_RUNTIME_WHEEL_SHA256": capsule["engine"]["wheel"]["sha256"],
        }
        | ({INTEGRITY_WARNING_ENV: warning} if warning else {})
    )
    if kind == "ohlryn":
        from ohlryn.cli import main as cli

        sys.argv = [str(release / "bin/ohlryn"), *arguments]
        raise SystemExit(cli())
    if not arguments:
        raise ValueError("runtime python requires -c, -m or a script")
    if arguments[0] == "-c":
        sys.argv = ["-c", *arguments[2:]]
        exec(compile(arguments[1], "<string>", "exec"), {"__name__": "__main__"})
    elif arguments[0] == "-m":
        sys.argv = [arguments[1], *arguments[2:]]
        runpy.run_module(arguments[1], run_name="__main__", alter_sys=True)
    else:
        sys.argv = arguments
        runpy.run_path(arguments[0], run_name="__main__")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    install = commands.add_parser("materialize")
    install.add_argument("--capsule", type=Path, required=True)
    install.add_argument("--root", type=Path, required=True)
    install.add_argument("--uv", required=True)
    install.add_argument("--digest", required=True)
    install.add_argument("--lease")
    release = commands.add_parser("release")
    release.add_argument("--root", type=Path, required=True)
    release.add_argument("--lease", required=True)
    inspect = commands.add_parser("inspect")
    inspect.add_argument("--release", type=Path, required=True)
    inspect.add_argument("--digest", required=True)
    launch = commands.add_parser("launch")
    launch.add_argument("--release", type=Path, required=True)
    launch.add_argument("--digest", required=True)
    launch.add_argument("--kind", choices=("python", "ohlryn"), required=True)
    launch.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.command == "materialize":
        result = materialize(
            args.capsule, args.root, expected_digest=args.digest, uv=args.uv, lease=args.lease
        )
    elif args.command == "release":
        result = release_lease(args.root, args.lease)
    elif args.command == "inspect":
        result = inspect_release(args.release, expected_digest=args.digest)
    else:
        _launch(
            args.release,
            args.digest,
            args.kind,
            args.arguments[1:] if args.arguments[:1] == ["--"] else args.arguments,
        )
        return
    print(json.dumps(result, sort_keys=True))
