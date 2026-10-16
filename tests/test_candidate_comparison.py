"""Comparing a candidate deploy against the bot's previously deployed one.

Printed as part of ``ohlryn deploy``'s plan (see cli.py's run_deploy_command),
so an operator sees what changed and how the new candidate's backtest
compares before deciding to run the plan.

"Previously deployed" is read live from the target's own release registry
(over ssh), not a local receipt -- a receipt only ever lived on whichever
machine ran ``ohlryn deploy``, which a second operator or a second machine
would never see. These tests fake the ssh read (``read_remote_registry_entry``)
rather than writing local receipt files.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from _bot_configs import write_manifest, write_split_bot
from _deployment_fixtures import project, reused_capsule, verification_run, wheel
from test_deployment_contract import attestation_fixture

from ohlryn.application.live.deploy import DeployManifest, load_deploy_manifest
from ohlryn.application.live.deploy_receipt import candidate_comparison
from ohlryn.application.live.rollout import DeployPlan, build_deploy_plan
from ohlryn.deployment import build_capsule, local_store, read_artifact, runtime_target, seal
from ohlryn.deployment.builder import EngineWheel

_SERVERS = {
    "server1": {
        "host": "ohlryn@10.0.1.20",
        "root": "/srv/ohlryn",
    }
}


def _fake_active(monkeypatch: pytest.MonkeyPatch, candidate_digest: str | None) -> None:
    """Make the target's registry report ``candidate_digest`` as active (or,
    with ``None``, report no registry entry at all -- a bot never deployed
    here). Patched where ``candidate_comparison`` looks it up from, not by
    faking a subprocess -- these tests are about the comparison logic, not
    about ``read_remote_registry_entry``'s own ssh/quoting, already covered
    in ``test_remote_materialize.py``.
    """

    def fake(server, managed_root, bot):
        if candidate_digest is None:
            return None
        return {
            "active": {"candidate_digest": candidate_digest},
            "pending": None,
            "retained": [],
            "retired": [],
        }

    monkeypatch.setattr(
        "ohlryn.application.live.remote_materialize.read_remote_registry_entry", fake
    )


def _runtime_directory(tmp_path: Path) -> Path:
    directory = tmp_path.parent / f"{tmp_path.name}-runtime"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _candidate_into(store: Path, build_root: Path, *, stake_amount: float) -> dict:
    """A capsule+candidate built with a distinctly different strategy document,
    published into ``store`` alongside whatever else already lives there."""

    def build(root: Path) -> Path:
        engine = EngineWheel.from_path(wheel(root / "engine"), git_ref="a" * 40)
        strategy = wheel(root / "strategy", "external", name="sample_strategy", version="1.0.0")
        source = project(root / "project", engine.path)
        runtime = {
            "directory": str(_runtime_directory(root)),
            "orders": "disabled",
        }
        write_split_bot(
            source, name="strategy-run.jsonc", live_name="live-a.jsonc", runtime=runtime
        )
        # Give each build a distinct strategy_params so the two capsules -- and
        # so their candidates -- are never byte-identical.
        strategy_path = source / "strategy-run.jsonc"
        document = json.loads(strategy_path.read_text())
        document["strategies"][0]["strategy_params"]["stake_amount"] = stake_amount
        strategy_path.write_text(json.dumps(document))
        build_capsule(
            source,
            root / "built-capsule",
            engine=engine,
            target=runtime_target(),
            source_roots=[],
            strategy_wheel=strategy,
            documents=["strategy-run.jsonc", "live-a.jsonc"],
        )
        return root / "built-capsule"

    build_root.mkdir(parents=True, exist_ok=True)
    built = reused_capsule(build_root / "built-capsule", ("split-bot", stake_amount), build)
    capsule = read_artifact(built / "capsule.json")
    run, run_files = verification_run(build_root / "run")
    candidate = seal(
        {
            "kind": "deployment-candidate",
            "capsule": capsule,
            "attestation": attestation_fixture(capsule, run_files),
        }
    )
    local_store.publish_capsule(store, built)
    local_store.publish_candidate(store, candidate)
    local_store.publish_run_artifact(store, candidate["digest"], run)
    return candidate


def _manifest(tmp_path: Path, store: Path, candidate: dict) -> Path:
    write_split_bot(
        tmp_path / "docs",
        name="strategy-run.jsonc",
        live_name="live-a.jsonc",
        runtime={
            "directory": str(_runtime_directory(tmp_path)),
            "orders": "disabled",
        },
    )
    entry = {
        "config": "docs/strategy-run.jsonc",
        "live": "docs/live-a.jsonc",
        "server": "server1",
        "candidate_root": str(store),
        "candidate_digest": candidate["digest"],
    }
    return write_manifest(tmp_path, bots={"bot-a": entry}, servers=_SERVERS)


def _plan(tmp_path: Path, store: Path, candidate: dict) -> tuple[DeployManifest, DeployPlan]:
    manifest = load_deploy_manifest(_manifest(tmp_path, store, candidate))
    bot = replace(
        manifest.bot("bot-a"),
        config=tmp_path / "docs" / "strategy-run.jsonc",
        live=tmp_path / "docs" / "live-a.jsonc",
        candidate_root=store,
    )
    manifest = replace(manifest, bots={"bot-a": bot})
    return manifest, build_deploy_plan(manifest, "bot-a", candidate_digest=candidate["digest"])


def test_no_comparison_on_a_first_deploy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = tmp_path / "store"
    candidate = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    manifest, plan = _plan(tmp_path, store, candidate)
    _fake_active(monkeypatch, None)

    assert candidate_comparison(manifest, plan) == []


def test_no_comparison_when_redeploying_the_same_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    candidate = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    manifest, plan = _plan(tmp_path, store, candidate)
    _fake_active(monkeypatch, candidate["digest"])

    assert candidate_comparison(manifest, plan) == []


def test_comparison_reports_a_changed_document_and_both_performance_summaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    first = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    local_store.publish_run_summary(
        store,
        first["digest"],
        {
            "period": {"start": "2020-01-01", "end": "2024-01-01"},
            "reports": [
                {
                    "definition_id": "core",
                    "metrics": {"total_return": {"state": "present", "value": 0.1, "unit": None}},
                }
            ],
        },
    )

    second = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    local_store.publish_run_summary(
        store,
        second["digest"],
        {
            "period": {"start": "2020-01-01", "end": "2025-01-01"},
            "reports": [
                {
                    "definition_id": "core",
                    "metrics": {"total_return": {"state": "present", "value": 0.2, "unit": None}},
                }
            ],
        },
    )
    manifest, plan = _plan(tmp_path, store, second)
    _fake_active(monkeypatch, first["digest"])

    lines = candidate_comparison(manifest, plan)

    assert any(first["digest"][:12] in line for line in lines)
    assert any("strategy-run.jsonc: changed" in line for line in lines)
    assert any("changed field: strategies." in line and "stake_amount" in line for line in lines)
    assert any("backtest periods differ" in line for line in lines)
    assert any("total_return: 0.1" in line for line in lines)
    assert any("total_return: 0.2" in line for line in lines)

    compact = candidate_comparison(manifest, plan, compact=True)
    assert any("Documents: " in line and " changed" in line for line in compact)
    assert any("Backtest periods differ" in line for line in compact)
    assert any(line.startswith("Previous candidate ") for line in compact)
    assert any(line.startswith("New candidate ") for line in compact)
    assert not any("total_return:" in line for line in compact)


def test_comparison_reports_a_pruned_previous_candidate_instead_of_silence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pruned or otherwise missing previous candidate is not an error, but
    it is a real discontinuity -- distinct from "nothing changed", which
    would look identical if this returned an empty list too."""

    store = tmp_path / "store"
    first = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    local_store.candidate_path(store, first["digest"]).unlink()

    second = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    manifest, plan = _plan(tmp_path, store, second)
    _fake_active(monkeypatch, first["digest"])

    lines = candidate_comparison(manifest, plan)

    assert len(lines) == 1
    assert "cannot compare" in lines[0]
    assert first["digest"][:12] in lines[0]


def test_cannot_compare_when_the_remote_registry_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ssh failure reading the registry is a real discontinuity too, not
    silence -- distinct from a genuine first deploy (no registry entry)."""

    store = tmp_path / "store"
    candidate = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    manifest, plan = _plan(tmp_path, store, candidate)

    def fake(server, managed_root, bot):
        raise subprocess.CalledProcessError(255, ("ssh",))

    monkeypatch.setattr(
        "ohlryn.application.live.remote_materialize.read_remote_registry_entry", fake
    )

    lines = candidate_comparison(manifest, plan)

    assert len(lines) == 1
    assert "cannot compare" in lines[0]


def test_a_capsule_that_only_gained_the_bytecode_marker_says_so() -> None:
    from ohlryn.application.live.deploy_receipt import _change

    dependencies = {"lock": {"sha256": "a" * 64}, "export": {"sha256": "b" * 64}}
    old = {"dependencies": dependencies}
    marked = {"dependencies": {**dependencies, "bytecode": "compiled"}}
    relocked = {"dependencies": {**dependencies, "lock": {"sha256": "c" * 64}}}

    assert _change("dependencies", old, old) == "unchanged"
    assert _change("dependencies", old, marked) == (
        "unchanged packages; environment installed once more with bytecode"
    )
    assert _change("dependencies", old, {**relocked}) == "changed"
