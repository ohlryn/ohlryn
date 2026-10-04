"""A local performance run keeps its identity when used for a remote candidate."""

from copy import deepcopy

import pytest
from test_deployment_contract import attestation_fixture, capsule_fixture

from ohlryn.deployment import digest, seal, verify


def reseal(document):
    return seal({k: v for k, v in document.items() if k != "digest"})


def data_identity(label="local"):
    files = {label + ".feather": "a" * 64}
    return {"files": files, "data_digest": digest(files), "as_of": "2026-09-30T00:00:00Z"}


def target_check(capsule):
    return {
        "check": "strategy-imports",
        "checked_at": "2026-09-30T00:00:00Z",
        "inputs": data_identity("server"),
        "receipt": seal(
            {
                "kind": "materialization-receipt",
                "capsule_digest": capsule["digest"],
                "dependency_digest": capsule["dependencies"]["dependency_digest"],
                "engine": capsule["engine"],
                "target": capsule["dependencies"]["target"],
                "installed": capsule["dependencies"]["packages"],
                "launcher_sha256": "a" * 64,
            }
        ),
    }


def local_candidate_document(run_files=None):
    target = capsule_fixture()
    execution = deepcopy(target)
    graph = execution["dependencies"]
    graph["target"]["sys_platform"] = "darwin"
    graph["dependency_digest"] = digest({k: graph[k] for k in ("target", "extras", "packages")})
    execution = reseal(execution)
    attestation = attestation_fixture(execution, run_files)
    attestation = reseal({**attestation, "scope": "local-performance"})
    return {
        "kind": "deployment-candidate",
        "capsule": target,
        "attestation": attestation,
        "verification": {
            "mode": "local-performance-target-smoke",
            "execution_capsule": execution,
            "local_inputs": data_identity(),
            "target_check": target_check(target),
        },
    }


def test_local_candidate_preserves_the_actual_execution_capsule():
    candidate = seal(local_candidate_document())
    assert verify(candidate) == candidate
    assert candidate["attestation"]["capsule_digest"] != candidate["capsule"]["digest"]
    assert (
        candidate["attestation"]["capsule_digest"]
        == candidate["verification"]["execution_capsule"]["digest"]
    )


@pytest.mark.parametrize("field", ["engine", "source", "documents", "bootstrap"])
def test_cross_platform_evidence_rejects_different_code(field):
    document = local_candidate_document()
    execution = document["verification"]["execution_capsule"]
    if field == "engine":
        execution[field]["wheel"]["sha256"] = "0" * 64
    elif field == "source":
        execution[field]["files"]["strategy/example.py"] = "0" * 64
    else:
        execution[field][next(iter(execution[field]))] = "0" * 64
    document["verification"]["execution_capsule"] = reseal(execution)
    with pytest.raises(ValueError, match="differ"):
        seal(document)


def test_local_scope_cannot_be_stripped_or_used_without_evidence():
    document = local_candidate_document()
    del document["verification"]
    with pytest.raises(ValueError, match="requires verification evidence"):
        seal(document)
    document = local_candidate_document()
    del document["attestation"]["scope"]
    document["attestation"] = reseal(document["attestation"])
    with pytest.raises(ValueError, match="explicit attestation scope"):
        seal(document)


def test_target_receipt_and_local_data_are_checked():
    document = local_candidate_document()
    check = document["verification"]["target_check"]
    check["receipt"]["capsule_digest"] = "0" * 64
    check["receipt"] = reseal(check["receipt"])
    with pytest.raises(ValueError, match="receipt does not describe"):
        seal(document)
    document = local_candidate_document()
    document["verification"]["local_inputs"]["data_digest"] = "0" * 64
    with pytest.raises(ValueError, match="input digest mismatch"):
        seal(document)


def test_sealing_reads_actual_local_run_identity(tmp_path, monkeypatch):
    import json

    from test_engine_run_artifact import _run_and_publish

    from ohlryn.deployment import seal_candidate

    document = local_candidate_document()
    evidence = document["verification"]
    execution = evidence["execution_capsule"]
    monkeypatch.setenv("OHLRYN_RUNTIME_CAPSULE_DIGEST", execution["digest"])
    monkeypatch.setenv("OHLRYN_RUNTIME_GIT_REF", execution["engine"]["git_ref"])
    monkeypatch.setenv("OHLRYN_RUNTIME_WHEEL_SHA256", execution["engine"]["wheel"]["sha256"])
    *_, published = _run_and_publish(tmp_path)
    run = published.artifact_path
    original = (run / "manifest.json").read_bytes()
    candidate = seal_candidate(document["capsule"], run, verification=evidence)
    assert (run / "manifest.json").read_bytes() == original
    assert json.loads(original)["build_attestation"]["capsule_digest"] == execution["digest"]
    assert candidate["attestation"]["capsule_digest"] == execution["digest"]
    from ohlryn.deployment import local_store

    store = tmp_path / "store"
    local_store.publish_candidate(store, candidate)
    local_store.publish_run_artifact(store, candidate["digest"], run)
    assert (
        local_store.find_local_performance_run(
            store, execution["digest"], evidence["local_inputs"]["data_digest"]
        )
        == candidate
    )
    assert local_store.find_local_performance_run(store, execution["digest"], "0" * 64) is None
    wrong = deepcopy(evidence)
    wrong["execution_capsule"] = document["capsule"]
    with pytest.raises(ValueError, match="run build attestation"):
        seal_candidate(document["capsule"], run, verification=wrong)


@pytest.mark.parametrize("backend", [None, {"name": "test.native", "version": "1"}])
@pytest.mark.parametrize("failure", [None, "missing", "manifest", "target", "wheel", "invalid"])
def test_live_gate_requires_bound_local_evidence(tmp_path, monkeypatch, failure, backend):
    """An external backend's run verifies live only through the same bound evidence."""
    import hashlib
    import json

    from test_live_order_gate import _authorized_composition

    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveVerificationError
    from ohlryn.application.live.verified import require_verified

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "fixture-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "fixture-secret")
    document = local_candidate_document()
    execution = document["verification"]["execution_capsule"]
    build = {
        "capsule_digest": execution["digest"],
        "git_ref": execution["engine"]["git_ref"],
        "wheel_sha256": execution["engine"]["wheel"]["sha256"],
    }
    for field, value in build.items():
        monkeypatch.setenv("OHLRYN_RUNTIME_" + field.upper(), value)
    _authorized_composition(tmp_path, build_attestation=build)
    run = tmp_path / "runs" / "verified"
    path = run / "manifest.json"
    manifest = json.loads(path.read_bytes())
    manifest["spec_fingerprint"] = document["attestation"]["resolved_spec_fingerprint"]
    if backend is not None:
        manifest["backend"] = backend
    path.write_text(json.dumps(manifest))
    run_files = {"manifest.json": hashlib.sha256(path.read_bytes()).hexdigest()}
    document["attestation"] = reseal(
        {**document["attestation"], "run_files": run_files, "run_digest": digest(run_files)}
    )
    candidate = seal(document)
    evidence = run / "candidate.json"
    evidence.write_text(json.dumps(candidate))
    monkeypatch.setenv("OHLRYN_RUNTIME_CAPSULE_DIGEST", document["capsule"]["digest"])
    if failure == "missing":
        evidence.unlink()
    elif failure == "manifest":
        path.write_bytes(path.read_bytes() + b" ")
    elif failure == "target":
        monkeypatch.setenv("OHLRYN_RUNTIME_CAPSULE_DIGEST", "0" * 64)
    elif failure == "wheel":
        monkeypatch.setenv("OHLRYN_RUNTIME_WHEEL_SHA256", "0" * 64)
    elif failure == "invalid":
        evidence.write_text("{}")
    config = load_live_run_config(tmp_path / "bot.jsonc")
    if failure is None:
        require_verified(config.strategies, config.workspace)
    else:
        with pytest.raises(LiveVerificationError):
            require_verified(config.strategies, config.workspace)
