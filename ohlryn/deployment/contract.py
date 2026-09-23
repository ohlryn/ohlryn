"""Canonical JSON shared by operator-side artifact producers and consumers."""

import json
from datetime import datetime
from importlib.resources import files
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from packaging.version import InvalidVersion, Version

from .integrity import (
    canonical_bytes,
    digest,
    payload_files,
    read_json,
    relative_path,
    verify_file_map,
)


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
    for name in payload_files(document):
        relative_path(name)
    return document


def read_artifact(path: Path) -> dict[str, Any]:
    """Read a manifest, rejecting duplicate keys before schema/digest validation."""

    return verify(read_json(path))


def verify_payload(document: dict[str, Any], root: Path) -> None:
    """Verify the exact file inventory in a payload-only directory.

    The manifest lives outside this directory. Symlinks and undeclared files are
    refused; neither a same-user concurrent writer nor malicious Python is sandboxed.
    """
    verify(document)
    verify_file_map(payload_files(document), root)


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
