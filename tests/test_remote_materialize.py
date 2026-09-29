"""Shipping a capsule to its target host and materializing it there.

Nothing here reaches a network, the same discipline `test_deploy_rollout.py`
already follows: these are tests about the plan (what gets copied, what the
remote bootstrap invocation looks like), not about running one.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath

import pytest
from _deployment_fixtures import project, wheel

from ohlryn.application.live.deploy import ServerSettings
from ohlryn.application.live.remote_materialize import (
    MATERIALIZE_STEP_LABEL,
    build_candidate_deploy_plan,
    build_materialize_plan,
    build_materialize_step,
    build_shipment_steps,
    capsule_staging_directory,
    parse_materialize_result,
    read_remote_registry_entry,
    read_remote_registry_events,
    release_python,
)
from ohlryn.deployment import build_capsule, read_artifact, runtime_target
from ohlryn.deployment.builder import EngineWheel

_SERVER = ServerSettings(
    name="server1",
    host="ops@10.0.1.20",
    release_root=None,
    service_user="ohlryn",
    executable="ohlryn",
    managed_root=PurePosixPath("/srv/ohlryn/runtime"),
    reference_root=PurePosixPath("/srv/ohlryn/reference"),
)


def _capsule(tmp_path: Path) -> Path:
    engine = EngineWheel.from_path(wheel(tmp_path / "engine"), git_ref="a" * 40)
    strategy = wheel(tmp_path / "strategy", "external", name="sample_strategy", version="1.0.0")
    source = project(tmp_path / "project", engine.path)
    output = tmp_path / "capsule"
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


def _digest(capsule_directory: Path) -> str:
    return json.loads((capsule_directory / "capsule.json").read_bytes())["digest"]


def test_staging_directory_is_named_after_the_capsule_digest() -> None:
    assert capsule_staging_directory("a" * 64) == PurePosixPath(f"/tmp/.ohlryn-capsule-{'a' * 64}")


def test_shipment_copies_capsule_json_and_every_payload_file(tmp_path: Path) -> None:
    capsule_directory = _capsule(tmp_path)
    remote = capsule_staging_directory(_digest(capsule_directory))

    steps = list(build_shipment_steps(_SERVER, capsule_directory, remote))

    copy_labels = {step.label for step in steps if step.label.startswith("copy ")}
    assert copy_labels == {
        "copy capsule.json",
        "copy payload/engine/ohlryn-0.0.1a0-py3-none-any.whl",
        "copy payload/pyproject.toml",
        "copy payload/strategy.json",
        "copy payload/bootstrap/host.pyz",
        "copy payload/uv.lock",
        "copy payload/requirements.txt",
        "copy payload/strategy/sample_strategy-1.0.0-py3-none-any.whl",
    }
    assert steps[0].label == "make room for the capsule"
    assert steps[0].argv[0] == "ssh"
    assert steps[-1].label == "verify shipped capsule bytes"


def test_every_copy_step_lands_inside_the_staging_directory(tmp_path: Path) -> None:
    capsule_directory = _capsule(tmp_path)
    remote = capsule_staging_directory(_digest(capsule_directory))

    steps = list(build_shipment_steps(_SERVER, capsule_directory, remote))

    for step in steps:
        if step.label.startswith("copy "):
            assert step.argv[0] == "scp"
            destination = step.argv[-1]
            assert destination.startswith(f"{_SERVER.host}:{remote.as_posix()}/")


def test_shipment_verification_names_every_file_and_its_digest(tmp_path: Path) -> None:
    capsule_directory = _capsule(tmp_path)
    remote = capsule_staging_directory(_digest(capsule_directory))

    steps = list(build_shipment_steps(_SERVER, capsule_directory, remote))
    verify_step = steps[-1]

    assert verify_step.argv[0] == "ssh"
    payload = verify_step.argv[-1]
    assert "capsule.json" in payload
    assert "payload/strategy.json" in payload
    # The digest of the local capsule.json bytes must appear, proving the
    # verification is bound to the exact bytes this shipment sends.
    capsule_sha = (
        __import__("hashlib").sha256((capsule_directory / "capsule.json").read_bytes()).hexdigest()
    )
    assert capsule_sha in payload


def test_materialize_step_wraps_the_bootstrap_over_ssh(tmp_path: Path) -> None:
    capsule_directory = _capsule(tmp_path)
    digest = _digest(capsule_directory)
    remote = capsule_staging_directory(digest)

    step = build_materialize_step(
        _SERVER,
        capsule_directory,
        remote,
        expected_digest=digest,
        managed_root=PurePosixPath("/srv/ohlryn/runtime"),
    )

    assert step.label == MATERIALIZE_STEP_LABEL
    assert step.argv[0] == "ssh"
    assert step.argv[1] == _SERVER.host
    command = step.argv[2]
    assert "materialize" in command
    assert digest in command
    assert "/srv/ohlryn/runtime" in command
    assert str(remote / "payload/bootstrap/host.pyz") in command


def test_materialize_step_refuses_a_capsule_with_a_different_digest(tmp_path: Path) -> None:
    capsule_directory = _capsule(tmp_path)
    remote = capsule_staging_directory("f" * 64)

    with pytest.raises(ValueError, match="reviewed identity"):
        build_materialize_step(
            _SERVER,
            capsule_directory,
            remote,
            expected_digest="f" * 64,
            managed_root=PurePosixPath("/srv/ohlryn/runtime"),
        )


def test_materialize_step_refuses_a_capsule_whose_payload_was_tampered(tmp_path: Path) -> None:
    capsule_directory = _capsule(tmp_path)
    digest = _digest(capsule_directory)
    (capsule_directory / "payload" / "strategy.json").write_bytes(b'{"tampered":true}\n')

    with pytest.raises(ValueError):
        build_materialize_step(
            _SERVER,
            capsule_directory,
            capsule_staging_directory(digest),
            expected_digest=digest,
            managed_root=PurePosixPath("/srv/ohlryn/runtime"),
        )


def test_build_materialize_plan_ships_then_materializes(tmp_path: Path) -> None:
    capsule_directory = _capsule(tmp_path)
    digest = _digest(capsule_directory)

    steps = build_materialize_plan(
        _SERVER,
        capsule_directory,
        expected_digest=digest,
        managed_root=PurePosixPath("/srv/ohlryn/runtime"),
    )

    assert steps[-1].label == MATERIALIZE_STEP_LABEL
    assert steps[-2].label == "verify shipped capsule bytes"


def test_every_remote_argument_is_quoted(tmp_path: Path) -> None:
    """A host or path with shell-meaningful characters must not break the
    command it is embedded in -- the same guard rollout.py's own steps have."""

    hostile = ServerSettings(
        name="server1",
        host="ops@10.0.1.20",
        release_root=None,
        service_user="oh; rm -rf /",
        executable="ohlryn",
        managed_root=PurePosixPath("/srv/ohlryn/runtime"),
        reference_root=PurePosixPath("/srv/ohlryn/reference"),
    )
    capsule_directory = _capsule(tmp_path)
    digest = _digest(capsule_directory)

    step = build_materialize_step(
        hostile,
        capsule_directory,
        capsule_staging_directory(digest),
        expected_digest=digest,
        managed_root=PurePosixPath("/srv/ohlryn/runtime"),
        uv="uv; rm -rf /",
    )

    # The hostile uv value must appear as a single shell-escaped token, never
    # able to terminate the command it was placed into.
    assert "'uv; rm -rf /'" in step.argv[2]


def test_parse_materialize_result_verifies_the_receipt() -> None:
    from test_deployment_contract import target_fixture

    from ohlryn.deployment import digest, seal

    installed_graph = {
        "target": target_fixture(),
        "extras": [],
        "packages": [],
    }
    receipt = seal(
        {
            "kind": "materialization-receipt",
            "capsule_digest": "a" * 64,
            "dependency_digest": digest(installed_graph),
            "engine": {
                "git_ref": "b" * 40,
                "wheel": {"path": "engine/ohlryn.whl", "sha256": "c" * 64},
            },
            "target": target_fixture(),
            "installed": [],
            "launcher_sha256": "d" * 64,
        }
    )
    stdout = json.dumps({"receipt": receipt, "release": "/srv/ohlryn/runtime/releases/" + "a" * 64})

    result = parse_materialize_result(stdout)

    assert result["receipt"] == receipt


def test_parse_materialize_result_refuses_a_tampered_receipt() -> None:
    stdout = json.dumps({"receipt": {"kind": "materialization-receipt", "digest": "a" * 64}})

    with pytest.raises(ValueError):
        parse_materialize_result(stdout)


def _candidate_for(tmp_path: Path, capsule_directory: Path) -> Path:
    from test_deployment_contract import attestation_fixture

    from ohlryn.deployment import seal

    capsule = read_artifact(capsule_directory / "capsule.json")
    candidate = seal(
        {
            "kind": "deployment-candidate",
            "capsule": capsule,
            "attestation": attestation_fixture(capsule),
        }
    )
    path = tmp_path / "candidate.json"
    path.write_text(json.dumps(candidate))
    return path


def test_release_python_is_computable_from_the_digest_alone() -> None:
    path = release_python(PurePosixPath("/srv/ohlryn/runtime"), "a" * 64)

    assert path == PurePosixPath(f"/srv/ohlryn/runtime/releases/{'a' * 64}/bin/python")


def test_candidate_deploy_plan_ships_materializes_and_registers(tmp_path: Path) -> None:
    """Stops at ``prepare``: activating is a separate, later step -- rollout.py
    only takes it once ``live doctor`` has checked the materialized release."""

    capsule_directory = _capsule(tmp_path)
    digest = _digest(capsule_directory)
    candidate_path = _candidate_for(tmp_path, capsule_directory)

    steps = build_candidate_deploy_plan(
        _SERVER,
        "bot-a",
        capsule_directory,
        candidate_path,
        managed_root=PurePosixPath("/srv/ohlryn/runtime"),
    )

    labels = [step.label for step in steps]
    assert "copy candidate.json" in labels
    assert labels.index("copy candidate.json") > labels.index("verify shipped capsule bytes")
    assert labels[-2] == MATERIALIZE_STEP_LABEL
    assert labels[-1] == "register the candidate for bot-a"
    assert "activate the candidate for bot-a" not in labels

    release = f"/srv/ohlryn/runtime/releases/{digest}/bin/python"
    assert steps[-1].argv[2].startswith(release)


def test_candidate_deploy_plan_refuses_a_candidate_for_a_different_capsule(
    tmp_path: Path,
) -> None:
    capsule_directory = _capsule(tmp_path)
    other_capsule_directory = _capsule(tmp_path / "other")
    candidate_path = _candidate_for(tmp_path, other_capsule_directory)

    with pytest.raises(ValueError, match="does not describe this capsule"):
        build_candidate_deploy_plan(
            _SERVER,
            "bot-a",
            capsule_directory,
            candidate_path,
            managed_root=PurePosixPath("/srv/ohlryn/runtime"),
        )


def test_candidate_deploy_plan_refuses_a_document_that_is_not_a_candidate(
    tmp_path: Path,
) -> None:
    capsule_directory = _capsule(tmp_path)
    not_a_candidate = tmp_path / "not-candidate.json"
    not_a_candidate.write_text((capsule_directory / "capsule.json").read_text())

    with pytest.raises(ValueError, match="deployment-candidate"):
        build_candidate_deploy_plan(
            _SERVER,
            "bot-a",
            capsule_directory,
            not_a_candidate,
            managed_root=PurePosixPath("/srv/ohlryn/runtime"),
        )


def test_verify_capsule_over_ssh_ships_materializes_backtests_and_pulls_the_run_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing here reaches a network either: ``subprocess.run`` itself is
    replaced, so every ssh/scp argv this function builds is inspected the
    same way the rest of this file inspects unexecuted ``Step`` argv --
    ``verify_capsule_over_ssh`` is just the one function in this module that
    executes its own steps instead of returning them for a deploy plan."""

    import subprocess

    from test_deployment_contract import target_fixture

    from ohlryn.application.live.remote_materialize import verify_capsule_over_ssh
    from ohlryn.deployment import digest, seal

    capsule_directory = _capsule(tmp_path)
    capsule_digest = _digest(capsule_directory)

    installed_graph = {
        "target": target_fixture(),
        "extras": [],
        "packages": [],
    }
    receipt = seal(
        {
            "kind": "materialization-receipt",
            "capsule_digest": capsule_digest,
            "dependency_digest": digest(installed_graph),
            "engine": {
                "git_ref": "b" * 40,
                "wheel": {"path": "engine/ohlryn.whl", "sha256": "c" * 64},
            },
            "target": target_fixture(),
            "installed": [],
            "launcher_sha256": "d" * 64,
        }
    )
    materialize_stdout = json.dumps({"receipt": receipt, "release": "unused"})

    calls: list[tuple[str, ...]] = []

    def fake_run(argv: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess:
        calls.append(tuple(argv))
        if argv[0] == "ssh" and "materialize" in argv[2]:
            return subprocess.CompletedProcess(argv, 0, stdout=materialize_stdout, stderr="")
        if argv[0] == "ssh" and "candidate-data" in argv[2]:
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"data_digest": "a" * 64, "files": {}}), stderr=""
            )
        if argv[0] == "scp" and argv[1] == "-q" and argv[2] == "-r":
            destination = Path(argv[-1])
            destination.mkdir(parents=True, exist_ok=True)
            run_directory = destination / "run-1"
            run_directory.mkdir()
            (run_directory / "manifest.json").write_text("{}")
            # `ohlryn backtest --output` also leaves its own lock file beside
            # the run directory, in the same directory this scp -r pulls back
            # whole -- a real bug (found rehearsing this over a genuine ssh
            # target) picked whichever of the two `iterdir()` happened to
            # return first, which is filesystem-order dependent.
            (destination / ".ohlryn-run-artifacts.lock").write_text("")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr("ohlryn.application.live.remote_materialize.subprocess.run", fake_run)

    local_output = tmp_path / "pulled"
    verification = verify_capsule_over_ssh(
        _SERVER,
        capsule_directory,
        capsule_digest=capsule_digest,
        config_document="strategy.json",
        local_output=local_output,
    )

    assert verification.run_directory == local_output / "run-1"
    assert verification.inputs["data_digest"] == "a" * 64
    assert calls[0][0] == "ssh" and "rm" in calls[0][2]  # "make room for the capsule"
    materialize_calls = [c for c in calls if c[0] == "ssh" and "materialize" in c[2]]
    assert len(materialize_calls) == 1
    assert "/tmp/.ohlryn-verify-" + capsule_digest in materialize_calls[0][2]
    # scratch_root is keyed by digest, not by invocation, so a second
    # verification of the same capsule must clear the previous run's leftover
    # output before backtesting again, or _only_run_directory later refuses
    # the accumulated directories.
    rm_run_calls = [c for c in calls if c[0] == "ssh" and "rm -rf" in c[2] and "runs" in c[2]]
    assert len(rm_run_calls) == 1
    assert calls.index(rm_run_calls[0]) < calls.index(
        next(c for c in calls if c[0] == "ssh" and "backtest" in c[2])
    )
    cleanup_call = calls[-1]
    assert cleanup_call[0] == "ssh" and "rm -rf" in cleanup_call[2]
    assert "/tmp/.ohlryn-verify-" + capsule_digest in cleanup_call[2]
    backtest_call = calls[-3]
    assert backtest_call[0] == "ssh" and "backtest" in backtest_call[2]
    assert "strategy.json" in backtest_call[2]
    # Verification reads the same root the bot's unit uses.
    assert backtest_call[2].startswith(f"env OHLRYN_ROOT={_SERVER.root} ")
    pull_back_call = calls[-2]
    assert pull_back_call[0] == "scp" and pull_back_call[1:3] == ("-q", "-r")


def test_matching_market_data_skips_the_remote_backtest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from test_deployment_contract import target_fixture

    from ohlryn.application.live.remote_materialize import verify_capsule_over_ssh
    from ohlryn.deployment import digest, seal

    capsule_directory = _capsule(tmp_path)
    capsule_digest = _digest(capsule_directory)
    graph = {"target": target_fixture(), "extras": [], "packages": []}
    receipt = seal(
        {
            "kind": "materialization-receipt",
            "capsule_digest": capsule_digest,
            "dependency_digest": digest(graph),
            "engine": {
                "git_ref": "b" * 40,
                "wheel": {"path": "engine/ohlryn.whl", "sha256": "c" * 64},
            },
            "target": target_fixture(),
            "installed": [],
            "launcher_sha256": "d" * 64,
        }
    )
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(tuple(argv))
        if argv[0] == "ssh" and "materialize" in argv[2]:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"receipt": receipt}))
        if argv[0] == "ssh" and "candidate-data" in argv[2]:
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"data_digest": "a" * 64})
            )
        return subprocess.CompletedProcess(argv, 0, stdout="")

    monkeypatch.setattr("ohlryn.application.live.remote_materialize.subprocess.run", fake_run)
    result = verify_capsule_over_ssh(
        _SERVER,
        capsule_directory,
        capsule_digest=capsule_digest,
        config_document="strategy.json",
        local_output=tmp_path / "runs",
        reusable=lambda digest: digest == "a" * 64,
    )
    assert result.reused is True
    assert result.run_directory is None
    assert not any("backtest" in argv[2] for argv in calls if argv[0] == "ssh")


def test_read_remote_registry_entry_distinguishes_missing_from_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registry file that does not exist yet and one that exists but can't
    be read (permission denied, an I/O error) must not collapse into the same
    ``None`` -- a caller like ``candidate_comparison`` needs the second case
    to raise, not silently agree with "nothing deployed yet".

    Runs the real embedded shell script locally via ``sh -c`` against a real
    file (in place of an actual ssh session) so this is genuine behavior, not
    an assertion about the script's text.
    """

    import subprocess as _subprocess

    real_run = _subprocess.run

    def run_locally(argv: tuple[str, ...], **kwargs: object) -> _subprocess.CompletedProcess:
        assert argv[0] == "ssh"
        script = argv[2]
        return real_run(
            ["sh", "-c", script], capture_output=True, text=True, check=kwargs.get("check", False)
        )

    monkeypatch.setattr("ohlryn.application.live.remote_materialize.subprocess.run", run_locally)

    root = PurePosixPath(str(tmp_path))
    registry_dir = tmp_path / "registry"
    registry_dir.mkdir()

    # Missing entirely: None, not an error.
    assert read_remote_registry_entry(_SERVER, root, "bot-a") is None

    # Present and readable: the real JSON.
    entry_path = registry_dir / "bot-a.json"
    entry_path.write_text('{"active": {"candidate_digest": "a"}}')
    assert read_remote_registry_entry(_SERVER, root, "bot-a") == {
        "active": {"candidate_digest": "a"}
    }

    # Present but unreadable: must raise, not silently return None.
    entry_path.chmod(0o000)
    try:
        with pytest.raises(Exception):  # noqa: B017 - CalledProcessError, cross-platform
            read_remote_registry_entry(_SERVER, root, "bot-a")
    finally:
        entry_path.chmod(0o644)


def test_read_remote_registry_events_reads_json_lines_and_rejects_wrong_bot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess as _subprocess

    real_run = _subprocess.run

    def run_locally(argv: tuple[str, ...], **kwargs: object) -> _subprocess.CompletedProcess:
        assert argv[0] == "ssh"
        return real_run(
            ["sh", "-c", argv[2]],
            capture_output=True,
            text=True,
            check=kwargs.get("check", False),
        )

    monkeypatch.setattr("ohlryn.application.live.remote_materialize.subprocess.run", run_locally)
    root = PurePosixPath(str(tmp_path))

    assert read_remote_registry_events(_SERVER, root, "bot-a") == []

    registry = tmp_path / "registry"
    registry.mkdir()
    event = {
        "kind": "installed-release-registry-event",
        "schema_version": 1,
        "bot": "bot-a",
        "action": "activate",
    }
    history = registry / "bot-a.events.jsonl"
    history.write_text(json.dumps(event) + "\n", encoding="utf-8")
    assert read_remote_registry_events(_SERVER, root, "bot-a") == [event]

    history.write_text(json.dumps({**event, "bot": "bot-b"}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not recognized"):
        read_remote_registry_events(_SERVER, root, "bot-a")
