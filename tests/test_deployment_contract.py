"""Portable artifact identities must survive transport and field ordering."""

import hashlib

import pytest

from ohlryn.deployment import canonical_bytes, digest


def test_canonical_identity_is_independent_of_mapping_order():
    first = {"z": ["전략", 1], "a": {"y": True, "x": None}}
    second = {"a": {"x": None, "y": True}, "z": ["전략", 1]}
    expected = b'{"a":{"x":null,"y":true},"z":["\\uc804\\ub7b5",1]}'
    assert canonical_bytes(first) == canonical_bytes(second) == expected
    assert digest(first) == hashlib.sha256(expected).hexdigest() == digest(second)


@pytest.mark.parametrize("value", [1.0, float("nan"), {1: "key"}, (1,), {"x": 2**53}])
def test_nonportable_json_identity_is_rejected(value):
    with pytest.raises(ValueError):
        canonical_bytes(value)


def test_sealed_artifacts_reject_drift_and_unknown_fields():
    from ohlryn.deployment import seal, verify

    receipt = {
        "kind": "materialization-receipt",
        "capsule_digest": "a" * 64,
        "dependency_digest": "b" * 64,
        "engine": {"git_ref": "c" * 40, "wheel": {"path": "engine/ohlryn.whl", "sha256": "d" * 64}},
        "target": target_fixture(),
        "installed": [],
        "launcher_sha256": "e" * 64,
    }
    sealed = seal(receipt)
    assert verify(sealed) == sealed
    assert "digest" not in receipt
    with pytest.raises(ValueError, match="digest"):
        verify(sealed | {"launcher_sha256": "f" * 64})
    with pytest.raises(ValueError):
        seal(receipt | {"unknown": "not ignored"})


def target_fixture():
    return {
        "implementation_name": "cpython",
        "implementation_version": "3.12.6",
        "os_name": "posix",
        "platform_machine": "x86_64",
        "platform_release": "6.1.0",
        "platform_system": "Linux",
        "platform_version": "fixture",
        "python_full_version": "3.12.6",
        "platform_python_implementation": "CPython",
        "python_version": "3.12",
        "sys_platform": "linux",
        "abi": "cpython-312-x86_64-linux-gnu",
        "platform": "linux-x86_64",
    }


def capsule_fixture():
    from ohlryn.deployment import seal

    graph = {"target": target_fixture(), "extras": [], "packages": []}
    return seal(
        {
            "kind": "runtime-capsule",
            "engine": {
                "git_ref": "a" * 40,
                "wheel": {"path": "engine/ohlryn.whl", "sha256": "b" * 64},
            },
            "dependencies": {
                **graph,
                "dependency_digest": digest(graph),
                "uv_version": "0.12.18",
                "lock": {"path": "uv.lock", "sha256": "c" * 64},
                "export": {"path": "requirements.txt", "sha256": "d" * 64},
            },
            "source": {
                "kind": "git",
                "git_ref": "e" * 40,
                "roots": ["strategy"],
                "files": {"strategy/example.py": "f" * 64},
            },
            "documents": {"strategy.json": "a" * 64, "live.json": "b" * 64},
            "bootstrap": {"bootstrap.py": "c" * 64},
        }
    )


def attestation_fixture(capsule, run_files=None):
    from ohlryn.deployment import seal

    run_files = {"run/result.json": "1" * 64} if run_files is None else run_files
    return seal(
        {
            "kind": "verified-run-attestation",
            "capsule_digest": capsule["digest"],
            "engine": capsule["engine"],
            "source_fingerprint": digest(capsule["source"]),
            "resolved_spec_fingerprint": "2" * 64,
            "run_files": run_files,
            "run_digest": digest(run_files),
            "verified_at": "2026-09-22T03:00:00Z",
        }
    )


def test_candidate_seals_existing_capsule_without_verification_cycle():
    from ohlryn.deployment import seal, verify

    capsule = capsule_fixture()
    attestation = attestation_fixture(capsule)
    candidate = seal(
        {
            "kind": "deployment-candidate",
            "capsule": capsule,
            "attestation": attestation,
        }
    )
    assert verify(candidate)["capsule"]["digest"] == capsule["digest"]
    # Same package version is irrelevant: a different build cannot inherit the run.
    changed = {**capsule, "engine": {**capsule["engine"], "git_ref": "f" * 40}}
    changed.pop("digest")
    with pytest.raises(ValueError, match="attestation"):
        seal(
            {
                "kind": "deployment-candidate",
                "capsule": seal(changed),
                "attestation": attestation,
            }
        )


@pytest.mark.parametrize("field", ["engine", "source_fingerprint", "run_digest"])
def test_attestation_cannot_claim_other_inputs(field):
    from ohlryn.deployment import seal

    capsule = capsule_fixture()
    attestation = attestation_fixture(capsule)
    attestation.pop("digest")
    attestation[field] = (
        {**capsule["engine"], "git_ref": "f" * 40} if field == "engine" else "f" * 64
    )
    with pytest.raises(ValueError):
        seal(
            {
                "kind": "deployment-candidate",
                "capsule": capsule,
                "attestation": seal(attestation),
            }
        )


def test_dependency_identity_matches_vector_419_captured_fixture():
    import json
    from pathlib import Path

    from ohlryn.deployment import dependency_identity

    fixture = json.loads(
        (Path(__file__).parent / "fixtures/deployment/vector-419-identity.json").read_text()
    )
    args = {k: fixture[k] for k in ("target", "extras")}
    assert dependency_identity(fixture["requirements"], **args) == fixture["expected"]
    reordered = "\n".join(reversed(fixture["requirements"].splitlines()))
    assert dependency_identity("# export\n" + reordered, **args) == fixture["expected"]
    assert dependency_identity(reordered.replace("a" * 40, "b" * 40), **args) == fixture["expected"]
    assert dependency_identity(reordered, target=args["target"], extras=[]) != fixture["expected"]


@pytest.mark.parametrize("field", list(target_fixture()))
def test_target_or_marker_drift_changes_dependency_identity(field):
    from ohlryn.deployment import dependency_identity

    requirements = "numpy==2.4.2\npyobjc-core==12.1 ; sys_platform == 'darwin'"
    target = target_fixture()
    first = dependency_identity(requirements, target=target)
    changed = target | {field: "darwin" if field == "sys_platform" else "different"}
    assert dependency_identity(requirements, target=changed) != first
    assert [p["name"] for p in first["packages"]] == ["numpy"]


@pytest.mark.parametrize(
    "requirements",
    [
        "numpy>=2",
        "numpy",
        "numpy==2.*",
        "numpy==2\nnumpy==3",
        "demo @ git+https://example.test/demo@main",
    ],
)
def test_dependency_graph_rejects_unpinned_or_conflicting_inputs(requirements):
    from ohlryn.deployment import dependency_identity

    with pytest.raises(ValueError):
        dependency_identity(requirements, target=target_fixture())


def test_dependency_graph_requires_complete_target():
    from ohlryn.deployment import dependency_identity

    with pytest.raises(ValueError):
        dependency_identity("numpy==2.4.2", target={"sys_platform": "linux"})


@pytest.mark.parametrize("path", ["../escape", "/absolute", "a/../b", "a//b", "./a", "a\\b"])
def test_capsule_refuses_unsafe_payload_paths(path):
    from ohlryn.deployment import seal

    capsule = capsule_fixture()
    capsule.pop("digest")
    capsule["bootstrap"] = {path: "a" * 64}
    with pytest.raises(ValueError, match="path"):
        seal(capsule)


def test_payload_verifier_catches_bootstrap_tampering_and_unlisted_files(tmp_path):
    from ohlryn.deployment import seal, verify_payload

    capsule = capsule_fixture()
    capsule.pop("digest")
    entries = [
        capsule["engine"]["wheel"],
        capsule["dependencies"]["lock"],
        capsule["dependencies"]["export"],
    ]
    for entry in entries:
        path = tmp_path / entry["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture")
        entry["sha256"] = hashlib.sha256(b"fixture").hexdigest()
    for mapping in [capsule["source"]["files"], capsule["documents"], capsule["bootstrap"]]:
        for name in mapping:
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture")
            mapping[name] = hashlib.sha256(b"fixture").hexdigest()
    capsule = seal(capsule)
    verify_payload(capsule, tmp_path)
    bootstrap = tmp_path / "bootstrap.py"
    bootstrap.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="bootstrap.py"):
        verify_payload(capsule, tmp_path)
    bootstrap.write_bytes(b"fixture")
    bootstrap.unlink()
    bootstrap.symlink_to(tmp_path / "strategy.json")
    with pytest.raises(ValueError, match="symlink"):
        verify_payload(capsule, tmp_path)
    bootstrap.unlink()
    bootstrap.write_bytes(b"fixture")
    (tmp_path / "unexpected.py").write_text("# implicit source is forbidden")
    with pytest.raises(ValueError, match="inventory"):
        verify_payload(capsule, tmp_path)


def test_duplicate_json_keys_are_rejected_before_identity_check(tmp_path):
    from ohlryn.deployment import read_artifact

    path = tmp_path / "artifact.json"
    path.write_text('{"schema_version":2,"schema_version":1}')
    with pytest.raises(ValueError, match="duplicate"):
        read_artifact(path)


@pytest.mark.parametrize("timestamp", ["not-a-dateZ", "2026-99-99T00:00:00Z"])
def test_attestation_rejects_invalid_verification_time(timestamp):
    from ohlryn.deployment import seal

    attestation = attestation_fixture(capsule_fixture())
    attestation.pop("digest")
    with pytest.raises(ValueError):
        seal(attestation | {"verified_at": timestamp})


def test_immutable_git_dependency_graph_is_accepted_by_capsule():
    from ohlryn.deployment import dependency_identity, seal

    capsule = capsule_fixture()
    capsule.pop("digest")
    graph = dependency_identity(
        "demo @ git+https://example.test/demo@" + "a" * 40, target=target_fixture()
    )
    capsule["dependencies"].update(graph)
    assert seal(capsule)["dependencies"]["packages"][0]["version"] == ""


@pytest.mark.parametrize("version", ["==garbage", "==1,>=0", "==1;bad"])
def test_artifact_reader_rejects_invalid_pins_even_with_recomputed_digests(version):
    from ohlryn.deployment import seal, verify

    capsule = capsule_fixture()
    dependencies = capsule["dependencies"]
    dependencies["packages"] = [
        {"name": "demo", "version": version, "source": "https://pypi.org/simple"}
    ]
    dependencies["dependency_digest"] = digest(
        {key: dependencies[key] for key in ("target", "extras", "packages")}
    )
    capsule["digest"] = digest({k: v for k, v in capsule.items() if k != "digest"})
    with pytest.raises(ValueError):
        verify(capsule)
    with pytest.raises(ValueError):
        seal(
            {
                "kind": "materialization-receipt",
                "capsule_digest": "a" * 64,
                "dependency_digest": "b" * 64,
                "engine": capsule["engine"],
                "target": target_fixture(),
                "installed": dependencies["packages"],
                "launcher_sha256": "c" * 64,
            }
        )


def _old_sealed(document):
    """Seal the way releases did while the formats still carried a version."""

    return document | {"digest": digest(document)}


def old_capsule_fixture():
    """A capsule as an earlier release built it: versioned, with the version
    inside the dependency graph its ``dependency_digest`` covers."""

    capsule = {key: value for key, value in capsule_fixture().items() if key != "digest"}
    graph = {"schema_version": 1, "target": target_fixture(), "extras": [], "packages": []}
    capsule["dependencies"] = {
        **capsule["dependencies"],
        **graph,
        "dependency_digest": digest(graph),
    }
    return _old_sealed({**capsule, "schema_version": 1})


def old_candidate_fixture():
    capsule = old_capsule_fixture()
    attestation = {
        key: value for key, value in attestation_fixture(capsule).items() if key != "digest"
    }
    attestation = _old_sealed(
        {**attestation, "schema_version": 1, "verification_schema_version": 1}
    )
    return _old_sealed(
        {
            "kind": "deployment-candidate",
            "schema_version": 1,
            "capsule": capsule,
            "attestation": attestation,
        }
    )


def test_documents_stored_with_their_old_format_version_still_verify_as_themselves():
    """이미 발행·설치된 capsule/candidate/receipt는 schema_version을 품은 채

    자기 digest로 검증된다.
    """

    from ohlryn.deployment import verify

    candidate = old_candidate_fixture()
    assert verify(candidate) == candidate
    assert verify(candidate["capsule"])["digest"] == candidate["capsule"]["digest"]
    receipt = _old_sealed(
        {
            "kind": "materialization-receipt",
            "schema_version": 1,
            "capsule_digest": "a" * 64,
            "dependency_digest": "b" * 64,
            "engine": {
                "git_ref": "c" * 40,
                "wheel": {"path": "engine/ohlryn.whl", "sha256": "d" * 64},
            },
            "target": target_fixture(),
            "installed": [],
            "launcher_sha256": "e" * 64,
        }
    )
    assert verify(receipt) == receipt


def test_the_old_version_stays_covered_by_the_digests_that_included_it():
    from ohlryn.deployment import verify

    capsule = old_capsule_fixture()
    with pytest.raises(ValueError, match="artifact digest"):
        verify(capsule | {"schema_version": 2})
    # Re-sealing over a graph whose version was edited still trips the graph digest.
    edited = {key: value for key, value in capsule.items() if key != "digest"}
    edited["dependencies"] = {**edited["dependencies"], "schema_version": 2}
    with pytest.raises(ValueError, match="dependency digest"):
        verify(_old_sealed(edited))


def test_the_graph_vector_419_recorded_still_verifies_inside_a_capsule():
    import json
    from pathlib import Path

    from ohlryn.deployment import verify

    fixture = json.loads(
        (Path(__file__).parent / "fixtures/deployment/vector-419-identity.json").read_text()
    )
    graph = {key: value for key, value in fixture["expected"].items() if key != "dependency_digest"}
    capsule = {key: value for key, value in capsule_fixture().items() if key != "digest"}
    capsule["dependencies"] = {
        **capsule["dependencies"],
        "schema_version": 1,
        **graph,
        # The digest Vector #419 recorded, over the graph as it then was.
        "dependency_digest": "306328b2df64bda999aeb668c6686b698c133402be6bf452052bd2d3097bb919",
    }
    assert verify(_old_sealed(capsule))


def test_a_new_dependency_graph_carries_no_format_version():
    from ohlryn.deployment import dependency_identity

    graph = dependency_identity("numpy==2.4.2", target=target_fixture())

    assert "schema_version" not in graph
