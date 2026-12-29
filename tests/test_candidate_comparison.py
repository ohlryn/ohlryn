"""The candidate review ``deploy plan`` and the ``deploy apply`` preview show.

An operator sees the new candidate's verification backtest beside the active
one's, what changed between them, and what was verified, before deciding to
run the plan.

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

from ohlryn.application.live import deploy_receipt
from ohlryn.application.live.deploy import DeployManifest, load_deploy_manifest
from ohlryn.application.live.deploy_receipt import candidate_review_lines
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


def _summary(start: str, end: str, *, roi: float, cagr: float, mdd: float, trades: int) -> dict:
    def present(value: float | int, unit: str) -> dict:
        return {"state": "present", "value": value, "unit": unit}

    return {
        "period": {"start": f"{start}T00:00:00+00:00", "end": f"{end}T00:00:00+00:00"},
        "reports": [
            {
                "definition_id": "growth-profile",
                "definition_version": 1,
                "metrics": {"cagr": present(cagr, "percent")},
            },
            {
                "definition_id": "generic-summary",
                "definition_version": 1,
                "metrics": {
                    "roi": present(roi, "percent"),
                    "mtm_mdd": present(mdd, "percent"),
                    "trade_count": present(trades, "count"),
                },
            },
        ],
    }


_UNVERIFIED = "Verification: local backtest of this capsule; no server check recorded"


def test_a_first_deploy_shows_the_new_candidate_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    candidate = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    local_store.publish_run_summary(
        store,
        candidate["digest"],
        _summary("2026-05-15", "2026-10-12", roi=27.19, cagr=79.6309, mdd=-27.4026, trades=518),
    )
    manifest, plan = _plan(tmp_path, store, candidate)
    _fake_active(monkeypatch, None)

    assert candidate_review_lines(manifest, plan) == [
        "Verification backtest (a check of this candidate, not a forecast):",
        "  Period                    Days  Trades  Return    CAGR      MDD",
        "  2026-05-15 -> 2026-10-12   150     518  27.19%  79.63%  -27.40%",
        _UNVERIFIED,
    ]


def test_a_redeploy_of_the_active_candidate_has_nothing_to_compare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    candidate = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    manifest, plan = _plan(tmp_path, store, candidate)
    _fake_active(monkeypatch, candidate["digest"])

    lines = candidate_review_lines(manifest, plan)

    assert lines[0] == "Verification backtest (a check of this candidate, not a forecast):"
    assert not any("Changes from" in line for line in lines)


def test_the_comparison_puts_both_runs_in_one_table_and_says_why_they_differ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    first = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    local_store.publish_run_summary(
        store,
        first["digest"],
        _summary("2026-05-15", "2026-10-12", roi=27.19, cagr=79.6309, mdd=-27.4026, trades=518),
    )
    second = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    local_store.publish_run_summary(
        store,
        second["digest"],
        _summary("2019-09-08", "2026-10-13", roi=2074086.58, cagr=305.884, mdd=-29.98, trades=7944),
    )
    manifest, plan = _plan(tmp_path, store, second)
    _fake_active(monkeypatch, first["digest"])

    lines = candidate_review_lines(manifest, plan)

    old, new = first["digest"][:12], second["digest"][:12]
    assert lines[:7] == [
        "Verification backtests -- periods differ, NOT like-for-like (a check, not a forecast):",
        "  Candidate  Period                     Days  Trades   Return     CAGR      MDD",
        "  Active     2026-05-15 -> 2026-10-12    150     518   27.19%   79.63%  -27.40%",
        "  New        2019-09-08 -> 2026-10-13  2,592   7,944  20,742x  305.88%  -29.98%",
        "  Return Nx: ending equity is N times the starting equity (at 1,000% or more)",
        f"Changes from active {old} to new {new}:",
        "  Engine: unchanged (aaaaaaaaaaaa)",
    ]
    # Each fixture build stages its own project, so its source, lock and other
    # documents may differ too; those lines have tests of their own below.
    settings = lines.index("  Settings (strategy-run.jsonc): 1 field changed")
    assert lines[settings + 1] == "    strategies.demo-momentum.strategy_params.stake_amount"
    assert lines[-4:] == [
        "  Backtest period changed:",
        "    start 2026-05-15 -> 2019-09-08 (2,441 days earlier)",
        "    end   2026-10-12 -> 2026-10-13 (1 day later)",
        _UNVERIFIED,
    ]

    verbose = candidate_review_lines(manifest, plan, verbose=True)
    assert verbose[: len(lines)] == lines
    assert verbose[len(lines)] == "Details:"
    assert f"  Active candidate {first['digest']}" in verbose
    assert f"  New candidate {second['digest']}" in verbose
    assert "      trade_count: 7944 count" in verbose


def test_the_same_period_reads_as_a_like_for_like_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    first = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    second = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    for candidate, cagr in ((first, 10.0), (second, 12.5)):
        local_store.publish_run_summary(
            store,
            candidate["digest"],
            _summary("2024-01-01", "2025-01-01", roi=cagr, cagr=cagr, mdd=-5.0, trades=1234),
        )
    manifest, plan = _plan(tmp_path, store, second)
    _fake_active(monkeypatch, first["digest"])

    lines = candidate_review_lines(manifest, plan)

    assert lines[0] == "Verification backtests over the same period (a check, not a forecast):"
    assert not any("Backtest period changed" in line for line in lines)


def test_engine_changes_name_their_commits_newest_first(monkeypatch: pytest.MonkeyPatch) -> None:
    titles = [f"fix: change {number} (#{number})" for number in range(5, 0, -1)]
    monkeypatch.setattr(deploy_receipt, "engine_history", lambda _old, _new: (titles, []))

    assert deploy_receipt._engine_change("1" * 40, "2" * 40, verbose=False) == [
        "  Engine: 111111111111 -> 222222222222, 5 commits, newest first:",
        "    fix: change 5 (#5)",
        "    fix: change 4 (#4)",
        "    fix: change 3 (#3)",
        "    and 2 more (--verbose lists more)",
    ]
    assert len(deploy_receipt._engine_change("1" * 40, "2" * 40, verbose=True)) == 6

    monkeypatch.setattr(deploy_receipt, "engine_history", lambda _old, _new: ([], titles[:2]))
    assert deploy_receipt._engine_change("1" * 40, "2" * 40, verbose=False) == [
        "  Engine: 111111111111 -> 222222222222, an older engine (2 commits back)"
    ]

    # No checkout holds both commits: the revisions alone, never a guess.
    monkeypatch.setattr(deploy_receipt, "engine_history", lambda _old, _new: None)
    assert deploy_receipt._engine_change("1" * 40, "2" * 40, verbose=False) == [
        "  Engine: 111111111111 -> 222222222222"
    ]


def test_source_and_package_changes_name_what_changed() -> None:
    old_source = {"kind": "git", "git_ref": "1" * 40, "files": {"a.py": "1", "b.py": "1"}}
    new_source = {"kind": "git", "git_ref": "2" * 40, "files": {"a.py": "2", "c.py": "1"}}
    assert deploy_receipt._source_change(old_source, new_source, verbose=False) == [
        "  Strategy source: 3 files changed (111111111111 -> 222222222222)",
        "    a.py",
        "    b.py (removed)",
        "    c.py (added)",
    ]

    def dependencies(lock: str, **versions: str) -> dict:
        packages = [{"name": name, "version": f"=={v}"} for name, v in versions.items()]
        return {"lock": lock, "packages": packages}

    assert deploy_receipt._package_change(
        dependencies("1", fastapi="0.143.1", pandas="2.2.0", polars="1.0"),
        dependencies("2", fastapi="0.143.3", numpy="2.0.0", polars="1.1"),
        verbose=False,
    ) == [
        "  Packages: 4 packages changed",
        "    fastapi 0.143.1 -> 0.143.3",
        "    numpy 2.0.0 (added)",
        "    pandas (removed)",
        "    and 1 more (--verbose lists more)",
    ]
    assert deploy_receipt._package_change(
        dependencies("1", a="1"), dependencies("2", a="1"), verbose=False
    ) == ["  Packages: same versions (the dependency lock changed)"]
    marked = {**dependencies("1", a="1"), "bytecode": "compiled"}
    assert deploy_receipt._package_change(dependencies("1", a="1"), marked, verbose=False) == [
        "  Packages: unchanged; environment installed once more with bytecode"
    ]
    # Back from a candidate built while bytecode was compiled.
    assert deploy_receipt._package_change(marked, dependencies("1", a="1"), verbose=False) == [
        "  Packages: unchanged; runs from the environment without bytecode"
    ]


def test_verification_is_said_once_and_data_only_when_it_needs_a_look() -> None:
    def candidate(server_files: dict) -> dict:
        return {
            "verification": {
                "local_inputs": {"files": {"a": "1", "b": "2"}},
                "target_check": {"inputs": {"files": server_files}},
            }
        }

    normal = deploy_receipt._verification_lines(candidate({"a": "9", "b": "9"}))
    assert normal == [
        "Verification: local backtest; server install and imports checked; no server backtest",
        "  Server data is refreshed on its own, so it normally differs from the local data",
    ]
    odd = deploy_receipt._verification_lines(candidate({"a": "1"}))
    assert odd[2].startswith("  Check: 1 of 2 files exist on only one side")


def test_a_candidate_without_a_server_install_check_does_not_claim_one() -> None:
    lines = deploy_receipt._verification_lines(
        {
            "verification": {
                "local_inputs": {"files": {"a": "1"}},
                "server_data": {"files": {"a": "complete"}, "downloaded": [], "sent": []},
            }
        }
    )
    assert lines == [
        "Verification: local backtest; no server backtest",
        "  When built, server market data checked: 1 file; nothing added",
        "  apply installs and assembles this release on the server before the old bot stops",
    ]


def test_an_active_candidate_this_store_no_longer_holds_cannot_be_compared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pruned or otherwise missing active candidate is not an error, but it
    is a real discontinuity -- distinct from "nothing changed", which would
    look identical if the review just showed the new candidate."""

    store = tmp_path / "store"
    first = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    local_store.candidate_path(store, first["digest"]).unlink()
    second = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    manifest, plan = _plan(tmp_path, store, second)
    _fake_active(monkeypatch, first["digest"])

    lines = candidate_review_lines(manifest, plan)

    assert lines[0] == (
        f"cannot compare: active candidate {first['digest'][:12]} is not readable under {store}"
    )
    assert lines[1] == "Verification backtest (a check of this candidate, not a forecast):"


def test_an_unreadable_registry_cannot_be_compared(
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

    lines = candidate_review_lines(manifest, plan)

    assert lines[0].startswith("cannot compare: bots.bot-a's remote registry could not be read")
    assert lines[1] == "Verification backtest (a check of this candidate, not a forecast):"


def test_a_review_that_cannot_be_rendered_drops_one_step_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A corrupt record never fails the deploy: the comparison falls back to
    the new candidate alone, and that to one line."""

    store = tmp_path / "store"
    first = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    second = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    manifest, plan = _plan(tmp_path, store, second)
    _fake_active(monkeypatch, first["digest"])
    local_store.run_summary_path(store, first["digest"]).write_text("{not json")

    lines = candidate_review_lines(manifest, plan)

    assert lines[0].startswith("comparison unavailable: ")
    assert lines[1] == "Verification backtest (a check of this candidate, not a forecast):"

    local_store.run_summary_path(store, second["digest"]).write_text("{not json")

    lines = candidate_review_lines(manifest, plan)

    assert len(lines) == 2
    assert lines[0].startswith("comparison unavailable: ")
    assert lines[1].startswith("review unavailable: ")


def test_a_candidate_without_a_backtest_says_so_beside_one_that_has_figures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_capsule_only_candidate import capsule_only_candidate

    store = tmp_path / "store"
    backtested = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    local_store.publish_run_summary(
        store,
        backtested["digest"],
        _summary("2026-05-15", "2026-10-12", roi=27.19, cagr=79.6309, mdd=-27.4026, trades=518),
    )
    second = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    unmeasured = capsule_only_candidate(second["capsule"])
    local_store.publish_candidate(store, unmeasured)
    none_ran = "Verification backtest: none; this candidate was sealed without one"

    manifest, plan = _plan(tmp_path, store, unmeasured)
    _fake_active(monkeypatch, None)
    assert candidate_review_lines(manifest, plan)[0] == none_ran

    _fake_active(monkeypatch, backtested["digest"])
    after_figures = candidate_review_lines(manifest, plan, verbose=True)
    assert "only one candidate ran one, nothing to compare" in after_figures[0]
    assert "27.19%" in after_figures[2]
    assert after_figures[3].split(maxsplit=1) == ["New", "(none; sealed without a backtest)"]
    assert "    no backtest ran; no performance figures" in after_figures
    assert "(no run summary published)" not in "\n".join(after_figures)

    manifest, plan = _plan(tmp_path, store, backtested)
    _fake_active(monkeypatch, unmeasured["digest"])
    before_figures = candidate_review_lines(manifest, plan)
    assert before_figures[2].split(maxsplit=1) == ["Active", "(none; sealed without a backtest)"]
    assert "27.19%" in before_figures[3]
