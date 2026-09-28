"""``ohlryn reference install-timer``/``uninstall-timer``: the --yes gate and
manifest/server resolution, at the CLI boundary.

``managed_root``/``reference_root`` are both derived from the server's own
``root`` -- these tests state (or omit, to exercise the default) ``root``
rather than passing paths on the command line.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from _bot_configs import write_manifest, write_split_bot

from ohlryn.cli import main

_REAL_RUN = subprocess.run


def _ssh_config_passes(fake):
    """Let the manifest's local ``ssh -G`` login lookup through; it connects nowhere."""

    def run(argv, *args, **kwargs):
        if tuple(argv[:2]) == ("ssh", "-G"):
            return _REAL_RUN(argv, *args, **kwargs)
        return fake(argv, *args, **kwargs)

    return run


_SERVERS = {"server1": {"host": "ops@10.0.1.20", "root": "/srv/ohlryn"}}


def _manifest(tmp_path: Path, *, servers: dict | None = None) -> Path:
    strategy, live = write_split_bot(tmp_path / "docs")
    return write_manifest(
        tmp_path,
        bots={"bot-a": {"config": "docs/strategy.jsonc", "live": "docs/live.jsonc"}},
        servers=_SERVERS if servers is None else servers,
    )


def test_install_timer_prints_the_plan_and_does_nothing_without_yes(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest_path = _manifest(tmp_path)

    def fail_if_called(*args: object, **kwargs: object) -> None:
        raise AssertionError("no command should run without --yes")

    monkeypatch.setattr(subprocess, "run", _ssh_config_passes(fail_if_called))

    exit_code = main(
        ["reference", "install-timer", "--deploy", str(manifest_path), "--server", "server1"]
    )

    assert exit_code == 0
    assert "pass --yes" in capsys.readouterr().out


def test_install_timer_runs_every_step_when_yes_is_given(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest_path = _manifest(tmp_path)
    calls: list[tuple[str, ...]] = []

    def fake_run(argv, input=None, text=None, check=None):  # noqa: A002 - matches subprocess.run
        calls.append(tuple(argv))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", _ssh_config_passes(fake_run))

    exit_code = main(
        [
            "reference",
            "install-timer",
            "--deploy",
            str(manifest_path),
            "--server",
            "server1",
            "--yes",
        ]
    )

    assert exit_code == 0
    assert len(calls) == 8
    assert "done" in capsys.readouterr().out


def test_install_timer_refuses_an_unknown_server(tmp_path: Path, capsys) -> None:
    manifest_path = _manifest(tmp_path)

    exit_code = main(
        [
            "reference",
            "install-timer",
            "--deploy",
            str(manifest_path),
            "--server",
            "not-a-server",
        ]
    )

    assert exit_code == 2
    assert "server1" in capsys.readouterr().err


def test_install_timer_uses_the_default_root_when_a_server_states_none(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No ``root`` at all is not an error -- ``DEFAULT_ROOT`` applies, the
    same way an unstated ``managed_root``/``reference_root`` used to be
    refused but an unstated ``root`` is not: the whole point of this field
    is that most servers never need to state it."""

    manifest_path = _manifest(tmp_path, servers={"server1": {"host": "ops@10.0.1.20"}})
    staged_text: list[str] = []

    def fake_run(argv, input=None, text=None, check=None):  # noqa: A002 - matches subprocess.run
        if input is not None:
            staged_text.append(input)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", _ssh_config_passes(fake_run))

    exit_code = main(
        [
            "reference",
            "install-timer",
            "--deploy",
            str(manifest_path),
            "--server",
            "server1",
            "--yes",
        ]
    )

    assert exit_code == 0
    joined = "\n".join(staged_text)
    assert "--root /var/lib/ohlryn" in joined
    # Not the derived paths -- refresh-host derives them itself from --root,
    # so the rendered command must never name them directly (the exact
    # regression that made every scheduled run fail argparse).
    assert "--managed-root" not in joined
    assert "--reference-root" not in joined


def test_uninstall_timer_prints_the_plan_and_does_nothing_without_yes(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest_path = _manifest(tmp_path)
    monkeypatch.setattr(
        subprocess,
        "run",
        _ssh_config_passes(lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not run"))),
    )

    exit_code = main(
        ["reference", "uninstall-timer", "--deploy", str(manifest_path), "--server", "server1"]
    )

    assert exit_code == 0
    assert "pass --yes" in capsys.readouterr().out
