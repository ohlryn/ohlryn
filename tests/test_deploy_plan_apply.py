"""The deploy planning boundary must be observable at the CLI."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from test_candidate_deploy import _deploy_cli_case

from ohlryn.application.live.deploy_receipt import candidate_comparison
from ohlryn.application.live.rollout import build_deploy_plan as actual_build_deploy_plan
from ohlryn.cli import main


def test_plan_without_candidate_never_builds_or_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest, _rollout, _candidate = _deploy_cli_case(tmp_path, monkeypatch)
    receipts = tmp_path / "receipts"

    def forbidden(*_args, **_kwargs):
        raise AssertionError("plan crossed the build or execution boundary")

    monkeypatch.setattr(
        "ohlryn.application.live.build_candidate.build_candidate_for_bot", forbidden
    )
    monkeypatch.setattr(
        "ohlryn.application.live.remote_materialize.read_remote_registry_entry",
        lambda *_args: None,
    )
    monkeypatch.setattr(subprocess, "run", forbidden)

    assert (
        main(
            [
                "deploy",
                "plan",
                "--deploy",
                str(manifest.path),
                "--bot",
                "bot_a",
                "--receipt-dir",
                str(receipts),
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert "build or selection required" in output
    assert "No deployment verified or applied" in output
    assert not receipts.exists()


def test_plan_reports_unknown_remote_state_without_building(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest, _rollout, _candidate = _deploy_cli_case(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "ohlryn.application.live.remote_materialize.read_remote_registry_entry",
        lambda *_args: (_ for _ in ()).throw(OSError("ssh unavailable")),
    )
    assert main(["deploy", "plan", "--deploy", str(manifest.path), "--bot", "bot_a"]) == 0
    assert (
        "Active candidate: unknown (remote read failed: ssh unavailable)" in capsys.readouterr().out
    )


def test_plan_reports_local_candidate_lookup_failure_as_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest, _rollout, _candidate = _deploy_cli_case(tmp_path, monkeypatch)
    candidate_directory = manifest.bot("bot_a").candidate_root / "candidates"
    scan = os.scandir

    def unavailable(path):
        if Path(path) == candidate_directory:
            raise PermissionError("candidate store unreadable")
        return scan(path)

    monkeypatch.setattr(os, "scandir", unavailable)
    monkeypatch.setattr(
        "ohlryn.application.live.remote_materialize.read_remote_registry_entry",
        lambda *_args: None,
    )
    assert main(["deploy", "plan", "--deploy", str(manifest.path), "--bot", "bot_a"]) == 0
    assert "Candidate: local lookup failed: candidate store unreadable" in capsys.readouterr().out


def test_plan_with_published_candidate_shows_exact_steps_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest, rollout, candidate = _deploy_cli_case(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "ohlryn.application.live.remote_materialize.read_remote_registry_entry",
        lambda *_args: {"active": {"candidate_digest": "a" * 64}},
    )
    monkeypatch.setattr(
        "ohlryn.application.live.deploy_receipt.candidate_comparison",
        candidate_comparison,
    )
    monkeypatch.setattr(
        "ohlryn.application.live.build_candidate.build_candidate_for_bot",
        lambda *_args, **_kwargs: pytest.fail("plan built a candidate"),
    )
    receipts = tmp_path / "receipts"
    assert (
        main(
            [
                "deploy",
                "plan",
                "--deploy",
                str(manifest.path),
                "--bot",
                "bot_a",
                "--candidate",
                candidate["digest"],
                "--receipt-dir",
                str(receipts),
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert f"Actions: {len(rollout.steps)} exact steps" in output
    assert "Active candidate: " + "a" * 12 + "\n" in output
    assert "cannot compare" in output
    assert f"--candidate {candidate['digest']}" in output
    assert "  1. refuse a competing" not in output
    assert output.count("New candidate ") == 1
    assert not receipts.exists()


def test_plan_verbose_shows_all_steps_without_running_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest, rollout, candidate = _deploy_cli_case(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "ohlryn.application.live.remote_materialize.read_remote_registry_entry",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        "ohlryn.application.live.deploy_receipt.candidate_comparison",
        candidate_comparison,
    )
    assert (
        main(
            [
                "deploy",
                "plan",
                "--deploy",
                str(manifest.path),
                "--bot",
                "bot_a",
                "--candidate",
                candidate["digest"],
                "--verbose",
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert f"Actions: {len(rollout.steps)} exact steps" in output
    assert "  1. refuse a competing Ohlryn unit" in output
    assert "No changes applied" in output


def test_plan_rejects_an_unpublished_selected_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest, _rollout, _candidate = _deploy_cli_case(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "ohlryn.application.live.remote_materialize.read_remote_registry_entry",
        lambda *_args: None,
    )
    # Let the real rollout builder check the local candidate store.
    monkeypatch.setattr(
        "ohlryn.application.live.rollout.build_deploy_plan", actual_build_deploy_plan
    )
    assert (
        main(
            [
                "deploy",
                "plan",
                "--deploy",
                str(manifest.path),
                "--bot",
                "bot_a",
                "--candidate",
                "f" * 64,
            ]
        )
        == 2
    )
    assert "exact steps unavailable" in capsys.readouterr().err


def test_apply_without_yes_refuses_noninteractive_input_before_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest, _rollout, candidate = _deploy_cli_case(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert (
        main(
            [
                "deploy",
                "apply",
                "--deploy",
                str(manifest.path),
                "--bot",
                "bot_a",
                "--candidate",
                candidate["digest"],
            ]
        )
        == 2
    )
    assert "pass --yes" in capsys.readouterr().err
    assert not (tmp_path / "deploy-records").exists()


def test_apply_shows_review_before_confirmation_and_cancel_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest, _rollout, candidate = _deploy_cli_case(tmp_path, monkeypatch)
    receipts = tmp_path / "receipts"
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    def refuse(prompt: str) -> str:
        preview = capsys.readouterr().out
        assert "Deployment review:" in preview
        assert f"New candidate: {candidate['digest'][:12]}\n" in preview
        assert "Active candidate: none" in preview
        assert "No changes have been made" in preview
        assert "Deploy this candidate" in prompt
        assert not receipts.exists()
        return "n"

    monkeypatch.setattr("builtins.input", refuse)
    assert (
        main(
            [
                "deploy",
                "apply",
                "--deploy",
                str(manifest.path),
                "--bot",
                "bot_a",
                "--candidate",
                candidate["digest"],
                "--receipt-dir",
                str(receipts),
            ]
        )
        == 0
    )
    assert "cancelled" in capsys.readouterr().out
    assert not receipts.exists()


def test_apply_refuses_if_active_candidate_changes_while_reviewing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest, _rollout, candidate = _deploy_cli_case(tmp_path, monkeypatch)
    receipts = tmp_path / "receipts"
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    reads = iter((None, {"active": {"candidate_digest": "a" * 64}}))
    monkeypatch.setattr(
        "ohlryn.application.live.remote_materialize.read_remote_registry_entry",
        lambda *_args: next(reads),
    )
    assert (
        main(
            [
                "deploy",
                "apply",
                "--deploy",
                str(manifest.path),
                "--bot",
                "bot_a",
                "--candidate",
                candidate["digest"],
                "--receipt-dir",
                str(receipts),
            ]
        )
        == 2
    )
    assert "active candidate changed during review" in capsys.readouterr().err
    assert not receipts.exists()


def test_apply_requires_a_preverified_candidate_even_with_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest, _rollout, _candidate = _deploy_cli_case(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "ohlryn.application.live.build_candidate.build_candidate_for_bot",
        lambda *_args, **_kwargs: pytest.fail("apply rebuilt the project"),
    )

    assert main(["deploy", "apply", "--deploy", str(manifest.path), "--bot", "bot_a", "--yes"]) == 2
    assert "--candidate" in capsys.readouterr().err


def test_apply_receipt_uses_project_storage_root_when_started_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest, _rollout, candidate = _deploy_cli_case(tmp_path, monkeypatch)
    storage = tmp_path / "persistent-store"
    (manifest.repository / "ohlryn.toml").write_text(f'[paths]\nroot = "{storage}"\n')
    elsewhere = tmp_path.parent / f"{tmp_path.name}-elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.delenv("OHLRYN_ROOT", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "fallback-home")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 0),
    )
    monkeypatch.setattr(
        "ohlryn.application.live.deploy_receipt.upload_deploy_receipt",
        lambda *_args: None,
    )

    assert (
        main(
            [
                "deploy",
                "apply",
                "--deploy",
                str(manifest.path),
                "--bot",
                "bot_a",
                "--candidate",
                candidate["digest"],
                "--yes",
            ]
        )
        == 0
    )
    assert list((storage / ".ohlryn/deploy-records").glob("*.json"))


def test_legacy_deploy_syntax_is_rejected_without_building(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest, _rollout, _candidate = _deploy_cli_case(tmp_path, monkeypatch)
    assert main(["deploy", "--deploy", str(manifest.path), "--bot", "bot_a", "--yes"]) == 2
    assert "choose 'plan' or 'apply'" in capsys.readouterr().err


def test_bare_deploy_shows_subcommand_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["deploy"]) == 0
    output = capsys.readouterr().out
    assert "{plan,apply,history}" in output
    assert "--candidate" in output


def test_plan_marks_malformed_remote_registry_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest, _rollout, _candidate = _deploy_cli_case(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "ohlryn.application.live.remote_materialize.read_remote_registry_entry",
        lambda *_args: ["bad registry"],
    )
    assert main(["deploy", "plan", "--deploy", str(manifest.path), "--bot", "bot_a"]) == 0
    assert "Active candidate: unknown" in capsys.readouterr().out


def test_apply_rechecks_remote_state_before_receipt_or_rollout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest, _rollout, candidate = _deploy_cli_case(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "ohlryn.application.live.remote_materialize.read_remote_registry_entry",
        lambda *_args: (_ for _ in ()).throw(OSError("registry unavailable")),
    )
    receipts = tmp_path / "receipts"
    assert (
        main(
            [
                "deploy",
                "apply",
                "--deploy",
                str(manifest.path),
                "--bot",
                "bot_a",
                "--candidate",
                candidate["digest"],
                "--yes",
                "--receipt-dir",
                str(receipts),
            ]
        )
        == 2
    )
    assert "registry unavailable" in capsys.readouterr().err
    assert not receipts.exists()


@pytest.mark.parametrize("interactive", [False, True])
def test_apply_selected_candidate_skips_build_and_keeps_rollout_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    interactive: bool,
) -> None:
    manifest, rollout, candidate = _deploy_cli_case(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "ohlryn.application.live.build_candidate.build_candidate_for_bot",
        lambda *_args, **_kwargs: pytest.fail("selected candidate was rebuilt"),
    )
    calls: list[tuple[str, ...]] = []

    def succeed(argv, **_kwargs):
        calls.append(tuple(argv))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", succeed)
    monkeypatch.setattr(
        "ohlryn.application.live.deploy_receipt.upload_deploy_receipt",
        lambda *_args: None,
    )
    if interactive:
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    approval = [] if interactive else ["--yes"]
    assert (
        main(
            [
                "deploy",
                "apply",
                "--deploy",
                str(manifest.path),
                "--bot",
                "bot_a",
                "--candidate",
                candidate["digest"],
                *approval,
                "--receipt-dir",
                str(tmp_path / "receipts"),
            ]
        )
        == 0
    )
    assert calls == [step.argv for step in rollout.steps]
    captured = capsys.readouterr()
    assert "Deployment review:" in captured.out
    assert "Deployment complete:" in captured.out
    assert "Receipt:" in captured.out
    assert "running 1:" not in captured.err
    assert "[1/4] Ship release Done" in captured.err
    assert "[4/4] Restart and verify Done" in captured.err
    if not interactive:
        assert "Confirmation skipped (--yes)" in captured.out


def test_rollout_ships_a_candidate_verified_by_an_external_backend(tmp_path: Path) -> None:
    import hashlib
    import json
    from types import SimpleNamespace

    from ohlryn.application.live.rollout import _verified_run_manifest
    from ohlryn.deployment import local_store

    digest = "a" * 64
    run = local_store.run_artifact_directory(tmp_path, digest)
    run.mkdir(parents=True)
    raw = json.dumps({"backend": {"name": "test.rust", "version": "0.1.0"}}).encode()
    (run / "manifest.json").write_bytes(raw)
    candidate = {
        "digest": digest,
        "attestation": {"run_files": {"manifest.json": hashlib.sha256(raw).hexdigest()}},
    }
    bot = SimpleNamespace(name="demo", candidate_root=tmp_path)

    assert _verified_run_manifest(bot, candidate) == (
        run / "manifest.json",
        hashlib.sha256(raw).hexdigest(),
    )
