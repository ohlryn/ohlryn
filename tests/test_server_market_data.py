"""A server is left holding what a candidate reads, over a stand-in ssh that runs locally."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import pandas as pd
import pytest
from _bot_configs import bot

from ohlryn.application.live.deploy import ServerSettings
from ohlryn.application.live.server_market_data import (
    CandidateMarketData,
    prepare_server_market_data,
)

_AS_OF = datetime(2024, 1, 3, 0, 5, tzinfo=UTC)
_PAIRS = ("AAA/USDT:USDT", "BBB/USDT:USDT")
_AAA, _BBB = (f"binance/futures/{name}_USDT_USDT-1h-futures.feather" for name in ("AAA", "BBB"))
_VENDOR = "macro/sample.parquet"


def _candles(start: str, end: str) -> pd.DataFrame:
    dates = pd.date_range(start, end, freq="1h", tz="UTC", inclusive="left").as_unit("ns")
    prices = dict.fromkeys(("open", "high", "low", "close", "volume"), 1.0)
    return pd.DataFrame({"date": dates, **prices})


def _store(root: Path, name: str, frame: pd.DataFrame) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_feather(path)


def _executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


class Lab:
    def __init__(self, root: Path, *, start: str | None = "2024-01-01", selector: bool = False):
        self.root = root
        self.local, self.exchange = root / "local", root / "exchange"
        self.calls = root / "ssh-calls"
        self.server = ServerSettings(
            name="prod",
            host="ops@example",
            release_root=None,
            service_user="ohlryn",
            executable="ohlryn",
            managed_root=PurePosixPath((root / "srv" / "runtime").as_posix()),
            reference_root=PurePosixPath((root / "srv" / "reference").as_posix()),
        )
        self.data = Path(self.server.data_root)
        self.data.mkdir(parents=True)
        document = bot(data={"exchange": "binance", **({"start": start} if start else {})})
        document["strategies"][0]["instruments"] = list(_PAIRS)
        if selector:
            document["strategies"][0]["live"] = {
                "instrument_universe": {
                    "source": "exchange",
                    "quote": "USDT",
                    "contract": "perpetual",
                    "status": "trading",
                    "refresh_interval_seconds": 3600,
                }
            }
        self.config = root / "bot.json"
        self.config.write_text(json.dumps(document))
        for name in (_AAA, _BBB):
            _store(self.local, name, _candles("2024-01-01", "2024-01-03"))
            _store(self.exchange, name, _candles("2024-01-01", "2024-01-03"))
        vendor = self.local / _VENDOR
        vendor.parent.mkdir()
        vendor.write_bytes(b"vendor")
        _executable(
            root / "bin" / "ssh",
            f'#!/bin/sh\necho "$2" | tr "\\n" " " | tail -c 12 >> {self.calls}\n'
            f'echo >> {self.calls}\nexec sh -c "$2"\n',
        )
        bare = Path(sys.base_prefix) / "bin" / "python3"
        _executable(root / "bin" / "python3", f'#!/bin/sh\nexec {bare} "$@"\n')

    def deploy_a_release(self, *, download: str = "") -> None:
        runtime = Path(self.server.managed_root)
        release = runtime / "releases" / "r1"
        _executable(release / "bin" / "python", f'#!/bin/sh\nexec {sys.executable} "$@"\n')
        copy = f"cp -R {self.exchange}/. {self.data}/"
        _executable(release / "bin" / "ohlryn", f"#!/bin/sh\n{download or copy}\n")
        for folder, name, content in (
            ("registry", "another-bot", {"active": {"candidate_digest": "c1"}}),
            ("candidates", "c1", {"capsule": {"digest": "r1"}}),
        ):
            (runtime / folder).mkdir(exist_ok=True)
            (runtime / folder / f"{name}.json").write_text(json.dumps(content))

    def hold(self, *names: str) -> None:
        for name in names:
            (self.data / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.local / name, self.data / name)

    def prepare(self) -> dict:
        files = {
            path.relative_to(self.local).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in self.local.rglob("*")
            if path.is_file()
        }
        data = CandidateMarketData(
            config=self.config,
            frozen=self.local,
            files=files,
            seedable=[_VENDOR],
            membership={},
            as_of=_AS_OF,
        )
        return prepare_server_market_data(self.server, "bot_a", data)

    def connections(self) -> int:
        return len(self.calls.read_text().splitlines())

    def held(self, name: str) -> pd.DataFrame:
        return pd.read_feather(self.data / name)


@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Lab:
    built = Lab(tmp_path)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    return built


def test_a_server_that_holds_everything_is_asked_once_and_left_alone(lab: Lab) -> None:
    lab.deploy_a_release(download="exit 9")
    lab.hold(_AAA, _BBB, _VENDOR)

    evidence = lab.prepare()

    assert evidence["files"] == {_AAA: "complete", _BBB: "complete", _VENDOR: "present"}
    assert evidence["downloaded"] == evidence["sent"] == []
    assert lab.connections() == 1


def test_an_absent_instrument_is_downloaded_by_the_server(lab: Lab) -> None:
    lab.deploy_a_release()
    lab.hold(_AAA, _VENDOR)

    evidence = lab.prepare()

    assert evidence["files"][_BBB] == "complete"
    assert (evidence["downloaded"], evidence["sent"]) == ([_BBB], [])
    assert lab.connections() == 3


@pytest.mark.parametrize(
    "held",
    [
        pd.concat([_candles("2024-01-01", "2024-01-02")]),
        pd.concat([_candles("2024-01-02", "2024-01-03")]),
        pd.concat([_candles("2024-01-01", "2024-01-02"), _candles("2024-01-02T03", "2024-01-03")]),
    ],
    ids=["ends early", "starts late", "has a hole"],
)
def test_a_file_that_misses_part_of_the_window_is_not_taken_as_held(
    lab: Lab, held: pd.DataFrame
) -> None:
    lab.deploy_a_release()
    lab.hold(_AAA, _VENDOR)
    _store(lab.data, _BBB, held.reset_index(drop=True))

    evidence = lab.prepare()

    assert evidence["downloaded"] == [_BBB]
    assert len(lab.held(_BBB)) == 48


def test_only_the_window_the_configuration_reads_is_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = Lab(tmp_path, start="2024-01-02")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    lab.deploy_a_release(download="exit 9")
    lab.hold(_VENDOR)
    for name in (_AAA, _BBB):
        _store(lab.data, name, _candles("2024-01-02", "2024-01-03"))

    assert lab.prepare()["files"][_AAA] == "complete"


def test_an_input_the_server_cannot_download_is_sent_and_a_held_one_is_kept(lab: Lab) -> None:
    lab.deploy_a_release(download="exit 9")
    lab.hold(_AAA, _BBB)

    evidence = lab.prepare()

    assert evidence["sent"] == [_VENDOR]
    assert (lab.data / _VENDOR).read_bytes() == b"vendor"

    (lab.data / _VENDOR).write_bytes(b"refreshed by the bot")
    assert lab.prepare()["sent"] == []
    assert (lab.data / _VENDOR).read_bytes() == b"refreshed by the bot"


def test_a_new_server_gets_the_local_files_and_no_runtime(lab: Lab) -> None:
    evidence = lab.prepare()

    assert evidence["sent"] == [_AAA, _BBB, _VENDOR]
    assert evidence["files"][_AAA] == "backtest-window"
    assert sorted(path.name for path in lab.data.parent.iterdir()) == ["data"]
    assert not list(lab.data.glob(".incoming-*"))


def test_a_new_server_filled_by_an_earlier_build_is_extended_without_losing_rows(lab: Lab) -> None:
    lab.hold(_AAA, _VENDOR)
    _store(lab.data, _BBB, _candles("2023-12-31", "2024-01-02"))

    evidence = lab.prepare()

    assert evidence["sent"] == [_BBB]
    assert len(lab.held(_BBB)) == 72


def test_a_release_that_cannot_download_falls_back_to_the_local_files(lab: Lab) -> None:
    lab.deploy_a_release(download="echo unknown setting >&2; exit 2")
    lab.hold(_AAA, _VENDOR)

    assert lab.prepare()["sent"] == [_BBB]


def test_an_instrument_only_a_universe_names_may_stay_missing_after_a_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = Lab(tmp_path, selector=True)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    lab.deploy_a_release(download="exit 0")
    lab.hold(_AAA, _VENDOR)

    evidence = lab.prepare()

    assert evidence["files"][_BBB] == "excluded"
    assert evidence["downloaded"] == []


def test_a_fixed_instrument_still_missing_after_a_download_fails_the_build(lab: Lab) -> None:
    lab.deploy_a_release(download="exit 0")
    lab.hold(_AAA, _VENDOR)

    with pytest.raises(ValueError, match="BBB_USDT_USDT.*absent"):
        lab.prepare()
