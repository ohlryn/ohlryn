"""Re-applying the candidate a bot already runs.

Changing only a bot's environment or unit means deploying the candidate that is
already active. That must reinstall the environment and unit and restart the
service without a registry transition: ``registry.activate`` refuses the active
digest, and ``prepare`` would leave it pending as well.

The remote commands that read or guard the registry run here for real, against
a managed root on local disk, so these tests exercise the same registry files a
host would hold. Everything else a plan sends over ssh is recorded, not run.
"""

from __future__ import annotations

import copy
import json
import shlex
import subprocess
import sys
from dataclasses import replace
from pathlib import Path, PurePosixPath

import pytest
from _bot_configs import BOT
from test_candidate_deploy import _candidate, _manifest
from test_deployment_registry import _candidate as _registry_candidate
from test_deployment_registry import _fake_release, _variant_capsule

from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.remote_materialize import MATERIALIZE_STEP_LABEL
from ohlryn.application.live.rollout import (
    STAGE_UNIT_LABEL,
    VERIFY_STARTED_LABEL,
    _verify_running_step,
    build_deploy_plan,
)
from ohlryn.deployment.registry import activate, prepare, read_entry

CONFIRM_LABEL = "confirm the candidate is still active for bot_a"


@pytest.fixture(autouse=True)
def _remove_cli_logging_handler_after_test():
    from ohlryn.application.live.runtime_logs import OWNED

    yield
    import logging

    logger = logging.getLogger("ohlryn")
    for handler in [item for item in logger.handlers if getattr(item, OWNED, False)]:
        logger.removeHandler(handler)


def _case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    stale_pending: bool = False,
    document: dict | None = None,
):
    """A bot whose host already runs ``candidate``, on a managed root at ``root``."""

    store, candidate = _candidate(tmp_path, document)
    manifest = _manifest(tmp_path, store)
    root = (tmp_path / "runtime").resolve()
    server = replace(manifest.servers["prod"], managed_root=PurePosixPath(root.as_posix()))
    manifest = replace(manifest, servers={"prod": server})
    _fake_release(root, candidate["capsule"])
    prepare(root, "bot_a", candidate)
    activate(root, "bot_a", candidate["digest"])
    if stale_pending:
        # What the failed apply of 2026-10-06 left behind: the active
        # candidate prepared again, never activated.
        prepare(root, "bot_a", candidate)
    monkeypatch.setattr(
        "ohlryn.application.live.deploy.load_deploy_manifest", lambda _path: manifest
    )
    monkeypatch.setattr("ohlryn.application.live.deploy.check_deployments", lambda _manifest: [])
    monkeypatch.setattr(
        "ohlryn.application.live.running_bot.read_running_bot",
        lambda *_args: {"state": "active", "boot": "enabled", "unit": None},
    )
    return manifest, root, candidate


class _Host:
    """Run registry commands against the local root; record everything else."""

    def __init__(self, root: Path, *, before=None, fail=None) -> None:
        self.root = root
        self.before = before
        self.fail = fail
        self.calls: list[tuple[str, ...]] = []
        self.stdin: dict[tuple[str, ...], str | None] = {}
        self._run = subprocess.run

    def _touches_registry(self, command: str) -> bool:
        if command.startswith("sudo ") or self.root.as_posix() not in command:
            return False
        return "registry" in command or "ohlryn.deployment" in command

    def __call__(self, argv, **kwargs):
        argv = tuple(argv)
        self.calls.append(argv)
        self.stdin[argv] = kwargs.get("input")
        if self.before is not None:
            self.before(argv)
        if self.fail is not None and self.fail(argv):
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="injected failure")
        if argv[0] != "ssh" or not self._touches_registry(argv[2]):
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        command = argv[2]
        words = shlex.split(command)
        if words[0] == "python3" or words[0].endswith("/bin/python"):
            local = (sys.executable, *words[1:])
        else:
            local = ("sh", "-c", command)
        completed = self._run(local, capture_output=True, text=True, check=False)
        if kwargs.get("check") and completed.returncode:
            raise subprocess.CalledProcessError(
                completed.returncode, argv, completed.stdout, completed.stderr
            )
        return subprocess.CompletedProcess(
            argv, completed.returncode, stdout=completed.stdout, stderr=completed.stderr
        )


def _registry_files(root: Path) -> tuple[bytes, bytes]:
    return (
        (root / "registry" / "bot_a.json").read_bytes(),
        (root / "registry" / "bot_a.events.jsonl").read_bytes(),
    )


def _apply(tmp_path: Path, manifest, candidate: dict) -> int:
    from ohlryn.cli import main

    return main(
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
            str(tmp_path / "receipts"),
            "--yes",
        ]
    )


def _receipt(tmp_path: Path) -> dict:
    return json.loads(next((tmp_path / "receipts").glob("*.json")).read_text(encoding="utf-8"))


def test_reapplying_the_active_candidate_restarts_it_without_a_registry_transition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest, root, candidate = _case(tmp_path, monkeypatch)
    before = _registry_files(root)
    host = _Host(root)
    monkeypatch.setattr(subprocess, "run", host)

    assert _apply(tmp_path, manifest, candidate) == 0

    assert _registry_files(root) == before
    receipt = _receipt(tmp_path)
    labels = receipt["planned_steps"]
    assert receipt["status"] == "deployed"
    assert receipt["reapply"] is True
    assert [item["label"] for item in receipt["completed_steps"]] == labels
    assert not any(label.startswith("register and activate") for label in labels)
    assert MATERIALIZE_STEP_LABEL not in labels
    assert not any(label.startswith("ship the capsule") for label in labels)
    doctor = labels.index("assemble the new release without running it")
    assert doctor < labels.index(CONFIRM_LABEL) < labels.index("preserve the previous unit")
    assert labels.index("install managed environment") < doctor
    assert labels[-2:] == ["restart the bot on its active release", VERIFY_STARTED_LABEL]
    # The active release may predate the ready line, as a rollback target may.
    verify = next(call for call in host.calls if "live run ready" in call[-1])
    assert (
        verify
        == _verify_running_step(
            manifest.servers["prod"], "ohlryn-bot-a.service", require_ready=False
        ).argv
    )

    environment = manifest.bot("bot_a").env_files[0].as_posix()
    install = next(
        call
        for call in host.calls
        if call[0] == "ssh" and "install -m 0600" in call[2] and environment in call[2]
    )
    assert install
    unit = next(text for call, text in host.stdin.items() if text and "[Service]" in text)
    assert f"EnvironmentFile={environment}" in unit
    assert any(call[2] == "sudo -n systemctl restart ohlryn-bot-a.service" for call in host.calls)

    captured = capsys.readouterr()
    assert "already active" in captured.out
    assert "registry unchanged" in captured.out
    assert "activate" not in next(
        line for line in captured.out.splitlines() if line.startswith("Actions:")
    )
    assert "[2/4] Check and confirm Done" in captured.err
    assert "[4/4] Restart and verify Done" in captured.err
    assert f"Reapplied: bot_a -> {candidate['digest'][:12]} (registry unchanged) · " in (
        captured.out
    )


def test_reapply_stops_before_the_unit_when_another_candidate_was_activated_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest, root, candidate = _case(tmp_path, monkeypatch)
    other = _registry_candidate(_variant_capsule())

    def deploy_elsewhere(argv: tuple[str, ...]) -> None:
        # Another operator's deploy finishes while this one is checking the
        # release, after the CLI's own last recheck.
        if argv[0] == "ssh" and " live doctor " in argv[2]:
            _fake_release(root, other["capsule"])
            prepare(root, "bot_a", other)
            activate(root, "bot_a", other["digest"])

    host = _Host(root, before=deploy_elsewhere)
    monkeypatch.setattr(subprocess, "run", host)

    assert _apply(tmp_path, manifest, candidate) == 1

    receipt = _receipt(tmp_path)
    assert receipt["failed_step"]["label"] == CONFIRM_LABEL
    assert read_entry(root, "bot_a")["active"]["candidate_digest"] == other["digest"]
    assert not any(
        call[0] == "ssh" and call[2].startswith("cat > /tmp/ohlryn-bot-a") for call in host.calls
    ), "a unit was staged after the guard failed"
    assert not any("systemctl restart" in call[-1] for call in host.calls)
    assert "no longer active" in capsys.readouterr().err


def test_a_candidate_sealed_under_older_document_rules_can_still_be_reapplied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The active release reads its documents with its own engine, which accepted
    them when it was deployed; this CLI's newer rules are not that release's."""

    document = copy.deepcopy(BOT)
    document["strategies"][0]["live"]["informative_timeframes"] = []
    manifest, root, candidate = _case(tmp_path, monkeypatch, document=document)
    before = _registry_files(root)
    monkeypatch.setattr(subprocess, "run", _Host(root))

    assert _apply(tmp_path, manifest, candidate) == 0

    assert _registry_files(root) == before
    assert _receipt(tmp_path)["reapply"] is True


def test_a_candidate_that_is_not_active_is_still_read_by_this_cli_before_it_ships(
    tmp_path: Path,
) -> None:
    document = copy.deepcopy(BOT)
    document["strategies"][0]["live"]["informative_timeframes"] = []
    store, candidate = _candidate(tmp_path, document)
    manifest = _manifest(tmp_path, store)

    with pytest.raises(LiveConfigError, match="is now a strategy setting"):
        build_deploy_plan(
            manifest,
            "bot_a",
            environment_files=(manifest.bot("bot_a").environment_file,),
            candidate_digest=candidate["digest"],
            active_candidate_digest="f" * 64,
        )


def test_a_reapply_that_does_not_start_points_back_at_the_unit_it_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest, root, candidate = _case(tmp_path, monkeypatch)
    host = _Host(root, fail=lambda argv: argv[0] == "ssh" and "live run ready" in argv[2])
    monkeypatch.setattr(subprocess, "run", host)

    assert _apply(tmp_path, manifest, candidate) == 1

    assert _receipt(tmp_path)["failed_step"]["label"] == VERIFY_STARTED_LABEL
    err = capsys.readouterr().err
    unit = "/etc/systemd/system/ohlryn-bot-a.service"
    assert f"sudo install -m 0644 -- {unit}.before {unit}" in err
    assert "no previous candidate" not in err
    assert "ohlryn rollback" not in err


def test_a_stale_pending_active_candidate_neither_blocks_reapply_nor_is_shown_as_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ohlryn.cli import main

    manifest, root, candidate = _case(tmp_path, monkeypatch, stale_pending=True)
    before = _registry_files(root)
    monkeypatch.setattr(subprocess, "run", _Host(root))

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
    plan_output = capsys.readouterr().out
    assert _apply(tmp_path, manifest, candidate) == 0
    apply_output = capsys.readouterr().out

    assert _registry_files(root) == before
    for output in (plan_output, apply_output):
        assert "left pending by an earlier apply" in output
    assert CONFIRM_LABEL in plan_output
    assert "register and activate" not in plan_output
    assert (
        "Ship environment -> check release -> confirm still active -> "
        "restart services -> verify running"
    ) in plan_output


def test_only_a_pending_candidate_that_is_the_active_one_is_called_stale() -> None:
    from ohlryn.cli import _stale_pending_line

    def entry(pending: str | None) -> dict:
        return {
            "pending": None if pending is None else {"candidate_digest": pending},
            "active": {"candidate_digest": "a" * 64},
        }

    assert _stale_pending_line(entry("a" * 64)) is not None
    assert _stale_pending_line(entry("b" * 64)) is None
    assert _stale_pending_line(entry(None)) is None
    assert _stale_pending_line(None) is None


def test_a_new_candidate_still_registers_and_activates_after_a_stale_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _manifest_document, root, candidate = _case(tmp_path, monkeypatch, stale_pending=True)
    other = _registry_candidate(_variant_capsule())
    _fake_release(root, other["capsule"])

    prepare(root, "bot_a", other)
    entry = activate(root, "bot_a", other["digest"])

    assert entry["pending"] is None
    assert entry["active"]["candidate_digest"] == other["digest"]
    assert [item["candidate_digest"] for item in entry["retained"]] == [candidate["digest"]]


@pytest.mark.parametrize("active", [None, "f" * 64], ids=["first-deploy", "other-active"])
def test_a_candidate_that_is_not_active_keeps_the_register_and_activate_steps(
    tmp_path: Path, active: str | None
) -> None:
    store, candidate = _candidate(tmp_path)
    manifest = _manifest(tmp_path, store)

    plan = build_deploy_plan(
        manifest,
        "bot_a",
        environment_files=(manifest.bot("bot_a").environment_file,),
        candidate_digest=candidate["digest"],
        active_candidate_digest=active,
    )

    labels = [step.label for step in plan.steps]
    assert plan.reapply is False
    assert MATERIALIZE_STEP_LABEL in labels
    assert "register and activate the candidate for bot_a" in labels
    assert CONFIRM_LABEL not in labels
    assert "restart the bot on the new release" in labels
    assert STAGE_UNIT_LABEL in labels
