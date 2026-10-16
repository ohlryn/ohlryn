"""``ohlryn rollback``: swap a bot's active candidate for one it still holds
retained, without re-shipping anything.

Nothing here reaches a network -- ``remote_materialize``'s own
``subprocess.run`` is faked, the same discipline ``test_remote_materialize.py``
and ``test_prune_candidates_cli.py`` already use for every ssh-shaped call.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from test_candidate_comparison import _candidate_into, _manifest

from ohlryn.application.live.deploy import load_deploy_manifest
from ohlryn.application.live.deploy_receipt import create_deploy_receipt
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.rollout import VERIFY_STARTED_LABEL, build_rollback_plan
from ohlryn.deployment import local_store


def _registry_entry(*, active_digest: str, retained_digests: list[str]) -> dict:
    return {
        "kind": "installed-release-registry-entry",
        "bot": "bot-a",
        "pending": None,
        "active": {"candidate_digest": active_digest, "activated_at": "2026-01-01T00:00:00Z"},
        "retained": [
            {"candidate_digest": digest, "retained_at": "2026-01-01T00:00:00Z"}
            for digest in retained_digests
        ],
        "retired": [],
    }


def _load_manifest(path: Path, store: Path):
    manifest = load_deploy_manifest(path)
    bot = replace(
        manifest.bot("bot-a"),
        config=path.parent / "docs" / "strategy-run.jsonc",
        live=path.parent / "docs" / "live-a.jsonc",
        candidate_root=store,
    )
    return replace(manifest, bots={"bot-a": bot})


def _stub_remote(
    monkeypatch: pytest.MonkeyPatch, store: Path, *, registry_entry: dict | None
) -> list[tuple[str, ...]]:
    """Fake every ssh call ``build_rollback_plan`` makes: reading the
    registry entry, reading the target candidate document (served here from
    the LOCAL store, whose bytes are identical to what a real target would
    hold, since this is the same candidate this test published), and the
    rollback/doctor/unit steps themselves (never actually executed by
    building a plan alone -- only inspected)."""

    calls: list[tuple[str, ...]] = []

    def fake_run(argv: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess:
        calls.append(tuple(argv))
        assert argv[0] == "ssh"
        script = argv[2]
        if "registry/bot-a.json" in script:
            stdout = json.dumps(registry_entry) if registry_entry is not None else "null"
            return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")
        if "candidates/" in script:
            digest = script.split("candidates/", 1)[1].split(".json", 1)[0]
            candidate = local_store.read_candidate(store, digest)
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(candidate), stderr="")
        # Any other ssh-shaped step this plan runs (the rollback script,
        # doctor, install/preserve unit, daemon-reload, enable, restart,
        # is-active) -- plan CONSTRUCTION never calls these; only a full
        # ``--yes`` CLI run (test_rollback_updates_the_local_ref_...) does,
        # and this patches the real ``subprocess.run`` (the same object
        # ``ohlryn.cli``'s own locally-imported ``subprocess`` resolves to),
        # so one fake here covers both.
        return subprocess.CompletedProcess(argv, 0, stdout="active", stderr="")

    monkeypatch.setattr("ohlryn.application.live.remote_materialize.subprocess.run", fake_run)
    return calls


def test_rollback_plan_checks_swaps_and_restarts_without_shipping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    active = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    retained = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    manifest_path = _manifest(tmp_path, store, active)
    manifest = _load_manifest(manifest_path, tmp_path / "store")

    _stub_remote(
        monkeypatch,
        store,
        registry_entry=_registry_entry(
            active_digest=active["digest"], retained_digests=[retained["digest"]]
        ),
    )

    plan = build_rollback_plan(manifest, "bot-a", to=retained["digest"])

    labels = [step.label for step in plan.steps]
    assert "assemble the new release without running it" in labels
    assert any(label.startswith("roll bot-a back to") for label in labels)
    assert "reload the service manager" in labels
    assert "restart the bot on the rolled-back release" in labels
    assert VERIFY_STARTED_LABEL in labels
    # Check before the pointer swap, the same "check before the promise"
    # order the deploy path holds to for activate.
    assert labels.index("assemble the new release without running it") < labels.index(
        next(label for label in labels if label.startswith("roll bot-a back to"))
    )
    # Nothing shipped: no copy- or ship-shaped step anywhere in the plan.
    assert not any(label.startswith(("copy ", "ship ")) for label in labels)
    assert plan.candidate_digest == retained["digest"]
    assert plan.bundle.digest == retained["capsule"]["digest"]
    assert plan.bundle.files == ()
    rollback_step = next(step for step in plan.steps if step.label.startswith("roll bot-a back to"))
    assert active["capsule"]["digest"] in rollback_step.argv[2]
    assert retained["capsule"]["digest"] not in rollback_step.argv[2]


def test_rollback_accepts_an_unambiguous_digest_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    active = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    retained = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    manifest_path = _manifest(tmp_path, store, active)
    manifest = _load_manifest(manifest_path, store)

    _stub_remote(
        monkeypatch,
        store,
        registry_entry=_registry_entry(
            active_digest=active["digest"], retained_digests=[retained["digest"]]
        ),
    )

    plan = build_rollback_plan(manifest, "bot-a", to=retained["digest"][:12])

    assert plan.candidate_digest == retained["digest"]


def test_rollback_receipt_does_not_require_the_retained_candidate_locally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    active = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    retained = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    manifest_path = _manifest(tmp_path, store, active)
    manifest = _load_manifest(manifest_path, store)
    _stub_remote(
        monkeypatch,
        store,
        registry_entry=_registry_entry(
            active_digest=active["digest"], retained_digests=[retained["digest"]]
        ),
    )
    plan = build_rollback_plan(manifest, "bot-a", to=retained["digest"])
    local_store.candidate_path(store, retained["digest"]).unlink()

    _path, receipt = create_deploy_receipt(tmp_path / "receipts", manifest, plan)

    assert receipt["candidate_digest"] == retained["digest"]
    assert receipt["verified_runs"] == {}


def test_rollback_refuses_an_ambiguous_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    active = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    retained_a = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    retained_b = _candidate_into(store, tmp_path / "build-3", stake_amount=300.0)
    manifest_path = _manifest(tmp_path, store, active)
    manifest = _load_manifest(manifest_path, store)

    _stub_remote(
        monkeypatch,
        store,
        registry_entry=_registry_entry(
            active_digest=active["digest"],
            retained_digests=[retained_a["digest"], retained_b["digest"]],
        ),
    )

    # An empty prefix matches every retained digest -- always ambiguous with
    # more than one retained candidate.
    with pytest.raises(LiveConfigError, match="more than one"):
        build_rollback_plan(manifest, "bot-a", to="")


def test_rollback_refuses_a_digest_that_is_not_retained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Naming the ACTIVE digest, or one that was never retained at all, must
    be refused -- not silently treated as some other operation. ``rollback``
    swaps to a retained target only, the same distinction
    ``registry.rollback`` itself enforces."""

    store = tmp_path / "store"
    active = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    manifest_path = _manifest(tmp_path, store, active)
    manifest = _load_manifest(manifest_path, store)

    _stub_remote(
        monkeypatch,
        store,
        registry_entry=_registry_entry(active_digest=active["digest"], retained_digests=[]),
    )

    with pytest.raises(LiveConfigError, match="no retained candidate"):
        build_rollback_plan(manifest, "bot-a", to=active["digest"])


def test_rollback_refuses_a_local_bot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from _bot_configs import write_manifest, write_split_bot

    write_split_bot(tmp_path / "docs")
    manifest_path = write_manifest(
        tmp_path,
        bots={
            "bot-a": {
                "config": "docs/strategy.jsonc",
                "live": "docs/live.jsonc",
                "candidate_root": str(tmp_path / "store"),
            }
        },
    )
    manifest = _load_manifest(manifest_path, tmp_path / "store")

    with pytest.raises(LiveConfigError, match="nothing to roll back"):
        build_rollback_plan(manifest, "bot-a", to="a" * 64)


def test_rollback_refuses_a_bot_never_deployed_to_its_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    active = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    manifest_path = _manifest(tmp_path, store, active)
    manifest = _load_manifest(manifest_path, store)

    _stub_remote(monkeypatch, store, registry_entry=None)

    with pytest.raises(LiveConfigError, match="never been deployed"):
        build_rollback_plan(manifest, "bot-a", to="a" * 64)


def test_rollback_updates_the_local_ref_after_a_successful_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ohlryn.cli import main

    store = tmp_path / "store"
    active = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    retained = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    manifest_path = _manifest(tmp_path, store, active)
    manifest = _load_manifest(manifest_path, store)
    local_store.write_deploy_ref(store, "bot-a", active["digest"])
    _stub_remote(
        monkeypatch,
        store,
        registry_entry=_registry_entry(
            active_digest=active["digest"], retained_digests=[retained["digest"]]
        ),
    )
    monkeypatch.setattr(
        "ohlryn.application.live.deploy.load_deploy_manifest", lambda _path: manifest
    )
    uploaded: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "ohlryn.application.live.deploy_receipt.upload_deploy_receipt",
        lambda server, receipt: uploaded.append((server.name, dict(receipt))),
    )

    exit_code = main(
        [
            "rollback",
            "--deploy",
            str(manifest_path),
            "--bot",
            "bot-a",
            "--to",
            retained["digest"],
            "--yes",
        ]
    )

    assert exit_code == 0
    assert local_store.read_deploy_refs(store)["bot-a"] == retained["digest"]
    assert [(name, item["status"]) for name, item in uploaded] == [("server1", "deployed")]
    ((_name, receipt),) = uploaded
    assert receipt["completed_steps"]
    assert all(isinstance(item["seconds"], float) for item in receipt["completed_steps"])
    output = capsys.readouterr().out
    assert "rolled back" in output
    assert retained["digest"] in output


def test_rollback_points_the_reference_refresh_at_the_rolled_back_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    active = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    retained = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    manifest = _load_manifest(_manifest(tmp_path, store, active), store)
    _stub_remote(
        monkeypatch,
        store,
        registry_entry=_registry_entry(
            active_digest=active["digest"], retained_digests=[retained["digest"]]
        ),
    )

    plan = build_rollback_plan(manifest, "bot-a", to=retained["digest"])

    service = plan.reference_unit_text
    assert service is not None
    release = plan.release.as_posix()
    assert release.endswith(retained["capsule"]["digest"])
    assert f" {release}/bin/ohlryn reference refresh --config {release}/payload/" in service
    assert active["capsule"]["digest"] not in service
    labels = [step.label for step in plan.steps]
    assert (
        labels.index("install the reference service")
        < labels.index("install the reference timer")
        < labels.index("reload the service manager")
        < labels.index("start the reference timer")
        < labels.index("restart the bot on the rolled-back release")
    )


def test_rollback_yes_stages_every_unit_on_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ohlryn.cli import main

    store = tmp_path / "store"
    active = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    retained = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    manifest_path = _manifest(tmp_path, store, active)
    manifest = _load_manifest(manifest_path, store)
    _stub_remote(
        monkeypatch,
        store,
        registry_entry=_registry_entry(
            active_digest=active["digest"], retained_digests=[retained["digest"]]
        ),
    )
    plan = build_rollback_plan(manifest, "bot-a", to=retained["digest"])
    stub = subprocess.run
    inputs: dict[str, object] = {}
    labels = {step.argv: step.label for step in plan.steps}

    def record(argv, **kwargs):
        if tuple(argv) in labels:
            inputs[labels[tuple(argv)]] = kwargs.get("input")
        return stub(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", record)
    monkeypatch.setattr(
        "ohlryn.application.live.deploy.load_deploy_manifest", lambda _path: manifest
    )
    monkeypatch.setattr(
        "ohlryn.application.live.deploy_receipt.upload_deploy_receipt",
        lambda _server, _receipt: None,
    )

    exit_code = main(
        [
            "rollback",
            "--deploy",
            str(manifest_path),
            "--bot",
            "bot-a",
            "--to",
            retained["digest"],
            "--receipt-dir",
            str(tmp_path / "receipts"),
            "--yes",
        ]
    )

    assert exit_code == 0
    assert inputs["stage the unit"] == plan.unit_text
    assert inputs["stage the reference service"] == plan.reference_unit_text
    assert inputs["stage the reference timer"] == plan.reference_timer_text
