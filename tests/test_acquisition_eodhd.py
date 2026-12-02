"""EODHD as a US equity source: its layer, the checked adjustment, the key kept out of sight."""

from __future__ import annotations

import argparse
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import pytest

from ohlryn.acquisition.credentials import (
    MissingCredentialError,
    SourceKey,
    resolve_source_key,
)
from ohlryn.acquisition.eodhd import prepare_eodhd_update
from ohlryn.acquisition.equity_sources import EquitySourceError, publish_updates
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.transfer import TransferPolicy
from ohlryn.data.equity_store import DataSources, load_adjusted_bars, source_file

SECRET = "sekrit-eodhd-token-0123"
KEY = SourceKey("EODHD_API_KEY", "environment", SECRET)
NOW = datetime(2026, 10, 15, 22, tzinfo=UTC)
FAST = TransferPolicy(max_attempts=2, initial_backoff=0, max_backoff=0)

# Five sessions, a 2:1 split before the third and a 1.00 dividend before the
# fifth. The vendor's adjusted close is worked out by hand: the dividend's
# factor is 1 - 1/50 = 0.98 against the fourth session's close, and the split
# halves the first two sessions on top of it.
_EOD = [
    {
        "date": "2026-01-05",
        "open": 100,
        "high": 101,
        "low": 99,
        "close": 100,
        "adjusted_close": 49.0,
        "volume": 1000,
    },
    {
        "date": "2026-01-06",
        "open": 100,
        "high": 101,
        "low": 99,
        "close": 100,
        "adjusted_close": 49.0,
        "volume": 1000,
    },
    {
        "date": "2026-01-07",
        "open": 50,
        "high": 51,
        "low": 49,
        "close": 50,
        "adjusted_close": 49.0,
        "volume": 2000,
    },
    {
        "date": "2026-01-08",
        "open": 50,
        "high": 51,
        "low": 49,
        "close": 50,
        "adjusted_close": 49.0,
        "volume": 2000,
    },
    {
        "date": "2026-01-09",
        "open": 49,
        "high": 50,
        "low": 48,
        "close": 49,
        "adjusted_close": 49.0,
        "volume": 2000,
    },
]
_SPLITS = [{"date": "2026-01-07", "split": "2.000000/1.000000"}]
_DIVIDENDS = [
    {
        "date": "2026-01-09",
        "declarationDate": "2025-12-15",
        "recordDate": "2026-01-09",
        "paymentDate": "2026-01-30",
        "period": "Quarterly",
        "value": 1.0,
        "unadjustedValue": 1.0,
        "currency": "USD",
    }
]


class _Response:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code = status
        self.content = json.dumps(body).encode() if not isinstance(body, bytes) else body
        self.headers: dict[str, str] = {}


class FakeEodhd:
    """Answers the three endpoints from tables, and records what it was asked."""

    def __init__(self, eod=_EOD, splits=_SPLITS, dividends=_DIVIDENDS) -> None:
        self.tables = {"eod": eod, "splits": splits, "div": dividends}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: str, params: dict[str, Any] | None = None) -> _Response:
        params = dict(params or {})
        self.calls.append((url, params))
        endpoint = url.rsplit("/", 2)[-2]
        rows = self.tables[endpoint]
        if rows is None:
            return _Response(404, {"error": "not found"})
        start = params.get("from")
        if endpoint == "eod" and start:
            rows = [row for row in rows if row["date"] >= start]
        return _Response(200, rows)

    def close(self) -> None:
        pass


def _prepare(tmp_path: Path, client: FakeEodhd, **options: Any):
    return prepare_eodhd_update(
        "XYZ", data_dir=tmp_path, key=KEY, client=client, policy=FAST, now=NOW, **options
    )


# --- the key -------------------------------------------------------------------------------


def test_the_key_is_read_from_the_environment_before_the_key_file(tmp_path: Path) -> None:
    key_file = tmp_path / "ohlryn" / ".env"
    key_file.parent.mkdir()
    key_file.write_text("# vendors\nexport EODHD_API_KEY='from-file'\n")
    key_file.chmod(0o600)
    environ = {"XDG_CONFIG_HOME": str(tmp_path)}

    found = resolve_source_key("eodhd", environ=environ)
    assert (found.value, found.origin) == ("from-file", str(key_file))
    assert "from-file" not in repr(found)

    environ["EODHD_API_KEY"] = "from-env"
    assert resolve_source_key("eodhd", environ=environ).origin == "environment"


def test_a_key_file_others_can_read_is_refused(tmp_path: Path) -> None:
    key_file = tmp_path / "ohlryn" / ".env"
    key_file.parent.mkdir()
    key_file.write_text("EODHD_API_KEY=readable\n")
    key_file.chmod(0o644)

    with pytest.raises(AcquisitionError, match="chmod 600") as refused:
        resolve_source_key("eodhd", environ={"XDG_CONFIG_HOME": str(tmp_path)})
    assert "readable" not in str(refused.value)


def test_a_missing_key_names_the_variable_and_the_file(tmp_path: Path) -> None:
    with pytest.raises(MissingCredentialError, match="EODHD_API_KEY") as missing:
        resolve_source_key("eodhd", environ={"XDG_CONFIG_HOME": str(tmp_path)})
    assert str(tmp_path / "ohlryn" / ".env") in str(missing.value)


def test_the_key_travels_as_a_query_parameter_and_never_in_an_error(tmp_path: Path) -> None:
    client = FakeEodhd()
    _prepare(tmp_path, client)
    assert all(params["api_token"] == SECRET and SECRET not in url for url, params in client.calls)

    class Failing(FakeEodhd):
        def get(self, url: str, params: dict[str, Any] | None = None) -> _Response:
            raise httpx.ConnectError(f"cannot reach {url}?api_token={SECRET}")

    with pytest.raises(AcquisitionError) as failed:
        _prepare(tmp_path, Failing())
    assert SECRET not in str(failed.value)
    assert "***" in str(failed.value)


# --- one symbol's layer ------------------------------------------------------------------


def test_a_symbol_is_built_from_raw_bars_and_its_ledger_and_checked_against_the_vendor(
    tmp_path: Path,
) -> None:
    update = _prepare(tmp_path, FakeEodhd())

    assert update.bars["close"].tolist() == [100, 100, 50, 50, 49]
    assert update.bars["adjusted_close"].tolist() == pytest.approx([49.0] * 5)
    assert update.splits["ratio"].tolist() == [2.0]
    dividend = update.dividends.iloc[0]
    assert (dividend["kind"], dividend["amount"], dividend["confirmed"]) == ("regular", 1.0, True)
    assert dividend["announced_date"] == pd.Timestamp("2025-12-15", tz="UTC")
    assert dividend["observed_at"] == pd.Timestamp(NOW)
    assert update.checked_rows == 5

    written = publish_updates([update], tmp_path)
    assert [path.relative_to(tmp_path).as_posix() for path in written] == [
        "eodhd/us/splits/XYZ.parquet",
        "eodhd/us/dividends/XYZ.parquet",
        "eodhd/us/1d/XYZ.parquet",
    ]
    sources = DataSources({"bars": "eodhd", "splits": "eodhd", "dividends": "eodhd"})
    read, receipt = load_adjusted_bars(
        tmp_path, "us", "XYZ", "1d", sources, start=NOW.replace(year=2000), end=NOW
    )
    assert read["close"].tolist() == pytest.approx([49.0] * 5)
    assert receipt.adjustment == "ledger"


def test_a_ledger_missing_a_split_disagrees_with_the_vendor_and_nothing_is_written(
    tmp_path: Path,
) -> None:
    with pytest.raises(EquitySourceError, match="nothing is written"):
        _prepare(tmp_path, FakeEodhd(splits=[]))
    assert not (tmp_path / "eodhd").exists()


def test_an_unknown_symbol_is_said_so(tmp_path: Path) -> None:
    with pytest.raises(EquitySourceError, match="no symbol XYZ.US"):
        _prepare(tmp_path, FakeEodhd(eod=None))


def test_a_refresh_asks_again_for_the_last_sessions_and_keeps_every_version(
    tmp_path: Path,
) -> None:
    publish_updates([_prepare(tmp_path, FakeEodhd())], tmp_path)

    # The vendor restates the last session's volume and corrects the dividend.
    restated = [dict(row) for row in _EOD]
    restated[-1]["volume"] = 2500
    corrected = [dict(_DIVIDENDS[0], value=1.01, unadjustedValue=1.01)]
    vendor_adjusted = [100 * 0.5 * (1 - 1.01 / 50)] * 2 + [50 * (1 - 1.01 / 50)] * 2 + [49]
    for row, adjusted in zip(restated, vendor_adjusted, strict=True):
        row["adjusted_close"] = adjusted
    client = FakeEodhd(eod=restated, dividends=corrected)
    later = NOW.replace(day=16)
    update = prepare_eodhd_update(
        "XYZ", data_dir=tmp_path, key=KEY, client=client, policy=FAST, now=later
    )

    eod_call = next(params for url, params in client.calls if "/eod/" in url)
    assert eod_call["from"] == "2026-01-05"  # five stored sessions back
    assert update.bars["volume"].iloc[-1] == 2500
    assert any("restated 1 stored sessions" in note for note in update.notes)
    assert update.dividends["amount"].tolist() == [1.0, 1.01]
    assert update.dividends["observed_at"].tolist() == [pd.Timestamp(NOW), pd.Timestamp(later)]
    # The split was stated the same way again, so it keeps when it was first seen.
    assert update.splits["observed_at"].tolist() == [pd.Timestamp(NOW)]


def test_a_symbol_is_published_whole_or_not_at_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    update = _prepare(tmp_path, FakeEodhd())
    original = pd.DataFrame.to_parquet
    calls = {"count": 0}

    def failing(self: pd.DataFrame, path: Any, *args: Any, **kwargs: Any) -> None:
        calls["count"] += 1
        if calls["count"] == 3:
            raise OSError("disk full")
        original(self, path, *args, **kwargs)

    monkeypatch.setattr(pd.DataFrame, "to_parquet", failing)
    with pytest.raises(OSError, match="disk full"):
        publish_updates([update], tmp_path)
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []
    assert not source_file(tmp_path, "eodhd", "us", "splits", "XYZ").exists()


# --- the command -------------------------------------------------------------------------


def test_the_download_command_reads_the_key_and_writes_the_symbols(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ohlryn.application import equity_download

    monkeypatch.setenv("EODHD_API_KEY", SECRET)
    monkeypatch.setattr("ohlryn.acquisition.eodhd.open_client", lambda policy: FakeEodhd())
    args = argparse.Namespace(source="eodhd", pair=["XYZ"], data=tmp_path, full=False)

    assert equity_download.run_equity_download(args) == 0
    output = capsys.readouterr()
    assert "eodhd XYZ: 5 bars" in output.out
    assert SECRET not in output.out + output.err
    assert source_file(tmp_path, "eodhd", "us", "1d", "XYZ").is_file()

    monkeypatch.setattr("ohlryn.acquisition.eodhd.open_client", lambda policy: FakeEodhd(eod=None))
    assert equity_download.run_equity_download(args) == 2
    assert os.environ["EODHD_API_KEY"] == SECRET


def test_the_amount_kept_is_the_one_paid_then_not_the_split_restated_one(tmp_path: Path) -> None:
    """Before a 2:1 split EODHD restates a 1.00 dividend as 0.50; the ledger keeps 1.00."""

    eod = [dict(row) for row in _EOD]
    # A 1.00 dividend ex the 6th, against the 5th's raw close of 100: factor 0.99
    # on the 5th, on top of the split's half and the later dividend's 0.98.
    eod[0]["adjusted_close"] = 100 * 0.5 * 0.98 * 0.99
    dividends = [
        dict(_DIVIDENDS[0], date="2026-01-06", value=0.5, unadjustedValue=1.0),
        _DIVIDENDS[0],
    ]

    update = _prepare(tmp_path, FakeEodhd(eod=eod, dividends=dividends))

    assert update.dividends["amount"].tolist() == [1.0, 1.0]


# --- what a review found -------------------------------------------------------------------


def test_a_vendor_stating_one_event_twice_is_refused(tmp_path: Path) -> None:
    twice = [_DIVIDENDS[0], dict(_DIVIDENDS[0], unadjustedValue=0.3)]

    with pytest.raises(EquitySourceError, match="states two regular on 2026-01-09"):
        _prepare(tmp_path, FakeEodhd(dividends=twice))


def test_a_full_refresh_reports_the_sessions_it_drops_and_restates(tmp_path: Path) -> None:
    publish_updates([_prepare(tmp_path, FakeEodhd())], tmp_path)
    shorter = [dict(row) for row in _EOD[1:]]
    shorter[0]["open"] = 99.5

    update = _prepare(tmp_path, FakeEodhd(eod=shorter), full=True)

    assert len(update.bars) == 4
    assert any("no longer states 1 stored sessions" in note for note in update.notes)
    assert any("restated 1 stored sessions" in note for note in update.notes)


def test_a_change_to_an_action_before_the_refreshed_sessions_checks_the_whole_history(
    tmp_path: Path,
) -> None:
    # Eleven sessions: the five a refresh asks for again start on the 12th.
    later = [dict(_EOD[-1], date=f"2026-01-{day}") for day in ("12", "13", "14", "15", "16")]
    eod = [dict(_EOD[0], date="2026-01-02"), *(dict(row) for row in _EOD), *later]
    publish_updates([_prepare(tmp_path, FakeEodhd(eod=eod))], tmp_path)

    # A split before the five sessions asked for again is restated: 3:1, not
    # 2:1. Only the whole history can check it, and the vendor's adjusted
    # closes do not agree with it, so nothing is written.
    client = FakeEodhd(eod=eod, splits=[{"date": "2026-01-07", "split": "3.000000/1.000000"}])
    with pytest.raises(EquitySourceError, match="nothing is written"):
        _prepare(tmp_path, client)
    eod_call = next(params for url, params in client.calls if "/eod/" in url)
    assert eod_call["from"] == "1900-01-01"


def test_one_symbols_failure_of_any_kind_leaves_the_others_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ohlryn.application import equity_download

    class PerSymbol(FakeEodhd):
        def get(self, url: str, params: dict[str, Any] | None = None) -> _Response:
            if "BAD.US" in url and "/div/" in url:
                # A dividend as large as the previous close cannot be adjusted for.
                return _Response(200, [dict(_DIVIDENDS[0], unadjustedValue=50.0)])
            return super().get(url, params)

    monkeypatch.setenv("EODHD_API_KEY", SECRET)
    monkeypatch.setattr("ohlryn.acquisition.eodhd.open_client", lambda policy: PerSymbol())
    args = argparse.Namespace(source="eodhd", pair=["BAD", "XYZ"], data=tmp_path, full=False)

    assert equity_download.run_equity_download(args) == 1
    assert source_file(tmp_path, "eodhd", "us", "1d", "XYZ").is_file()
    assert not source_file(tmp_path, "eodhd", "us", "1d", "BAD").exists()
    assert "failed BAD" in capsys.readouterr().err


def test_an_option_the_vendor_would_ignore_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from ohlryn.application import equity_download

    args = argparse.Namespace(
        source="eodhd", pair=["XYZ"], data=tmp_path, full=False, start="2020-01-01"
    )

    assert equity_download.run_equity_download(args) == 2
    assert "--start is not read" in capsys.readouterr().err


def test_a_lowercase_or_invalid_ticker_is_refused_before_any_request(tmp_path: Path) -> None:
    client = FakeEodhd()
    for symbol in ("spy", "BRK/B", ""):
        with pytest.raises(EquitySourceError, match="not a ticker"):
            prepare_eodhd_update(symbol, data_dir=tmp_path, key=KEY, client=client, policy=FAST)
    assert client.calls == []


def test_a_dividend_stated_only_split_restated_is_left_out(tmp_path: Path) -> None:
    restated_only = [{k: v for k, v in _DIVIDENDS[0].items() if k != "unadjustedValue"}]
    eod = [dict(row, adjusted_close=row["close"]) for row in _EOD]
    eod[0]["adjusted_close"] = eod[1]["adjusted_close"] = 50.0

    update = _prepare(tmp_path, FakeEodhd(eod=eod, dividends=restated_only))

    assert update.dividends.empty
    assert any("has no amount" in note for note in update.notes)


def test_a_refusal_keeps_its_status_and_not_the_key(tmp_path: Path) -> None:
    from ohlryn.acquisition.errors import HttpRefusal

    class Unauthorised(FakeEodhd):
        def get(self, url: str, params: dict[str, Any] | None = None) -> _Response:
            return _Response(401, f"invalid token {SECRET}".encode())

    with pytest.raises(HttpRefusal) as refused:
        _prepare(tmp_path, Unauthorised())
    assert refused.value.status == 401
    assert SECRET not in str(refused.value) and SECRET.encode() not in refused.value.body


def test_the_http_clients_request_log_never_carries_the_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    KEY.guard_logs()
    with caplog.at_level(logging.INFO, logger="httpx"):
        logging.getLogger("httpx").info(
            'HTTP Request: GET %s "HTTP/1.1 200 OK"',
            f"https://eodhd.com/api/eod/X?api_token={SECRET}",
        )
    assert SECRET not in caplog.text
    assert "api_token=***" in caplog.text


def test_an_unreadable_key_file_is_an_error_not_a_traceback(tmp_path: Path) -> None:
    key_file = tmp_path / "ohlryn" / ".env"
    key_file.parent.mkdir()
    key_file.write_bytes(b"EODHD_API_KEY=\xff\xfe\n")
    key_file.chmod(0o600)

    with pytest.raises(AcquisitionError, match="cannot read"):
        resolve_source_key("eodhd", environ={"XDG_CONFIG_HOME": str(tmp_path)})


def test_a_session_missing_from_the_refreshed_window_is_kept_and_reported(tmp_path: Path) -> None:
    publish_updates([_prepare(tmp_path, FakeEodhd())], tmp_path)
    without_seventh = [row for row in _EOD if row["date"] != "2026-01-07"]

    incremental = _prepare(tmp_path, FakeEodhd(eod=without_seventh))
    assert pd.Timestamp("2026-01-07", tz="UTC") in set(incremental.bars["date"])
    assert any("kept as stored" in note for note in incremental.notes)

    full = _prepare(tmp_path, FakeEodhd(eod=without_seventh), full=True)
    assert pd.Timestamp("2026-01-07", tz="UTC") not in set(full.bars["date"])
    assert any("a full refresh drops them" in note for note in full.notes)
    assert not any("kept as stored" in note for note in full.notes)


def test_a_reclassified_dividend_is_counted_once_and_a_dropped_one_is_withdrawn(
    tmp_path: Path,
) -> None:
    from ohlryn.data.equity_store import latest_versions

    publish_updates([_prepare(tmp_path, FakeEodhd())], tmp_path)
    # The same 1.00 payment, now stated as a special dividend.
    special = [dict(_DIVIDENDS[0], period="Special")]

    update = _prepare(tmp_path, FakeEodhd(dividends=special))

    current = latest_versions(update.dividends)
    assert current["kind"].tolist() == ["special"]
    withdrawn = update.dividends.loc[update.dividends["withdrawn"]]
    assert withdrawn["kind"].tolist() == ["regular"]
    # Counted once, the adjustment still agrees with the vendor's.
    assert update.bars["adjusted_close"].tolist() == pytest.approx([49.0] * 5)

    # Stated again as regular, the withdrawn event stands again.
    publish_updates([update], tmp_path)
    again = latest_versions(_prepare(tmp_path, FakeEodhd()).dividends)
    assert again["kind"].tolist() == ["regular"]


def test_an_empty_answer_withdraws_nothing(tmp_path: Path) -> None:
    publish_updates([_prepare(tmp_path, FakeEodhd())], tmp_path)

    with pytest.raises(EquitySourceError, match="withdraws nothing"):
        _prepare(tmp_path, FakeEodhd(dividends=[]))


def test_events_before_a_shorter_read_and_those_named_without_an_amount_stand(
    tmp_path: Path,
) -> None:
    from ohlryn.data.equity_store import latest_versions

    earlier = dict(_DIVIDENDS[0], date="2026-01-02", unadjustedValue=0.5)
    eod = [dict(row) for row in _EOD]
    eod[0]["adjusted_close"] = eod[1]["adjusted_close"] = 49.0  # ex the 2nd: before any bar
    publish_updates(
        [_prepare(tmp_path, FakeEodhd(eod=eod, dividends=[earlier, *_DIVIDENDS]))], tmp_path
    )

    # A read that starts at the 9th says nothing of the 2nd.
    shorter = _prepare(tmp_path, FakeEodhd(eod=eod, dividends=_DIVIDENDS))
    assert not shorter.dividends["withdrawn"].any()
    # One that names the 9th without an amount has not taken it back.
    no_amount = [earlier, dict(_DIVIDENDS[0], unadjustedValue=None)]
    update = _prepare(tmp_path, FakeEodhd(eod=eod, dividends=no_amount))
    assert not update.dividends["withdrawn"].any()
    assert latest_versions(update.dividends)["ex_date"].dt.day.tolist() == [2, 9]


def test_a_date_the_main_layer_withdrew_is_reported_against_a_layer_that_states_it(
    tmp_path: Path,
) -> None:
    from ohlryn.data.equity_store import DataSources, load_dividend_history, unlabeled_file

    publish_updates([_prepare(tmp_path, FakeEodhd())], tmp_path)
    # EODHD takes the dividend back: its whole history now names one before the
    # first bar and one after the last, neither of which adjusts a bar.
    eod = [dict(row) for row in _EOD]
    for row, adjusted in zip(eod, [50.0, 50.0, 50.0, 50.0, 49.0], strict=True):
        row["adjusted_close"] = adjusted
    later = [
        dict(_DIVIDENDS[0], date="2025-12-01", unadjustedValue=0.5),
        dict(_DIVIDENDS[0], date="2026-02-02"),
    ]
    publish_updates([_prepare(tmp_path, FakeEodhd(eod=eod, dividends=later))], tmp_path)
    legacy = pd.DataFrame(
        {
            "ex_date": pd.to_datetime(["2026-01-09"], utc=True),
            "kind": ["regular"],
            "amount": [1.0],
            "observed_at": pd.to_datetime(["2026-01-01"], utc=True),
        }
    )
    path = unlabeled_file(tmp_path, "us", "dividends", "XYZ")
    path.parent.mkdir(parents=True, exist_ok=True)
    legacy.to_parquet(path, index=False)

    history, receipt = load_dividend_history(
        tmp_path, "us", "XYZ", DataSources({"dividends": "eodhd"})
    )

    assert 9 not in history.current()["ex_date"].dt.day.tolist()
    (overlap,) = receipt.overlaps
    assert (overlap.compared, overlap.differing, overlap.max_relative_difference) == (1, 1, 1.0)


# --- a second source settles a disagreement -------------------------------------------------
#
# LQD's closes from 2026-10-27 as EODHD stated them, and its monthly
# distributions. From 11/06 to 12/01 EODHD's adjusted close left out the 11/02
# distribution its own ledger listed (0.3835% on 10/30); on 12/01 before the
# session's bar it had already taken the 12/01 one. The ledger was right both
# times, and the refresh refused for three weeks.

_LQD = {
    "2026-10-27": 104.3,
    "2026-10-28": 104.07,
    "2026-10-29": 104.22,
    "2026-10-30": 104.27,
    "2026-11-02": 103.71,
    "2026-11-03": 103.72,
    "2026-11-04": 104.5,
    "2026-11-05": 104.66,
    "2026-11-06": 104.53,
    "2026-11-09": 104.67,
    "2026-11-10": 103.88,
    "2026-11-11": 103.96,
    "2026-11-12": 103.05,
    "2026-11-13": 102.81,
    "2026-11-16": 102.8,
    "2026-11-17": 102.74,
    "2026-11-18": 103.15,
    "2026-11-19": 103.08,
    "2026-11-20": 103.69,
    "2026-11-23": 103.93,
    "2026-11-24": 103.79,
    "2026-11-25": 104.29,
    "2026-11-27": 104.0,
    "2026-11-30": 103.97,
}


def _distribution(day: str, amount: float) -> dict[str, Any]:
    return {
        "date": day,
        "declarationDate": "2026-09-05",
        "recordDate": day,
        "paymentDate": day[:8] + "05",
        "period": "Monthly",
        "value": amount,
        "unadjustedValue": amount,
        "currency": "USD",
    }


def _lqd(through: str, *, adjusted: Any) -> list[dict[str, Any]]:
    """LQD's sessions through ``through``, EODHD's adjusted close given by ``adjusted``."""

    days = [day for day in _LQD if day <= through]
    return [
        {
            "date": day,
            "open": _LQD[day],
            "high": _LQD[day],
            "low": _LQD[day],
            "close": _LQD[day],
            "adjusted_close": round(adjusted(day), 4),
            "volume": 1000,
        }
        for day in days
    ]


def _rebuilt(day: str, through: str, dividends: dict[str, float]) -> float:
    """The close adjusted by each distribution the ledger lists after ``day``, up to ``through``."""

    factor = 1.0
    for ex, amount in dividends.items():
        if day < ex <= through:
            before = max(d for d in _LQD if d < ex)
            factor *= 1 - amount / _LQD[before]
    return _LQD[day] * factor


def _opinion(other: Any):
    """A second source stating ``other(day)`` as its adjusted close, traded as LQD traded.

    ``other`` returns ``None`` for a session the source leaves out.
    """

    from ohlryn.acquisition.eodhd import DEFAULT_TOLERANCE, VENDOR_ADJUSTED_ROUNDING
    from ohlryn.acquisition.equity_sources import confirms_rebuild

    asked: list[str] = []

    def opinion(symbol, traded, rebuilt, vendor):
        asked.append(symbol)
        stated = {
            day: value
            for day in rebuilt.index
            if (value := other(day.date().isoformat())) is not None
        }
        factor = pd.Series(
            {day: round(value, 4) / _LQD[day.date().isoformat()] for day, value in stated.items()},
            dtype="float64",
        )
        agrees = confirms_rebuild(
            rebuilt,
            vendor,
            traded,
            factor,
            tolerance=DEFAULT_TOLERANCE,
            rounding=VENDOR_ADJUSTED_ROUNDING,
        )
        return "KIS" if agrees else None

    return opinion, asked


_NOVEMBER = {"2026-11-02": 0.39995}


@pytest.mark.parametrize("kis_agrees", [True, False])
def test_eodhd_late_with_a_distribution_is_written_when_kis_sides_with_the_ledger(
    tmp_path: Path, kis_agrees: bool
) -> None:
    """11/14: EODHD's adjusted close leaves out the 11/02 distribution its own ledger lists.

    KIS adjusting for it settles it for the ledger and the refresh goes on; KIS
    leaving it out as well leaves the read refused, waiting for a person.
    """

    through = "2026-11-13"
    rebuilt = lambda day: _rebuilt(day, through, _NOVEMBER)  # noqa: E731
    client = FakeEodhd(
        eod=_lqd(through, adjusted=lambda day: _LQD[day]),
        splits=[],
        dividends=[_distribution("2026-11-02", 0.39995)],
    )
    opinion, asked = _opinion(rebuilt if kis_agrees else (lambda day: _LQD[day]))
    now = datetime(2026, 11, 14, 0, 10, tzinfo=UTC)

    def prepare():
        return prepare_eodhd_update(
            "LQD",
            data_dir=tmp_path,
            key=KEY,
            client=client,
            policy=FAST,
            now=now,
            full=True,
            second_opinion=opinion,
        )

    if not kis_agrees:
        with pytest.raises(EquitySourceError, match="differs from the vendor's adjusted close"):
            prepare()
        assert asked == ["LQD"]
        return
    update = prepare()
    assert asked == ["LQD"]
    assert any("sources disagree" in note and "KIS sides" in note for note in update.notes)
    # What is written is the rebuild from the ledger, not EODHD's column.
    days = [d for d in _LQD if d <= through]
    assert update.bars["close"].tolist() == [_LQD[d] for d in days]
    assert update.bars["adjusted_close"].tolist() == pytest.approx(
        [rebuilt(d) for d in days], rel=1e-12
    )
    assert update.worst_adjustment_gap == pytest.approx(0.003835, abs=2e-5)


def test_eodhd_early_with_a_distribution_before_its_session_is_written_when_kis_agrees(
    tmp_path: Path,
) -> None:
    """12/01 before the session closed: EODHD had already taken the 12/01 distribution."""

    through = "2026-11-30"
    december = 1 - 0.43922 / _LQD["2026-11-30"]
    client = FakeEodhd(
        eod=_lqd(through, adjusted=lambda day: _LQD[day] * december),
        splits=[],
        dividends=[_distribution("2026-12-01", 0.43922)],
    )
    opinion, asked = _opinion(lambda day: _LQD[day])

    update = prepare_eodhd_update(
        "LQD",
        data_dir=tmp_path,
        key=KEY,
        client=client,
        policy=FAST,
        now=datetime(2026, 12, 1, 11, 49, tzinfo=UTC),
        full=True,
        second_opinion=opinion,
    )

    assert asked == ["LQD"]
    # The rebuild has not gone ex 12/01 yet: the stored adjusted close is the traded one.
    assert update.bars["adjusted_close"].tolist() == [_LQD[d] for d in _LQD if d <= through]


def test_without_a_second_source_a_disagreement_is_still_refused(tmp_path: Path) -> None:
    through = "2026-11-13"
    client = FakeEodhd(
        eod=_lqd(through, adjusted=lambda day: _LQD[day]),
        splits=[],
        dividends=[_distribution("2026-11-02", 0.39995)],
    )

    with pytest.raises(EquitySourceError, match="differs from the vendor's adjusted close"):
        prepare_eodhd_update(
            "LQD",
            data_dir=tmp_path,
            key=KEY,
            client=client,
            policy=FAST,
            now=datetime(2026, 11, 14, 0, 10, tzinfo=UTC),
            full=True,
        )


@pytest.mark.parametrize(
    "kis",
    [
        # Only the sessions before the distribution: the dispute is never read.
        lambda day: _LQD[day] if day < "2026-11-02" else None,
        # The same, agreeing with the rebuild on every session it does state.
        lambda day: _rebuilt(day, "2026-11-13", _NOVEMBER) if day < "2026-11-02" else None,
        # A session in the middle left out, or stated as nothing.
        lambda day: None if day == "2026-11-05" else _rebuilt(day, "2026-11-13", _NOVEMBER),
        lambda day: float("nan") if day == "2026-11-05" else _rebuilt(day, "2026-11-13", _NOVEMBER),
    ],
    ids=["before-only", "before-only-agreeing", "session-missing", "session-nan"],
)
def test_a_second_source_that_leaves_out_a_session_settles_nothing(tmp_path: Path, kis) -> None:
    through = "2026-11-13"
    client = FakeEodhd(
        eod=_lqd(through, adjusted=lambda day: _LQD[day]),
        splits=[],
        dividends=[_distribution("2026-11-02", 0.39995)],
    )
    opinion, _ = _opinion(kis)

    with pytest.raises(EquitySourceError, match="differs from the vendor's adjusted close"):
        prepare_eodhd_update(
            "LQD",
            data_dir=tmp_path,
            key=KEY,
            client=client,
            policy=FAST,
            now=datetime(2026, 11, 14, 0, 10, tzinfo=UTC),
            full=True,
            second_opinion=opinion,
        )


def test_two_sources_early_with_the_same_distribution_do_not_outvote_the_ledger(
    tmp_path: Path,
) -> None:
    """12/01 before its bar: EODHD and KIS both took the distribution; the rebuild has not."""

    through = "2026-11-30"
    december = 1 - 0.43922 / _LQD["2026-11-30"]
    client = FakeEodhd(
        eod=_lqd(through, adjusted=lambda day: _LQD[day] * december),
        splits=[],
        dividends=[_distribution("2026-12-01", 0.43922)],
    )
    opinion, _ = _opinion(lambda day: _LQD[day] * december)

    with pytest.raises(EquitySourceError, match="differs from the vendor's adjusted close"):
        prepare_eodhd_update(
            "LQD",
            data_dir=tmp_path,
            key=KEY,
            client=client,
            policy=FAST,
            now=datetime(2026, 12, 1, 11, 49, tzinfo=UTC),
            full=True,
            second_opinion=opinion,
        )
