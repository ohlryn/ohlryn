"""What ``deploy status`` answers about a deployed bot, against a server on local disk.

The script that reads the server runs for real; ``systemctl``, ``sudo`` and ``journalctl`` are
stand-ins, and the journal holds invented lines.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_deploy_reapply import _remove_cli_logging_handler_after_test  # noqa: F401
from test_deploy_running_bot import (
    _RUNNING_CANDIDATE,
    _UNIT,
    _other_engine,
    _same_code_from_another_commit,
    _Server,
)

from ohlryn.cli import main
from ohlryn.deployment import local_store

_JOURNALCTL = """\
#!{python}
import json, sys
options = dict(a.lstrip("-").split("=", 1) for a in sys.argv[1:] if "=" in a)
since = float(options.get("since", "@0")[1:])
until = float(options.get("until", "@1e12")[1:])
kind = "restart" if "MESSAGE_ID" in options else "line"
unit = options.get("UNIT") or options.get("_SYSTEMD_UNIT")
found = [
    e for e in map(json.loads, open({journal!r}))
    if since <= e["at"] <= until and (unit is None or (e["unit"], e["kind"]) == (unit, kind))
]
for e in found[-int(options.get("lines", len(found) or 1)):]:
    print(f"{{e['at']:.6f}} sample-host sample[7]: {{e['text']}}")
"""


class _StatusServer(_Server):
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path, monkeypatch)
        self.reachable = True
        self.drops_content_read = False
        self.journal = tmp_path / "journal.jsonl"
        self.journal.touch()
        self.command("sudo", '#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n')
        self.command(
            "journalctl", _JOURNALCTL.format(python=sys.executable, journal=str(self.journal))
        )
        self.log("the server's oldest entry", ago=7200, unit="other.service")

    def command(self, name: str, text: str) -> None:
        path = self.tmp_path / "commands" / name
        path.write_text(text)
        path.chmod(0o755)

    def log(self, text: str, *, ago: float, unit: str = _UNIT, kind: str = "line") -> None:
        entry = {"at": time.time() - ago, "unit": unit, "kind": kind, "text": text}
        with self.journal.open("a") as stream:
            stream.write(json.dumps(entry) + "\n")

    def error(self, *, ago: float, unit: str = _UNIT) -> None:
        self.log("[2026-01-01 00:00:00,000] [ERROR] invented failure", ago=ago, unit=unit)

    def installed_ago(self, seconds: float) -> None:
        moment = time.time() - seconds
        os.utime(self.units / _UNIT, (moment, moment))

    def runs_for(self, seconds: float, *, state: str = "active", restarts: int = 0) -> None:
        self.installed_ago(seconds + 5)
        self.service(state, started_ago=seconds, restarts=restarts)

    def __call__(self, argv, **kwargs):
        if argv[0] == "ssh" and not self.reachable:
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(255, argv, stderr="no route")
            return subprocess.CompletedProcess(argv, 255, stdout="", stderr="no route to server\n")
        reads_content = argv[0] == "ssh" and argv[2].endswith(f"/{_UNIT}")
        if reads_content and self.drops_content_read:
            return subprocess.CompletedProcess(argv, 255, stdout="", stderr="connection reset\n")
        return super().__call__(argv, **kwargs)

    def status(self, *extra: str) -> int:
        manifest = str(self.manifest.path)
        return main(["deploy", "status", "--deploy", manifest, "--bot", "bot_a", *extra])


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _StatusServer:
    return _StatusServer(tmp_path, monkeypatch)


def _status_json(
    server: _StatusServer, capsys: pytest.CaptureFixture[str], *extra: str
) -> tuple[int, dict]:
    capsys.readouterr()
    code = server.status("--json", *extra)
    return code, json.loads(capsys.readouterr().out)


def _since(ago: float) -> tuple[str, str]:
    moment = datetime.fromtimestamp(time.time() - ago, UTC)
    return "--since", moment.isoformat().replace("+00:00", "Z")


def test_a_healthy_bot_exits_zero_and_is_only_read(
    server: _StatusServer, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs()
    server.runs_for(1800)
    server.error(ago=1900)
    server.error(ago=60, unit="other.service")
    server.log("[2026-01-01 00:00:00,000] [INFO] quoted: [x] [ERROR] text", ago=60)

    for period in ((), _since(1850)):
        code, report = _status_json(server, capsys, "--candidate", _RUNNING_CANDIDATE, *period)
        assert code == 0
        assert (report["running"], report["changed"]) == (True, False)
        assert (report["automatic_restarts"], report["errors"]) == (0, 0)
        assert (report["problems"], report["unverified"]) == ([], [])
        assert report["candidate"] == report["active_candidate"] == _RUNNING_CANDIDATE
    assert server.status() == 0
    assert "No problem found" in capsys.readouterr().out
    writes = ("systemctl restart", "systemctl start", "systemctl stop", "install ", "rm ")
    assert not any(write in call for call in server.calls for write in writes)


@pytest.mark.parametrize("state", ["inactive", "failed", "activating"])
def test_a_bot_that_is_not_up_is_a_problem(
    server: _StatusServer, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    server.runs()
    server.runs_for(1800, state=state)

    code, report = _status_json(server, capsys)
    assert (code, report["running"]) == (1, False)
    assert state in report["problems"][0]


def test_a_bot_that_was_never_deployed_is_a_problem(
    server: _StatusServer, capsys: pytest.CaptureFixture[str]
) -> None:
    code, report = _status_json(server, capsys)
    assert (code, report["running"], report["candidate"]) == (1, False, None)


def test_another_candidate_is_named_by_what_differs(
    server: _StatusServer, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs(_other_engine)
    server.runs_for(1800)

    code, report = _status_json(server, capsys, "--candidate", server.candidate["digest"])
    assert (code, report["running"], report["changed"]) == (1, True, True)
    assert [change["part"] for change in report["changes"]] == ["engine"]


def test_a_candidate_apply_left_alone_as_the_same_content_is_not_a_problem(
    server: _StatusServer, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs(_same_code_from_another_commit)
    server.runs_for(1800)
    assert server.deploy("apply", "--yes") == 0

    code, report = _status_json(server, capsys, "--candidate", server.candidate["digest"])
    assert (code, report["changed"], report["changes"]) == (0, False, [])


def _drop_the_content_read(server: _StatusServer) -> None:
    server.drops_content_read = True


def _break_the_release(server: _StatusServer) -> None:
    next(server.root.glob("releases/*/capsule.json")).write_text("{")


def _lose_the_local_candidate(server: _StatusServer) -> None:
    store = server.manifest.bot("bot_a").candidate_root
    assert store is not None
    local_store.candidate_path(store, server.candidate["digest"]).unlink()


@pytest.mark.parametrize(
    ("breaks", "reason"),
    [
        (_drop_the_content_read, "connection reset"),
        (_break_the_release, "cannot read what the bot runs"),
        (_lose_the_local_candidate, "no candidate published"),
    ],
)
def test_content_that_cannot_be_compared_is_unverified_not_different(
    server: _StatusServer, capsys: pytest.CaptureFixture[str], breaks, reason: str
) -> None:
    server.runs(_same_code_from_another_commit)
    server.runs_for(1800)
    breaks(server)

    code, report = _status_json(server, capsys, "--candidate", server.candidate["digest"])
    assert (code, report["running"], report["changed"]) == (2, True, None)
    assert (report["changes"], report["problems"]) == ([], [])
    assert reason in report["unverified"][0]


def test_a_known_difference_stands_when_the_rest_cannot_be_compared(
    server: _StatusServer, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs(_same_code_from_another_commit)
    server.runs_for(1800)
    server.service("active", boot="disabled", started_ago=1800)
    _break_the_release(server)

    code, report = _status_json(server, capsys, "--candidate", server.candidate["digest"])
    assert (code, report["changed"]) == (1, True)
    assert [change["part"] for change in report["changes"]] == ["settings"]
    assert "cannot read what the bot runs" in report["unverified"][0]


@pytest.mark.parametrize(
    ("edit", "changed", "problems"),
    [(_same_code_from_another_commit, False, 1), (_other_engine, True, 2)],
)
def test_a_stopped_bot_is_called_another_candidate_only_by_its_content(
    server: _StatusServer, capsys: pytest.CaptureFixture[str], edit, changed: bool, problems: int
) -> None:
    server.runs(edit)
    server.runs_for(1800, state="inactive")

    code, report = _status_json(server, capsys, "--candidate", server.candidate["digest"])
    assert (code, report["running"], report["changed"]) == (1, False, changed)
    assert len(report["problems"]) == problems
    assert "not running (inactive)" in report["problems"][0]


def test_an_unreadable_registry_does_not_make_the_asked_candidate_different(
    server: _StatusServer, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs(_same_code_from_another_commit)
    server.runs_for(1800)
    (server.root / "registry" / "bot_a.json").write_text("{")

    code, report = _status_json(server, capsys, "--candidate", server.candidate["digest"])
    assert (code, report["changed"], report["problems"]) == (2, False, [])


def test_a_process_older_than_its_unit_leaves_the_candidate_unverified(
    server: _StatusServer, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs()
    server.service("active", started_ago=1800)

    code, report = _status_json(server, capsys)
    assert (code, report["changed"], report["problems"]) == (2, None, [])
    assert "installed unit" in report["unverified"][0]


def test_automatic_restarts_count_only_inside_the_period(
    server: _StatusServer, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs()
    server.runs_for(600, restarts=2)
    server.log("Scheduled restart job", ago=1200, kind="restart")
    server.log("Scheduled restart job", ago=610, kind="restart")

    counts = {}
    for name, period in {"all": (), "both": _since(1500), "one": _since(900)}.items():
        code, report = _status_json(server, capsys, *period)
        assert code == 1
        counts[name] = report["automatic_restarts"]
    assert counts == {"all": 2, "both": 2, "one": 1}
    code, report = _status_json(server, capsys, *_since(300))
    assert (code, report["automatic_restarts"]) == (0, 0)


def test_a_restart_followed_by_a_start_by_hand_is_still_found(
    server: _StatusServer, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs()
    server.runs_for(600, restarts=0)
    server.log("Scheduled restart job", ago=1200, kind="restart")

    code, report = _status_json(server, capsys, *_since(1500))
    assert (code, report["automatic_restarts"]) == (1, 1)


def test_a_server_reboot_counts_as_an_automatic_restart(
    server: _StatusServer, capsys: pytest.CaptureFixture[str]
) -> None:
    server.booted = time.time() - 600
    server.runs()
    server.runs_for(60)

    code, report = _status_json(server, capsys, *_since(300))
    assert (code, report["automatic_restarts"]) == (0, 0)
    code, report = _status_json(server, capsys, *_since(3600))
    assert (code, report["automatic_restarts"]) == (1, 1)


def test_error_lines_count_only_inside_the_period_and_are_not_quoted(
    server: _StatusServer, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs()
    server.runs_for(1800)
    server.error(ago=1200)
    server.error(ago=300)

    code, report = _status_json(server, capsys)
    assert (code, report["errors"]) == (1, 2)
    code, report = _status_json(server, capsys, *_since(600))
    assert (code, report["errors"]) == (1, 1)
    assert "invented failure" not in json.dumps(report)


def test_an_unreachable_server_is_unverified_not_healthy(
    server: _StatusServer, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs()
    server.reachable = False

    code, report = _status_json(server, capsys)
    assert code == 2
    known = ("running", "changed", "automatic_restarts", "errors")
    assert [report[key] for key in known] == [None] * 4
    assert report["problems"] == [] and "no route to server" in report["unverified"][0]
    assert server.status() == 2
    printed = capsys.readouterr().out
    assert "Not verified:" in printed and "No problem found" not in printed


def test_a_journal_that_cannot_be_read_is_unverified(
    server: _StatusServer, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs()
    server.runs_for(1800)
    server.command("sudo", "#!/bin/sh\necho 'a password is required' >&2\nexit 1\n")

    code, report = _status_json(server, capsys, *_since(900))
    assert (code, report["running"], report["changed"]) == (2, True, False)
    assert (report["automatic_restarts"], report["errors"]) == (None, None)
    assert "password is required" in report["unverified"][0]


def test_a_journal_that_starts_too_late_hides_no_error_and_claims_no_silence(
    server: _StatusServer, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs()
    server.runs_for(1800)
    server.journal.write_text("")

    code, report = _status_json(server, capsys)
    assert (code, report["errors"]) == (2, None)
    server.error(ago=60)
    code, report = _status_json(server, capsys)
    assert (code, report["errors"]) == (1, 1)


def test_an_unreadable_registry_is_unverified(
    server: _StatusServer, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs()
    server.runs_for(1800)
    (server.root / "registry" / "bot_a.json").write_text("{")

    code, report = _status_json(server, capsys)
    assert (code, report["active_candidate"], report["changed"]) == (2, None, None)
    assert "registry" in report["unverified"][0]


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (("--since", "2026-01-01T00:00:00"), "UTC timestamp"),
        (("--since", "2999-01-01T00:00:00Z"), "in the future"),
        (("--candidate", "abc"), "full candidate digest"),
        (("--yes",), "only valid with apply"),
    ],
)
def test_a_question_that_cannot_be_answered_is_refused_before_the_server_is_read(
    server: _StatusServer, capsys: pytest.CaptureFixture[str], extra: tuple[str, ...], message: str
) -> None:
    assert server.status(*extra) == 2
    assert message in capsys.readouterr().err
    assert server.calls == []


def test_since_belongs_to_status(server: _StatusServer, capsys: pytest.CaptureFixture[str]) -> None:
    assert server.deploy("plan", *_since(60)) == 2
    assert "--since is only valid with status" in capsys.readouterr().err
