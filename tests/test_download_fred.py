"""``ohlryn download --source fred``: macro series named by hand, refreshed like declared ones.

FRED reads its key under its fixed name, as every keyed source does, and a
series named here is merged and written by the same path ``download --config``
uses for the series a strategy declares.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.application.root import OHLRYN_ROOT_ENV
from ohlryn.cli import main
from ohlryn.data import MacroSeries


def _observations(days: list[str], values: list[float]) -> pd.DataFrame:
    stamps = pd.to_datetime(days, utc=True)
    return pd.DataFrame(
        {"date": stamps, "value": values, "released_date": stamps, "release_attested": True}
    )


@pytest.fixture
def fetched(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[dict[str, Any]]:
    """FRED's answer, recorded: each request's series, key and start."""

    calls: list[dict[str, Any]] = []

    def fetch(series: MacroSeries, *, key: Any, start: datetime) -> pd.DataFrame:
        calls.append({"series": series, "key": key.value, "start": start})
        return _observations(["2026-01-02", "2026-01-05"], [-0.43, -0.51])

    monkeypatch.setattr("ohlryn.application.config_data._fetch_fred", fetch)
    monkeypatch.setenv("FRED_API_KEY", "secret-key")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return calls


def _download(tmp_path: Path, *args: str) -> int:
    return main(["download", "--source", "fred", *args, "--data", str(tmp_path)])


def test_a_series_is_written_to_its_source_directory_with_the_fixed_key(
    tmp_path: Path, fetched: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert _download(tmp_path, "--pair", "T10Y2Y:1d", "--start", "2026-01-01") == 0

    assert fetched[0]["series"] == MacroSeries(source="FRED", code="T10Y2Y", cadence="1d")
    assert fetched[0]["key"] == "secret-key"
    assert fetched[0]["start"] == datetime(2026, 1, 1, tzinfo=UTC)
    stored = pd.read_parquet(tmp_path / "fred" / "macro" / "T10Y2Y-1d.parquet")
    assert stored["value"].tolist() == [-0.43, -0.51]
    output = capsys.readouterr()
    assert "1 macro series written" in output.out
    assert "secret-key" not in output.out + output.err


def test_the_key_is_also_read_from_the_users_key_file(
    tmp_path: Path, fetched: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRED_API_KEY")
    key_file = tmp_path / "config" / "ohlryn" / ".env"
    key_file.parent.mkdir(parents=True)
    key_file.write_text("FRED_API_KEY=from-file\n")
    key_file.chmod(0o600)

    assert _download(tmp_path, "--pair", "T10Y2Y:1d") == 0
    assert fetched[0]["key"] == "from-file"


def test_without_a_start_the_whole_history_is_asked_for(
    tmp_path: Path, fetched: list[dict[str, Any]]
) -> None:
    assert _download(tmp_path, "--pair", "T10Y2Y:1d") == 0
    assert fetched[0]["start"] == datetime(1900, 1, 1, tzinfo=UTC)


def test_a_refresh_resumes_at_the_newest_stored_observation_and_full_does_not(
    tmp_path: Path, fetched: list[dict[str, Any]]
) -> None:
    assert _download(tmp_path, "--pair", "T10Y2Y:1d", "--start", "2026-01-01") == 0
    # The same stable lower bound a scheduler repeats: asked from the newest
    # stored date, which FRED may since have restated.
    assert _download(tmp_path, "--pair", "T10Y2Y:1d", "--start", "2026-01-01") == 0
    assert _download(tmp_path, "--pair", "T10Y2Y:1d", "--start", "2025-06-01", "--full") == 0

    assert [call["start"] for call in fetched] == [
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 5, tzinfo=UTC),
        datetime(2025, 6, 1, tzinfo=UTC),
    ]


def test_a_missing_key_stops_before_any_request_and_names_only_the_variable(
    tmp_path: Path,
    fetched: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("FRED_API_KEY")

    assert _download(tmp_path, "--pair", "T10Y2Y:1d") == 2
    assert fetched == []
    assert "fred needs FRED_API_KEY" in capsys.readouterr().err


def test_one_failed_series_writes_none_of_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fetch(series: MacroSeries, *, key: Any, start: datetime) -> pd.DataFrame:
        if series.code == "T10Y3M":
            raise AcquisitionError("FRED answered with status 500")
        return _observations(["2026-01-02"], [-0.43])

    monkeypatch.setattr("ohlryn.application.config_data._fetch_fred", fetch)
    monkeypatch.setenv("FRED_API_KEY", "secret-key")

    assert _download(tmp_path, "--pair", "T10Y2Y:1d", "T10Y3M:1d") == 2
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []
    assert "failed FRED:T10Y3M:1d" in capsys.readouterr().err


def test_the_download_defaults_to_the_machine_root_data(
    tmp_path: Path, fetched: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ohlryn"
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(root))

    assert main(["download", "--source", "fred", "--pair", "T10Y2Y:1d"]) == 0
    assert (root / "data" / "fred" / "macro" / "T10Y2Y-1d.parquet").is_file()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ((), "needs --pair SERIES"),
        (("--pair", "UNRATE", "--end", "2026-02-01"), "--end is not read by --source fred"),
        (("--pair", "UNRATE", "--timeframe", "1d"), "--timeframe is not read by --source fred"),
    ],
)
def test_options_fred_does_not_read_are_refused(
    tmp_path: Path,
    fetched: list[dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
    args: tuple[str, ...],
    message: str,
) -> None:
    assert _download(tmp_path, *args) == 2
    assert fetched == []
    assert message in capsys.readouterr().err


# --- naming a series --------------------------------------------------------------------------


def test_a_series_the_engine_knows_states_its_own_cadence(
    tmp_path: Path, fetched: list[dict[str, Any]]
) -> None:
    assert _download(tmp_path, "--pair", "UNRATE") == 0
    assert fetched[0]["series"].cadence == "1mo"


def test_a_known_series_told_the_wrong_cadence_is_refused(
    tmp_path: Path, fetched: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    # A monthly series filed under a daily label reads back as a different
    # series, and nothing downstream could tell. Obeying the caller here would
    # make the mistake unreportable.
    assert _download(tmp_path, "--pair", "UNRATE:1d") == 2
    assert fetched == []
    assert "UNRATE is 1mo" in capsys.readouterr().err


def test_a_series_the_engine_never_heard_of_has_its_cadence_asked_of_fred(
    tmp_path: Path, fetched: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Typing a cadence FRED already states is work, and a cadence typed beside
    # a code is a cadence that can disagree with it.
    asked: list[dict[str, Any]] = []

    def cadence(code: str, **options: Any) -> str:
        asked.append(options)
        return "1w"

    monkeypatch.setattr("ohlryn.acquisition.fred.fetch_fred_cadence", cadence)

    assert _download(tmp_path, "--pair", "ECBASSETSW") == 0
    assert fetched[0]["series"] == MacroSeries(source="FRED", code="ECBASSETSW", cadence="1w")
    assert asked[0]["api_key"] == "secret-key"


def test_a_frequency_the_engine_cannot_name_stops_the_run(
    tmp_path: Path,
    fetched: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def refuse(code: str, **_: Any) -> str:
        raise AcquisitionError(f"FRED calls {code} 'XYZ', which this engine has no cadence for")

    monkeypatch.setattr("ohlryn.acquisition.fred.fetch_fred_cadence", refuse)

    assert _download(tmp_path, "--pair", "SOMETHING") == 2
    assert fetched == []
    assert "SOMETHING: FRED calls SOMETHING 'XYZ'" in capsys.readouterr().err


def test_a_series_the_engine_never_heard_of_is_still_acquirable(
    tmp_path: Path, fetched: list[dict[str, Any]]
) -> None:
    # The registry spares a caller from restating a known cadence. It does not
    # decide which of FRED's series may be acquired.
    assert _download(tmp_path, "--pair", "CPIAUCSL:1mo") == 0
    assert fetched[0]["series"].series_id == "FRED:CPIAUCSL"


def test_the_separate_macro_command_is_gone() -> None:
    with pytest.raises(SystemExit):
        main(["download-macro", "--series", "UNRATE"])


# --- the requests FRED is sent ----------------------------------------------------------------


class _Response:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.status_code = 200
        self.content = json.dumps(payload).encode()
        self.headers: dict[str, str] = {}


class _FRED:
    """Answers FRED's three endpoints the way it does, and records every request sent."""

    def __init__(self, observations: list[tuple[str, str]]) -> None:
        self.observations = observations
        self.requests: list[dict[str, Any]] = []

    def get(self, url: str, params: dict[str, Any] | None = None) -> _Response:
        params = dict(params or {})
        self.requests.append({"url": url, "params": params})
        if url.endswith("/vintagedates"):
            return _Response({"count": 1, "offset": 0, "vintage_dates": ["2026-01-02"]})
        start = params["observation_start"]
        rows = [
            {"realtime_start": day, "realtime_end": "9999-12-31", "date": day, "value": value}
            for day, value in self.observations
            if day >= start
        ]
        return _Response({"count": len(rows), "offset": 0, "observations": rows})

    def close(self) -> None:
        pass


def test_a_refresh_asks_fred_only_from_the_newest_stored_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fred = _FRED([("2026-01-02", "-0.43"), ("2026-01-05", "-0.51")])
    monkeypatch.setattr("ohlryn.acquisition.transfer.open_client", lambda policy: fred)
    monkeypatch.setenv("FRED_API_KEY", "secret-key")

    assert _download(tmp_path, "--pair", "T10Y2Y:1d", "--start", "2026-01-01") == 0
    fred.requests.clear()
    fred.observations.append(("2026-01-06", "-0.49"))
    assert _download(tmp_path, "--pair", "T10Y2Y:1d", "--start", "2026-01-01") == 0

    observations = [r for r in fred.requests if r["url"].endswith("/observations")]
    assert {r["params"]["observation_start"] for r in observations} == {"2026-01-05"}
    assert all(r["params"]["api_key"] == "secret-key" for r in fred.requests)
    stored = pd.read_parquet(tmp_path / "fred" / "macro" / "T10Y2Y-1d.parquet")
    assert stored["value"].tolist() == [-0.43, -0.51, -0.49]


def test_a_failed_request_never_shows_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The transfer layer's error can quote the request with its query; the key is cut out."""

    import httpx

    from ohlryn.acquisition.transfer import TransferPolicy

    class _Unreachable(_FRED):
        def get(self, url: str, params: dict[str, Any] | None = None) -> _Response:
            raise httpx.ConnectError(f"cannot reach {url}?api_key={(params or {})['api_key']}")

    monkeypatch.setattr("ohlryn.acquisition.transfer.open_client", lambda policy: _Unreachable([]))
    monkeypatch.setattr(
        "ohlryn.acquisition.transfer.TransferPolicy",
        lambda: TransferPolicy(max_attempts=1, initial_backoff=0.0, timeout=1.0),
    )
    monkeypatch.setenv("FRED_API_KEY", "secret-key")

    assert _download(tmp_path, "--pair", "T10Y2Y:1d") == 2

    output = capsys.readouterr()
    assert "failed FRED:T10Y2Y:1d" in output.err
    assert "api_key=***" in output.err
    assert "secret-key" not in output.out + output.err


@pytest.mark.parametrize("name", ["FOO:1d:x", "FOO:"])
def test_a_misspelt_series_is_refused_by_name(
    tmp_path: Path, fetched: list[dict[str, Any]], capsys: pytest.CaptureFixture[str], name: str
) -> None:
    assert _download(tmp_path, "--pair", name) == 2
    assert fetched == []
    assert f"download error: {name}: " in capsys.readouterr().err


def test_two_names_of_one_series_fetch_it_once(
    tmp_path: Path, fetched: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert _download(tmp_path, "--pair", "unemployment", "UNRATE") == 0
    assert [call["series"].code for call in fetched] == ["UNRATE"]
    assert "1 macro series written" in capsys.readouterr().out
