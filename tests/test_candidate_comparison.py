"""Comparing a candidate deploy against the bot's previously deployed one.

Printed as part of ``ohlryn deploy``'s plan (see cli.py's run_deploy_command),
so an operator sees what changed and how the new candidate's backtest
compares before deciding to run the plan.
"""

from __future__ import annotations

from pathlib import Path

from _bot_configs import write_manifest, write_split_bot
from _deployment_fixtures import project, wheel
from test_deployment_contract import attestation_fixture

from ohlryn.application.live.deploy import DeployManifest, load_deploy_manifest
from ohlryn.application.live.deploy_receipt import (
    candidate_comparison,
    create_deploy_receipt,
    save_deploy_receipt,
)
from ohlryn.application.live.rollout import DeployPlan, build_deploy_plan
from ohlryn.deployment import build_capsule, local_store, read_artifact, runtime_target, seal
from ohlryn.deployment.builder import EngineWheel


def _deploy(receipts: Path, manifest: DeployManifest, plan: DeployPlan) -> None:
    """Record a receipt the way a REAL ``--yes`` run finishes, not a preview.

    ``create_deploy_receipt`` alone only ever writes ``status: "planned"``
    (what a preview, with no ``--yes``, also produces) -- ``candidate_comparison``
    must not treat that as "previously deployed", so every fixture standing
    in for an actual past deploy has to reach ``"deployed"`` the same way
    ``cli.py``'s own ``run_deploy_command`` does once every step succeeds.
    """

    path, receipt = create_deploy_receipt(receipts, manifest, plan)
    receipt["status"] = "deployed"
    save_deploy_receipt(path, receipt)


_SERVERS = {
    "server1": {
        "host": "ops@10.0.1.20",
        "service_user": "ohlryn",
        "managed_root": "/srv/ohlryn/runtime",
    }
}


def _runtime_directory(tmp_path: Path) -> Path:
    directory = tmp_path.parent / f"{tmp_path.name}-runtime"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _candidate_into(store: Path, build_root: Path, *, stake_amount: float) -> dict:
    """A capsule+candidate built with a distinctly different strategy document,
    published into ``store`` alongside whatever else already lives there."""

    engine = EngineWheel.from_path(wheel(build_root / "engine"), git_ref="a" * 40)
    strategy = wheel(build_root / "strategy", "external", name="sample_strategy", version="1.0.0")
    source = project(build_root / "project", engine.path)
    runtime = {
        "directory": str(_runtime_directory(build_root)),
        "tick_interval_seconds": 1,
        "orders": "disabled",
    }
    write_split_bot(source, name="strategy-run.jsonc", live_name="live-a.jsonc", runtime=runtime)
    # Give each build a distinct strategy_params so the two capsules -- and so
    # their candidates -- are never byte-identical.
    import json as _json

    strategy_path = source / "strategy-run.jsonc"
    document = _json.loads(strategy_path.read_text())
    document["strategies"][0]["strategy_params"]["stake_amount"] = stake_amount
    strategy_path.write_text(_json.dumps(document))

    built = build_root / "built-capsule"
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
    local_store.publish_capsule(store, built)
    local_store.publish_candidate(store, candidate)
    return candidate


def _manifest(tmp_path: Path, store: Path, candidate: dict) -> Path:
    write_split_bot(
        tmp_path / "docs",
        name="strategy-run.jsonc",
        live_name="live-a.jsonc",
        runtime={
            "directory": str(_runtime_directory(tmp_path)),
            "tick_interval_seconds": 1,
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


def test_no_comparison_on_a_first_deploy(tmp_path: Path) -> None:
    store = tmp_path / "store"
    candidate = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    manifest = load_deploy_manifest(_manifest(tmp_path, store, candidate))
    plan = build_deploy_plan(manifest, "bot-a")

    assert candidate_comparison(tmp_path / "receipts", manifest, plan) == []


def test_no_comparison_when_redeploying_the_same_candidate(tmp_path: Path) -> None:
    store = tmp_path / "store"
    candidate = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    manifest = load_deploy_manifest(_manifest(tmp_path, store, candidate))
    plan = build_deploy_plan(manifest, "bot-a")
    receipts = tmp_path / "receipts"
    _deploy(receipts, manifest, plan)

    assert candidate_comparison(receipts, manifest, plan) == []


def test_comparison_reports_a_changed_document_and_both_performance_summaries(
    tmp_path: Path,
) -> None:
    store = tmp_path / "store"
    first = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    manifest = load_deploy_manifest(_manifest(tmp_path, store, first))
    first_plan = build_deploy_plan(manifest, "bot-a")
    receipts = tmp_path / "receipts"
    _deploy(receipts, manifest, first_plan)
    local_store.publish_run_summary(
        store,
        first["digest"],
        {
            "reports": [
                {
                    "definition_id": "core",
                    "metrics": {"total_return": {"state": "present", "value": 0.1, "unit": None}},
                }
            ]
        },
    )

    second = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    manifest = load_deploy_manifest(_manifest(tmp_path, store, second))
    second_plan = build_deploy_plan(manifest, "bot-a")
    local_store.publish_run_summary(
        store,
        second["digest"],
        {
            "reports": [
                {
                    "definition_id": "core",
                    "metrics": {"total_return": {"state": "present", "value": 0.2, "unit": None}},
                }
            ]
        },
    )

    lines = candidate_comparison(receipts, manifest, second_plan)

    assert any(first["digest"][:12] in line for line in lines)
    assert any("strategy-run.jsonc: changed" in line for line in lines)
    assert any("total_return: 0.1" in line for line in lines)
    assert any("total_return: 0.2" in line for line in lines)


def test_comparison_reports_a_pruned_previous_candidate_instead_of_silence(
    tmp_path: Path,
) -> None:
    """A pruned or otherwise missing previous candidate is not an error, but
    it is a real discontinuity -- distinct from "nothing changed", which
    would look identical if this returned an empty list too."""

    store = tmp_path / "store"
    first = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    manifest = load_deploy_manifest(_manifest(tmp_path, store, first))
    first_plan = build_deploy_plan(manifest, "bot-a")
    receipts = tmp_path / "receipts"
    _deploy(receipts, manifest, first_plan)
    local_store.candidate_path(store, first["digest"]).unlink()

    second = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    manifest = load_deploy_manifest(_manifest(tmp_path, store, second))
    second_plan = build_deploy_plan(manifest, "bot-a")

    lines = candidate_comparison(receipts, manifest, second_plan)

    assert len(lines) == 1
    assert "cannot compare" in lines[0]
    assert first["digest"][:12] in lines[0]


def test_no_comparison_against_a_preview_that_was_never_actually_deployed(
    tmp_path: Path,
) -> None:
    """Previewing (no ``--yes``) writes a ``status: "planned"`` receipt too --
    it must never be mistaken for "the bot's last deployed candidate", or
    previewing B then actually deploying C would compare C against its own
    still-unrun preview and print nothing."""

    store = tmp_path / "store"
    first = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    manifest = load_deploy_manifest(_manifest(tmp_path, store, first))
    first_plan = build_deploy_plan(manifest, "bot-a")
    receipts = tmp_path / "receipts"
    _deploy(receipts, manifest, first_plan)

    previewed = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    manifest = load_deploy_manifest(_manifest(tmp_path, store, previewed))
    previewed_plan = build_deploy_plan(manifest, "bot-a")
    create_deploy_receipt(receipts, manifest, previewed_plan)  # preview only, no --yes

    deployed = _candidate_into(store, tmp_path / "build-3", stake_amount=300.0)
    manifest = load_deploy_manifest(_manifest(tmp_path, store, deployed))
    deployed_plan = build_deploy_plan(manifest, "bot-a")

    lines = candidate_comparison(receipts, manifest, deployed_plan)

    # Compared against the FIRST (actually deployed) candidate, not the
    # previewed-but-never-run second one.
    assert any(first["digest"][:12] in line for line in lines)
    assert not any(previewed["digest"][:12] in line for line in lines)
