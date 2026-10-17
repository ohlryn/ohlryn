"""The console state tool must not overwrite the wrong file or leak a login."""

import importlib.util
import json
import stat
from pathlib import Path

import pytest

TOOL = Path(__file__).parents[1] / "scripts" / "console_state.py"
PASSWORD = "pw-should-never-be-printed"


@pytest.fixture
def tool(monkeypatch):
    spec = importlib.util.spec_from_file_location("console_state", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.delenv(module.MANIFEST_ENV, raising=False)
    monkeypatch.setattr(module, "ssh_hostname", lambda alias: f"{alias}.example")
    return module


@pytest.fixture
def manifest(tmp_path):
    env_dir = tmp_path / "env"
    env_dir.mkdir()
    bots = []
    for name, port in (("alpha", 8010), ("beta", 8011)):
        env_file = env_dir / f"{name}.env"
        env_file.write_text(f"WEB_USERNAME=ops\nWEB_PASSWORD='{PASSWORD}'\n")
        bots.append(
            f"[bots.{name}]\n"
            f'server = "s1"\n'
            f'environment_file = "{env_file}"\n'
            f"monitor_port = {port}\n"
        )
    path = tmp_path / "deploy.toml"
    path.write_text('[servers.s1]\nhost = "s1"\n\n' + "\n".join(bots))
    return path


def test_manifest_is_required(tool, tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_info:
        tool.main(["--out", str(tmp_path / "state.json")])
    assert exit_info.value.code == 2
    assert "--manifest is required" in capsys.readouterr().err


def test_manifest_can_come_from_the_environment(tool, manifest, tmp_path, monkeypatch):
    monkeypatch.setenv(tool.MANIFEST_ENV, str(manifest))
    monkeypatch.setattr(tool, "check", lambda url, username, password: 200)
    out = tmp_path / "state.json"
    tool.main(["--out", str(out)])
    assert out.exists()


def test_unreadable_manifest_names_the_path(tool, tmp_path):
    missing = tmp_path / "missing.toml"
    with pytest.raises(SystemExit) as exit_info:
        tool.main(["--manifest", str(missing), "--out", str(tmp_path / "state.json")])
    assert str(missing) in str(exit_info.value)


def test_other_origin_without_out_never_touches_the_default_state_file(
    tool, manifest, tmp_path, monkeypatch, capsys
):
    default = tmp_path / "default.json"
    default.write_text("main console bots")
    monkeypatch.setattr(tool, "DEFAULT_OUT", default)
    monkeypatch.setattr(tool, "check", lambda url, username, password: 200)

    with pytest.raises(SystemExit) as exit_info:
        tool.main(["--manifest", str(manifest), "--origin", "http://127.0.0.1:5173"])

    assert exit_info.value.code == 2
    assert "--out is required" in capsys.readouterr().err
    assert default.read_text() == "main console bots"


def test_failed_bot_writes_nothing_and_is_named(tool, manifest, tmp_path, monkeypatch):
    statuses = {8010: 200, 8011: 401}
    monkeypatch.setattr(
        tool, "check", lambda url, username, password: statuses[int(url.rsplit(":", 1)[1])]
    )
    out = tmp_path / "state" / "state.json"

    with pytest.raises(SystemExit) as exit_info:
        tool.main(["--manifest", str(manifest), "--out", str(out)])

    assert "beta" in str(exit_info.value)
    assert "alpha" not in str(exit_info.value)
    assert not out.exists()


def test_bot_without_an_environment_file_fails_instead_of_crashing(
    tool, manifest, tmp_path, monkeypatch
):
    (tmp_path / "env" / "alpha.env").unlink()
    monkeypatch.setattr(tool, "check", lambda url, username, password: 200)

    with pytest.raises(SystemExit) as exit_info:
        tool.main(["--manifest", str(manifest), "--out", str(tmp_path / "state.json")])

    assert "alpha" in str(exit_info.value)


def test_state_is_private_complete_and_silent_about_the_password(
    tool, manifest, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(tool, "check", lambda url, username, password: 200)
    out = tmp_path / "state" / "ohlryn-console-127.json"

    tool.main(["--manifest", str(manifest), "--origin", "http://127.0.0.1:5173", "--out", str(out)])

    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert stat.S_IMODE(out.parent.stat().st_mode) == 0o700
    state = json.loads(out.read_text())
    (origin,) = state["origins"]
    assert origin["origin"] == "http://127.0.0.1:5173"
    (entry,) = origin["localStorage"]
    assert entry["name"] == "bot-connections"
    connections = json.loads(entry["value"])["state"]["connections"]
    assert [c["name"] for c in connections] == ["alpha", "beta"]
    assert [c["url"] for c in connections] == ["http://s1.example:8010", "http://s1.example:8011"]
    captured = capsys.readouterr()
    assert PASSWORD not in captured.out + captured.err
