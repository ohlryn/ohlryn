"""Canonical JSON shared by operator-side artifact producers and consumers."""

import json
import re
from datetime import datetime
from importlib.resources import files
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from packaging.version import InvalidVersion, Version

from .integrity import (
    canonical_bytes,
    dependency_graph,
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
    payload = {key: value for key, value in document.items() if key != "digest"}
    if digest(payload) != document["digest"]:
        raise ValueError("artifact digest mismatch")
    kind = document["kind"]
    if kind == "runtime-capsule":
        dependencies = document["dependencies"]
        if digest(dependency_graph(dependencies)) != dependencies["dependency_digest"]:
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
        if "attestation" not in document:
            _verify_capsule_only(capsule, document["verification"])
            return _with_portable_paths(document)
        attestation = verify(document["attestation"])
        if "verification" in document:
            if attestation.get("scope") != "local-performance":
                raise ValueError("local verification requires an explicit attestation scope")
            evidence = document["verification"]
            execution = verify(evidence["execution_capsule"])
            require_same_code(capsule, execution)
            verify_market_inputs(evidence["local_inputs"])
            if "server_data" in evidence:
                _verify_server_data(evidence["server_data"])
            else:
                require_target_receipt(capsule, evidence["target_check"]["receipt"])
                verify_market_inputs(evidence["target_check"]["inputs"])
                _utc_timestamp(evidence["target_check"]["checked_at"])
            capsule = execution
        elif "scope" in attestation:
            raise ValueError("local performance attestation requires verification evidence")
        if (
            attestation["capsule_digest"] != capsule["digest"]
            or attestation["engine"] != capsule["engine"]
            or attestation["source_fingerprint"] != digest(capsule["source"])
        ):
            raise ValueError("attestation does not describe this capsule")
    elif kind == "materialization-receipt":
        _ordered_packages(document["installed"])
    return _with_portable_paths(document)


def _with_portable_paths(document: dict[str, Any]) -> dict[str, Any]:
    for name in payload_files(document):
        relative_path(name)
    return document


def _verify_capsule_only(capsule: dict[str, Any], evidence: dict[str, Any]) -> None:
    require_same_code(capsule, verify(evidence["execution_capsule"]))
    verify_market_inputs(evidence["local_inputs"])
    if "server_data" in evidence:
        _verify_server_data(evidence["server_data"])


def _utc_timestamp(value: str) -> None:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    offset = moment.utcoffset()
    if offset is None or offset.total_seconds() != 0:
        raise ValueError("verification timestamp must be UTC")


def _verify_server_data(server_data: dict[str, Any]) -> None:
    _utc_timestamp(server_data["checked_at"])
    for name in server_data["files"]:
        relative_path(name)
    if not {*server_data["downloaded"], *server_data["sent"]} <= server_data["files"].keys():
        raise ValueError("server data evidence names a file it did not check")


def verify_market_inputs(inputs: dict[str, Any]) -> None:
    if (
        not isinstance(inputs, dict)
        or set(inputs) != {"files", "data_digest", "as_of"}
        or not isinstance(inputs["files"], dict)
        or not isinstance(inputs["as_of"], str)
    ):
        raise ValueError("invalid market input evidence")
    if digest(inputs["files"]) != inputs["data_digest"]:
        raise ValueError("market input digest mismatch")
    for name, value in inputs["files"].items():
        if (
            not isinstance(name, str)
            or not isinstance(value, str)
            or not re.fullmatch(r"[0-9a-f]{64}", value)
        ):
            raise ValueError("invalid market input file identity")
        relative_path(name)
    _utc_timestamp(inputs["as_of"])


def require_same_code(target: dict[str, Any], execution: dict[str, Any]) -> None:
    """Same code, documents and lock; platform-selected dependencies may differ."""
    for field in ("engine", "source", "documents", "bootstrap"):
        if target[field] != execution[field]:
            raise ValueError(f"local and target capsule {field} differ")
    for field in ("lock", "export", "extras", "uv_version"):
        if target["dependencies"][field] != execution["dependencies"][field]:
            raise ValueError(f"local and target capsule dependency {field} differ")


def require_target_receipt(capsule: dict[str, Any], receipt: dict[str, Any]) -> None:
    verify(receipt)
    dependencies = capsule["dependencies"]
    if (
        receipt["kind"] != "materialization-receipt"
        or receipt["capsule_digest"] != capsule["digest"]
        or receipt["engine"] != capsule["engine"]
        or receipt["dependency_digest"] != dependencies["dependency_digest"]
        or receipt["target"] != dependencies["target"]
        or receipt["installed"] != dependencies["packages"]
    ):
        raise ValueError("materialization receipt does not describe the target capsule")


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
