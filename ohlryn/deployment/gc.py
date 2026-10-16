"""Reclaim materialized releases, wheels and dependency layers nothing needs.

The registry's ``protected_capsule_digests`` already answers "what does any
bot still need" -- this module is only the other half: walk what is actually
on disk, and remove exactly the complete, unprotected, unambiguous layers.
Anything this cannot classify with confidence (a symlink, an incomplete
layer, a release whose own name disagrees with its capsule) is left alone
rather than guessed at.

Reference computation and deletion happen under one held root lock, matching
the note on ``protected_candidate_digests``/``protected_capsule_digests``:
computing the reference set and then locking only for the delete would reopen
the race a ``prepare``/``activate`` running in between could cause -- a
release GC was about to remove could be freshly protected, or one it judged
protected could have just been retired.

A release that finished materializing more recently than ``min_age_seconds``
ago is never removed even if nothing protects it yet: ``prepare`` has not
necessarily run for a release someone just built, and the ``.complete.json``
marker's own file modification time is the only signal available for "may
still be about to be claimed," short of making garbage collection itself
aware of an in-flight build.

That age is time since the release was *first* materialized, not since it
was last touched: ``materialize()``'s cache-hit path (an already-existing
release) never refreshes ``.complete.json``. So an old, unprotected release
being re-materialized right before a ``prepare`` can, in the gap between the
two, be swept by a collection cycle that started after the cache hit
returned but before ``prepare`` recorded it as pending. This surfaces loudly,
not silently: ``prepare`` refuses with "no materialized release" and the
caller re-materializes and tries again. Closing this fully would mean
refreshing the marker's mtime on every cache hit in ``_host.py``, which this
module does not do.

Every release this keeps -- protected *or* only deferred by the grace period
above -- also keeps its own engine wheel, optional strategy wheel and
dependency layer: a release nobody has claimed yet still needs the exact
bytes it was materialized from to ever run. And whenever a release cannot be
classified at all (a symlink, missing ``.complete.json``, or a directory name
that disagrees with its own capsule digest), this refuses to guess which
layers might belong to it -- the entire wheel and dependency sweep is
deferred for that cycle rather than risk deleting something it still needs.
One such release blocks layer collection on the whole root until an operator
resolves it; that cost is deliberate, the same fail-closed choice
``protected_capsule_digests`` already makes.

That rule has one deliberate exception: a ``.pending-*`` or ``.trash-*``
sibling is never "a release this cannot classify," because it never was one.
``materialize()`` and ``_wheel_layer`` (``_host.py``) both stage a new layer
under ``.pending-*`` before the atomic rename that publishes it, and a killed
process can leave that debris behind; ``_remove`` below does the same at the
other end with ``.trash-*``. Neither has ever published anything a release or
registry entry could name -- ``_host.py``'s own ``_recover_dependency``
already treats a stray ``.pending-*`` the same way -- so both are ignored
outright rather than treated as an unresolved release that halts collection.
"""

from __future__ import annotations

import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from ._host import _dependency_key, _root_lock, _unseal
from .integrity import read_json
from .registry import protected_capsule_digests

_DEFAULT_MIN_AGE_SECONDS = 3600.0


def _is_complete(path: Path) -> bool:
    marker = path / ".complete.json"
    return marker.is_file() and not marker.is_symlink()


def _completed_at(path: Path) -> float:
    return (path / ".complete.json").stat().st_mtime


def _is_transient(path: Path) -> bool:
    """A staging or trash sibling that never was, or no longer is, a layer.

    ``materialize()`` and ``_wheel_layer`` both stage new layers under a
    ``.pending-*`` ``TemporaryDirectory`` before the atomic rename that
    publishes them; a killed process can leave one behind. ``_recover_dependency``
    (``_host.py``) already treats a non-symlinked ``.pending-*`` entry as never
    having published anything reachable, for the same reason this does: it
    cannot be what any release or registry entry names. A ``.trash-*`` sibling
    is the same story at the other end -- ``_remove`` renamed something out of
    the way and a crash stopped it before ``rmtree`` finished. Neither is a
    real layer this needs to classify, protect or defer; both are ignored
    outright.
    """

    return not path.is_symlink() and path.name.startswith((".pending-", ".trash-"))


def _protect_layers(capsule: dict[str, Any], wheels: set[str], dependency_keys: set[str]) -> None:
    wheels.add(capsule["engine"]["wheel"]["sha256"])
    if capsule["source"]["kind"] == "wheel":
        wheels.add(capsule["source"]["wheel"]["sha256"])
    dependency_keys.add(_dependency_key(capsule))


def _entry_names(directory: Path) -> list[str]:
    if not directory.is_dir() or directory.is_symlink():
        return []
    return sorted(path.name for path in directory.iterdir() if not _is_transient(path))


def _plan(
    root: Path,
    *,
    now: float,
    min_age_seconds: float,
    protected_capsules: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Read-only classification; the caller must already hold the root lock."""

    protected_capsules = protected_capsules | protected_capsule_digests(root)
    protected_wheels: set[str] = set()
    protected_dependency_keys: set[str] = set()
    removable_releases: list[str] = []
    deferred_releases: list[str] = []
    every_release_resolved = True

    releases_dir = root / "releases"
    if releases_dir.is_dir() and not releases_dir.is_symlink():
        for path in sorted(releases_dir.iterdir()):
            if _is_transient(path):
                continue
            if path.is_symlink() or not _is_complete(path):
                deferred_releases.append(path.name)
                every_release_resolved = False
                continue
            capsule = read_json(path / "capsule.json")
            if capsule.get("digest") != path.name:
                # The one directory name that disagrees with its own contents:
                # never guess at this one, always defer it.
                deferred_releases.append(path.name)
                every_release_resolved = False
                continue
            if capsule["digest"] in protected_capsules:
                _protect_layers(capsule, protected_wheels, protected_dependency_keys)
            elif now - _completed_at(path) >= min_age_seconds:
                removable_releases.append(path.name)
            else:
                # Not yet protected, but too young to remove: still keeps its
                # own layers, the same as a protected release would.
                deferred_releases.append(path.name)
                _protect_layers(capsule, protected_wheels, protected_dependency_keys)

    if every_release_resolved:
        removable_wheels, deferred_wheels = _removable_layers(
            root / "wheels", protected_wheels, now=now, min_age_seconds=min_age_seconds
        )
        removable_dependencies, deferred_dependencies = _removable_layers(
            root / "dependencies",
            protected_dependency_keys,
            now=now,
            min_age_seconds=min_age_seconds,
        )
    else:
        # A release this cannot trust might need any wheel or dependency layer
        # on this root; nothing here can be resolved with confidence until it
        # can be classified, so the whole sweep defers rather than guess.
        removable_wheels, deferred_wheels = [], _entry_names(root / "wheels")
        removable_dependencies, deferred_dependencies = [], _entry_names(root / "dependencies")

    return {
        "releases": {"removable": removable_releases, "deferred": deferred_releases},
        "wheels": {"removable": removable_wheels, "deferred": deferred_wheels},
        "dependencies": {"removable": removable_dependencies, "deferred": deferred_dependencies},
    }


def _removable_layers(
    directory: Path, protected: set[str], *, now: float, min_age_seconds: float
) -> tuple[list[str], list[str]]:
    removable: list[str] = []
    deferred: list[str] = []
    if not directory.is_dir() or directory.is_symlink():
        return removable, deferred
    for path in sorted(directory.iterdir()):
        if _is_transient(path):
            continue
        if path.is_symlink() or not _is_complete(path):
            deferred.append(path.name)
        elif path.name in protected:
            continue
        elif now - _completed_at(path) >= min_age_seconds:
            removable.append(path.name)
        else:
            deferred.append(path.name)
    return removable, deferred


def _remove(path: Path) -> None:
    """Rename out of the canonical name before deleting.

    A crash mid-``rmtree`` then never leaves a half-deleted directory under
    the name anything else on this root could resolve back to; it leaves an
    orphaned ``.trash-*`` sibling, which the next collection call sweeps
    first, unconditionally, before classifying anything else.
    """

    trash = path.with_name(f".trash-{uuid.uuid4().hex}")
    path.rename(trash)
    _unseal(trash)  # Published layers are read-only directories.
    shutil.rmtree(trash)


def _clear_orphaned_trash(directory: Path) -> None:
    if not directory.is_dir() or directory.is_symlink():
        return
    for path in directory.glob(".trash-*"):
        if not path.is_symlink():
            _unseal(path)
            shutil.rmtree(path)


def collect(
    root: Path,
    *,
    min_age_seconds: float = _DEFAULT_MIN_AGE_SECONDS,
    protected_capsules: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Exactly what garbage collection would remove, and defer, and why.

    Removes no release, wheel or dependency layer. It is not a dry run in the
    stronger sense of touching nothing at all, though: acquiring the root lock
    (``_root_lock``) is what already adopts an empty path as a managed
    runtime root, the same as ``materialize_capsule`` does, so pointing this
    at the wrong empty directory claims it. An operator or a scheduled job can
    call this to see the plan before ``collect_garbage`` acts on the
    identical one.

    ``protected_capsules`` adds releases a caller keeps for its own reasons
    to those the root's registry protects; a root with no registry, such as
    the one local candidate builds run in, has only these.
    """

    with _root_lock(root):
        return _plan(
            root,
            now=time.time(),
            min_age_seconds=min_age_seconds,
            protected_capsules=protected_capsules,
        )


def collect_garbage(
    root: Path,
    *,
    min_age_seconds: float = _DEFAULT_MIN_AGE_SECONDS,
    protected_capsules: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Remove exactly the layers ``collect`` would name as removable.

    The plan and the deletion happen under the same held lock, so nothing a
    concurrent ``prepare``/``activate``/``rollback``/``retire`` changes in
    between can be acted on with a stale reference set.
    """

    with _root_lock(root):
        for subdirectory in ("releases", "wheels", "dependencies"):
            _clear_orphaned_trash(root / subdirectory)
        plan = _plan(
            root,
            now=time.time(),
            min_age_seconds=min_age_seconds,
            protected_capsules=protected_capsules,
        )
        for kind, subdirectory in (
            ("releases", "releases"),
            ("wheels", "wheels"),
            ("dependencies", "dependencies"),
        ):
            for name in plan[kind]["removable"]:
                _remove(root / subdirectory / name)
        return plan


__all__ = ["collect", "collect_garbage"]
