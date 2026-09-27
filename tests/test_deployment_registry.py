"""Per-bot pending/active/retained/retired pointers, and what they protect.

Materializing a real release is a whole other subsystem's concern
(``test_host_materializer.py``); these tests fabricate the one fact the
registry actually reads off a release -- its ``capsule.json`` -- so state
transitions can be tested without paying for a real ``uv``-backed install.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from test_deployment_contract import attestation_fixture, capsule_fixture

from ohlryn.deployment import registry as registry_module
from ohlryn.deployment import seal, verify
from ohlryn.deployment.registry import (
    activate,
    prepare,
    protected_candidate_digests,
    protected_capsule_digests,
    read_entry,
    read_events,
    retire,
    rollback,
)


def _candidate(capsule: dict | None = None) -> dict:
    capsule = capsule or capsule_fixture()
    attestation = attestation_fixture(capsule)
    return seal(
        {
            "kind": "deployment-candidate",
            "capsule": capsule,
            "attestation": attestation,
        }
    )


def _variant_capsule() -> dict:
    """A second, distinct, schema-valid capsule -- same shape, different digest."""

    base = capsule_fixture()
    unsealed = {key: value for key, value in base.items() if key != "digest"}
    unsealed["engine"] = {
        **unsealed["engine"],
        "wheel": {"path": "engine/ohlryn.whl", "sha256": "9" * 64},
    }
    return seal(unsealed)


def _fake_release(root: Path, capsule: dict) -> Path:
    from ohlryn.deployment._host import OWNER
    from ohlryn.deployment.integrity import canonical_bytes

    root.mkdir(parents=True, exist_ok=True)
    owner = root / ".owner.json"
    if not owner.exists():
        owner.write_bytes(canonical_bytes(OWNER))
    release = root / "releases" / capsule["digest"]
    release.mkdir(parents=True, exist_ok=True)
    (release / "capsule.json").write_bytes(json.dumps(capsule).encode())
    return release


def _prepared(root: Path, bot: str, capsule: dict | None = None) -> dict:
    """Prepare a fresh candidate against a fake release; return the candidate."""

    capsule = capsule or capsule_fixture()
    candidate = _candidate(capsule)
    _fake_release(root, capsule)
    prepare(root, bot, candidate)
    return candidate


def test_prepare_refuses_a_candidate_with_no_materialized_release(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no materialized release"):
        prepare(tmp_path, "bot-a", _candidate())


def test_prepare_refuses_a_release_whose_capsule_json_was_swapped(tmp_path: Path) -> None:
    capsule = capsule_fixture()
    candidate = _candidate(capsule)
    release = _fake_release(tmp_path, capsule)
    (release / "capsule.json").write_bytes(json.dumps(_variant_capsule()).encode())

    with pytest.raises(ValueError, match="capsule digest differs"):
        prepare(tmp_path, "bot-a", candidate)


def test_prepare_refuses_a_symlinked_release_directory(tmp_path: Path) -> None:
    capsule = capsule_fixture()
    candidate = _candidate(capsule)
    real = _fake_release(tmp_path, capsule)
    real.rename(tmp_path / "elsewhere")
    (tmp_path / "releases" / capsule["digest"]).symlink_to(tmp_path / "elsewhere")

    with pytest.raises(ValueError, match="no materialized release"):
        prepare(tmp_path, "bot-a", candidate)


def test_prepare_refuses_a_candidate_whose_digest_no_longer_matches_its_contents(
    tmp_path: Path,
) -> None:
    """The boundary that persists a candidate must not trust it unverified."""

    capsule = capsule_fixture()
    candidate = _candidate(capsule)
    _fake_release(tmp_path, capsule)
    tampered = {
        **candidate,
        "attestation": {**candidate["attestation"], "verified_at": "2099-01-01T00:00:00Z"},
    }

    with pytest.raises(ValueError):
        prepare(tmp_path, "bot-a", tampered)


def test_prepare_records_a_pending_candidate_and_publishes_it(tmp_path: Path) -> None:
    capsule = capsule_fixture()
    candidate = _candidate(capsule)
    _fake_release(tmp_path, capsule)

    entry = prepare(tmp_path, "bot-a", candidate)

    assert entry["pending"]["candidate_digest"] == candidate["digest"]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", entry["pending"]["prepared_at"])
    assert entry["active"] is None
    assert entry["retained"] == []
    assert read_entry(tmp_path, "bot-a") == entry
    published_path = tmp_path / "candidates" / f"{candidate['digest']}.json"
    assert published_path.is_file()
    assert verify(json.loads(published_path.read_bytes())) == candidate


def test_prepare_is_idempotent_for_the_same_candidate(tmp_path: Path) -> None:
    capsule = capsule_fixture()
    candidate = _candidate(capsule)
    _fake_release(tmp_path, capsule)

    prepare(tmp_path, "bot-a", candidate)
    prepare(tmp_path, "bot-a", candidate)  # must not raise: same digest, same bytes


def test_read_entry_refuses_a_symlinked_entry_file(tmp_path: Path) -> None:
    candidate = _prepared(tmp_path, "bot-a")
    activate(tmp_path, "bot-a", candidate["digest"])
    real = tmp_path / "registry" / "bot-a.json"
    real.rename(tmp_path / "registry" / "elsewhere.json")
    real.symlink_to(tmp_path / "registry" / "elsewhere.json")

    with pytest.raises(ValueError, match="cannot be a symlink"):
        read_entry(tmp_path, "bot-a")


def test_activate_promotes_pending_and_clears_it(tmp_path: Path) -> None:
    candidate = _prepared(tmp_path, "bot-a")

    entry = activate(tmp_path, "bot-a", candidate["digest"])

    assert entry["active"]["candidate_digest"] == candidate["digest"]
    assert entry["pending"] is None
    assert entry["retained"] == []


def test_activate_refuses_when_nothing_is_pending(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no pending candidate"):
        activate(tmp_path, "bot-a", "a" * 64)


def test_activate_refuses_a_digest_that_is_not_what_is_pending(tmp_path: Path) -> None:
    """A concurrent prepare must not let a caller activate the wrong candidate."""

    intended = _prepared(tmp_path, "bot-a")
    swapped_in = _prepared(tmp_path, "bot-a", _variant_capsule())
    assert swapped_in["digest"] != intended["digest"]

    with pytest.raises(ValueError, match="another prepare ran first"):
        activate(tmp_path, "bot-a", intended["digest"])


def test_a_second_activation_retains_the_first_active(tmp_path: Path) -> None:
    first = _prepared(tmp_path, "bot-a")
    activate(tmp_path, "bot-a", first["digest"])

    second = _prepared(tmp_path, "bot-a", _variant_capsule())
    entry = activate(tmp_path, "bot-a", second["digest"])

    assert entry["active"]["candidate_digest"] == second["digest"]
    assert [item["candidate_digest"] for item in entry["retained"]] == [first["digest"]]


def test_rollback_swaps_active_for_a_retained_candidate(tmp_path: Path) -> None:
    first = _prepared(tmp_path, "bot-a")
    activate(tmp_path, "bot-a", first["digest"])
    second = _prepared(tmp_path, "bot-a", _variant_capsule())
    activate(tmp_path, "bot-a", second["digest"])

    entry = rollback(tmp_path, "bot-a", first["digest"])

    assert entry["active"]["candidate_digest"] == first["digest"]
    assert [item["candidate_digest"] for item in entry["retained"]] == [second["digest"]]


def test_rollback_refuses_a_candidate_this_bot_never_retained(tmp_path: Path) -> None:
    candidate = _prepared(tmp_path, "bot-a")
    activate(tmp_path, "bot-a", candidate["digest"])

    with pytest.raises(ValueError, match="not a retained rollback target"):
        rollback(tmp_path, "bot-a", "f" * 64)


def test_retire_narrows_retained_without_touching_active(tmp_path: Path) -> None:
    first = _prepared(tmp_path, "bot-a")
    activate(tmp_path, "bot-a", first["digest"])
    second = _prepared(tmp_path, "bot-a", _variant_capsule())
    activate(tmp_path, "bot-a", second["digest"])

    entry = retire(tmp_path, "bot-a", first["digest"])

    assert entry["retained"] == []
    assert entry["retired"] == [first["digest"]]
    assert entry["active"]["candidate_digest"] == second["digest"]


def test_every_registry_transition_appends_the_resulting_state_to_bot_history(
    tmp_path: Path,
) -> None:
    first = _prepared(tmp_path, "bot-a")
    activate(tmp_path, "bot-a", first["digest"])
    second = _prepared(tmp_path, "bot-a", _variant_capsule())
    activate(tmp_path, "bot-a", second["digest"])
    rollback(tmp_path, "bot-a", first["digest"])
    final = retire(tmp_path, "bot-a", second["digest"])

    events = read_events(tmp_path, "bot-a")

    assert [event["action"] for event in events] == [
        "prepare",
        "activate",
        "prepare",
        "activate",
        "rollback",
        "retire",
    ]
    assert [event["candidate_digest"] for event in events] == [
        first["digest"],
        first["digest"],
        second["digest"],
        second["digest"],
        first["digest"],
        second["digest"],
    ]
    assert events[-1]["state"] == final
    assert events[-1]["state"] == read_entry(tmp_path, "bot-a")
    assert all(event["bot"] == "bot-a" for event in events)
    assert all(event["kind"] == "installed-release-registry-event" for event in events)
    assert all("schema_version" not in event for event in events)


def test_an_event_append_failure_restores_the_previous_registry_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = _prepared(tmp_path, "bot-a")
    before = read_entry(tmp_path, "bot-a")
    before_events = read_events(tmp_path, "bot-a")

    def fail_append(*_args, **_kwargs) -> None:
        raise OSError("injected history write failure")

    monkeypatch.setattr(registry_module, "_append_event", fail_append)

    with pytest.raises(OSError, match="injected history write failure"):
        activate(tmp_path, "bot-a", candidate["digest"])

    assert read_entry(tmp_path, "bot-a") == before
    assert read_events(tmp_path, "bot-a") == before_events


def test_a_failure_after_appending_the_event_removes_that_uncommitted_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = _prepared(tmp_path, "bot-a")
    before = read_entry(tmp_path, "bot-a")
    before_events = read_events(tmp_path, "bot-a")
    append = registry_module._append_event

    def append_then_fail(*args, **kwargs) -> None:
        append(*args, **kwargs)
        raise OSError("injected failure after event append")

    monkeypatch.setattr(registry_module, "_append_event", append_then_fail)

    with pytest.raises(OSError, match="injected failure after event append"):
        activate(tmp_path, "bot-a", candidate["digest"])

    assert read_entry(tmp_path, "bot-a") == before
    assert read_events(tmp_path, "bot-a") == before_events


def test_a_failure_after_replacing_state_restores_it_before_returning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = _prepared(tmp_path, "bot-a")
    before = read_entry(tmp_path, "bot-a")
    before_events = read_events(tmp_path, "bot-a")
    write = registry_module._write_entry
    injected = False

    def write_then_fail(root: Path, bot: str, entry: dict) -> None:
        nonlocal injected
        write(root, bot, entry)
        if not injected and entry["active"] is not None:
            injected = True
            raise OSError("injected failure after state replace")

    monkeypatch.setattr(registry_module, "_write_entry", write_then_fail)

    with pytest.raises(OSError, match="injected failure after state replace"):
        activate(tmp_path, "bot-a", candidate["digest"])

    assert read_entry(tmp_path, "bot-a") == before
    assert read_events(tmp_path, "bot-a") == before_events


def test_retire_refuses_the_active_candidate(tmp_path: Path) -> None:
    candidate = _prepared(tmp_path, "bot-a")
    activate(tmp_path, "bot-a", candidate["digest"])

    with pytest.raises(ValueError, match="currently active"):
        retire(tmp_path, "bot-a", candidate["digest"])


def test_retire_refuses_a_candidate_this_bot_never_retained(tmp_path: Path) -> None:
    _prepared(tmp_path, "bot-a")

    with pytest.raises(ValueError, match="not retained"):
        retire(tmp_path, "bot-a", "f" * 64)


def test_activate_refuses_the_digest_that_is_already_active(tmp_path: Path) -> None:
    candidate = _prepared(tmp_path, "bot-a")
    activate(tmp_path, "bot-a", candidate["digest"])
    _prepared(tmp_path, "bot-a", candidate["capsule"])  # re-prepare the same candidate

    with pytest.raises(ValueError, match="already active"):
        activate(tmp_path, "bot-a", candidate["digest"])


def test_rollback_refuses_the_digest_that_is_already_active(tmp_path: Path) -> None:
    candidate = _prepared(tmp_path, "bot-a")
    activate(tmp_path, "bot-a", candidate["digest"])

    with pytest.raises(ValueError, match="already active"):
        rollback(tmp_path, "bot-a", candidate["digest"])


def test_reactivating_a_prior_candidate_never_leaves_it_in_both_active_and_retained(
    tmp_path: Path,
) -> None:
    """The exact sequence an independent review found could duplicate state:
    activate A, activate B, re-prepare A, activate A again."""

    first = _prepared(tmp_path, "bot-a")
    activate(tmp_path, "bot-a", first["digest"])
    second = _prepared(tmp_path, "bot-a", _variant_capsule())
    activate(tmp_path, "bot-a", second["digest"])
    _prepared(tmp_path, "bot-a", first["capsule"])
    entry = activate(tmp_path, "bot-a", first["digest"])

    assert entry["active"]["candidate_digest"] == first["digest"]
    retained_digests = [item["candidate_digest"] for item in entry["retained"]]
    assert retained_digests == [second["digest"]]
    assert first["digest"] not in entry["retired"]


def test_protected_digests_span_every_bot_on_the_root(tmp_path: Path) -> None:
    a_candidate = _prepared(tmp_path, "bot-a")
    activate(tmp_path, "bot-a", a_candidate["digest"])

    b_candidate = _prepared(tmp_path, "bot-b", _variant_capsule())  # left pending

    assert protected_candidate_digests(tmp_path) == {a_candidate["digest"], b_candidate["digest"]}
    assert protected_capsule_digests(tmp_path) == {
        a_candidate["capsule"]["digest"],
        b_candidate["capsule"]["digest"],
    }


def test_a_retained_rollback_target_is_still_protected(tmp_path: Path) -> None:
    """The rollback half of the reference set: retained, not just active."""

    first = _prepared(tmp_path, "bot-a")
    activate(tmp_path, "bot-a", first["digest"])
    second = _prepared(tmp_path, "bot-a", _variant_capsule())
    activate(tmp_path, "bot-a", second["digest"])

    protected_candidates = protected_candidate_digests(tmp_path)
    protected_capsules = protected_capsule_digests(tmp_path)

    assert first["digest"] in protected_candidates
    assert second["digest"] in protected_candidates
    assert first["capsule"]["digest"] in protected_capsules
    assert second["capsule"]["digest"] in protected_capsules


def test_retired_candidates_are_not_protected(tmp_path: Path) -> None:
    first = _prepared(tmp_path, "bot-a")
    activate(tmp_path, "bot-a", first["digest"])
    second = _prepared(tmp_path, "bot-a", _variant_capsule())
    activate(tmp_path, "bot-a", second["digest"])
    retire(tmp_path, "bot-a", first["digest"])

    assert first["digest"] not in protected_candidate_digests(tmp_path)
    assert first["capsule"]["digest"] not in protected_capsule_digests(tmp_path)
    assert second["digest"] in protected_candidate_digests(tmp_path)


def test_an_unresolved_candidate_reference_is_refused_not_silently_dropped(
    tmp_path: Path,
) -> None:
    """A registry entry naming a candidate whose file is missing must be a hard
    failure: silently excluding its capsule would let a GC delete a release a
    bot's own pointer still names."""

    candidate = _prepared(tmp_path, "bot-a")
    (tmp_path / "candidates" / f"{candidate['digest']}.json").unlink()

    assert candidate["digest"] in protected_candidate_digests(tmp_path)
    with pytest.raises(ValueError, match="missing from the candidate store"):
        protected_capsule_digests(tmp_path)


def test_an_absent_registry_directory_is_the_only_case_that_is_empty(tmp_path: Path) -> None:
    assert protected_candidate_digests(tmp_path) == frozenset()
    assert protected_capsule_digests(tmp_path) == frozenset()


def test_a_symlinked_registry_directory_is_refused_not_treated_as_empty(
    tmp_path: Path,
) -> None:
    _prepared(tmp_path, "bot-a")
    real = tmp_path / "registry"
    real.rename(tmp_path / "registry-real")
    real.symlink_to(tmp_path / "registry-real")

    with pytest.raises(ValueError, match="cannot be a symlink"):
        protected_candidate_digests(tmp_path)


def test_a_symlinked_registry_entry_is_refused_not_skipped(tmp_path: Path) -> None:
    _prepared(tmp_path, "bot-a")
    real = tmp_path / "registry" / "bot-a.json"
    real.rename(tmp_path / "registry" / "bot-a-real.json")
    real.symlink_to(tmp_path / "registry" / "bot-a-real.json")

    with pytest.raises(ValueError, match="cannot be a symlink"):
        protected_candidate_digests(tmp_path)


def _old_root(root: Path) -> dict:
    """A host root as earlier releases left it: every document versioned."""

    from test_deployment_contract import old_candidate_fixture

    from ohlryn.deployment.integrity import canonical_bytes

    old = old_candidate_fixture()
    root.mkdir(parents=True, exist_ok=True)
    (root / ".owner.json").write_bytes(
        canonical_bytes({"kind": "ohlryn-runtime-root", "schema_version": 1})
    )
    _fake_release(root, old["capsule"])
    (root / "candidates").mkdir()
    (root / "candidates" / f"{old['digest']}.json").write_bytes(canonical_bytes(old))
    (root / "registry").mkdir()
    (root / "registry" / "bot-a.json").write_bytes(
        canonical_bytes(
            {
                "kind": "installed-release-registry-entry",
                "schema_version": 1,
                "bot": "bot-a",
                "pending": None,
                "active": {
                    "candidate_digest": old["digest"],
                    "activated_at": "2026-09-01T00:00:00Z",
                },
                "retained": [],
                "retired": [],
            }
        )
    )
    return old


def test_a_root_written_with_old_format_versions_keeps_working(tmp_path: Path) -> None:
    """서버에 이미 있는 owner marker·registry entry·candidate는 schema_version을 품고 있다.

    새 엔진이 그 root를 소유로 인정하고, entry를 읽고, 그 위에 다음 배포를 올릴 수 있어야 한다.
    """

    old = _old_root(tmp_path)

    assert read_entry(tmp_path, "bot-a")["active"]["candidate_digest"] == old["digest"]
    assert protected_candidate_digests(tmp_path) == {old["digest"]}
    assert protected_capsule_digests(tmp_path) == {old["capsule"]["digest"]}

    new = _prepared(tmp_path, "bot-a", _variant_capsule())
    entry = activate(tmp_path, "bot-a", new["digest"])

    assert [item["candidate_digest"] for item in entry["retained"]] == [old["digest"]]
    stored = json.loads((tmp_path / "registry" / "bot-a.json").read_bytes())
    assert "schema_version" not in stored
    assert "schema_version" not in new
    # The marker an earlier release wrote is recognised, not rewritten.
    assert json.loads((tmp_path / ".owner.json").read_bytes())["schema_version"] == 1
    # And the old candidate is still a rollback target.
    assert rollback(tmp_path, "bot-a", old["digest"])["active"]["candidate_digest"] == old["digest"]


def test_an_old_entry_with_an_unknown_field_is_still_refused(tmp_path: Path) -> None:
    _old_root(tmp_path)
    path = tmp_path / "registry" / "bot-a.json"
    path.write_text(json.dumps({**json.loads(path.read_bytes()), "future": 1}))

    with pytest.raises(ValueError, match="unexpected shape"):
        read_entry(tmp_path, "bot-a")


def test_a_runtime_root_marker_of_another_kind_is_refused(tmp_path: Path) -> None:
    from ohlryn.deployment.integrity import canonical_bytes

    tmp_path.joinpath(".owner.json").write_bytes(
        canonical_bytes({"kind": "something-else", "schema_version": 1})
    )
    capsule = capsule_fixture()
    _fake_release(tmp_path, capsule)

    with pytest.raises(ValueError, match="immutable artifact differs"):
        prepare(tmp_path, "bot-a", _candidate(capsule))
