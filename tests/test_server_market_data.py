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

from ohlryn.acquisition.series import write_series
from ohlryn.application.live.deploy import ServerSettings
from ohlryn.application.live.server_market_data import (
    CandidateMarketData,
    prepare_server_market_data,
)

_AS_OF = datetime(2024, 1, 3, 0, 5, tzinfo=UTC)
_PAIRS = ("AAA/USDT:USDT", "BBB/USDT:USDT")
_AAA, _BBB = (f"binance/futures/{name}_USDT_USDT-1h-futures.feather" for name in ("AAA", "BBB"))
_VENDOR = "macro/sample.parquet"
_BBB_FUNDING = "binance/futures/BBB_USDT_USDT-8h-funding_rate.feather"
_FUNDING = {"kind": "funding_rate", "timeframe": "8h"}


def _candles(start: str, end: str, *, price: float = 1.0) -> pd.DataFrame:
    dates = pd.date_range(start, end, freq="1h", tz="UTC", inclusive="left").as_unit("ns")
    prices = dict.fromkeys(("open", "high", "low", "close", "volume"), price)
    return pd.DataFrame({"date": dates, **prices})


def _funding(*dates: str) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.DatetimeIndex(dates, tz="UTC").as_unit("ns"),
            "funding_rate": [0.0001] * len(dates),
        }
    )


def _store_funding(root: Path, name: str, frame: pd.DataFrame) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    write_series(frame, path, **_FUNDING)


def _store(root: Path, name: str, frame: pd.DataFrame) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_feather(path)


def _executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


class Lab:
    def __init__(
        self,
        root: Path,
        *,
        start: str | None = "2024-01-01",
        selector: bool = False,
        timeframe: str = "1h",
        history_bars: int | None = None,
        funding: bool = False,
    ):
        self.root = root
        self.local, self.exchange = root / "local", root / "exchange"
        self.calls = root / "ssh-calls"
        self.download_log = root / "downloads"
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
        document["strategies"][0]["timeframe"] = timeframe
        if history_bars is not None:
            document["strategies"][0]["required_history_bars"] = history_bars
        if funding:
            document["cost_model"] = {"commission": 0.0, "slippage": 0.0, "funding": True}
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
        _executable(
            release / "bin" / "ohlryn",
            f"#!/bin/sh\necho x >> {self.download_log}\n{download or copy}\n",
        )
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

    def downloads(self) -> int:
        return len(self.download_log.read_text().split()) if self.download_log.exists() else 0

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


@pytest.fixture
def make_lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    return lambda **options: Lab(tmp_path, **options)


@pytest.mark.parametrize("selector", [False, True], ids=["fixed", "universe"])
def test_the_candle_the_listing_falls_in_is_sent_and_nothing_is_downloaded_again(
    make_lab, selector: bool
) -> None:
    lab = make_lab(start=None, selector=selector)
    lab.deploy_a_release()
    lab.hold(_AAA, _VENDOR)
    _store(lab.exchange, _BBB, _candles("2024-01-01T01", "2024-01-03", price=2.0))

    evidence = lab.prepare()

    assert evidence["files"][_BBB] == "backtest-window"
    assert evidence["sent"] == [_BBB]
    assert lab.held(_BBB)["close"].tolist() == [1.0, *[2.0] * 47]
    assert lab.downloads() == 1

    again = lab.prepare()

    assert again["files"] == evidence["files"]
    assert again["downloaded"] == again["sent"] == []
    assert lab.downloads() == 1


def test_funding_inside_the_listing_candle_is_sent_and_nothing_is_downloaded_again(
    make_lab,
) -> None:
    lab = make_lab(start=None, timeframe="1d", funding=True)
    listed = ("2024-01-01T16", "2024-01-02T00", "2024-01-02T08", "2024-01-02T16")
    for pair in ("AAA", "BBB"):
        candles = f"binance/futures/{pair}_USDT_USDT-1d-futures.feather"
        funding = f"binance/futures/{pair}_USDT_USDT-8h-funding_rate.feather"
        days = _candles("2024-01-01", "2024-01-03").iloc[::24].reset_index(drop=True)
        _store(lab.local, candles, days)
        _store(lab.exchange, candles, days.iloc[1:].reset_index(drop=True))
        _store_funding(lab.local, funding, _funding(*listed))
        _store_funding(lab.exchange, funding, _funding(*listed[1:]))
    lab.deploy_a_release()

    evidence = lab.prepare()

    assert _BBB_FUNDING in evidence["sent"]
    assert len(lab.held(_BBB_FUNDING)) == 4
    assert lab.prepare()["sent"] == []
    assert lab.downloads() == 1


@pytest.mark.parametrize(
    "served",
    [
        pd.concat([_candles("2024-01-01", "2024-01-02"), _candles("2024-01-02T01", "2024-01-03")]),
        _candles("2024-01-01T02", "2024-01-03"),
        _candles("2024-01-01", "2024-01-02T23"),
    ],
    ids=["a hole", "more than the listing candle", "the last candle"],
)
def test_candles_the_download_really_lacks_are_not_sent_and_fail_the_build(
    make_lab, served: pd.DataFrame
) -> None:
    lab = make_lab(start=None)
    lab.deploy_a_release()
    lab.hold(_AAA, _VENDOR)
    _store(lab.exchange, _BBB, served.reset_index(drop=True))

    with pytest.raises(ValueError, match="BBB_USDT_USDT.*short"):
        lab.prepare()

    assert len(lab.held(_BBB)) == len(served)


def test_a_funding_event_missing_from_the_middle_fails_the_build(make_lab) -> None:
    lab = make_lab(start=None, funding=True)
    events = ("2024-01-01T08", "2024-01-01T16", "2024-01-02T00")
    for pair in ("AAA", "BBB"):
        funding = f"binance/futures/{pair}_USDT_USDT-8h-funding_rate.feather"
        _store_funding(lab.local, funding, _funding(*events))
        _store_funding(lab.exchange, funding, _funding(events[0], events[2]))
    lab.deploy_a_release()

    with pytest.raises(ValueError, match="funding_rate.*short"):
        lab.prepare()


def test_a_server_holding_the_history_a_decision_needs_is_not_asked_to_download(make_lab) -> None:
    lab = make_lab(start=None, history_bars=48)
    lab.deploy_a_release()
    lab.hold(_AAA, _BBB, _VENDOR)

    assert lab.prepare()["files"][_BBB] == "backtest-window"
    assert lab.downloads() == 0
    assert lab.connections() == 1


def test_history_a_first_decision_would_lack_is_downloaded(make_lab) -> None:
    lab = make_lab(start=None, history_bars=72)
    lab.deploy_a_release()
    lab.hold(_AAA, _BBB, _VENDOR)
    for name in (_AAA, _BBB):
        _store(lab.exchange, name, _candles("2023-12-31", "2024-01-03"))

    lab.prepare()

    assert len(lab.held(_BBB)) == 72
    lab.prepare()
    assert lab.downloads() == 1


def _candles_without(hour: str) -> pd.DataFrame:
    whole = _candles("2024-01-01", "2024-01-03")
    return whole[whole["date"] != pd.Timestamp(hour, tz="UTC")].reset_index(drop=True)


def test_a_hole_the_backtest_did_not_have_is_not_hidden_by_an_equal_count(make_lab) -> None:
    lab = make_lab(start=None, history_bars=3)
    _store(lab.local, _BBB, _candles_without("2024-01-01T05"))
    _store(lab.exchange, _BBB, _candles_without("2024-01-01T09"))
    lab.deploy_a_release()
    lab.hold(_AAA, _VENDOR)
    _store(lab.data, _BBB, _candles_without("2024-01-01T09"))

    with pytest.raises(ValueError, match="BBB_USDT_USDT.*short"):
        lab.prepare()


@pytest.mark.parametrize(
    ("history_bars", "downloads"),
    [(45, 0), (47, 0), (72, 1)],
    ids=["inside the needed history", "exactly enough candles", "too few candles since listing"],
)
def test_a_hole_the_backtest_also_had_is_not_asked_for_again(
    make_lab, history_bars: int, downloads: int
) -> None:
    lab = make_lab(start=None, history_bars=history_bars)
    for root in (lab.local, lab.exchange):
        _store(root, _BBB, _candles_without("2024-01-01T05"))
    lab.deploy_a_release()
    lab.hold(_AAA, _BBB, _VENDOR)

    for _ in range(3):
        assert lab.prepare()["files"][_BBB] == "backtest-window"

    assert lab.downloads() == downloads
