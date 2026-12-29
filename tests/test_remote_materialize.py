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
            # Data and imports are checked by one remote process.
            if failure == "imports":
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({} if failure == "inputs" else data_identity("server"))
            )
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
        (check,) = [c for c in calls if c[0] == "ssh" and "candidate-data" in c[2]]
        assert "resolve_fingerprints" in check[2]
        assert "from ohlryn.server.deployment import serving_attachment" in check[2]
    remote = [c for c in calls if c[0] == "ssh"]
    assert not any(" backtest " in c[2] for c in remote)
    assert not any(c[0] == "scp" for c in calls)
    # Installed under the server root, kept between builds, leased by this one.
    (materialize,) = [c for c in remote if "materialize" in c[2]]
    assert f"--root {_SERVER.root}/verify-runtime" in materialize[2]
    lease = shlex.split(materialize[2])[-1]
    assert "--lease" in shlex.split(materialize[2])
    assert not any("/tmp" in c[2] for c in remote)
    assert calls[-1][0] == "ssh"
    assert f"release --root {_SERVER.root}/verify-runtime --lease {lease}" in calls[-1][2]
    assert f"rm -rf -- {_SERVER.root}/verify-incoming/{capsule['digest']}-{lease}" in calls[-1][2]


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


def _run_target_check(tmp_path: Path, import_check: str, *, code: int = 0, seconds: int = 60):
    """Run the target check against a stub engine CLI whose candidate-data prints noise."""

    import sys

    from ohlryn.application.live.remote_materialize import _target_check_script

    stub = tmp_path / "stub" / "ohlryn"
    stub.mkdir(parents=True, exist_ok=True)
    (stub / "__init__.py").write_text("")
    (stub / "cli.py").write_text(
        "import json,sys\n"
        "def main(argv):\n"
        "    print('a strategy printed this')\n"
        "    print(json.dumps({'argv': argv}))\n"
        f"    return {code}\n"
    )
    script = _target_check_script(import_check, seconds=seconds)
    prefix = f"import sys;sys.path.insert(0,{str(stub.parent)!r})\n"
    return subprocess.run(
        [sys.executable, "-I", "-c", prefix + script,
         "bot.json", "/srv/data", "--universe-membership", "members.json"],
        capture_output=True,
        text=True,
        check=False,
        env={"OHLRYN_PROGRESS": "jsonl", "OHLRYN_PROGRESS_LOCATION": "server"},
    )  # fmt: skip


def test_the_target_check_returns_only_the_data_identity_after_both_checks(tmp_path: Path):
    result = _run_target_check(tmp_path, "import sys\nprint('import noise', sys.argv)")

    assert result.returncode == 0, result.stderr
    # The data step's own stdout, untouched; everything else went to stderr.
    lines = result.stdout.splitlines()
    assert lines[0] == "a strategy printed this"
    assert json.loads(lines[1]) == {
        "argv": [
            "candidate-data",
            "--config",
            "bot.json",
            "--data",
            "/srv/data",
            "--universe-membership",
            "members.json",
        ]
    }
    assert "import noise ['-c', 'bot.json']" in result.stderr
    assert 'ohlryn-progress:{"activity": "Checking strategy imports"' in result.stderr


def test_the_target_check_stops_when_the_data_step_fails(tmp_path: Path):
    result = _run_target_check(tmp_path, "raise AssertionError('imports ran')", code=2)

    assert result.returncode == 2
    assert "imports ran" not in result.stderr
    assert "Checking strategy imports" not in result.stderr


def test_a_failing_or_hanging_import_fails_the_target_check(tmp_path: Path):
    failed = _run_target_check(tmp_path, "import strategy_that_is_not_there")
    assert failed.returncode != 0
    assert "ModuleNotFoundError" in failed.stderr

    hung = _run_target_check(tmp_path, "import time\ntime.sleep(30)", seconds=1)
    assert hung.returncode != 0
    assert "strategy imports did not finish within 1s" in hung.stderr

    # An import that swallows the timeout and keeps waiting is still stopped.
    swallowed = _run_target_check(
        tmp_path,
        "import time\ntry:\n    time.sleep(30)\nexcept Exception:\n    time.sleep(30)",
        seconds=1,
    )
    assert swallowed.returncode == 124
    assert "strategy imports did not finish within 1s" in swallowed.stderr
    assert swallowed.stdout == ""
