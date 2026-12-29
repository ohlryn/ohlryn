"""Stdlib artifact identity shared with the shipped bootstrap (no host imports)."""

import hashlib
import json
from pathlib import Path, PurePosixPath
from typing import Any


def canonical_bytes(value: object) -> bytes:
    """Encode the v1 identity domain as ASCII JSON, without whitespace."""
    _portable(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def digest(value: object) -> str:
    """SHA-256 of canonical JSON; file hashes use their raw bytes instead."""
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


#: What a capsule's ``dependency_digest`` covers. A capsule built before the
#: format version was dropped also has ``schema_version`` in its graph and in
#: its digest, so that key is covered where present -- an old capsule still
#: verifies as itself -- and never required.
_DEPENDENCY_GRAPH_FIELDS = ("schema_version", "target", "extras", "packages")


def dependency_graph(dependencies: dict[str, Any]) -> dict[str, Any]:
    """The part of a capsule's dependencies its ``dependency_digest`` covers."""

    return {key: dependencies[key] for key in _DEPENDENCY_GRAPH_FIELDS if key in dependencies}


def relative_path(name: str) -> None:
    path = PurePosixPath(name)
    if (
        not name
        or path.is_absolute()
        or ".." in path.parts
        or "\\" in name
        or path.as_posix() != name
        or name == "."
        or any(ord(char) < 32 for char in name)
    ):
        raise ValueError(f"invalid payload path: {name!r}")


def payload_files(document: dict[str, Any]) -> dict[str, str]:
    kind = document["kind"]
    groups = []
    if kind == "runtime-capsule":
        dependencies, source = document["dependencies"], document["source"]
        entries = [document["engine"]["wheel"], dependencies["lock"], dependencies["export"]]
        if source["kind"] == "wheel":
            entries.append(source["wheel"])
        else:
            roots = source["roots"]
            if roots != sorted(set(roots)):
                raise ValueError("source roots must be sorted and unique")
            for root in roots:
                relative_path(root)
            for name in source["files"]:
                if not any(name == root or name.startswith(root + "/") for root in roots):
                    raise ValueError("source file outside declared roots")
            groups.append(source["files"])
        groups.extend({entry["path"]: entry["sha256"]} for entry in entries)
        groups.extend([document["documents"], document["bootstrap"]])
    elif kind == "verified-run-attestation":
        groups.append(document["run_files"])
    elif kind == "deployment-candidate":
        groups.append(payload_files(document["capsule"]))
        if "attestation" in document:
            groups.append(payload_files(document["attestation"]))
    result: dict[str, str] = {}
    for group in groups:
        if result.keys() & group.keys():
            raise ValueError("payload path has multiple owners")
        result.update(group)
    return result


def _portable(value: object) -> None:
    if value is None or type(value) is bool:
        return
    if type(value) is str:
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("Unicode scalar values required") from exc
        return
    if type(value) is int and abs(value) <= 2**53 - 1:
        return
    if type(value) is list:
        for item in value:
            _portable(item)
        return
    if type(value) is dict and all(type(key) is str for key in value):
        for key, item in value.items():
            _portable(key)
            _portable(item)
        return
    raise ValueError("identity requires JSON values with safe integers and no floats")


def verify_file_map(expected: dict[str, str], root: Path) -> None:
    """Compare a regular-file-only directory to an exact declared inventory."""
    for name in expected:
        relative_path(name)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("payload root must be a real directory")
    actual = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"payload symlink: {path.relative_to(root)}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError("payload must contain only regular files")
        actual[path.relative_to(root).as_posix()] = path
    if actual.keys() != expected.keys():
        raise ValueError("payload inventory differs from manifest")
    for name, sha256 in expected.items():
        if hashlib.sha256(actual[name].read_bytes()).hexdigest() != sha256:
            raise ValueError(f"payload digest mismatch: {name}")


def read_json(path: Path) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    result = json.loads(path.read_bytes(), object_pairs_hook=unique)
    canonical_bytes(result)
    if not isinstance(result, dict):
        raise ValueError("expected a JSON object")
    return result


# This code comes from the trusted operator, never from a not-yet-checked payload.
BOOTSTRAP_GUARD = """import hashlib,runpy,sys
from pathlib import Path
path=Path(sys.argv[1])
if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest()!=sys.argv[2]:
    raise ValueError('bootstrap bytes differ before execution')
sys.argv=[str(path),*sys.argv[3:]]
runpy.run_path(str(path),run_name='__main__')
"""
