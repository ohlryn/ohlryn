"""A candidate sealed without a backtest, and the release its order gate accepts."""

from __future__ import annotations

import os
from copy import deepcopy
from pathlib import Path

import pytest
from test_deployment_contract import capsule_fixture
from test_local_candidate_verification import data_identity, local_candidate_document, reseal

import ohlryn
from ohlryn.application.live.errors import LiveVerificationError
from ohlryn.application.live.sealed_release import require_sealed_release
from ohlryn.deployment import is_capsule_only, seal, seal_capsule_only_candidate, verify


def capsule_only_candidate(capsule: dict) -> dict:
    return seal_capsule_only_candidate(
        capsule,
        execution_capsule=capsule,
        local_inputs=data_identity(),
        server_data={
            "checked_at": "2026-09-30T00:00:00Z",
            "files": {"local.feather": "complete"},
            "downloaded": [],
            "sent": [],
        },
    )


def _started_by_the_launcher_of(capsule: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OHLRYN_RUNTIME_CAPSULE_DIGEST", capsule["digest"])
    monkeypatch.setenv("OHLRYN_RUNTIME_GIT_REF", capsule["engine"]["git_ref"])
    monkeypatch.setenv("OHLRYN_RUNTIME_WHEEL_SHA256", capsule["engine"]["wheel"]["sha256"])


def test_a_capsule_only_candidate_carries_no_attestation() -> None:
    candidate = capsule_only_candidate(capsule_fixture())

    assert verify(candidate) == candidate
    assert is_capsule_only(candidate)
    assert "attestation" not in candidate


def test_a_backtested_candidate_cannot_drop_its_run_or_claim_it_had_none() -> None:
    without_run = local_candidate_document()
    del without_run["attestation"]
    with pytest.raises(ValueError):
        seal(without_run)

    relabelled = local_candidate_document()
    relabelled["verification"] = capsule_only_candidate(capsule_fixture())["verification"]
    with pytest.raises(ValueError):
        seal(relabelled)


def test_the_checked_code_must_be_the_sealed_code() -> None:
    capsule = capsule_fixture()
    other = deepcopy(capsule)
    other["source"]["files"]["strategy/example.py"] = "0" * 64

    with pytest.raises(ValueError, match="differ"):
        seal_capsule_only_candidate(
            capsule, execution_capsule=reseal(other), local_inputs=data_identity()
        )


def test_only_the_sealed_release_may_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capsule = capsule_fixture()
    candidate = capsule_only_candidate(capsule)
    payload = tmp_path / "releases" / capsule["digest"] / "payload"
    document = payload / next(iter(capsule["documents"]))
    source = payload / capsule["source"]["roots"][0]
    monkeypatch.delenv("OHLRYN_RUNTIME_CAPSULE_DIGEST", raising=False)
    monkeypatch.delenv("OHLRYN_RUNTIME_GIT_REF", raising=False)
    monkeypatch.delenv("OHLRYN_RUNTIME_WHEEL_SHA256", raising=False)

    with pytest.raises(LiveVerificationError, match="current process differs"):
        require_sealed_release(candidate, document, source)

    _started_by_the_launcher_of(capsule, monkeypatch)
    with pytest.raises(LiveVerificationError, match="not a document of its installed release"):
        require_sealed_release(candidate, tmp_path / document.name, source)
    with pytest.raises(LiveVerificationError, match="not from the sealed source"):
        require_sealed_release(candidate, document, tmp_path / "elsewhere")
    with pytest.raises(LiveVerificationError, match="is not the sealed engine"):
        require_sealed_release(candidate, document, source)


@pytest.mark.network
@pytest.mark.integration
def test_an_installed_release_orders_until_any_sealed_file_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_host_materializer import capsule as built_capsule

    from ohlryn.deployment import materialize_capsule

    built, capsule = built_capsule(tmp_path)
    candidate = capsule_only_candidate(capsule)
    installed = materialize_capsule(built, tmp_path / "runtime", expected_digest=capsule["digest"])
    release = Path(installed["release"])
    engine = tmp_path / "runtime/wheels" / capsule["engine"]["wheel"]["sha256"] / "site/ohlryn"
    package = next(
        Path(installed["dependency_environment"]).rglob("site-packages/packaging/__init__.py")
    )
    document = release / "payload/strategy.json"
    source = release / "payload/workspace"
    _started_by_the_launcher_of(capsule, monkeypatch)
    monkeypatch.setattr(ohlryn, "__file__", str(engine / "__init__.py"))

    require_sealed_release(candidate, document, source)

    for changed in (document, source / "strategies/sample.py", engine / "cli.py", package):
        sealed, mode = changed.read_bytes(), changed.stat().st_mode
        os.chmod(changed, 0o644)
        changed.write_bytes(sealed + b"\n")
        with pytest.raises(LiveVerificationError, match="is not the sealed candidate"):
            require_sealed_release(candidate, document, source)
        changed.write_bytes(sealed)
        os.chmod(changed, mode)

    require_sealed_release(candidate, document, source)
