"""A local, content-addressed store for capsules and candidates an operator builds.

Unlike ``registry.py`` (the remote managed root: mutable pending/active/
retained pointers, flock-protected, written by whatever host materializes a
release), this store has exactly one writer -- the operator's own machine --
and holds nothing mutable. Every object is named by its own digest and never
rewritten, so no locking is needed for it; adding it would be weight this
model does not carry. The one exception is ``verify-runtime/``: a managed
runtime root, which keeps its own lock, and which builds hold shared
(``verify-runtime.lock``) while a prune of it waits for none of them.

Layout under one ``root``::

    engine-wheels/<wheel-sha>/<wheel>  stable source URI for editable engine builds
    engine-builds/<source-sha>/         the wheel built from one git+URL@COMMIT and its
                                            record, reused by later builds (a cache)
    capsules/<capsule-digest>/          capsule.json + payload/, as build_capsule wrote it
    candidates/<candidate-digest>.json  the sealed deployment-candidate document
    runs/<candidate-digest>/summary.json   small report projection, kept forever
    runs/<candidate-digest>/inputs.json    prepared market-data identity, kept forever
    runs/<candidate-digest>/artifact/      the full raw run artifact, kept only
                                            while something still references it
    verify-runtime/                     the managed runtime root local runs execute
                                            in, reused across builds (a cache)
    build-records/<stamp>-<bot>-<id>.json  one per build-candidate run: each stage's
                                            seconds and what it reused; never in a digest
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import time
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import gc
from .builder import EngineWheel
from .candidate import execution_capsule_digest, is_capsule_only
from .contract import read_artifact, verify

__all__ = [
    "PruneResult",
    "candidate_path",
    "capsule_directory",
    "prune_unreferenced_run_artifacts",
    "prune_verify_runtime",
    "publish_candidate",
    "publish_capsule",
    "publish_engine_build",
    "publish_build_record",
    "publish_engine_wheel",
    "publish_run_artifact",
    "publish_run_inputs",
    "publish_run_summary",
    "read_candidate",
    "find_candidate_for_capsule",
    "find_local_performance_run",
    "read_capsule",
    "read_deploy_refs",
    "read_engine_build",
    "read_run_summary",
    "read_run_inputs",
    "run_artifact_directory",
    "run_summary_path",
    "using_verify_runtime",
    "write_deploy_ref",
]


def capsule_directory(root: Path, capsule_digest: str) -> Path:
    """Where a capsule with this digest lives, published or not."""

    return root / "capsules" / capsule_digest


def candidate_path(root: Path, candidate_digest: str) -> Path:
    """Where a sealed candidate with this digest lives, published or not."""

    return root / "candidates" / f"{candidate_digest}.json"


def run_summary_path(root: Path, candidate_digest: str) -> Path:
    """Where a run's small report summary lives, published or not."""

    return root / "runs" / candidate_digest / "summary.json"


def run_artifact_directory(root: Path, candidate_digest: str) -> Path:
    """Where a run's full raw artifact lives, published or not."""

    return root / "runs" / candidate_digest / "artifact"


def run_inputs_path(root: Path, candidate_digest: str) -> Path:
    return root / "runs" / candidate_digest / "inputs.json"


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _cleanup_stale_staging(destination: Path, current: Path) -> None:
    """Best-effort removal of a previous crashed publish's leftover staging.

    Never fatal: a stale entry this fails to remove is harmless (the next
    publish attempt names its own staging path by the current pid) and must
    never block the publish actually being attempted right now.
    """

    for entry in destination.parent.glob(f".{destination.name}.staging-*"):
        if entry != current:
            try:
                if entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
            except OSError:
                pass


def _publish_directory(destination: Path, source: Path) -> Path:
    """Atomic no-overwrite publish of a directory tree.

    Content-addressed, so publishing the same digest twice is a no-op: the
    directory that already exists names exactly these bytes by construction.
    A same-digest race between two writers is out of scope -- this store has
    exactly one, per its own module docstring.
    """

    if destination.exists():
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = destination.parent / f".{destination.name}.staging-{os.getpid()}"
    _cleanup_stale_staging(destination, staging)
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(source, staging)
    for path in staging.rglob("*"):
        if path.is_file():
            _fsync_file(path)
    try:
        os.rename(staging, destination)
    except FileExistsError:
        shutil.rmtree(staging, ignore_errors=True)
    _fsync_directory(destination.parent)
    return destination


def _publish_bytes(destination: Path, contents: bytes) -> Path:
    """Atomic no-overwrite publish of one file's bytes."""

    if destination.exists():
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = destination.parent / f".{destination.name}.staging-{os.getpid()}"
    _cleanup_stale_staging(destination, staging)
    with open(staging, "wb") as stream:
        stream.write(contents)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.rename(staging, destination)
    except FileExistsError:
        staging.unlink(missing_ok=True)
    _fsync_directory(destination.parent)
    return destination


def publish_capsule(root: Path, built_capsule_directory: Path) -> Path:
    """Publish a just-built capsule directory, named by its own digest."""

    capsule = read_artifact(built_capsule_directory / "capsule.json")
    return _publish_directory(capsule_directory(root, capsule["digest"]), built_capsule_directory)


def publish_engine_wheel(root: Path, engine: EngineWheel) -> Path:
    """Give editable-build wheels a stable URI before locking candidate dependencies.

    A scratch URI in pyproject.toml would change capsule identity on every
    invocation even when the engine bytes and all market data are unchanged.
    """
    contents = engine.path.read_bytes()
    if hashlib.sha256(contents).hexdigest() != engine.sha256:
        raise ValueError("engine wheel changed before publication")
    destination = root.resolve() / "engine-wheels" / engine.sha256 / engine.path.name
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink() or (destination.exists() and destination.read_bytes() != contents):
        raise ValueError("stored engine wheel differs from its content identity")
    return _publish_bytes(destination, contents)


def _engine_build_directory(root: Path, source: str) -> Path:
    return root.resolve() / "engine-builds" / hashlib.sha256(source.encode()).hexdigest()


def read_engine_build(root: Path, source: str) -> EngineWheel | None:
    """The engine wheel an earlier build made from exactly ``source``, if whole.

    ``source`` is ``git+URL@COMMIT``: a wheel is built from that commit's
    tracked bytes alone, so the same source always builds the same wheel, and
    building it again costs a clone and a build for nothing. An entry that
    does not hold exactly what its record names -- missing, cut short, other
    bytes -- is removed and ``None`` returned, so the caller builds afresh.
    """

    directory = _engine_build_directory(root, source)
    if not directory.exists() and not directory.is_symlink():
        return None
    try:
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("not a directory")
        record = json.loads((directory / "build.json").read_bytes())
        if record.get("source") != source or not isinstance(record.get("wheel"), str):
            raise ValueError("record names another source")
        wheel = directory / record["wheel"]
        if wheel.parent != directory or wheel.is_symlink():
            raise ValueError("record names a wheel outside its entry")
        engine = EngineWheel.from_path(wheel, git_ref=record.get("git_ref", ""))
        if engine.sha256 != record.get("sha256"):
            raise ValueError("wheel bytes differ from the record")
        return engine
    except (OSError, ValueError, UnicodeError, KeyError, TypeError, zipfile.BadZipFile):
        _discard(directory)
        return None


def publish_engine_build(root: Path, source: str, engine: EngineWheel) -> EngineWheel:
    """Keep a freshly built engine wheel for later builds of the same source.

    Whole or not at all: the entry is staged under a private name and renamed
    into place with its record last written. Two builds of one source that
    finish together keep whichever landed first; both wheels are the same.
    Returns the kept wheel, or ``engine`` itself when nothing could be kept.
    """

    directory = _engine_build_directory(root, source)
    contents = engine.path.read_bytes()
    if hashlib.sha256(contents).hexdigest() != engine.sha256:
        raise ValueError("engine wheel changed before it was kept")
    directory.parent.mkdir(parents=True, exist_ok=True)
    # Builds of one engine commit can run at once, so only staging a day old
    # -- a build that died -- is cleared, never one still being written.
    for stale in directory.parent.glob(f".{directory.name}.staging-*"):
        try:
            if time.time() - stale.stat().st_mtime > 86400:
                _discard(stale)
        except OSError:
            continue
    staging = directory.parent / f".{directory.name}.staging-{os.getpid()}-{uuid4().hex}"
    staging.mkdir()
    try:
        wheel = staging / engine.path.name
        with open(wheel, "wb") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        record = {
            "source": source,
            "git_ref": engine.git_ref,
            "wheel": engine.path.name,
            "sha256": engine.sha256,
        }
        (staging / "build.json").write_text(json.dumps(record, sort_keys=True) + "\n")
        _fsync_file(staging / "build.json")
        try:
            os.rename(staging, directory)
        except OSError:
            if not directory.exists():
                raise
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    _fsync_directory(directory.parent)
    # Another build of the same source may have landed first; either wheel is
    # this source's. One that did not land whole was discarded by the read.
    kept = read_engine_build(root, source)
    return engine if kept is None else kept


def _discard(path: Path) -> None:
    """Move an unusable entry out of its name, then delete it; never fatal."""

    trash = path.with_name(f".{path.name}.discarded-{uuid4().hex}")
    try:
        os.rename(path, trash)
    except OSError:
        return
    if trash.is_dir() and not trash.is_symlink():
        shutil.rmtree(trash, ignore_errors=True)
    else:
        trash.unlink(missing_ok=True)


def publish_candidate(root: Path, candidate: dict[str, Any]) -> Path:
    """Publish a sealed candidate document, named by its own digest."""

    if candidate.get("kind") != "deployment-candidate":
        raise ValueError("local_store.publish_candidate requires a deployment-candidate")
    verify(candidate)
    contents = (json.dumps(candidate, indent=2, sort_keys=True) + "\n").encode()
    return _publish_bytes(candidate_path(root, candidate["digest"]), contents)


def publish_run_summary(root: Path, candidate_digest: str, summary: dict[str, Any]) -> Path:
    """Publish a run's small report summary. Kept forever -- see module docstring."""

    contents = (json.dumps(summary, indent=2, sort_keys=True) + "\n").encode()
    return _publish_bytes(run_summary_path(root, candidate_digest), contents)


def publish_run_inputs(root: Path, candidate_digest: str, inputs: dict[str, Any]) -> Path:
    """Keep the exact prepared market-data identity used by this verification."""

    if not _valid_run_inputs(inputs):
        raise ValueError("candidate run inputs have an invalid data digest")
    contents = (json.dumps(inputs, indent=2, sort_keys=True) + "\n").encode()
    return _publish_bytes(run_inputs_path(root, candidate_digest), contents)


def publish_build_record(root: Path, record: dict[str, Any]) -> Path:
    """Keep one build's stage times and reuse beside -- never inside -- what it built.

    Named by when it was written, so a listing reads in order. Nothing reads a
    record back to decide anything, so one that cannot be written costs the
    record, not the build.
    """

    bot = re.sub(r"[^A-Za-z0-9_.-]", "_", str(record.get("bot", "bot")))
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    contents = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode()
    destination = root / "build-records" / f"{stamp}-{bot}-{uuid4().hex[:8]}.json"
    return _publish_bytes(destination, contents)


def publish_run_artifact(root: Path, candidate_digest: str, run_directory: Path) -> Path:
    """Publish a run's full raw artifact directory."""

    return _publish_directory(run_artifact_directory(root, candidate_digest), run_directory)


def read_candidate(root: Path, candidate_digest: str) -> dict[str, Any]:
    """Read and verify a published candidate.

    ``read_artifact`` only checks that a document's digest is internally
    self-consistent (its own bytes hash to its own ``digest`` field) -- it
    never compares that against the digest the CALLER asked for. Nothing
    else does either: this store names a candidate by digest in its path
    alone, so a hand-copied or renamed file at the wrong path would
    otherwise be silently trusted as whatever digest its filename claims.
    """

    path = candidate_path(root, candidate_digest)
    if not path.is_file():
        raise ValueError(f"no candidate published at digest {candidate_digest} under {root}")
    candidate = read_artifact(path)
    if candidate["digest"] != candidate_digest:
        raise ValueError(
            f"candidate at {path} has digest {candidate['digest']}, not the requested "
            f"{candidate_digest}"
        )
    return candidate


def find_candidate_for_capsule(
    root: Path, capsule_digest: str, *, data_digest: str | None = None
) -> dict[str, Any] | None:
    """Return a verified candidate for this capsule and prepared market data.

    Only a built-in Python run is reused: an external backend's summary names
    it, and a native build is not part of the capsule identity.
    """

    directory = root / "candidates"
    if not directory.is_dir():
        return None
    for path in sorted(directory.glob("*.json")):
        try:
            candidate = read_candidate(root, path.stem)
        except (OSError, UnicodeError, ValueError):
            continue
        capsule = candidate.get("capsule")
        if not isinstance(capsule, dict) or capsule.get("digest") != capsule_digest:
            continue
        if is_capsule_only(candidate):
            continue
        if data_digest is not None:
            inputs = read_run_inputs(root, candidate["digest"])
            if inputs is None or inputs.get("data_digest") != data_digest:
                continue
            try:
                summary = read_run_summary(root, candidate["digest"])
            except (OSError, UnicodeError, ValueError):
                continue
            if not isinstance(summary, dict) or not isinstance(summary.get("reports"), list):
                continue
            if "backend" in summary:
                continue
        return candidate
    return None


def find_local_performance_run(
    root: Path, execution_digest: str, data_digest: str
) -> dict[str, Any] | None:
    """Reuse performance by local code/runtime/data, independently of server evidence.

    A pruned or corrupt run is a cache miss. Server checks are refreshed by the
    builder and sealed into a new candidate, never overwritten on an old one.
    A run by an external backend is never reused; see ``find_candidate_for_capsule``.
    """
    from ohlryn.backtest import ArtifactReader
    from ohlryn.deployment.candidate import require_local_run_binding

    for path in sorted((root / "candidates").glob("*.json")):
        try:
            candidate = read_candidate(root, path.stem)
            evidence = candidate.get("verification")
            if (
                evidence is None
                or is_capsule_only(candidate)
                or evidence["execution_capsule"]["digest"] != execution_digest
                or evidence["local_inputs"]["data_digest"] != data_digest
            ):
                continue
            run = run_artifact_directory(root, candidate["digest"])
            manifest = (run / "manifest.json").read_bytes()
            require_local_run_binding(candidate, manifest)
            if "backend" in json.loads(manifest):
                continue
            ArtifactReader().read(run)
        except (OSError, UnicodeError, ValueError):
            continue
        return candidate
    return None


def read_capsule(root: Path, capsule_digest: str) -> dict[str, Any]:
    """Read and verify a published capsule. See ``read_candidate`` for why
    the requested digest is cross-checked against the document's own."""

    directory = capsule_directory(root, capsule_digest)
    if not directory.is_dir():
        raise ValueError(f"no capsule published at digest {capsule_digest} under {root}")
    capsule = read_artifact(directory / "capsule.json")
    if capsule["digest"] != capsule_digest:
        raise ValueError(
            f"capsule at {directory} has digest {capsule['digest']}, not the requested "
            f"{capsule_digest}"
        )
    return capsule


def read_run_summary(root: Path, candidate_digest: str) -> dict[str, Any] | None:
    """Read a run's summary, or ``None`` if it was never published."""

    path = run_summary_path(root, candidate_digest)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def read_run_inputs(root: Path, candidate_digest: str) -> dict[str, Any] | None:
    path = run_inputs_path(root, candidate_digest)
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    return value if isinstance(value, dict) and _valid_run_inputs(value) else None


def _valid_run_inputs(value: dict[str, Any]) -> bool:
    files = value.get("files")
    if not isinstance(files, dict) or not files:
        return False
    if not all(isinstance(key, str) and isinstance(digest, str) for key, digest in files.items()):
        return False
    encoded = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    return value.get("data_digest") == hashlib.sha256(encoded).hexdigest()


def _deploy_ref_path(root: Path, bot_name: str) -> Path:
    return root / "refs" / f"{bot_name}.json"


def write_deploy_ref(root: Path, bot_name: str, candidate_digest: str) -> Path:
    """Record what this bot is currently deployed at -- the one thing in
    this store that IS overwritten, since "what is bot X pointed at right
    now" changes on every real deploy, unlike everything else here which is
    named and frozen by its own digest.

    This is what makes pruning fail-closed across manifests: two different
    deploy manifests (paper vs live, say) can name the same ``candidate_root``
    for different bots, and a prune invoked with only one of them must not
    delete what the other still has deployed. Reading every bot's ref
    straight from the store itself -- rather than trusting whichever single
    manifest a prune happens to be given -- means the keep-set does not
    depend on which manifest is on hand.
    """

    path = _deploy_ref_path(root, bot_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.parent / f".{path.name}.staging-{os.getpid()}"
    contents = json.dumps({"candidate_digest": candidate_digest}, indent=2, sort_keys=True) + "\n"
    with open(staging, "w", encoding="utf-8") as stream:
        stream.write(contents)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(staging, path)
    _fsync_directory(path.parent)
    return path


def read_deploy_refs(root: Path) -> dict[str, str]:
    """Every bot's currently-deployed digest, read from the store's own
    refs -- see ``write_deploy_ref``. Malformed or unreadable entries are
    skipped rather than failing the whole read: a prune that cannot make
    sense of one bot's ref should still protect every other bot's."""

    refs_directory = root / "refs"
    if not refs_directory.is_dir():
        return {}
    result: dict[str, str] = {}
    for path in refs_directory.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        digest = data.get("candidate_digest") if isinstance(data, dict) else None
        if isinstance(digest, str):
            result[path.stem] = digest
    return result


@dataclass(frozen=True, slots=True)
class PruneResult:
    """What one prune pass actually did -- some digests may fail to delete
    (a locked file, a permissions error) without that aborting the rest."""

    pruned: tuple[str, ...]
    failed: tuple[tuple[str, str], ...]


def prune_unreferenced_run_artifacts(root: Path, *, keep_digests: frozenset[str]) -> PruneResult:
    """Delete full run artifacts for candidates nothing currently names.

    Explicit, caller-invoked pruning of the heavy ``runs/<digest>/artifact/``
    directories only -- the cheap ``summary.json`` beside each is untouched,
    so a pruned candidate's performance is still comparable later, only its
    raw trades/equity data is gone. Never called automatically: a candidate
    an operator built and has not yet pointed any bot at is still "currently
    referenced" only if the caller says so via ``keep_digests`` -- this
    function does not itself decide what counts as in use.

    One digest's deletion failing (a locked file, a permissions error) does
    not abort the rest of the batch -- it is recorded in ``failed`` and the
    remaining digests are still attempted.
    """

    runs_directory = root / "runs"
    if not runs_directory.is_dir():
        return PruneResult(pruned=(), failed=())
    pruned = []
    failed = []
    for entry in sorted(runs_directory.iterdir()):
        if not entry.is_dir() or entry.name in keep_digests:
            continue
        artifact = entry / "artifact"
        if not artifact.is_dir():
            continue
        try:
            shutil.rmtree(artifact)
        except OSError as exc:
            failed.append((entry.name, str(exc)))
        else:
            pruned.append(entry.name)
    return PruneResult(pruned=tuple(pruned), failed=tuple(failed))


_VERIFY_RUNTIME = "verify-runtime"


def _verify_runtime_lock(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(
        root / f"{_VERIFY_RUNTIME}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
    )
    return os.fdopen(descriptor, "w")


@contextmanager
def using_verify_runtime(root: Path) -> Iterator[Path]:
    """The runtime root a candidate build materializes and runs in, held for it.

    It outlives the build, so the next one with the same dependency closure
    and engine reuses the environment instead of installing it again -- and
    so the operating system has already seen its native libraries, which is
    most of what a fresh environment's first run costs. Materializing into it
    takes the root's own lock; what this holds, shared, is the promise that a
    prune does not remove a release out from under a run still using it.
    """

    with _verify_runtime_lock(root) as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        # The host materializer accepts only a canonical root; the store's own
        # path may name a symlink (/tmp on macOS) that resolves elsewhere.
        yield root.resolve() / _VERIFY_RUNTIME


def prune_verify_runtime(root: Path, *, keep_digests: frozenset[str]) -> dict[str, Any] | None:
    """Remove what local runs installed that no kept candidate ran in.

    A kept candidate keeps the release its local run executed in, and that
    release keeps its environment and wheels; everything else goes, after the
    same grace period a host's own collection allows. ``None`` when a build
    is using the root: this does not wait for it.

    Nothing deployed depends on this root -- it is a cache -- so a kept digest
    with no readable candidate here protects nothing rather than refusing.
    """

    if not (root / _VERIFY_RUNTIME).is_dir():
        return {}
    with _verify_runtime_lock(root) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        runtime = root.resolve() / _VERIFY_RUNTIME
        protected: set[str] = set()
        for candidate_digest in keep_digests:
            try:
                candidate = read_candidate(root, candidate_digest)
            except (OSError, ValueError):
                continue
            protected.add(execution_capsule_digest(candidate))
        return gc.collect_garbage(runtime, protected_capsules=frozenset(protected))
