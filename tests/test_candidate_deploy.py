"""Deploying a capsule/candidate bot: the path ``build_deploy_plan`` takes
instead of the bundle one when a bot names ``candidate_root``/``candidate_digest``.

Nothing here reaches a network, the same discipline ``test_deploy_rollout.py``
already follows for the bundle path: these are tests about the plan (what
ships, what order the steps run in, what the unit says), not about running one.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _bot_configs import write_manifest, write_split_bot
from _deployment_fixtures import project, wheel
from test_deployment_contract import attestation_fixture

from ohlryn.application.live.deploy import load_deploy_manifest
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.remote_materialize import MATERIALIZE_STEP_LABEL
from ohlryn.application.live.rollout import build_deploy_plan
from ohlryn.deployment import build_capsule, local_store, read_artifact, runtime_target, seal
from ohlryn.deployment.builder import EngineWheel

_SERVERS = {
    "server1": {
        "host": "ops@10.0.1.20",
        "service_user": "ohlryn",
        "root": "/srv/ohlryn",
    }
}


def _runtime_directory(tmp_path: Path) -> Path:
    """A runtime directory outside the manifest's own bundle root.

    A deployed bot's runtime directory may not sit inside the bundle -- a
    release replaces the bundle wholesale -- so every fixture here needs one
    that is a sibling of ``tmp_path``, not a child of it.
    """

    directory = tmp_path.parent / f"{tmp_path.name}-runtime"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _capsule_and_candidate(
    tmp_path: Path, *, documents: list[str] | None = None
) -> tuple[Path, dict]:
    """Build a capsule+candidate and publish them into a local store.

    Returns the store root and the sealed candidate dict.
    """

    engine = EngineWheel.from_path(wheel(tmp_path / "engine"), git_ref="a" * 40)
    strategy = wheel(tmp_path / "strategy", "external", name="sample_strategy", version="1.0.0")
    source = project(tmp_path / "project", engine.path)
    # Real, loadable documents -- not placeholders -- because
    # ``_outlives_the_release`` now reads these embedded bytes directly (the
    # bug it was written to catch: a relative runtime.directory would resolve
    # inside whatever directory holds these files, which for a release is a
    # fresh one every deploy).
    runtime = {
        "directory": str(_runtime_directory(tmp_path)),
        "tick_interval_seconds": 1,
        "orders": "disabled",
    }
    write_split_bot(source, name="strategy-run.jsonc", live_name="live-a.jsonc", runtime=runtime)
    write_split_bot(source, name="strategy-run.jsonc", live_name="live-b.jsonc", runtime=runtime)
    built = tmp_path / "built-capsule"
    build_capsule(
        source,
        built,
        engine=engine,
        target=runtime_target(),
        source_roots=[],
        strategy_wheel=strategy,
        documents=["strategy-run.jsonc", "live-a.jsonc"] if documents is None else documents,
    )
    capsule = read_artifact(built / "capsule.json")
    candidate = seal(
        {
            "kind": "deployment-candidate",
            "schema_version": 1,
            "capsule": capsule,
            "attestation": attestation_fixture(capsule),
        }
    )
    store = tmp_path / "store"
    local_store.publish_capsule(store, built)
    local_store.publish_candidate(store, candidate)
    return store, candidate


def _local_documents(tmp_path: Path) -> tuple[Path, Path]:
    """The operator's own local config/live pair.

    Named exactly like the documents ``_capsule_and_candidate`` embeds --
    ``_candidate_capsule_documents`` resolves a capsule's documents by these
    manifest-stated names, not by a fixed convention, so a fixture whose local
    names disagreed with the embedded ones would be testing a bot that could
    never actually deploy.
    """

    return write_split_bot(
        tmp_path / "docs",
        name="strategy-run.jsonc",
        live_name="live-a.jsonc",
        runtime={
            "directory": str(_runtime_directory(tmp_path)),
            "tick_interval_seconds": 1,
            "orders": "disabled",
        },
    )


def _manifest_for(
    tmp_path: Path, store: Path, candidate: dict, *, servers: dict | None = None
) -> Path:
    _local_documents(tmp_path)
    entry = {
        "config": "docs/strategy-run.jsonc",
        "live": "docs/live-a.jsonc",
        "server": "server1",
        "candidate_root": str(store),
        "candidate_digest": candidate["digest"],
    }
    return write_manifest(
        tmp_path, bots={"bot-a": entry}, servers=_SERVERS if servers is None else servers
    )


def _manifest(
    tmp_path: Path, *, servers: dict | None = None, documents=None, **entry_fields
) -> Path:
    store, candidate = _capsule_and_candidate(tmp_path, documents=documents)
    _local_documents(tmp_path)
    entry = {
        "config": "docs/strategy-run.jsonc",
        "live": "docs/live-a.jsonc",
        "server": "server1",
        "candidate_root": str(store),
        "candidate_digest": candidate["digest"],
        **entry_fields,
    }
    return write_manifest(
        tmp_path, bots={"bot-a": entry}, servers=_SERVERS if servers is None else servers
    )


def _plan(tmp_path: Path, **kwargs):
    return build_deploy_plan(load_deploy_manifest(_manifest(tmp_path, **kwargs)), "bot-a")


def _labels(plan) -> list[str]:
    return [step.label for step in plan.steps]


def test_candidate_plan_ships_materializes_registers_and_activates(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    labels = _labels(plan)

    assert "refuse a competing Ohlryn unit" in labels
    assert "copy capsule.json" in labels
    assert "copy candidate.json" in labels
    assert MATERIALIZE_STEP_LABEL in labels
    assert "register the candidate for bot-a" in labels
    assert "activate the candidate for bot-a" in labels
    assert "assemble the new release without running it" in labels
    assert "restart the bot on the new release" in labels


def test_candidate_plan_orders_ship_materialize_register_check_activate_restart(
    tmp_path: Path,
) -> None:
    """Activate comes after the doctor check, not before it: activating flips
    this bot's registry pointer, which is a promise this release runs, and
    nothing should make that promise before ``live doctor`` has checked it."""

    plan = _plan(tmp_path)
    labels = _labels(plan)

    assert (
        labels.index("copy candidate.json")
        < labels.index(MATERIALIZE_STEP_LABEL)
        < labels.index("register the candidate for bot-a")
        < labels.index("assemble the new release without running it")
        < labels.index("activate the candidate for bot-a")
        < labels.index("restart the bot on the new release")
    )


def test_activate_step_is_given_the_candidate_digest_not_the_capsule_digest(
    tmp_path: Path,
) -> None:
    """The release's own python path is named after the CAPSULE digest, so an
    assertion that only checks *some* digest appears in the activate step's
    argv would pass even if the wrong one were plumbed through. This checks the
    argument ``activate`` actually receives, in isolation from that path."""

    import shlex

    store, candidate = _capsule_and_candidate(tmp_path)
    assert candidate["digest"] != candidate["capsule"]["digest"]

    manifest_path = _manifest_for(tmp_path, store, candidate)
    plan = build_deploy_plan(load_deploy_manifest(manifest_path), "bot-a")

    activate_step = next(
        step for step in plan.steps if step.label == "activate the candidate for bot-a"
    )
    activated_digest = shlex.split(activate_step.argv[2])[-1]

    assert activated_digest == candidate["digest"]
    assert activated_digest != candidate["capsule"]["digest"]
    assert plan.candidate_digest == candidate["digest"]


def test_candidate_unit_points_at_the_release_launcher_not_pythonpath(tmp_path: Path) -> None:
    plan = _plan(tmp_path)

    assert "/bin/ohlryn live run --config" in plan.unit_text
    assert "strategy-run.jsonc" in plan.unit_text
    assert "live-a.jsonc" in plan.unit_text
    assert "PYTHONPATH" not in plan.unit_text
    assert "ohlryn-deploy.jsonc" not in plan.unit_text
    assert 'Environment="OHLRYN_ROOT=/srv/ohlryn"' in plan.unit_text
    assert "ExecStart=/usr/bin/env OHLRYN_ROOT=/srv/ohlryn" in plan.unit_text


def test_candidate_preflight_cannot_have_its_root_overridden_by_an_environment_file(
    tmp_path: Path,
) -> None:
    plan = _plan(tmp_path)
    doctor = next(
        step for step in plan.steps if step.label == "assemble the new release without running it"
    )

    assert "env OHLRYN_ROOT=/srv/ohlryn" in doctor.argv[2]


def test_candidate_plan_records_both_the_capsule_and_candidate_digest(tmp_path: Path) -> None:
    store, candidate = _capsule_and_candidate(tmp_path)
    manifest_path = _manifest_for(tmp_path, store, candidate)
    plan = build_deploy_plan(load_deploy_manifest(manifest_path), "bot-a")

    assert plan.bundle.digest == candidate["capsule"]["digest"]
    assert str(plan.release).endswith(f"releases/{candidate['capsule']['digest']}")
    assert plan.candidate_digest == candidate["digest"]
    assert plan.candidate_digest != plan.bundle.digest


def test_candidate_bot_with_no_server_is_refused(tmp_path: Path) -> None:
    with pytest.raises(LiveConfigError, match="nothing to materialize"):
        _plan(tmp_path, server=None)


def test_candidate_missing_the_conventional_config_document_is_refused(tmp_path: Path) -> None:
    with pytest.raises(LiveConfigError, match="strategy-run.jsonc"):
        _plan(tmp_path, documents=["live-a.jsonc"])


def test_a_bot_with_no_live_document_omits_the_live_flag(tmp_path: Path) -> None:
    """A single merged document (venue and runtime included) needs no --live --
    the same single-document mode the bundle path already supports."""

    from _bot_configs import bot as bot_document

    engine = EngineWheel.from_path(wheel(tmp_path / "engine"), git_ref="a" * 40)
    strategy = wheel(tmp_path / "strategy", "external", name="sample_strategy", version="1.0.0")
    source = project(tmp_path / "project", engine.path)
    merged = bot_document(
        runtime={
            "directory": str(_runtime_directory(tmp_path)),
            "tick_interval_seconds": 1,
            "orders": "disabled",
        }
    )
    (source / "strategy-run.jsonc").write_text(json.dumps(merged), encoding="utf-8")
    built = tmp_path / "built-capsule"
    build_capsule(
        source,
        built,
        engine=engine,
        target=runtime_target(),
        source_roots=[],
        strategy_wheel=strategy,
        documents=["strategy-run.jsonc"],
    )
    capsule = read_artifact(built / "capsule.json")
    candidate = seal(
        {
            "kind": "deployment-candidate",
            "schema_version": 1,
            "capsule": capsule,
            "attestation": attestation_fixture(capsule),
        }
    )
    store = tmp_path / "store"
    local_store.publish_capsule(store, built)
    local_store.publish_candidate(store, candidate)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "strategy-run.jsonc").write_text(json.dumps(merged), encoding="utf-8")
    manifest_path = write_manifest(
        tmp_path,
        bots={
            "bot-a": {
                "config": "docs/strategy-run.jsonc",
                "server": "server1",
                "candidate_root": str(store),
                "candidate_digest": candidate["digest"],
            }
        },
        servers=_SERVERS,
    )

    plan = build_deploy_plan(load_deploy_manifest(manifest_path), "bot-a")

    assert "--config" in plan.unit_text
    assert "--live" not in plan.unit_text


def test_a_bot_naming_a_live_document_the_capsule_does_not_embed_is_refused(
    tmp_path: Path,
) -> None:
    """A capsule shared across accounts may embed several live documents (or
    none named after this bot's own); silently falling back to whichever one
    happens to be there would run this bot on the wrong account."""

    with pytest.raises(LiveConfigError, match="live-a.jsonc"):
        _plan(tmp_path, documents=["strategy-run.jsonc", "live-b.jsonc"])


def test_outlives_the_release_checks_the_embedded_document_not_the_local_copy(
    tmp_path: Path,
) -> None:
    """The operator's local docs/live-a.jsonc can have a perfectly good
    runtime.directory while the capsule embeds a *different* live-a.jsonc
    whose runtime.directory is relative -- nothing requires the two to be
    byte-identical. If this guard read the local file, it would pass; it must
    read what the release will actually run, which is the embedded one."""

    engine = EngineWheel.from_path(wheel(tmp_path / "engine"), git_ref="a" * 40)
    strategy = wheel(tmp_path / "strategy", "external", name="sample_strategy", version="1.0.0")
    source = project(tmp_path / "project", engine.path)
    # Embedded live-a.jsonc: a relative runtime.directory, which resolves
    # against wherever this document itself lives -- the release's payload/,
    # a fresh directory every deploy.
    write_split_bot(
        source,
        name="strategy-run.jsonc",
        live_name="live-a.jsonc",
        runtime={"directory": "runtime", "tick_interval_seconds": 1, "orders": "disabled"},
    )
    built = tmp_path / "built-capsule"
    build_capsule(
        source,
        built,
        engine=engine,
        target=runtime_target(),
        source_roots=[],
        strategy_wheel=strategy,
        documents=["strategy-run.jsonc", "live-a.jsonc"],
    )
    capsule = read_artifact(built / "capsule.json")
    candidate = seal(
        {
            "kind": "deployment-candidate",
            "schema_version": 1,
            "capsule": capsule,
            "attestation": attestation_fixture(capsule),
        }
    )
    store = tmp_path / "store"
    local_store.publish_capsule(store, built)
    local_store.publish_candidate(store, candidate)
    # Local live-a.jsonc: perfectly fine, outside the bundle -- deliberately
    # different bytes from the embedded one above.
    manifest_path = _manifest_for(tmp_path, store, candidate)

    with pytest.raises(LiveConfigError, match="keeps its runtime directory inside the bundle"):
        build_deploy_plan(load_deploy_manifest(manifest_path), "bot-a")


def test_a_bot_with_no_candidate_root_still_uses_the_bundle_path(tmp_path: Path) -> None:
    """The candidate branch only fires when candidate_root/candidate_digest are
    named at all -- an ordinary bundle bot is unaffected by any of this."""

    strategy, live = write_split_bot(tmp_path / "docs")
    manifest_path = write_manifest(
        tmp_path, bots={"bot-a": {"config": "docs/strategy.jsonc", "live": "docs/live.jsonc"}}
    )

    plan_bot = load_deploy_manifest(manifest_path).bot("bot-a")

    assert plan_bot.candidate_root is None
    assert plan_bot.is_local
    with pytest.raises(LiveConfigError, match="nothing to ship"):
        build_deploy_plan(load_deploy_manifest(manifest_path), "bot-a")


def test_a_bot_with_a_candidate_root_but_no_digest_yet_cannot_be_deployed(
    tmp_path: Path,
) -> None:
    """A build-capable bot (``candidate_root`` set, nothing built yet or
    nothing chosen yet) is a valid manifest, but deploying it is refused with
    a clear message, not the internal assert candidate-mode plan building
    relies on once a digest is actually present."""

    strategy, live = write_split_bot(tmp_path / "docs")
    manifest_path = write_manifest(
        tmp_path,
        bots={
            "bot-a": {
                "config": "docs/strategy.jsonc",
                "live": "docs/live.jsonc",
                "server": "server1",
                "candidate_root": str(tmp_path / "store"),
            }
        },
        servers=_SERVERS,
    )

    with pytest.raises(LiveConfigError, match="no candidate_digest yet"):
        build_deploy_plan(load_deploy_manifest(manifest_path), "bot-a")
