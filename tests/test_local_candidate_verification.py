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


def _sealed_live_run(tmp_path, monkeypatch, backend, native_class=None):
    """A live-verifiable run whose manifest records `backend`, sealed as a candidate.

    With `native_class`, the run attests the native-wrapped fingerprint of the
    current source, as a native backend run does.
    """
    import hashlib
    import json

    from test_live_order_gate import _authorized_composition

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
    if native_class is not None:
        from ohlryn.backtest.engine.artifact import native_strategy_fingerprint

        manifest["strategy_fingerprints"] = {
            strategy_id: native_strategy_fingerprint(
                backend["version"].partition("+")[2], native_class, source
            )
            for strategy_id, source in manifest["strategy_fingerprints"].items()
        }
    path.write_text(json.dumps(manifest))
    run_files = {"manifest.json": hashlib.sha256(path.read_bytes()).hexdigest()}
    document["attestation"] = reseal(
        {**document["attestation"], "run_files": run_files, "run_digest": digest(run_files)}
    )
    candidate = seal(document)
    evidence = run / "candidate.json"
    evidence.write_text(json.dumps(candidate))
    monkeypatch.setenv("OHLRYN_RUNTIME_CAPSULE_DIGEST", document["capsule"]["digest"])
    return path, evidence


_NATIVE_BACKEND = {"name": "test.rust", "version": "1+" + "ab" * 32}


@pytest.mark.parametrize("backend", [None, _NATIVE_BACKEND])
@pytest.mark.parametrize("failure", [None, "missing", "manifest", "target", "wheel", "invalid"])
def test_live_gate_requires_bound_local_evidence(tmp_path, monkeypatch, failure, backend):
    """A native backend's run verifies live only through the same bound evidence."""
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveVerificationError
    from ohlryn.application.live.verified import require_verified

    path, evidence = _sealed_live_run(
        tmp_path, monkeypatch, backend, native_class="Probe" if backend else None
    )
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


def test_a_native_run_that_attested_other_source_is_refused_with_the_compared_value(
    tmp_path, monkeypatch
):
    """The sealed candidate is intact, yet a run for different source still fails."""
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveVerificationError
    from ohlryn.application.live.verified import require_verified
    from ohlryn.backtest.engine.artifact import native_strategy_fingerprint

    _sealed_live_run(tmp_path, monkeypatch, _NATIVE_BACKEND, native_class="Probe")
    probe = tmp_path / "workspace" / "strategies" / "probe.py"
    probe.write_text(probe.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    config = load_live_run_config(tmp_path / "bot.jsonc")
    with pytest.raises(LiveVerificationError, match="bound to native implementation") as caught:
        require_verified(config.strategies, config.workspace)
    assert "ab" * 32 in str(caught.value)
    assert native_strategy_fingerprint("ab" * 32, "Probe", "0" * 64) not in str(caught.value)


@pytest.mark.parametrize(
    "backend",
    [
        {"name": "test.native", "version": "1+" + "ab" * 32},
        {"name": "test.rust", "version": "1"},
        "rust",
    ],
)
def test_an_unrecognised_external_backend_is_refused_even_with_a_sealed_candidate(
    tmp_path, monkeypatch, backend
):
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveVerificationError
    from ohlryn.application.live.verified import require_verified

    _sealed_live_run(tmp_path, monkeypatch, backend)
    config = load_live_run_config(tmp_path / "bot.jsonc")
    with pytest.raises(LiveVerificationError, match="unrecognised external backend"):
        require_verified(config.strategies, config.workspace)


def test_native_implementation_digest_reads_only_rust_backends_with_a_digest():
    from ohlryn.backtest.engine.artifact import native_implementation_digest

    backend = {"name": "example-provider.rust", "version": "0.1.0+" + "cd" * 32}
    assert native_implementation_digest(backend) == "cd" * 32
    assert native_implementation_digest({"name": "a.rust", "version": "1"}) is None
    assert native_implementation_digest({"name": "a.python", "version": "1+ab"}) is None
    assert native_implementation_digest(None) is None


def server_data_candidate_document(**changes):
    document = local_candidate_document()
    verification = document["verification"]
    del verification["target_check"]
    verification["mode"] = "local-performance-server-data"
    verification["server_data"] = {
        "checked_at": "2026-09-30T00:00:00Z",
        "files": {"demo/BTC_USDT-1h.feather": "complete"},
        "downloaded": [],
        "sent": [],
        **changes,
    }
    return document


def test_server_data_evidence_seals_without_a_target_receipt():
    candidate = seal(server_data_candidate_document())
    assert verify(candidate) == candidate


@pytest.mark.parametrize(
    "changes",
    [
        {"files": {"../outside": "complete"}},
        {"files": {"demo/a.feather": "short"}},
        {"sent": ["demo/unchecked.feather"]},
        {"checked_at": "2026-09-30T00:00:00+09:00"},
    ],
)
def test_server_data_evidence_refuses_what_was_not_checked(changes):
    with pytest.raises(ValueError):
        seal(server_data_candidate_document(**changes))


def test_evidence_cannot_mix_an_install_check_with_server_data():
    document = server_data_candidate_document()
    document["verification"]["target_check"] = target_check(document["capsule"])
    with pytest.raises(ValueError):
        seal(document)
