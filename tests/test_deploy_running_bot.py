"""What plan and apply do about a bot that already runs, against a server on local disk.

The script that reads the server runs for real; only ``systemctl`` is a stand-in.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path, PurePosixPath

import pytest
from _bot_configs import BOT
from _deployment_fixtures import wheel
from test_candidate_deploy import _candidate, _manifest
from test_deploy_reapply import _remove_cli_logging_handler_after_test  # noqa: F401

from ohlryn.application.live.rollout import build_deploy_plan
from ohlryn.cli import main
from ohlryn.deployment import digest, local_store, seal
from ohlryn.deployment.integrity import dependency_graph

_UNIT = "ohlryn-bot-a.service"
_RUNNING_CANDIDATE = "c" * 64
_WITH_SERVER_CLOCK = """\
import sys, time
booted, source = float(sys.argv.pop(1)), sys.argv.pop(1)
time.clock_gettime = lambda _clock: time.time() - booted
exec(compile(source, "running.py", "exec"), {"__name__": "__main__"})
"""


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class _Server:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.root = (tmp_path / "server" / "runtime").resolve()
        self.units = tmp_path / "units"
        self.units.mkdir()
        self.python = sys.executable
        self.booted = time.time() - 86400
        self.calls: list[str] = []
        store, self.candidate = _candidate(tmp_path)
        self.capsule_directory = local_store.capsule_directory(
            store, self.candidate["capsule"]["digest"]
        )
        manifest = _manifest(tmp_path, store)
        prod = replace(manifest.servers["prod"], managed_root=PurePosixPath(self.root))
        self.manifest = replace(manifest, servers={"prod": prod})
        self._run = subprocess.run
        commands = tmp_path / "commands"
        commands.mkdir()
        self.shown = tmp_path / "systemctl.txt"
        (commands / "systemctl").write_text(f"#!/bin/sh\ncat {shlex.quote(str(self.shown))}\n")
        (commands / "systemctl").chmod(0o755)
        monkeypatch.setenv("PATH", f"{commands}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setattr(subprocess, "run", self)
        monkeypatch.setattr("ohlryn.application.live.running_bot.UNIT_DIRECTORY", self.units)
        monkeypatch.setattr(
            "ohlryn.application.live.deploy.load_deploy_manifest", lambda _path: self.manifest
        )
        monkeypatch.setattr("ohlryn.application.live.deploy.check_deployments", lambda _: [])
        self.service("inactive", boot="")

    def service(
        self, state: str, *, boot: str = "enabled", started_ago: float = 0.0, restarts: int = 0
    ) -> None:
        started = int((time.time() - self.booted - started_ago) * 1_000_000)
        self.shown.write_text(
            f"ActiveState={state}\nUnitFileState={boot}\nNeedDaemonReload=no\n"
            f"ExecMainStartTimestampMonotonic={started}\nNRestarts={restarts}\n"
        )

    def runs(self, edit: Callable[[Path, dict], None] = lambda _payload, _capsule: None) -> None:
        """Install and start the candidate's content as ``edit`` changed it."""

        staged = self.tmp_path / "staged"
        shutil.copytree(self.capsule_directory, staged)
        capsule = json.loads((staged / "capsule.json").read_bytes())
        del capsule["digest"]
        edit(staged / "payload", capsule)
        capsule = seal(capsule)
        (staged / "capsule.json").write_text(json.dumps(capsule))
        release = self.root / "releases" / capsule["digest"]
        release.parent.mkdir(parents=True)
        staged.rename(release)
        bot = self.manifest.bot("bot_a")
        plan = build_deploy_plan(
            self.manifest,
            "bot_a",
            environment_files=(bot.environment_file,),
            candidate_digest=self.candidate["digest"],
        )
        unit = plan.unit_text.replace(plan.bundle.digest, capsule["digest"])
        (self.units / _UNIT).write_text(
            unit.replace(self.candidate["digest"], _RUNNING_CANDIDATE), encoding="utf-8"
        )
        registry = self.root / "registry" / "bot_a.json"
        registry.parent.mkdir()
        registry.write_text(json.dumps({"active": {"candidate_digest": _RUNNING_CANDIDATE}}))
        self.service("active")

    def __call__(self, argv, **kwargs):
        if argv[0] == "scp" or "ssh" in argv[1:]:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[0] != "ssh":
            return self._run(argv, **kwargs)
        self.calls.append(argv[2])
        if argv[2].startswith("test -e ") and "/registry/" in argv[2]:
            return self._run(("sh", "-c", argv[2]), **kwargs)
        words = shlex.split(argv[2])
        if words[0] == "python3" and str(self.units / _UNIT) in words:
            isolated, command, source, *arguments = words[1:]
            clocked = (_WITH_SERVER_CLOCK, str(self.booted), source)
            return self._run((self.python, isolated, command, *clocked, *arguments), **kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    @property
    def restarted(self) -> bool:
        return any(f"systemctl restart {_UNIT}" in call for call in self.calls)

    def deploy(self, action: str, *extra: str) -> int:
        return main(
            [
                *("deploy", action, "--deploy", str(self.manifest.path), "--bot", "bot_a"),
                *("--candidate", self.candidate["digest"]),
                *("--receipt-dir", str(self.tmp_path / "receipts")),
                *extra,
            ]
        )


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Server:
    return _Server(tmp_path, monkeypatch)


def _plan_json(server: _Server, capsys: pytest.CaptureFixture[str], *extra: str) -> dict:
    capsys.readouterr()
    assert server.deploy("plan", "--json", *extra) == 0
    return json.loads(capsys.readouterr().out)


def _same_code_from_another_commit(payload: Path, capsule: dict) -> None:
    (payload / capsule["engine"]["wheel"]["path"]).unlink()
    rebuilt = wheel(payload / "engine", version="0.0.1a1")
    capsule["engine"] = {
        "git_ref": "b" * 40,
        "wheel": {"path": f"engine/{rebuilt.name}", "sha256": _sha(rebuilt)},
    }
    for name, entry in (("uv.lock", capsule["dependencies"]["lock"]), ("pyproject.toml", None)):
        with (payload / name).open("a") as stream:
            stream.write("# pinned to another engine commit\n")
        if entry is None:
            capsule["documents"][name] = _sha(payload / name)
        else:
            entry["sha256"] = _sha(payload / name)


def _other_engine(payload: Path, capsule: dict) -> None:
    (payload / capsule["engine"]["wheel"]["path"]).unlink()
    changed = wheel(payload / "engine", "other")
    capsule["engine"]["wheel"]["sha256"] = _sha(changed)


def _other_strategies(payload: Path, capsule: dict) -> None:
    source = capsule["source"]["wheel"]
    (payload / source["path"]).unlink()
    source["sha256"] = _sha(
        wheel(payload / "strategy", "changed", name="sample_strategy", version="1")
    )


def _other_packages(_payload: Path, capsule: dict) -> None:
    dependencies = capsule["dependencies"]
    dependencies["packages"].append(
        {"name": "sample-package", "version": "==1.0", "source": "https://pypi.org/simple"}
    )
    dependencies["dependency_digest"] = digest(dependency_graph(dependencies))


def _with_document(change: Callable[[dict], None]) -> Callable[[Path, dict], None]:
    def edit(payload: Path, capsule: dict) -> None:
        document = copy.deepcopy(BOT) | json.loads((payload / "bot.json").read_bytes())
        change(document)
        (payload / "bot.json").write_text(json.dumps(document))
        capsule["documents"]["bot.json"] = _sha(payload / "bot.json")

    return edit


def _add_strategy(document: dict) -> None:
    document["strategies"].append(document["strategies"][0] | {"id": "retired-sample"})


def test_apply_leaves_a_bot_alone_when_only_the_commit_and_digest_differ(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs(_same_code_from_another_commit)

    report = _plan_json(server, capsys)
    assert report["running"] is True
    assert (report["changed"], report["changes"], report["refusals"]) == (False, [], [])

    assert server.deploy("apply", "--yes") == 0
    assert "already runs this content" in capsys.readouterr().out
    assert not server.restarted
    assert not (server.tmp_path / "receipts").exists()

    assert server.deploy("apply", "--yes", "--restart") == 0
    assert server.restarted


@pytest.mark.parametrize(
    ("part", "edit"),
    [
        ("engine", _other_engine),
        ("strategies", _other_strategies),
        ("packages", _other_packages),
        ("settings", _with_document(lambda document: document["account"].update(initial_cash=5))),
    ],
)
def test_apply_restarts_when_one_part_differs_and_plan_names_it(
    server: _Server, capsys: pytest.CaptureFixture[str], part: str, edit
) -> None:
    server.runs(edit)

    report = _plan_json(server, capsys)
    assert report["changed"] is True
    assert [change["part"] for change in report["changes"]] == [part]
    assert report["refusals"] == []
    assert server.deploy("apply", "--yes") == 0
    assert server.restarted


def test_a_changed_environment_value_is_applied_without_showing_it(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs()
    bot = server.manifest.bot("bot_a")
    assert bot.environment_file is not None
    before = _sha(bot.environment_file)
    bot.environment_file.write_text("BINANCE_API_KEY=rotated-sample\n", encoding="utf-8")
    after = _sha(bot.environment_file)
    installed = Path(str(bot.env_files[0]).replace(before, after))
    server.manifest = replace(server.manifest, bots={"bot_a": replace(bot, env_files=(installed,))})

    report = _plan_json(server, capsys)
    assert [change["part"] for change in report["changes"]] == ["settings"]
    assert server.deploy("plan") == 0
    assert server.deploy("apply", "--yes") == 0
    assert server.restarted
    printed = "".join(capsys.readouterr()) + json.dumps(report)
    assert not any(secret in printed for secret in ("rotated-sample", before[:12], after[:12]))


@pytest.mark.parametrize("state", ["inactive", "failed"])
def test_a_stopped_bot_starts_only_when_asked(
    server: _Server, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    server.runs()
    server.service(state)

    report = _plan_json(server, capsys)
    assert report["running"] is False
    assert "--start" in report["refusals"][0]
    assert server.deploy("apply", "--yes", "--restart") == 2
    assert "--start" in capsys.readouterr().err
    assert not server.restarted
    assert not (server.tmp_path / "receipts").exists()

    assert server.deploy("apply", "--yes", "--start") == 0
    assert server.restarted


def test_a_first_deployment_needs_no_extra_flag(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    report = _plan_json(server, capsys)
    assert (report["running"], report["changed"], report["refusals"]) == (False, True, [])
    assert server.deploy("apply", "--yes") == 0
    assert server.restarted


def test_dropping_a_running_strategy_is_refused_unless_stated(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs(_with_document(_add_strategy))

    assert server.deploy("apply", "--yes") == 2
    refusal = capsys.readouterr().err
    assert "retired-sample" in refusal and "--remove-strategies" in refusal
    assert not server.restarted
    assert server.deploy("apply", "--yes", "--remove-strategies") == 0
    assert server.restarted


def test_a_release_that_cannot_be_read_is_never_called_the_same(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs()
    next(server.root.glob("releases/*/capsule.json")).unlink()

    report = _plan_json(server, capsys)
    assert report["changed"] is True
    assert "cannot read what the bot runs" in report["refusals"][0]
    assert server.deploy("apply", "--yes") == 2
    assert not server.restarted


def test_a_server_that_cannot_run_the_reader_is_refused(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs()
    server.python = "/usr/bin/false"

    report = _plan_json(server, capsys)
    assert report["running"] is None and report["changed"] is True and report["refusals"]
    assert server.deploy("apply", "--yes", "--start", "--remove-strategies", "--restart") == 2
    assert "cannot read whether the bot runs" in capsys.readouterr().err
    assert not server.restarted


def test_a_process_older_than_its_installed_unit_is_restarted(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs()
    server.service("active", started_ago=3600)

    report = _plan_json(server, capsys)
    assert [change["part"] for change in report["changes"]] == ["service"]
    assert server.deploy("apply", "--yes") == 0
    assert server.restarted


def test_a_bot_stopped_during_review_is_not_started(
    server: _Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs(_other_engine)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    def stop_then_confirm(_prompt: str) -> str:
        server.service("inactive")
        return "y"

    monkeypatch.setattr("builtins.input", stop_then_confirm)
    assert server.deploy("apply") == 2
    assert "changed during review" in capsys.readouterr().err
    assert not server.restarted


@pytest.mark.parametrize("action", ["apply", "history"])
def test_json_is_only_for_a_plan_of_one_candidate(
    server: _Server, capsys: pytest.CaptureFixture[str], action: str
) -> None:
    assert server.deploy(action, "--json") == 2
    assert "--json is only valid with plan --candidate or status" in capsys.readouterr().err
