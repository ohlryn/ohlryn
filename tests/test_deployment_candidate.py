"""Seal one completed backtest run against a materialized capsule.

``contract.py`` already enforces that a ``deployment-candidate``'s attestation
describes the exact capsule it is bundled with; these tests are about the one
thing that module cannot check on its own -- that ``seal_candidate`` reads the
real bytes of a real published run artifact, and refuses anything that is not
one.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_deployment_contract import capsule_fixture

from ohlryn.deployment import seal_candidate, verify


def _published_run(tmp_path: Path) -> Path:
    from test_engine_run_artifact import _run_and_publish

    _engine, _trades, _equity, published = _run_and_publish(tmp_path)
    return published.artifact_path


def test_seal_candidate_binds_a_real_run_to_a_capsule(tmp_path: Path) -> None:
    capsule = capsule_fixture()
    run_directory = _published_run(tmp_path)

    candidate = seal_candidate(
        capsule, run_directory, verified_at=datetime(2026, 9, 23, tzinfo=UTC)
    )

    assert verify(candidate) == candidate
    assert candidate["capsule"]["digest"] == capsule["digest"]
    attestation = candidate["attestation"]
    assert attestation["capsule_digest"] == capsule["digest"]
    assert attestation["verified_at"] == "2026-09-23T00:00:00Z"
    assert "schema_version" not in candidate
    assert not {"schema_version", "verification_schema_version"} & set(attestation)
    assert set(attestation["run_files"]) >= {
        "manifest.json",
        "data/trades.jsonl",
        "data/equity.parquet",
    }


def test_seal_candidate_run_digest_differs_between_two_distinct_runs(tmp_path: Path) -> None:
    """The candidate binds exact bytes: two different runs seal to different digests."""

    capsule = capsule_fixture()
    first_run = _published_run(tmp_path / "a")
    second_run = _published_run(tmp_path / "b")

    first = seal_candidate(capsule, first_run)
    second = seal_candidate(capsule, second_run)

    assert first["attestation"]["run_digest"] != second["attestation"]["run_digest"]
    assert first["digest"] != second["digest"]


def test_seal_candidate_refuses_a_run_tampered_after_publishing(tmp_path: Path) -> None:
    """A run artifact that no longer matches its own recorded digests is never sealed."""

    run_directory = _published_run(tmp_path)
    (run_directory / "data" / "trades.jsonl").write_bytes(b'{"tampered":true}\n')

    with pytest.raises(Exception, match="SHA-256 mismatch"):  # noqa: PT011 - ArtifactReader's own error
        seal_candidate(capsule_fixture(), run_directory)


def test_seal_candidate_refuses_a_run_directory_with_no_manifest(tmp_path: Path) -> None:
    run_directory = tmp_path / "empty-run"
    run_directory.mkdir()

    with pytest.raises(ValueError, match="manifest.json"):
        seal_candidate(capsule_fixture(), run_directory)


def test_seal_candidate_refuses_a_symlink_inside_the_run_directory(tmp_path: Path) -> None:
    run_directory = _published_run(tmp_path)
    (run_directory / "sneaky.json").symlink_to(run_directory / "manifest.json")

    with pytest.raises(ValueError, match="symlink"):
        seal_candidate(capsule_fixture(), run_directory)


def test_seal_candidate_refuses_a_run_artifact_that_fails_its_own_validation(
    tmp_path: Path,
) -> None:
    """A run this repository would not call valid is never sealed into a candidate."""

    run_directory = _published_run(tmp_path)
    (run_directory / "data" / "equity.parquet").write_bytes(b"")

    with pytest.raises(Exception):  # noqa: B017,PT011 - ArtifactReader's own validation error
        seal_candidate(capsule_fixture(), run_directory)


def test_seal_candidate_rejects_a_document_that_is_not_a_runtime_capsule(
    tmp_path: Path,
) -> None:
    run_directory = _published_run(tmp_path)

    with pytest.raises(ValueError, match="runtime-capsule"):
        seal_candidate({"kind": "verified-run-attestation"}, run_directory)
