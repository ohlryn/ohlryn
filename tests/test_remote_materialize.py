"""Shipping a capsule to its target host and materializing it there.

Nothing here reaches a network, the same discipline `test_deploy_rollout.py`
already follows: these are tests about the plan (what gets copied, what the
remote bootstrap invocation looks like), not about running one.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath

import pytest
from _deployment_fixtures import project, reused_capsule, wheel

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


def _capsule(tmp_path: Path, strategy_label: str = "external") -> Path:
    def build(root: Path) -> Path:
        engine = EngineWheel.from_path(wheel(root / "engine"), git_ref="a" * 40)
        strategy = wheel(root / "strategy", strategy_label, name="sample_strategy", version="1.0.0")
        build_capsule(
            project(root / "project", engine.path),
            root / "capsule",
            engine=engine,
            target=runtime_target(),
            source_roots=[],
            strategy_wheel=strategy,
            documents=["strategy.json"],
        )
        return root / "capsule"

    tmp_path.mkdir(parents=True, exist_ok=True)
    return reused_capsule(tmp_path / "capsule", ("remote-strategy", strategy_label), build)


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
    other_capsule_directory = _capsule(tmp_path / "other", strategy_label="another")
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


@pytest.mark.parametrize("failure", [None, "imports", "receipt", "inputs"])
@pytest.mark.parametrize("streamed", [False, True])
def test_remote_verification_checks_imports_without_backtest_or_reverse_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure, streamed
) -> None:
    import subprocess

    from test_local_candidate_verification import data_identity, reseal, target_check

    from ohlryn.application.live.remote_materialize import verify_capsule_over_ssh

    directory = _capsule(tmp_path)
    capsule = read_artifact(directory / "capsule.json")
    receipt = target_check(capsule)["receipt"]
    if failure == "receipt":
        receipt = reseal({**receipt, "capsule_digest": "0" * 64})
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(tuple(argv))
        if argv[0] == "ssh" and "materialize" in argv[2]:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"receipt": receipt}))
        if argv[0] == "ssh" and "candidate-data" in argv[2]:
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({} if failure == "inputs" else data_identity("server"))
            )
        if argv[0] == "ssh" and "resolve_fingerprints" in argv[2] and failure == "imports":
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 0, stdout="")

    monkeypatch.setattr("ohlryn.application.live.remote_materialize.subprocess.run", fake_run)
    if streamed:
        import io

        from ohlryn.application.live.candidate_progress import CandidateProgress

        progress = CandidateProgress("demo", stream=io.StringIO(), tty=False)
        progress.start(4, "Verify target (no live change)")
        monkeypatch.setattr(
            "ohlryn.application.live.remote_materialize.run_streamed",
            lambda argv, _callback, **_kwargs: fake_run(argv),
        )
    else:
        progress = None

    def invoke():
        return verify_capsule_over_ssh(
            _SERVER,
            directory,
            capsule_digest=capsule["digest"],
            config_document="strategy.json",
            progress=progress,
        )

    if failure:
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            invoke()
    else:
        result = invoke()
        assert result["inputs"] == data_identity("server")
        assert result["receipt"] == receipt
        assert result["check"] == "strategy-imports"
        assert any("resolve_fingerprints" in c[2] for c in calls if c[0] == "ssh")
        assert any(
            "from ohlryn.server.deployment import serving_attachment" in c[2]
            for c in calls
            if c[0] == "ssh"
        )
        assert any("candidate-data" in c[2] for c in calls if c[0] == "ssh")
    assert not any(" backtest " in c[2] for c in calls if c[0] == "ssh")
    assert all(c[-1].startswith(_SERVER.host + ":") for c in calls if c[0] == "scp")
    assert calls[-1][0] == "ssh" and "rm -rf" in calls[-1][2]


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


def test_cleanup_removes_a_sealed_verification_root(tmp_path):
    import os
    import shlex
    import subprocess

    from ohlryn.application.live.remote_materialize import _removal
    from ohlryn.deployment._host import _seal

    scratch = tmp_path / "scratch"
    layer = scratch / "releases" / "digest" / "payload"
    layer.mkdir(parents=True)
    (layer / "file.py").write_text("")
    _seal(scratch / "releases" / "digest")
    staging = tmp_path / "staging"
    staging.mkdir()
    missing = tmp_path / "never-created"

    subprocess.run(
        shlex.join(_removal(str(scratch), str(staging), str(missing))), shell=True, check=True
    )
    assert not scratch.exists() and not staging.exists()
    assert os.listdir(tmp_path) == []


def test_a_host_is_seeded_only_with_what_it_lacks(tmp_path: Path, monkeypatch) -> None:
    import hashlib
    import subprocess
    from types import SimpleNamespace

    from ohlryn.application.live import remote_materialize

    server = _SERVER
    held, absent = tmp_path / "held.parquet", tmp_path / "absent.parquet"
    held.write_bytes(b"held")
    absent.write_bytes(b"absent")
    digest = hashlib.sha256(b"absent").hexdigest()
    sent: list[tuple[str, ...]] = []

    def run(argv, input=None, **_kwargs):
        sent.append(tuple(argv))
        if input is not None:
            assert json.loads(input) == [
                "us/1d/ABSENT.parquet",
                "us/1d/HELD.parquet",
                "us/1d/LATE.parquet",
            ]
            return SimpleNamespace(
                returncode=0, stdout=json.dumps(["us/1d/ABSENT.parquet", "us/1d/LATE.parquet"])
            )
        placing = argv[0] == "ssh" and "os.link" in argv[-1]
        # The server's refresh wrote the second one first: nothing is placed.
        beaten = placing and "LATE" in " ".join(argv)
        stdout = "placed\n" if placing and not beaten else ""
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    seeded = remote_materialize.seed_server_data(
        server,
        {
            "us/1d/HELD.parquet": (held, hashlib.sha256(b"held").hexdigest()),
            "us/1d/ABSENT.parquet": (absent, digest),
            "us/1d/LATE.parquet": (absent, digest),
        },
        token="t",
    )

    assert seeded == ["us/1d/ABSENT.parquet"]
    copies = [argv for argv in sent if argv[0] == "scp"]
    assert copies[0] == (
        "scp",
        "-q",
        "--",
        str(absent),
        f"{_SERVER.host}:{(_SERVER.root / 'data' / 'us/1d/.ABSENT.parquet.seeding-t')}",
    )
    # Placed by a step that checks the bytes against the local file's digest.
    assert digest in sent[-1][-1]


def test_a_seed_outside_the_data_root_is_refused(tmp_path: Path) -> None:
    from ohlryn.application.live import remote_materialize

    server = _SERVER
    with pytest.raises(ValueError):
        remote_materialize.seed_server_data(
            server, {"../etc/passwd": (tmp_path / "x", "0" * 64)}, token="t"
        )
