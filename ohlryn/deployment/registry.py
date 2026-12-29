"""Per-host bookkeeping: which candidate each bot has prepared, activated, or
kept for rollback, and which materialized artifacts that makes safe to keep.

A managed root can serve several bots that share the same materialized
releases, wheels and dependency layers -- so "is anything still using this?"
cannot be answered from one bot's state alone. This module gives every bot its
own small, mutable pointer file (``registry/<bot>.json``), and a candidate a
bot points at is published once, immutably, content-addressed by its own
digest (``candidates/<digest>.json``) -- the same shape ``releases/`` already
uses for capsules. That split is what lets a reference count be computed at
all: read every bot's pointers, dereference the candidates they name, and
whatever capsule digest none of them still needs is not referenced by anyone.

Every state transition holds the same root lock a materialize does, so it is
never valid to read one bot's file, decide something, and write it back
without holding that lock the whole time -- a concurrent transition on another
bot, or a second write to the same bot, is what the lock rules out.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ._host import _canonical, _publish, _root_lock
from .integrity import canonical_bytes, read_json

_BOT_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_ENTRY_FIELDS = frozenset({"kind", "bot", "pending", "active", "retained", "retired"})
_EVENT_FIELDS = frozenset(
    {
        "kind",
        "bot",
        "action",
        "candidate_digest",
        "recorded_at",
        "state",
    }
)
_EVENT_ACTIONS = frozenset({"prepare", "activate", "rollback", "retire"})
#: Entries and events written before the format version was dropped still
#: carry one. It never changed, so it is read past -- and dropped on the next
#: write of an entry.
_IGNORED_ENTRY_FIELDS = frozenset({"schema_version"})


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _bot_name(bot: str) -> str:
    if not _BOT_NAME_PATTERN.fullmatch(bot):
        raise ValueError(f"invalid bot name: {bot!r}")
    return bot


def _candidate_path(root: Path, candidate_digest: str) -> Path:
    return root / "candidates" / f"{candidate_digest}.json"


def _registry_path(root: Path, bot: str) -> Path:
    return root / "registry" / f"{_bot_name(bot)}.json"


def _events_path(root: Path, bot: str) -> Path:
    return root / "registry" / f"{_bot_name(bot)}.events.jsonl"


def _empty_entry(bot: str) -> dict[str, Any]:
    return {
        "kind": "installed-release-registry-entry",
        "bot": bot,
        "pending": None,
        "active": None,
        "retained": [],
        "retired": [],
    }


def _validate_entry_shape(entry: Any, path: Path) -> dict[str, Any]:
    """The one check every reader of a registry entry needs, in one place --
    so a malformed entry is refused everywhere this file is read, not only
    through ``_read_entry``."""

    if not isinstance(entry, dict) or set(entry) - _IGNORED_ENTRY_FIELDS != _ENTRY_FIELDS:
        raise ValueError(f"registry entry {path} has an unexpected shape")
    if entry["kind"] != "installed-release-registry-entry":
        raise ValueError(f"registry entry {path} is not a recognized entry")
    return {key: value for key, value in entry.items() if key in _ENTRY_FIELDS}


def _read_entry(root: Path, bot: str) -> dict[str, Any]:
    path = _registry_path(root, bot)
    if path.is_symlink():
        raise ValueError(f"registry entry cannot be a symlink: {path}")
    if not path.exists():
        return _empty_entry(bot)
    entry = _validate_entry_shape(read_json(path), path)
    if entry["bot"] != bot:
        raise ValueError(f"registry entry {path} names a different bot")
    return entry


def _write_entry(root: Path, bot: str, entry: dict[str, Any]) -> None:
    """Atomically replace the whole file; this is a mutable pointer, not an
    immutable artifact, so unlike ``_publish`` it is expected to change."""

    path = _registry_path(root, bot)
    _canonical(path.parent, create=True)
    data = canonical_bytes(entry)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _append_event(root: Path, bot: str, event: dict[str, Any]) -> None:
    """Durably append one complete JSON line while the caller holds the root lock."""

    path = _events_path(root, bot)
    _canonical(path.parent, create=True)
    if path.is_symlink():
        raise ValueError(f"registry event history cannot be a symlink: {path}")
    data = canonical_bytes(event) + b"\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    try:
        written = os.write(descriptor, data)
        if written != len(data):
            raise OSError(f"short registry event write: {written} of {len(data)} bytes")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _remove_new_entry(root: Path, bot: str) -> None:
    path = _registry_path(root, bot)
    path.unlink(missing_ok=True)
    if not path.parent.exists():
        return
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _event_checkpoint(root: Path, bot: str) -> tuple[bool, int]:
    path = _events_path(root, bot)
    if path.is_symlink():
        raise ValueError(f"registry event history cannot be a symlink: {path}")
    if not path.exists():
        return False, 0
    return True, path.stat().st_size


def _restore_event_checkpoint(root: Path, bot: str, checkpoint: tuple[bool, int]) -> None:
    path = _events_path(root, bot)
    existed, size = checkpoint
    if existed:
        flags = os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(path, flags)
        try:
            os.ftruncate(descriptor, size)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return
    path.unlink(missing_ok=True)
    if not path.parent.exists():
        return
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _commit_transition(
    root: Path,
    bot: str,
    previous: dict[str, Any],
    current: dict[str, Any],
    *,
    action: str,
    candidate_digest: str,
) -> dict[str, Any]:
    """Commit state and its audit event as one locked logical transition.

    Two filesystem files cannot be renamed atomically together. The state is
    therefore replaced first, the event is appended second, and an append
    failure restores the exact prior state before the exception escapes. Both
    writes happen under the same root lock held by every public transition.
    """

    path_existed = _registry_path(root, bot).exists()
    event_checkpoint = _event_checkpoint(root, bot)
    event = {
        "kind": "installed-release-registry-event",
        "bot": bot,
        "action": action,
        "candidate_digest": candidate_digest,
        "recorded_at": _now(),
        "state": current,
    }
    try:
        _write_entry(root, bot, current)
        _append_event(root, bot, event)
    except BaseException:
        try:
            _restore_event_checkpoint(root, bot, event_checkpoint)
        finally:
            if path_existed:
                _write_entry(root, bot, previous)
            else:
                _remove_new_entry(root, bot)
        raise
    return current


def _validate_event(event: Any, path: Path, line_number: int, bot: str) -> dict[str, Any]:
    if not isinstance(event, dict) or set(event) - _IGNORED_ENTRY_FIELDS != _EVENT_FIELDS:
        raise ValueError(f"registry event {path}:{line_number} has an unexpected shape")
    if event["kind"] != "installed-release-registry-event":
        raise ValueError(f"registry event {path}:{line_number} is not recognized")
    if event["bot"] != bot or event["action"] not in _EVENT_ACTIONS:
        raise ValueError(f"registry event {path}:{line_number} has invalid identity")
    _validate_entry_shape(event["state"], path)
    if event["state"]["bot"] != bot:
        raise ValueError(f"registry event {path}:{line_number} names a different bot state")
    return event


def _require_release_present(root: Path, candidate: dict[str, Any]) -> None:
    capsule_digest = candidate["capsule"]["digest"]
    release = root / "releases" / capsule_digest
    if release.is_symlink() or not release.is_dir():
        raise ValueError(f"no materialized release for capsule {capsule_digest}")
    on_disk = read_json(release / "capsule.json")
    if on_disk.get("digest") != capsule_digest:
        raise ValueError("materialized release capsule digest differs from candidate")


def prepare(root: Path, bot: str, candidate: dict[str, Any]) -> dict[str, Any]:
    """Publish a verified candidate and record it as this bot's pending release.

    The candidate is re-verified here regardless of the caller's own state: this
    is the boundary that persists it, so it is the boundary that must not trust
    an unverified document. Publishing is idempotent -- the same candidate
    digest always names the same bytes -- so calling this again with the same
    candidate is a no-op past the first time.
    """

    from .contract import verify

    candidate = verify(dict(candidate))
    if candidate["kind"] != "deployment-candidate":
        raise ValueError("prepare requires a deployment-candidate")
    with _root_lock(root):
        _require_release_present(root, candidate)
        _canonical(root / "candidates", create=True)
        _publish(_candidate_path(root, candidate["digest"]), canonical_bytes(candidate))
        previous = _read_entry(root, bot)
        entry = {
            **previous,
            "pending": {"candidate_digest": candidate["digest"], "prepared_at": _now()},
        }
        return _commit_transition(
            root,
            bot,
            previous,
            entry,
            action="prepare",
            candidate_digest=candidate["digest"],
        )


def activate(root: Path, bot: str, candidate_digest: str) -> dict[str, Any]:
    """Promote the pending candidate to active; a prior active is retained.

    ``candidate_digest`` must name exactly what the caller intends to
    activate, checked against what is pending at the moment the lock is
    acquired. ``prepare`` and ``activate`` are two separate locked operations,
    not one transaction, so a caller that only said "activate whatever is
    pending" could activate a candidate a concurrent ``prepare`` swapped in
    between the two calls -- naming the digest turns that race into a refusal
    instead of a silent wrong activation.

    Activating the digest that is already active is refused rather than
    treated as a no-op: any digest this bot re-prepares and re-activates is
    dropped from ``retained``/``retired`` first, so a candidate can never end
    up both active and still listed as a rollback target, or active and
    marked retired -- either of which would mislead a GC or an operator
    reading this entry.
    """

    with _root_lock(root):
        previous = _read_entry(root, bot)
        pending = previous["pending"]
        if pending is None:
            raise ValueError(f"bot {bot!r} has no pending candidate to activate")
        if pending["candidate_digest"] != candidate_digest:
            raise ValueError(
                f"bot {bot!r} has {pending['candidate_digest']} pending, not {candidate_digest}; "
                "another prepare ran first"
            )
        if (
            previous["active"] is not None
            and previous["active"]["candidate_digest"] == candidate_digest
        ):
            raise ValueError(f"candidate {candidate_digest} is already active for {bot!r}")
        retained = [
            item for item in previous["retained"] if item["candidate_digest"] != candidate_digest
        ]
        if previous["active"] is not None:
            retained.insert(0, {**previous["active"], "retained_at": _now()})
        retired = [digest for digest in previous["retired"] if digest != candidate_digest]
        entry = {
            **previous,
            "active": {"candidate_digest": pending["candidate_digest"], "activated_at": _now()},
            "pending": None,
            "retained": retained,
            "retired": retired,
        }
        return _commit_transition(
            root,
            bot,
            previous,
            entry,
            action="activate",
            candidate_digest=candidate_digest,
        )


def rollback(root: Path, bot: str, candidate_digest: str) -> dict[str, Any]:
    """Swap the active candidate for one this bot still holds for rollback.

    Rolling back to the digest that is already active is refused as a no-op,
    for the same reason ``activate`` refuses it: the point is to swap, and
    every other digest this leaves in ``retained``/``retired`` stays disjoint
    from whichever one becomes active.
    """

    with _root_lock(root):
        previous = _read_entry(root, bot)
        if (
            previous["active"] is not None
            and previous["active"]["candidate_digest"] == candidate_digest
        ):
            raise ValueError(f"candidate {candidate_digest} is already active for {bot!r}")
        retained = list(previous["retained"])
        target = next(
            (item for item in retained if item["candidate_digest"] == candidate_digest), None
        )
        if target is None:
            raise ValueError(
                f"candidate {candidate_digest} is not a retained rollback target for {bot!r}"
            )
        if previous["active"] is None:
            raise ValueError(f"bot {bot!r} has no active candidate to roll back from")
        remaining = [item for item in retained if item["candidate_digest"] != candidate_digest]
        remaining.insert(0, {**previous["active"], "retained_at": _now()})
        retired = [digest for digest in previous["retired"] if digest != candidate_digest]
        entry = {
            **previous,
            "active": {"candidate_digest": candidate_digest, "activated_at": _now()},
            "retained": remaining,
            "retired": retired,
        }
        return _commit_transition(
            root,
            bot,
            previous,
            entry,
            action="rollback",
            candidate_digest=candidate_digest,
        )


def retire(root: Path, bot: str, candidate_digest: str) -> dict[str, Any]:
    """Drop a retained candidate from rollback eligibility, so GC may reclaim it.

    Retiring the active candidate, or one this bot never retained, is refused:
    retire only narrows what a bot still protects, it never changes what a bot
    is currently running.
    """

    with _root_lock(root):
        return retire_under_lock(root, bot, candidate_digest)


def retire_under_lock(root: Path, bot: str, candidate_digest: str) -> dict[str, Any]:
    previous = _read_entry(root, bot)
    if (
        previous["active"] is not None
        and previous["active"]["candidate_digest"] == candidate_digest
    ):
        raise ValueError(
            f"candidate {candidate_digest} is currently active for {bot!r}; retire never "
            "touches the active candidate"
        )
    remaining = [
        item for item in previous["retained"] if item["candidate_digest"] != candidate_digest
    ]
    if len(remaining) == len(previous["retained"]):
        raise ValueError(f"candidate {candidate_digest} is not retained for {bot!r}")
    retired = previous["retired"]
    if candidate_digest not in retired:
        retired = [*retired, candidate_digest]
    entry = {**previous, "retained": remaining, "retired": retired}
    return _commit_transition(
        root,
        bot,
        previous,
        entry,
        action="retire",
        candidate_digest=candidate_digest,
    )


def read_entry(root: Path, bot: str) -> dict[str, Any]:
    """Read-only: a bot's current pending/active/retained/retired pointers."""

    return _read_entry(root, bot)


def read_events(root: Path, bot: str) -> list[dict[str, Any]]:
    """Read and validate one bot's append-only deployment history."""

    path = _events_path(root, bot)
    if path.is_symlink():
        raise ValueError(f"registry event history cannot be a symlink: {path}")
    if not path.exists():
        return []
    events: list[dict[str, Any]] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"registry event {path}:{line_number} is not valid JSON") from exc
        events.append(_validate_event(event, path, line_number, bot))
    return events


def protected_candidate_digests(
    root: Path, *, replacing: dict[str, Any] | None = None
) -> frozenset[str]:
    """Every candidate digest still reachable from any bot's registry entry.

    Not ``retired``: that state exists precisely to mark a candidate no longer
    protected, so garbage collection may reclaim what only it still named.

    A GC trusts this set as "safe to delete anything not in it", so an
    under-report here is far worse than an over-report: a registry directory
    or an entry file that is not what it should be is refused outright rather
    than silently treated as protecting nothing. An absent ``registry/``
    directory is the one case that is genuinely empty -- a root nothing has
    ever prepared a candidate on -- so that alone returns an empty set.

    This does not take ``_root_lock`` itself, so it is a point-in-time read: a
    concurrent ``prepare``/``activate``/``rollback``/``retire`` on this root
    could change the answer before a caller acts on it. A future GC must
    compute this (and delete on the strength of it) while holding the lock for
    the whole operation -- calling this first and locking only for the delete
    would reopen the same race the state transitions above refuse to allow.

    ``replacing`` is one bot's entry as a caller is about to make it, read in
    place of the one on disk.
    """

    registry_dir = root / "registry"
    if registry_dir.is_symlink():
        raise ValueError(f"registry directory cannot be a symlink: {registry_dir}")
    if not registry_dir.exists():
        return frozenset()
    if not registry_dir.is_dir():
        raise ValueError(f"registry directory is not a directory: {registry_dir}")
    protected: set[str] = set()
    for path in sorted(registry_dir.glob("*.json")):
        if path.is_symlink():
            raise ValueError(f"registry entry cannot be a symlink: {path}")
        entry = _validate_entry_shape(read_json(path), path)
        if replacing is not None and path == _registry_path(root, replacing["bot"]):
            entry = replacing
        if entry["pending"]:
            protected.add(entry["pending"]["candidate_digest"])
        if entry["active"]:
            protected.add(entry["active"]["candidate_digest"])
        for item in entry["retained"]:
            protected.add(item["candidate_digest"])
    return frozenset(protected)


def protected_capsule_digests(
    root: Path, *, replacing: dict[str, Any] | None = None
) -> frozenset[str]:
    """Every capsule digest a still-protected candidate's release depends on.

    A candidate digest a registry entry still names but that has no matching
    file in ``candidates/`` is refused outright, for the same reason as above:
    silently treating it as protecting nothing would let a GC delete a release
    a bot's ``active`` or ``pending`` pointer still names.
    """

    protected: set[str] = set()
    for candidate_digest in protected_candidate_digests(root, replacing=replacing):
        path = _candidate_path(root, candidate_digest)
        if path.is_symlink():
            raise ValueError(f"candidate {candidate_digest} cannot be a symlink: {path}")
        if not path.is_file():
            raise ValueError(
                f"candidate {candidate_digest} is referenced by the registry but missing from "
                "the candidate store; resolve this before trusting the result as a GC reference"
            )
        candidate = read_json(path)
        protected.add(candidate["capsule"]["digest"])
    return frozenset(protected)


__all__ = [
    "activate",
    "prepare",
    "protected_candidate_digests",
    "protected_capsule_digests",
    "read_entry",
    "retire",
    "retire_under_lock",
    "rollback",
]
