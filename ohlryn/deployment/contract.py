"""Canonical JSON shared by operator-side artifact producers and consumers."""

import hashlib
import json
from datetime import datetime
from importlib.resources import files
from pathlib import Path, PurePosixPath
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from packaging.version import InvalidVersion, Version


def canonical_bytes(value: object) -> bytes:
    """Encode the v1 identity domain as ASCII JSON, without whitespace."""
    _portable(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def digest(value: object) -> str:
    """SHA-256 of canonical JSON; file hashes use their raw bytes instead."""
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def seal(document: dict[str, Any]) -> dict[str, Any]:
    """Return a validated copy with its own digest, without changing the input."""
    if "digest" in document:
        raise ValueError("seal requires an unsigned document")
    result = json.loads(canonical_bytes(document))
    result["digest"] = digest(document)
    return verify(result)


def verify(document: dict[str, Any]) -> dict[str, Any]:
    """Validate schema and identity; this does not authenticate the producer."""
    canonical_bytes(document)
    schema = json.loads(
        files("ohlryn").joinpath("schemas/deployment/v1/artifacts.schema.json").read_text()
    )
    try:
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(document)
    except ValidationError as exc:
        raise ValueError(f"invalid deployment artifact at {list(exc.absolute_path)}") from exc
    if type(document["schema_version"]) is not int:
        raise ValueError("schema_version must be an exact integer")
    payload = {key: value for key, value in document.items() if key != "digest"}
    if digest(payload) != document["digest"]:
        raise ValueError("artifact digest mismatch")
    kind = document["kind"]
    if kind == "runtime-capsule":
        dependencies = document["dependencies"]
        graph = {
            key: dependencies[key] for key in ("schema_version", "target", "extras", "packages")
        }
        if digest(graph) != dependencies["dependency_digest"]:
            raise ValueError("dependency digest mismatch")
        if dependencies["extras"] != sorted(set(dependencies["extras"])):
            raise ValueError("extras must be sorted and unique")
        _ordered_packages(dependencies["packages"])
    elif kind == "verified-run-attestation":
        # jsonschema's date-time format needs an optional dependency; always enforce it.
        datetime.strptime(document["verified_at"], "%Y-%m-%dT%H:%M:%SZ")
        if digest(document["run_files"]) != document["run_digest"]:
            raise ValueError("run digest mismatch")
    elif kind == "deployment-candidate":
        capsule = verify(document["capsule"])
        attestation = verify(document["attestation"])
        if (
            attestation["capsule_digest"] != capsule["digest"]
            or attestation["engine"] != capsule["engine"]
            or attestation["source_fingerprint"] != digest(capsule["source"])
        ):
            raise ValueError("attestation does not describe this capsule")
    elif kind == "materialization-receipt":
        _ordered_packages(document["installed"])
    for name in _payload_files(document):
        _relative_path(name)
    return document


def read_artifact(path: Path) -> dict[str, Any]:
    """Read a manifest, rejecting duplicate keys before schema/digest validation."""

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    return verify(json.loads(path.read_bytes(), object_pairs_hook=unique))


def verify_payload(document: dict[str, Any], root: Path) -> None:
    """Verify the exact file inventory in a payload-only directory.

    The manifest lives outside this directory. Symlinks and undeclared files are
    refused; neither a same-user concurrent writer nor malicious Python is sandboxed.
    """
    verify(document)
    expected = _payload_files(document)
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


def _relative_path(name: str) -> None:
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


def _payload_files(document: dict[str, Any]) -> dict[str, str]:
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
                _relative_path(root)
            for name in source["files"]:
                if not any(name == root or name.startswith(root + "/") for root in roots):
                    raise ValueError("source file outside declared roots")
            groups.append(source["files"])
        groups.extend({entry["path"]: entry["sha256"]} for entry in entries)
        groups.extend([document["documents"], document["bootstrap"]])
    elif kind == "verified-run-attestation":
        groups.append(document["run_files"])
    elif kind == "deployment-candidate":
        groups.extend(
            [_payload_files(document["capsule"]), _payload_files(document["attestation"])]
        )
    result: dict[str, str] = {}
    for group in groups:
        if result.keys() & group.keys():
            raise ValueError("payload path has multiple owners")
        result.update(group)
    return result


def _ordered_packages(packages: list[dict[str, str]]) -> None:
    names = [package["name"] for package in packages]
    if names != sorted(set(names)):
        raise ValueError("packages must have sorted, unique canonical names")
    for package in packages:
        if package["source"] == "https://pypi.org/simple":
            try:
                Version(package["version"][2:])
            except InvalidVersion as exc:
                raise ValueError(f"invalid pinned version for {package['name']}") from exc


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
