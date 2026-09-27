from __future__ import annotations

from pathlib import Path

import pytest

from ohlryn.application.root import OHLRYN_ROOT_ENV, resolve_ohlryn_root
from ohlryn.cli import main


def test_local_root_defaults_under_the_home_data_directory(tmp_path: Path) -> None:
    home = tmp_path / "home"

    root = resolve_ohlryn_root("local", environment={}, home=home)

    assert root.path == home / ".local" / "share" / "ohlryn"
    assert root.data == root.path / "data"
    assert root.candidates == root.path / "candidates"
    assert root.deploy_records == root.path / "deploy-records"


def test_server_root_defaults_to_var_lib() -> None:
    root = resolve_ohlryn_root("server", environment={})

    assert root.path == Path("/var/lib/ohlryn")
    assert root.data == Path("/var/lib/ohlryn/data")
    assert root.runtime == Path("/var/lib/ohlryn/runtime")
    assert root.reference == Path("/var/lib/ohlryn/reference")


def test_ohlryn_root_environment_overrides_both_environments(tmp_path: Path) -> None:
    stated = tmp_path / "shared"

    local = resolve_ohlryn_root("local", environment={OHLRYN_ROOT_ENV: str(stated)})
    server = resolve_ohlryn_root("server", environment={OHLRYN_ROOT_ENV: str(stated)})

    assert local.path == stated
    assert server.path == stated


@pytest.mark.parametrize("stated", ["relative/root", "/"])
def test_a_machine_root_must_be_an_absolute_directory_below_the_filesystem_root(
    stated: str,
) -> None:
    with pytest.raises(ValueError, match="absolute path|filesystem root"):
        resolve_ohlryn_root("local", environment={OHLRYN_ROOT_ENV: stated})


def test_an_invalid_root_is_a_cli_error_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(OHLRYN_ROOT_ENV, "relative/root")

    assert (
        main(
            [
                "download",
                "--pair",
                "BTC/USDT",
                "--timeframe",
                "1d",
                "--start",
                "2026-01-01",
            ]
        )
        == 2
    )

    assert "download error: OHLRYN_ROOT must be an absolute path" in capsys.readouterr().err


def test_refresh_host_derives_every_server_directory_from_ohlryn_root(
    tmp_path: Path, monkeypatch
) -> None:
    import ohlryn.application.reference.host_service as host_service

    stated = tmp_path / "server-root"
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(stated))
    captured: dict[str, Path] = {}

    def refresh(managed_root, reference_root, data_root, *, lock_path):
        captured.update(
            managed=managed_root,
            reference=reference_root,
            data=data_root,
            lock=lock_path,
        )
        return {}

    monkeypatch.setattr(host_service, "run_host_reference_refresh", refresh)

    assert main(["reference", "refresh-host"]) == 0
    assert captured == {
        "managed": stated / "runtime",
        "reference": stated / "reference",
        "data": stated / "data",
        "lock": stated / "runtime" / "reference.lock",
    }
