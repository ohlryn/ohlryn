"""The macro download command's contract with whatever is running it.

FRED is the one source here that needs a credential, and the command never
learns its name: the operator says which environment variable holds it. A key
on the command line would sit in every process listing and shell history on the
box, so there is no flag that takes one.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.result import SeriesAcquisitionResult
from ohlryn.application.root import OHLRYN_ROOT_ENV
from ohlryn.cli import main
from ohlryn.data import MacroSeries


def _result(tmp_path: Path, rows: int = 2) -> SeriesAcquisitionResult:
    frame = pd.DataFrame(
        {
            "date": pd.to_datetime(["2026-01-02", "2026-01-05"], utc=True)[:rows],
            "value": [-0.43, -0.51][:rows],
            "released_date": pd.to_datetime(["2026-01-02", "2026-01-05"], utc=True)[:rows],
        }
    )
    return SeriesAcquisitionResult(
        path=tmp_path / "macro" / "T10Y2Y-1d.feather", frame=frame, written=True
    )


def test_the_operator_names_the_variable_that_holds_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[dict[str, Any]] = []

    def _download(**kwargs: Any) -> SeriesAcquisitionResult:
        seen.append(kwargs)
        return _result(tmp_path)

    monkeypatch.setattr("ohlryn.acquisition.fred.download_fred_macro_series", _download)
    monkeypatch.setenv("MY_OWN_FRED_KEY", "secret-key")

    exit_code = main(
        [
            "download-macro",
            "--series",
            "T10Y2Y:1d",
            "--start",
            "2026-01-01",
            "--api-key-env",
            "MY_OWN_FRED_KEY",
            "--data",
            str(tmp_path),
        ]
    )

    assert exit_code == 0
    assert seen[0]["series"].series_id == "FRED:T10Y2Y"
    assert seen[0]["series"].cadence == "1d"
    assert seen[0]["api_key"] == "secret-key"
    assert seen[0]["start"] == datetime(2026, 1, 1, tzinfo=UTC)
    assert "FRED:T10Y2Y 1d: 2 observations" in capsys.readouterr().out


def test_macro_download_defaults_to_the_machine_root_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []

    def _download(**kwargs: Any) -> SeriesAcquisitionResult:
        seen.append(kwargs)
        return _result(tmp_path)

    root = tmp_path / "ohlryn"
    monkeypatch.setattr("ohlryn.acquisition.fred.download_fred_macro_series", _download)
    monkeypatch.setenv("MY_OWN_FRED_KEY", "secret-key")
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(root))

    assert (
        main(
            [
                "download-macro",
                "--series",
                "T10Y2Y:1d",
                "--start",
                "2026-01-01",
                "--api-key-env",
                "MY_OWN_FRED_KEY",
            ]
        )
        == 0
    )
    assert seen[0]["data_dir"] == root / "data"


def test_an_unset_variable_stops_the_run_without_naming_its_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("MY_OWN_FRED_KEY", raising=False)

    exit_code = main(
        [
            "download-macro",
            "--series",
            "T10Y2Y:1d",
            "--start",
            "2026-01-01",
            "--api-key-env",
            "MY_OWN_FRED_KEY",
            "--data",
            str(tmp_path),
        ]
    )

    assert exit_code == 2
    assert "MY_OWN_FRED_KEY" in capsys.readouterr().err


def _run(tmp_path: Path, series: str) -> int:
    return main(
        [
            "download-macro",
            "--series",
            series,
            "--start",
            "2026-01-01",
            "--api-key-env",
            "MY_OWN_FRED_KEY",
            "--data",
            str(tmp_path),
        ]
    )


def test_a_series_the_engine_knows_states_its_own_cadence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []

    def _download(**kwargs: Any) -> SeriesAcquisitionResult:
        seen.append(kwargs)
        return _result(tmp_path)

    monkeypatch.setattr("ohlryn.acquisition.fred.download_fred_macro_series", _download)
    monkeypatch.setenv("MY_OWN_FRED_KEY", "secret-key")

    assert _run(tmp_path, "UNRATE") == 0
    assert seen[0]["series"].cadence == "1mo"


def test_a_known_series_told_the_wrong_cadence_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A monthly series filed under a daily label reads back as a different
    # series, and nothing downstream could tell. Obeying the caller here would
    # make the mistake unreportable.
    monkeypatch.setenv("MY_OWN_FRED_KEY", "secret-key")

    assert _run(tmp_path, "UNRATE:1d") == 2
    assert "UNRATE is 1mo" in capsys.readouterr().err


def test_a_series_the_engine_never_heard_of_has_its_cadence_asked_of_fred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Typing a cadence FRED already states is work, and a cadence typed beside
    # a code is a cadence that can disagree with it.
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr("ohlryn.acquisition.fred.fetch_fred_cadence", lambda code, **_: "1w")
    monkeypatch.setattr(
        "ohlryn.acquisition.fred.download_fred_macro_series",
        lambda **kwargs: (seen.append(kwargs), _result(tmp_path))[1],
    )
    monkeypatch.setenv("MY_OWN_FRED_KEY", "secret-key")

    assert _run(tmp_path, "ECBASSETSW") == 0
    assert seen[0]["series"] == MacroSeries(source="FRED", code="ECBASSETSW", cadence="1w")


def test_a_frequency_the_engine_cannot_name_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _refuse(code: str, **_: Any) -> str:
        raise AcquisitionError(f"FRED calls {code} 'XYZ', which this engine has no cadence for")

    monkeypatch.setattr("ohlryn.acquisition.fred.fetch_fred_cadence", _refuse)
    monkeypatch.setenv("MY_OWN_FRED_KEY", "secret-key")

    assert _run(tmp_path, "SOMETHING") == 2
    assert "no cadence for" in capsys.readouterr().err


def test_a_series_the_engine_never_heard_of_is_still_acquirable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The registry spares a caller from restating a known cadence. It does not
    # decide which of FRED's series may be acquired.
    seen: list[dict[str, Any]] = []

    def _download(**kwargs: Any) -> SeriesAcquisitionResult:
        seen.append(kwargs)
        return _result(tmp_path)

    monkeypatch.setattr("ohlryn.acquisition.fred.download_fred_macro_series", _download)
    monkeypatch.setenv("MY_OWN_FRED_KEY", "secret-key")

    assert _run(tmp_path, "CPIAUCSL:1mo") == 0
    assert seen[0]["series"].series_id == "FRED:CPIAUCSL"
