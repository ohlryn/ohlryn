"""The operator's local, content-addressed capsule/candidate store.

Single-writer, immutable, no locking -- unlike registry.py's remote managed
root. These tests are about the store's own guarantees (idempotent publish,
clear refusal of the unpublished), not about building real capsules end to
end (test_remote_materialize.py and test_candidate_deploy.py already cover
that surface).
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
from _deployment_fixtures import project, wheel
from test_deployment_contract import attestation_fixture

from ohlryn.deployment import build_capsule, local_store, read_artifact, runtime_target, seal
from ohlryn.deployment.builder import EngineWheel


def _capsule(tmp_path: Path) -> Path:
    engine = EngineWheel.from_path(wheel(tmp_path / "engine"), git_ref="a" * 40)
    strategy = wheel(tmp_path / "strategy", "external", name="sample_strategy", version="1.0.0")
    source = project(tmp_path / "project", engine.path)
    output = tmp_path / "built-capsule"
    build_capsule(
        source,
        output,
        engine=engine,
        target=runtime_target(),
        source_roots=[],
        strategy_wheel=strategy,
        documents=["strategy.json"],
    )
    return output


def _candidate_for(capsule_directory: Path, tmp_path: Path) -> dict:
    capsule = read_artifact(capsule_directory / "capsule.json")
    run_directory = tmp_path / "run"
    run_directory.mkdir()
    (run_directory / "manifest.json").write_text(json.dumps({"spec_fingerprint": "f" * 64}))
    return seal(
        {
            "kind": "deployment-candidate",
            "capsule": capsule,
            "attestation": attestation_fixture(capsule),
        }
    )


def test_publish_capsule_is_named_by_its_own_digest(tmp_path: Path) -> None:
    built = _capsule(tmp_path / "a")
    digest = read_artifact(built / "capsule.json")["digest"]
    root = tmp_path / "store"

    destination = local_store.publish_capsule(root, built)

    assert destination == local_store.capsule_directory(root, digest)
    assert (destination / "capsule.json").is_file()
    assert local_store.read_capsule(root, digest)["digest"] == digest


def test_publish_capsule_twice_is_a_no_op(tmp_path: Path) -> None:
    built = _capsule(tmp_path / "a")
    root = tmp_path / "store"

    first = local_store.publish_capsule(root, built)
    second = local_store.publish_capsule(root, built)

    assert first == second
    assert first.is_dir()


def test_read_capsule_refuses_an_unpublished_digest(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no capsule published"):
        local_store.read_capsule(tmp_path / "store", "a" * 64)


def test_publish_and_read_candidate_round_trips(tmp_path: Path) -> None:
    built = _capsule(tmp_path / "a")
    candidate = _candidate_for(built, tmp_path)
    root = tmp_path / "store"

    path = local_store.publish_candidate(root, candidate)

    assert path == local_store.candidate_path(root, candidate["digest"])
    assert local_store.read_candidate(root, candidate["digest"]) == candidate


def test_a_store_written_with_old_format_versions_still_reads(tmp_path: Path) -> None:
    """이미 로컬 store에 쌓인 capsule·candidate는 schema_version을 품은 채 제 digest로 읽힌다."""

    from test_deployment_contract import old_candidate_fixture

    old = old_candidate_fixture()
    root = tmp_path / "store"
    capsule_directory = local_store.capsule_directory(root, old["capsule"]["digest"])
    capsule_directory.mkdir(parents=True)
    (capsule_directory / "capsule.json").write_text(json.dumps(old["capsule"]))
    # As publish_candidate wrote it, without re-verifying through today's writer.
    candidate_path = local_store.candidate_path(root, old["digest"])
    candidate_path.parent.mkdir(parents=True)
    candidate_path.write_text(json.dumps(old, indent=2, sort_keys=True) + "\n")

    assert local_store.read_capsule(root, old["capsule"]["digest"]) == old["capsule"]
    assert local_store.read_candidate(root, old["digest"]) == old
    assert local_store.find_candidate_for_capsule(root, old["capsule"]["digest"]) == old


def test_publish_candidate_twice_is_a_no_op(tmp_path: Path) -> None:
    built = _capsule(tmp_path / "a")
    candidate = _candidate_for(built, tmp_path)
    root = tmp_path / "store"

    first = local_store.publish_candidate(root, candidate)
    second = local_store.publish_candidate(root, candidate)

    assert first == second
    assert local_store.read_candidate(root, candidate["digest"]) == candidate


def test_find_candidate_for_capsule_reuses_only_a_valid_published_candidate(
    tmp_path: Path,
) -> None:
    built = _capsule(tmp_path / "a")
    candidate = _candidate_for(built, tmp_path)
    root = tmp_path / "store"
    capsule_digest = candidate["capsule"]["digest"]

    assert local_store.find_candidate_for_capsule(root, capsule_digest) is None
    malformed = local_store.candidate_path(root, "0" * 64)
    malformed.parent.mkdir(parents=True)
    malformed.write_text("not json", encoding="utf-8")
    local_store.publish_candidate(root, candidate)

    assert local_store.find_candidate_for_capsule(root, capsule_digest) == candidate


def test_candidate_reuse_requires_matching_market_data_and_a_saved_summary(
    tmp_path: Path,
) -> None:
    built = _capsule(tmp_path / "a")
    candidate = _candidate_for(built, tmp_path)
    root = tmp_path / "store"
    local_store.publish_candidate(root, candidate)
    local_store.publish_run_summary(root, candidate["digest"], {"reports": []})
    artifact = local_store.run_artifact_directory(root, candidate["digest"])
    artifact.mkdir(parents=True)
    (artifact / "manifest.json").write_text("{}")
    capsule_digest = candidate["capsule"]["digest"]
    files = {"binance/futures/BTC.feather": "a" * 64}
    data_digest = hashlib.sha256(
        json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()

    assert (
        local_store.find_candidate_for_capsule(root, capsule_digest, data_digest=data_digest)
        is None
    )
    local_store.publish_run_inputs(
        root, candidate["digest"], {"data_digest": data_digest, "files": files}
    )
    assert (
        local_store.find_candidate_for_capsule(root, capsule_digest, data_digest=data_digest)
        == candidate
    )
    assert (
        local_store.find_candidate_for_capsule(root, capsule_digest, data_digest="b" * 64) is None
    )

    (artifact / "manifest.json").unlink()
    assert (
        local_store.find_candidate_for_capsule(root, capsule_digest, data_digest=data_digest)
        == candidate
    )
    local_store.run_summary_path(root, candidate["digest"]).unlink()
    assert (
        local_store.find_candidate_for_capsule(root, capsule_digest, data_digest=data_digest)
        is None
    )
    local_store.run_summary_path(root, candidate["digest"]).write_text("not json")
    assert (
        local_store.find_candidate_for_capsule(root, capsule_digest, data_digest=data_digest)
        is None
    )


def test_publish_candidate_refuses_a_document_that_is_not_a_candidate(tmp_path: Path) -> None:
    built = _capsule(tmp_path / "a")
    capsule = read_artifact(built / "capsule.json")

    with pytest.raises(ValueError, match="deployment-candidate"):
        local_store.publish_candidate(tmp_path / "store", capsule)


def test_read_candidate_refuses_an_unpublished_digest(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no candidate published"):
        local_store.read_candidate(tmp_path / "store", "b" * 64)


def test_read_candidate_refuses_a_digest_that_does_not_match_the_file(tmp_path: Path) -> None:
    """``read_artifact`` only checks internal self-consistency -- a
    hand-copied or renamed file at the wrong digest-named path would
    otherwise be silently trusted as whatever the path claims."""

    built = _capsule(tmp_path / "a")
    candidate = _candidate_for(built, tmp_path)
    root = tmp_path / "store"
    local_store.publish_candidate(root, candidate)
    wrong_digest = "0" * 64
    assert wrong_digest != candidate["digest"]
    local_store.candidate_path(root, wrong_digest).write_bytes(
        local_store.candidate_path(root, candidate["digest"]).read_bytes()
    )

    with pytest.raises(ValueError, match="not the requested"):
        local_store.read_candidate(root, wrong_digest)


def test_read_capsule_refuses_a_digest_that_does_not_match_the_directory(tmp_path: Path) -> None:
    built = _capsule(tmp_path / "a")
    root = tmp_path / "store"
    real_digest = read_artifact(built / "capsule.json")["digest"]
    local_store.publish_capsule(root, built)
    wrong_digest = "1" * 64
    assert wrong_digest != real_digest
    import shutil

    shutil.copytree(
        local_store.capsule_directory(root, real_digest),
        local_store.capsule_directory(root, wrong_digest),
    )

    with pytest.raises(ValueError, match="not the requested"):
        local_store.read_capsule(root, wrong_digest)


def test_run_summary_round_trips_and_defaults_to_none(tmp_path: Path) -> None:
    root = tmp_path / "store"
    digest = "c" * 64

    assert local_store.read_run_summary(root, digest) is None

    local_store.publish_run_summary(root, digest, {"reports": []})

    assert local_store.read_run_summary(root, digest) == {"reports": []}


def test_publish_run_artifact_copies_the_directory(tmp_path: Path) -> None:
    root = tmp_path / "store"
    digest = "d" * 64
    source = tmp_path / "run"
    source.mkdir()
    (source / "trades.jsonl").write_text("{}\n")

    destination = local_store.publish_run_artifact(root, digest, source)

    assert destination == local_store.run_artifact_directory(root, digest)
    assert (destination / "trades.jsonl").read_text() == "{}\n"


def test_prune_removes_only_artifacts_outside_keep_digests(tmp_path: Path) -> None:
    root = tmp_path / "store"
    kept, pruned = "e" * 64, "f" * 64
    for digest in (kept, pruned):
        source = tmp_path / digest
        source.mkdir()
        (source / "trades.jsonl").write_text("{}\n")
        local_store.publish_run_artifact(root, digest, source)
        local_store.publish_run_summary(root, digest, {"reports": []})

    result = local_store.prune_unreferenced_run_artifacts(root, keep_digests=frozenset({kept}))

    assert result.pruned == (pruned,)
    assert result.failed == ()
    assert local_store.run_artifact_directory(root, kept).is_dir()
    assert not local_store.run_artifact_directory(root, pruned).exists()
    # The summary survives pruning -- only the heavy artifact is removed.
    assert local_store.read_run_summary(root, pruned) == {"reports": []}


def test_deploy_ref_round_trips_and_is_overwritten_by_the_next_deploy(tmp_path: Path) -> None:
    root = tmp_path / "store"

    assert local_store.read_deploy_refs(root) == {}

    local_store.write_deploy_ref(root, "bot-a", "a" * 64)
    assert local_store.read_deploy_refs(root) == {"bot-a": "a" * 64}

    local_store.write_deploy_ref(root, "bot-a", "b" * 64)
    assert local_store.read_deploy_refs(root) == {"bot-a": "b" * 64}


def _verify_release(store: Path, capsule: dict, *, age_seconds: float) -> Path:
    """A completed release, and the layers it needs, in the store's verify runtime."""

    import os

    from test_deployment_gc import _fake_layers_for
    from test_deployment_registry import _fake_release

    runtime = store.resolve() / "verify-runtime"
    release = _fake_release(runtime, capsule)
    (release / ".complete.json").write_bytes(b"{}")
    stamp = (release / ".complete.json").stat().st_mtime - age_seconds
    os.utime(release / ".complete.json", (stamp, stamp))
    _fake_layers_for(runtime, capsule, age_seconds=age_seconds)
    return release


def test_prune_verify_runtime_keeps_only_what_kept_candidates_ran_in(tmp_path: Path) -> None:
    from test_deployment_contract import capsule_fixture
    from test_deployment_registry import _candidate, _variant_capsule

    store = tmp_path / "store"
    kept, dropped, fresh = capsule_fixture(), _variant_capsule(), _other_capsule()
    candidate = _candidate(kept)
    local_store.publish_candidate(store, candidate)
    kept_release = _verify_release(store, kept, age_seconds=7200)
    dropped_release = _verify_release(store, dropped, age_seconds=7200)
    fresh_release = _verify_release(store, fresh, age_seconds=60)

    plan = local_store.prune_verify_runtime(
        store, keep_digests=frozenset({candidate["digest"], "f" * 64})
    )

    assert plan is not None
    assert plan["releases"]["removable"] == [dropped["digest"]]
    assert plan["wheels"]["removable"] == [dropped["engine"]["wheel"]["sha256"]]
    assert kept_release.exists() and fresh_release.exists()
    assert not dropped_release.exists()


def test_prune_verify_runtime_leaves_a_root_a_build_is_using(tmp_path: Path) -> None:
    from test_deployment_registry import _variant_capsule

    store = tmp_path / "store"
    release = _verify_release(store, _variant_capsule(), age_seconds=7200)

    with local_store.using_verify_runtime(store) as runtime:
        # Builds share it; only a prune is kept out, and it does not wait.
        with local_store.using_verify_runtime(store) as again:
            assert again == runtime == release.parent.parent
        assert local_store.prune_verify_runtime(store, keep_digests=frozenset()) is None
    assert release.exists()

    plan = local_store.prune_verify_runtime(store, keep_digests=frozenset())
    assert plan is not None and not release.exists()


def test_prune_verify_runtime_creates_nothing_in_a_store_without_one(tmp_path: Path) -> None:
    assert local_store.prune_verify_runtime(tmp_path / "store", keep_digests=frozenset()) == {}
    assert not (tmp_path / "store").exists()


def test_the_verify_runtime_is_canonical_under_a_symlinked_store(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")

    with local_store.using_verify_runtime(tmp_path / "link") as runtime:
        assert runtime == (tmp_path / "real").resolve() / "verify-runtime"


def _other_capsule() -> dict:
    from test_deployment_contract import capsule_fixture

    unsealed = {key: value for key, value in capsule_fixture().items() if key != "digest"}
    unsealed["engine"] = {
        **unsealed["engine"],
        "wheel": {"path": "engine/ohlryn.whl", "sha256": "8" * 64},
    }
    return seal(unsealed)


def test_a_build_record_sits_beside_the_candidate_and_never_changes_it(tmp_path: Path) -> None:
    """A build's stage times are kept, but outside anything a digest covers."""

    built = _capsule(tmp_path / "a")
    candidate = _candidate_for(built, tmp_path)
    root = tmp_path / "store"
    local_store.publish_capsule(root, built)
    local_store.publish_candidate(root, candidate)
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}

    record = {"kind": "candidate-build-record", "bot": "a/b", "candidate_digest": "x", "stages": []}
    first = local_store.publish_build_record(root, record)
    second = local_store.publish_build_record(root, record)

    assert first != second  # One per build, never overwritten.
    assert first.parent == second.parent == root / "build-records"
    assert re.fullmatch(r"\d{8}T\d{6}Z-a_b-[0-9a-f]{8}\.json", first.name)
    assert json.loads(first.read_text()) == record
    after = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    assert {path: after[path] for path in before} == before
    assert set(after) - set(before) == {first, second}
    assert local_store.read_candidate(root, candidate["digest"]) == candidate


def test_a_candidate_without_a_backtest_offers_no_run_to_reuse(tmp_path: Path) -> None:
    from test_capsule_only_candidate import capsule_only_candidate
    from test_deployment_contract import capsule_fixture

    capsule = capsule_fixture()
    candidate = capsule_only_candidate(capsule)
    inputs = candidate["verification"]["local_inputs"]
    local_store.publish_candidate(tmp_path, candidate)

    assert local_store.read_candidate(tmp_path, candidate["digest"]) == candidate
    assert local_store.find_candidate_for_capsule(tmp_path, capsule["digest"]) is None
    assert (
        local_store.find_local_performance_run(tmp_path, capsule["digest"], inputs["data_digest"])
        is None
    )


def test_prune_verify_runtime_keeps_what_a_candidate_without_a_backtest_was_checked_in(
    tmp_path: Path,
) -> None:
    from test_capsule_only_candidate import capsule_only_candidate
    from test_deployment_contract import capsule_fixture

    capsule = capsule_fixture()
    candidate = capsule_only_candidate(capsule)
    local_store.publish_candidate(tmp_path, candidate)
    release = _verify_release(tmp_path, capsule, age_seconds=7200)

    local_store.prune_verify_runtime(tmp_path, keep_digests=frozenset({candidate["digest"]}))

    assert release.exists()
