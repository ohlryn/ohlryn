"""Shipping a capsule to its target host and materializing it there.

Nothing here reaches a network, the same discipline `test_deploy_rollout.py`
already follows: these are tests about the plan (what gets copied, what the
remote bootstrap invocation looks like), not about running one.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path, PurePosixPath

import pytest
from _deployment_fixtures import project, reused_capsule, wheel

from ohlryn.application.live.deploy import ServerSettings
from ohlryn.application.live.remote_materialize import (
    MATERIALIZE_STEP_LABEL,
    build_activate_step,
    build_candidate_shipment_plan,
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


_CAPSULE_FILES = {
    "capsule.json",
    "payload/engine/ohlryn-0.0.1a0-py3-none-any.whl",
    "payload/pyproject.toml",
    "payload/strategy.json",
    "payload/bootstrap/host.pyz",
    "payload/uv.lock",
    "payload/requirements.txt",
    "payload/strategy/sample_strategy-1.0.0-py3-none-any.whl",
}


def _local_ssh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, corrupt: bytes = b"") -> None:
    """Put an ``ssh`` on PATH that runs the remote command here.

    ``corrupt`` names bytes the transport flips on the way, the first time
    they pass: a damaged file inside an archive that still parses.
    """

    import os
    import stat
    import sys

    bin_directory = tmp_path / "bin"
    bin_directory.mkdir(exist_ok=True)
    flip = (
        "import sys;data=sys.stdin.buffer.read();needle=bytes.fromhex(sys.argv[1]);"
        "index=data.find(needle);assert index>=0,'needle not in stream';"
        "data=data[:index]+bytes([data[index]^1])+data[index+1:];sys.stdout.buffer.write(data)"
    )
    body = f'{sys.executable} -c "{flip}" {corrupt.hex()} | sh -c "$1"' if corrupt else 'sh -c "$1"'
    ssh = bin_directory / "ssh"
    ssh.write_text(f"#!/bin/sh\nshift\n{body}\n")
    ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_directory}{os.pathsep}{os.environ['PATH']}")


def _run(step) -> subprocess.CompletedProcess:
    return subprocess.run(step.argv, capture_output=True, text=True, check=False)


def test_shipment_is_one_step_naming_every_file_and_its_digest(tmp_path: Path) -> None:
    import hashlib

    capsule_directory = _capsule(tmp_path)
    remote = capsule_staging_directory(_digest(capsule_directory))

    (step,) = build_shipment_steps(_SERVER, capsule_directory, remote)

    assert step.label == "ship the capsule (verified by bytes)"
    receiver = step.argv[step.argv.index("ssh") :]
    assert receiver[1] == _SERVER.host
    expected = dict(json.loads(shlex.split(receiver[2])[-1]))
    assert set(expected) == _CAPSULE_FILES
    # Bound to the exact bytes this shipment sends.
    capsule_sha = hashlib.sha256((capsule_directory / "capsule.json").read_bytes()).hexdigest()
    assert expected["capsule.json"] == capsule_sha
    assert remote.as_posix() in shlex.split(receiver[2])


def test_a_shipment_lands_byte_for_byte_and_replaces_what_was_staged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capsule_directory = _capsule(tmp_path / "local")
    remote = tmp_path / "remote" / "staging"
    (remote / "payload").mkdir(parents=True)
    (remote / "payload" / "left-over.txt").write_text("from an earlier shipment")
    _local_ssh(tmp_path, monkeypatch)

    (step,) = build_shipment_steps(_SERVER, capsule_directory, PurePosixPath(remote))
    result = _run(step)

    assert result.returncode == 0, result.stderr
    landed = {path.relative_to(remote).as_posix() for path in remote.rglob("*") if path.is_file()}
    assert landed == _CAPSULE_FILES
    for name in _CAPSULE_FILES:
        assert (remote / name).read_bytes() == (capsule_directory / name).read_bytes()


def test_a_file_damaged_in_transit_is_named_and_nothing_takes_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capsule_directory = _capsule(tmp_path / "local")
    remote = tmp_path / "remote"
    _local_ssh(
        tmp_path,
        monkeypatch,
        corrupt=(capsule_directory / "payload" / "strategy.json").read_bytes()[:24],
    )

    (step,) = build_shipment_steps(_SERVER, capsule_directory, PurePosixPath(remote))
    result = _run(step)

    assert result.returncode != 0
    assert "capsule bytes differ: payload/strategy.json" in result.stderr
    assert not [path for path in remote.rglob("*") if path.is_file()]


def _receive(
    tmp_path: Path, archive: bytes, expected: dict[str, str], *, replace: bool
) -> subprocess.CompletedProcess:
    import sys

    from ohlryn.application.live.remote_materialize import _RECEIVE_FILES

    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            _RECEIVE_FILES,
            str(tmp_path / "target"),
            "replace" if replace else "place",
            "verified run",
            json.dumps(list(expected.items())),
        ],
        input=archive,
        capture_output=True,
        check=False,
    )


def _archive(files: dict[str, bytes]) -> bytes:
    import io
    import tarfile

    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for name, data in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    return stream.getvalue()


def _sha(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def test_the_receiver_refuses_an_entry_it_was_not_told_to_expect(tmp_path: Path) -> None:
    result = _receive(
        tmp_path,
        _archive({"manifest.json": b"{}", "../escape": b"x"}),
        {"manifest.json": _sha(b"{}")},
        replace=False,
    )

    assert result.returncode != 0
    assert b"unexpected entry: ../escape" in result.stderr
    assert not (tmp_path / "escape").exists()
    assert not (tmp_path / "target" / "manifest.json").exists()


def test_the_receiver_refuses_a_cut_short_stream(tmp_path: Path) -> None:
    whole = _archive({"manifest.json": b"x" * 4096})

    result = _receive(tmp_path, whole[:1200], {"manifest.json": _sha(b"x" * 4096)}, replace=False)

    assert result.returncode != 0
    assert b"incomplete or damaged" in result.stderr or b"bytes differ" in result.stderr
    assert not (tmp_path / "target" / "manifest.json").exists()


def test_placing_files_replaces_only_them_and_only_when_all_match(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "manifest.json").write_bytes(b"old manifest")
    (target / "kept.json").write_bytes(b"other")
    expected = {"manifest.json": _sha(b"new manifest"), "candidate.json": _sha(b"evidence")}

    refused = _receive(
        tmp_path,
        _archive({"manifest.json": b"new manifest", "candidate.json": b"tampered"}),
        expected,
        replace=False,
    )
    assert refused.returncode != 0
    assert b"verified run bytes differ: candidate.json" in refused.stderr
    assert (target / "manifest.json").read_bytes() == b"old manifest"
    assert sorted(path.name for path in target.iterdir()) == ["kept.json", "manifest.json"]

    placed = _receive(
        tmp_path,
        _archive({"manifest.json": b"new manifest", "candidate.json": b"evidence"}),
        expected,
        replace=False,
    )
    assert placed.returncode == 0, placed.stderr
    assert (target / "manifest.json").read_bytes() == b"new manifest"
    assert (target / "candidate.json").read_bytes() == b"evidence"
    assert (target / "kept.json").read_bytes() == b"other"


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

    assert [step.label for step in steps] == [
        "ship the capsule (verified by bytes)",
        MATERIALIZE_STEP_LABEL,
    ]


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


def test_candidate_shipment_leaves_the_registry_to_a_later_step(tmp_path: Path) -> None:
    capsule_directory = _capsule(tmp_path)
    candidate_path = _candidate_for(tmp_path, capsule_directory)

    steps = build_candidate_shipment_plan(
        _SERVER,
        capsule_directory,
        candidate_path,
        managed_root=PurePosixPath("/srv/ohlryn/runtime"),
    )

    labels = [step.label for step in steps]
    assert labels[0] == "ship the capsule and candidate.json (verified by bytes)"
    receiver = steps[0].argv[steps[0].argv.index("ssh") :]
    assert "candidate.json" in dict(json.loads(shlex.split(receiver[2])[-1]))
    assert labels[1:] == [MATERIALIZE_STEP_LABEL]


def _activate_here(root: Path, staged: Path, candidate_digest: str, monkeypatch):
    import subprocess
    import sys

    from ohlryn.application.live import remote_materialize

    monkeypatch.setattr(remote_materialize, "_staged_candidate", lambda _digest: staged)
    step = build_activate_step(
        _SERVER,
        managed_root=PurePosixPath(root.as_posix()),
        bot="bot-a",
        capsule_digest="a" * 64,
        candidate_digest=candidate_digest,
    )
    return subprocess.run(
        [sys.executable, *shlex.split(step.argv[2])[1:]], capture_output=True, text=True
    )


def test_one_step_registers_and_activates_and_refuses_another_deploys_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_deployment_registry import _candidate, _fake_release, _variant_capsule

    from ohlryn.deployment import read_entry, read_events

    root = tmp_path / "runtime"
    first, second = _candidate(), _candidate(_variant_capsule())
    for candidate in (first, second):
        _fake_release(root, candidate["capsule"])
    staged = tmp_path / "candidate.json"
    staged.write_text(json.dumps(first))

    assert _activate_here(root, staged, first["digest"], monkeypatch).returncode == 0
    entry = read_entry(root, "bot-a")
    assert entry["active"]["candidate_digest"] == first["digest"]
    assert entry["pending"] is None
    assert [event["action"] for event in read_events(root, "bot-a")] == ["prepare", "activate"]

    refused = _activate_here(root, staged, second["digest"], monkeypatch)
    assert refused.returncode != 0 and "another deploy replaced it" in refused.stderr
    assert read_entry(root, "bot-a") == entry


def test_candidate_deploy_plan_refuses_a_candidate_for_a_different_capsule(
    tmp_path: Path,
) -> None:
    capsule_directory = _capsule(tmp_path)
    other_capsule_directory = _capsule(tmp_path / "other", strategy_label="another")
    candidate_path = _candidate_for(tmp_path, other_capsule_directory)

    with pytest.raises(ValueError, match="does not describe this capsule"):
        build_candidate_shipment_plan(
            _SERVER,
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
        build_candidate_shipment_plan(
            _SERVER,
            capsule_directory,
            not_a_candidate,
            managed_root=PurePosixPath("/srv/ohlryn/runtime"),
        )


def test_read_remote_registry_entry_distinguishes_missing_from_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registry file that does not exist yet and one that exists but can't
    be read (permission denied, an I/O error) must not collapse into the same
    ``None`` -- a caller like ``candidate_review_lines`` needs the second case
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
