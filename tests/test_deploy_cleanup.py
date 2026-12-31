from __future__ import annotations

import copy
import os
import shlex
import subprocess
import sys
from dataclasses import replace
from pathlib import Path, PurePosixPath

import pytest
from _bot_configs import BOT
from test_candidate_deploy import _candidate, _manifest
from test_deploy_reapply import _remove_cli_logging_handler_after_test  # noqa: F401
from test_deployment_gc import _fake_layers_for
from test_deployment_registry import _candidate as _registry_candidate
from test_deployment_registry import _fake_release, _variant_capsule

from ohlryn.cli import main
from ohlryn.deployment import activate, collect_garbage, prepare, read_entry, read_events
from ohlryn.deployment.gc import clean_after_deploy

_HOURS_AGO = 7200.0


def _install(root: Path, capsule: dict, *, age_seconds: float = _HOURS_AGO) -> None:
    marker = _fake_release(root, capsule) / ".complete.json"
    marker.write_bytes(b"{}" * 4096)
    stamp = marker.stat().st_mtime - age_seconds
    os.utime(marker, (stamp, stamp))
    _fake_layers_for(root, capsule, age_seconds=age_seconds)


class _SharedServer:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.root = (tmp_path / "server" / "runtime").resolve()
        self.keep_rollbacks: int | None = None
        self.fail_cleanup = False
        self.shipping: dict = {}
        self.manifests: dict[str, object] = {}
        self._run = subprocess.run
        monkeypatch.setattr(subprocess, "run", self)
        monkeypatch.setattr(
            "ohlryn.application.live.deploy.load_deploy_manifest", lambda path: self.manifest(path)
        )
        monkeypatch.setattr("ohlryn.application.live.deploy.check_deployments", lambda _: [])
        monkeypatch.setattr(
            "ohlryn.application.live.running_bot.read_running_bot",
            lambda *_args: {"state": "active", "boot": "enabled", "unit": None},
        )

    def build(self, number: int) -> dict:
        directory = self.tmp_path / f"candidate-{number}"
        directory.mkdir()
        document = copy.deepcopy(BOT)
        document["account"]["initial_cash"] = 10_000 + number
        store, candidate = _candidate(directory, document)
        self.manifests[directory.name] = _manifest(directory, store)
        return candidate

    def manifest(self, path: Path):
        base = self.manifests[Path(path).parent.name]
        server = replace(
            base.servers["prod"],
            managed_root=PurePosixPath(self.root.as_posix()),
            keep_rollbacks=self.keep_rollbacks,
        )
        first = base.bots["bot_a"]
        second = replace(first, name="bot_b", unit_name="ohlryn-bot-b.service")
        return replace(base, servers={"prod": server}, bots={"bot_a": first, "bot_b": second})

    def __call__(self, argv, **kwargs):
        if argv[0] != "scp" and "ssh" not in argv:
            return self._run(argv, **kwargs)
        words = shlex.split(argv[2]) if argv[0] == "ssh" else []
        if self.fail_cleanup and "clean" in words:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="disk went away\n")
        if self.root.as_posix() not in " ".join(words) or words[0] == "sudo":
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if "materialize" in words:
            _install(self.root, self.shipping["capsule"])
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if "import activate,prepare" in argv[2]:
            prepare(self.root, words[-3], self.shipping)
            activate(self.root, words[-3], words[-1])
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if words[0] in {"python3", "sh"} or words[0].endswith("/bin/python"):
            local = tuple(
                sys.executable if word == "python3" or word.endswith("/bin/python") else word
                for word in words
            )
        else:
            local = ("sh", "-c", argv[2])
        return self._run(local, **kwargs)

    def deploy(self, bot: str, number: int, candidate: dict, *extra: str) -> int:
        self.shipping = candidate
        return main(
            [
                "deploy",
                "apply",
                *("--deploy", str(self.tmp_path / f"candidate-{number}" / "deploy.toml")),
                *("--bot", bot),
                *("--candidate", candidate["digest"]),
                *("--receipt-dir", str(self.tmp_path / "receipts")),
                "--yes",
                *extra,
            ]
        )

    def run(self, *arguments: str, number: int = 1) -> int:
        manifest = self.tmp_path / f"candidate-{number}" / "deploy.toml"
        return main([*arguments, "--deploy", str(manifest)])

    def installed(self) -> set[str]:
        return {path.name for path in (self.root / "releases").iterdir()}

    def rollback_targets(self, bot: str) -> list[str]:
        return [item["candidate_digest"] for item in read_entry(self.root, bot)["retained"]]


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _SharedServer:
    return _SharedServer(tmp_path, monkeypatch)


def _digests(*candidates: dict) -> list[str]:
    return [candidate["digest"] for candidate in candidates]


def _releases(*candidates: dict) -> set[str]:
    return {candidate["capsule"]["digest"] for candidate in candidates}


def _files(root: Path) -> dict[str, tuple[int, int]]:
    return {
        path.relative_to(root).as_posix(): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in root.rglob("*")
    }


def test_deploys_leave_only_what_two_bots_run_or_keep_and_the_kept_version_rolls_back(
    server: _SharedServer, capsys: pytest.CaptureFixture[str]
) -> None:
    v1, v2, v3, v4, v5 = (server.build(number) for number in range(1, 6))
    for number, candidate in enumerate((v1, v2, v3, v4), start=1):
        assert server.deploy("bot_a", number, candidate) == 0
    for number, candidate in ((2, v2), (1, v1)):
        assert server.deploy("bot_b", number, candidate) == 0
    assert "Cleanup" not in capsys.readouterr().out
    assert server.installed() == _releases(v1, v2, v3, v4)

    server.keep_rollbacks = 1
    before = _files(server.root)
    assert server.run("deploy", "cleanup-preview", "--bot", "bot_a") == 0
    preview = capsys.readouterr().out
    assert _files(server.root) == before
    assert server.deploy("bot_a", 5, v5) == 0
    applied = capsys.readouterr().out

    assert server.installed() == _releases(v1, v2, v4, v5)
    assert server.rollback_targets("bot_a") == _digests(v4)
    assert server.rollback_targets("bot_b") == _digests(v2)
    would = next(line for line in preview.splitlines() if line.startswith("Would remove:"))
    removed, freed = would.removeprefix("Would remove: ").rsplit(", ", 1)
    assert removed.startswith("1 release(s)")
    assert f"Cleanup: removed {removed}, freed {freed}" in applied
    assert freed != "0 B"

    assert server.run("rollback", "--bot", "bot_a", "--to", v4["digest"], "--yes", number=5) == 0
    assert read_entry(server.root, "bot_a")["active"]["candidate_digest"] == v4["digest"]
    assert server.installed() == _releases(v1, v2, v4, v5)


def test_a_cleanup_that_fails_leaves_the_deploy_successful_with_a_warning(
    server: _SharedServer, capsys: pytest.CaptureFixture[str]
) -> None:
    v1, v2, v3 = (server.build(number) for number in range(1, 4))
    for number, candidate in ((1, v1), (2, v2)):
        assert server.deploy("bot_a", number, candidate) == 0
    server.keep_rollbacks = 1
    server.fail_cleanup = True

    assert server.deploy("bot_a", 3, v3, "--strict") == 0

    out = capsys.readouterr().out
    assert "Deployment complete: bot_a" in out
    assert "Cleanup warning: old runtimes were not fully removed: disk went away" in out
    assert read_entry(server.root, "bot_a")["active"]["candidate_digest"] == v3["digest"]


def test_reapplying_the_active_version_removes_nothing(
    server: _SharedServer, capsys: pytest.CaptureFixture[str]
) -> None:
    v1, v2, v3 = (server.build(number) for number in range(1, 4))
    for number, candidate in enumerate((v1, v2, v3), start=1):
        assert server.deploy("bot_a", number, candidate) == 0
    server.keep_rollbacks = 1

    assert server.deploy("bot_a", 3, v3) == 0

    assert "Cleanup" not in capsys.readouterr().out
    assert server.rollback_targets("bot_a") == _digests(v2, v1)


def test_cleanup_keeps_a_waiting_version_and_changes_nothing_when_the_registry_is_damaged(
    tmp_path: Path,
) -> None:
    root = tmp_path / "runtime"
    old, waiting = _registry_candidate(), _registry_candidate(_variant_capsule())
    for candidate in (old, waiting):
        _install(root, candidate["capsule"])
        prepare(root, "bot-a", candidate)
        activate(root, "bot-a", candidate["digest"])
    prepare(root, "bot-b", old)

    damaged = root / "registry" / "bot-c.json"
    damaged.write_text("{}")
    events = read_events(root, "bot-a")
    with pytest.raises(ValueError, match="unexpected shape"):
        clean_after_deploy(root, "bot-a", keep=1)
    assert read_events(root, "bot-a") == events
    damaged.unlink()

    clean_after_deploy(root, "bot-a", keep=1)

    assert {path.name for path in (root / "releases").iterdir()} == _releases(old, waiting)
    assert collect_garbage(root)["releases"]["removable"] == []
