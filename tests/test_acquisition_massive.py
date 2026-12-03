"""Massive as a source of US equity dividends and splits."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from ohlryn.acquisition.credentials import SourceKey
from ohlryn.acquisition.equity_sources import EquitySourceError, publish_updates
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.massive import prepare_massive_update
from ohlryn.acquisition.transfer import RequestBudget, TransferPolicy
from ohlryn.data.equity_store import DataSources, load_dividend_history, source_file

SECRET = "demo" + "-credential"
KEY = SourceKey("MASSIVE_API_KEY", "environment", SECRET)
NOW = datetime(2026, 10, 15, 22, tzinfo=UTC)
FAST = TransferPolicy(max_attempts=2, initial_backoff=0, max_backoff=0)
#: Never waits: the real free-plan budget is shared by the whole process.
UNBOUNDED = RequestBudget(10**6, 1.0)

# Shaped like the 2026-10-15 capture of /stocks/v1/dividends?ticker=SPY.
_DIVIDENDS = [
    {
        "cash_amount": 1.903516,
        "currency": "USD",
        "declaration_date": "2026-01-02",
        "distribution_type": "recurring",
        "ex_dividend_date": "2026-06-18",
        "frequency": 4,
        "id": "E5f8cb568f1ff3bfec9921c115d5ff8bc4c86def1dbc616a3c7e18e45e4ed7f06",
        "pay_date": "2026-07-31",
        "record_date": "2026-06-18",
        "ticker": "SPY",
    },
    {
        "cash_amount": 1.888834,
        "currency": "USD",
        "declaration_date": "2026-01-02",
        "distribution_type": "recurring",
        "ex_dividend_date": "2026-09-18",
        "frequency": 4,
        "id": "Ee200185c7d52210a3545572d52692ac2d3ffce754c2016fba5b7951bbbd2b570",
        "pay_date": "2026-10-30",
        "record_date": "2026-09-18",
        "ticker": "SPY",
    },
]
_SPLITS = [
    {
        "execution_date": "2020-08-31",
        "id": "E88b",
        "split_from": 1.0,
        "split_to": 4.0,
        "adjustment_type": "forward_split",
        "ticker": "SPY",
    }
]


class _Response:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code = status
        self.content = json.dumps(body).encode()
        self.headers: dict[str, str] = {}


class FakeMassive:
    """Answers the reference endpoints, splitting dividends over two pages."""

    def __init__(self, dividends=_DIVIDENDS, splits=_SPLITS, ticker: bool = True) -> None:
        self.dividends, self.splits, self.ticker = dividends, splits, ticker
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: str, params: dict[str, Any] | None = None) -> _Response:
        params = dict(params or {})
        self.calls.append((url, params))
        if "/tickers/" in url:
            if not self.ticker:
                return _Response(404, {"status": "NOT_FOUND"})
            return _Response(200, {"status": "OK", "results": {"ticker": url.rsplit("/", 1)[-1]}})
        if url.endswith("/dividends"):
            first, rest = self.dividends[:1], self.dividends[1:]
            body: dict[str, Any] = {"status": "OK", "results": first}
            if rest:
                body["next_url"] = "https://api.massive.com/stocks/v1/dividends?cursor=page2"
            return _Response(200, body)
        if "cursor=page2" in url:
            return _Response(200, {"status": "OK", "results": self.dividends[1:]})
        return _Response(200, {"status": "OK", "results": self.splits})

    def close(self) -> None:
        pass


def _prepare(tmp_path: Path, client: FakeMassive, **options: Any):
    return prepare_massive_update(
        "SPY",
        data_dir=tmp_path,
        key=KEY,
        client=client,
        policy=FAST,
        budget=UNBOUNDED,
        now=NOW,
        **options,
    )


def test_dividends_are_read_across_pages_and_kept_as_paid(tmp_path: Path) -> None:
    client = FakeMassive()
    update = _prepare(tmp_path, client)

    assert update.bars is None
    assert update.dividends["amount"].tolist() == [1.903516, 1.888834]
    assert update.dividends["kind"].tolist() == ["regular", "regular"]
    assert update.dividends["announced_date"].iloc[0] == pd.Timestamp("2026-01-02", tz="UTC")
    assert update.splits["ratio"].tolist() == [4.0]
    # The cursor page carries the query; only the key is sent again.
    assert client.calls[1] == (
        "https://api.massive.com/stocks/v1/dividends?cursor=page2",
        {"apiKey": SECRET},
    )
    assert all(SECRET not in url for url, _params in client.calls)


def test_only_the_actions_are_written_and_a_run_reads_them_as_main(tmp_path: Path) -> None:
    written = publish_updates([_prepare(tmp_path, FakeMassive())], tmp_path)

    assert [path.relative_to(tmp_path).as_posix() for path in written] == [
        "massive/us/splits/SPY.parquet",
        "massive/us/dividends/SPY.parquet",
    ]
    history, receipt = load_dividend_history(
        tmp_path, "us", "SPY", DataSources({"dividends": "massive"})
    )
    assert receipt.layers[0].source == "massive"
    assert history.visible_through(datetime(2026, 9, 18, 12, tzinfo=UTC), include_unattested=True)[
        "amount"
    ].tolist() == [1.903516, 1.888834]


def test_a_distribution_keeps_its_type_as_its_kind(tmp_path: Path) -> None:
    rows = [
        dict(_DIVIDENDS[0], distribution_type="special"),
        dict(_DIVIDENDS[1], distribution_type="supplemental"),
    ]

    update = _prepare(tmp_path, FakeMassive(dividends=rows))

    assert update.dividends["kind"].tolist() == ["special", "supplemental"]


def test_a_symbol_massive_does_not_know_is_refused_rather_than_written_empty(
    tmp_path: Path,
) -> None:
    with pytest.raises(EquitySourceError, match="no symbol SPY"):
        _prepare(tmp_path, FakeMassive(dividends=[], splits=[], ticker=False))

    # One that exists and never paid or split writes an empty ledger.
    update = _prepare(tmp_path, FakeMassive(dividends=[], splits=[]))
    assert update.dividends.empty and update.splits.empty


def test_a_refusal_never_carries_the_key(tmp_path: Path) -> None:
    class Refusing(FakeMassive):
        def get(self, url: str, params: dict[str, Any] | None = None) -> _Response:
            response = _Response(403, {"status": "NOT_AUTHORIZED"})
            response.content = f"bad key {SECRET}".encode()
            return response

    from ohlryn.acquisition.errors import HttpRefusal

    with pytest.raises(HttpRefusal) as refused:
        _prepare(tmp_path, Refusing())
    assert refused.value.status == 403
    assert SECRET not in str(refused.value) and SECRET.encode() not in refused.value.body


def test_a_restated_amount_is_a_new_version(tmp_path: Path) -> None:
    publish_updates([_prepare(tmp_path, FakeMassive())], tmp_path)
    corrected = [_DIVIDENDS[0], dict(_DIVIDENDS[1], cash_amount=1.9)]
    later = NOW.replace(day=20)

    update = prepare_massive_update(
        "SPY",
        data_dir=tmp_path,
        key=KEY,
        client=FakeMassive(dividends=corrected),
        policy=FAST,
        budget=UNBOUNDED,
        now=later,
    )

    assert update.dividends["amount"].tolist() == [1.903516, 1.888834, 1.9]
    assert update.dividends["observed_at"].tolist()[-1] == pd.Timestamp(later)


def test_the_download_command_writes_massive_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ohlryn.application import equity_download

    monkeypatch.setenv("MASSIVE_API_KEY", SECRET)
    monkeypatch.setattr("ohlryn.acquisition.massive.open_client", lambda policy: FakeMassive())
    monkeypatch.setattr("ohlryn.acquisition.massive.FREE_PLAN_BUDGET", UNBOUNDED)
    args = argparse.Namespace(source="massive", pair=["SPY"], data=tmp_path, full=False)

    assert equity_download.run_equity_download(args) == 0
    output = capsys.readouterr().out
    assert "massive SPY: 1 split and 2 dividend versions" in output
    assert SECRET not in output
    assert source_file(tmp_path, "massive", "us", "dividends", "SPY").is_file()


def test_a_lowercase_ticker_is_refused_before_any_request(tmp_path: Path) -> None:
    client = FakeMassive()

    with pytest.raises(EquitySourceError, match="not a ticker"):
        prepare_massive_update("spy", data_dir=tmp_path, key=KEY, client=client, policy=FAST)
    assert client.calls == []


def test_a_distribution_restated_under_another_type_is_counted_once(tmp_path: Path) -> None:
    """Massive restating a payment's type, as measured live, must not double it."""

    from ohlryn.data.equity_store import latest_versions

    publish_updates([_prepare(tmp_path, FakeMassive())], tmp_path)
    retyped = [_DIVIDENDS[0], dict(_DIVIDENDS[1], distribution_type="unknown")]

    update = _prepare(tmp_path, FakeMassive(dividends=retyped))

    current = latest_versions(update.dividends)
    assert current["kind"].tolist() == ["regular", "unknown"]
    assert current["amount"].sum() == pytest.approx(1.903516 + 1.888834)


def test_an_empty_answer_over_a_stored_ledger_is_refused(tmp_path: Path) -> None:
    publish_updates([_prepare(tmp_path, FakeMassive())], tmp_path)

    with pytest.raises(EquitySourceError, match="withdraws nothing"):
        _prepare(tmp_path, FakeMassive(dividends=[]))


def test_one_amount_under_two_types_on_a_date_is_refused(tmp_path: Path) -> None:
    twice = [_DIVIDENDS[0], dict(_DIVIDENDS[0], distribution_type="unknown")]

    with pytest.raises(EquitySourceError, match="under two distribution types"):
        _prepare(tmp_path, FakeMassive(dividends=twice))


def test_a_next_page_on_another_host_is_not_sent_the_key(tmp_path: Path) -> None:
    class Elsewhere(FakeMassive):
        def get(self, url: str, params: dict[str, Any] | None = None) -> _Response:
            self.calls.append((url, dict(params or {})))
            body = {"status": "OK", "results": _DIVIDENDS[:1], "next_url": "https://evil.example/x"}
            return _Response(200, body)

    client = Elsewhere()
    with pytest.raises(AcquisitionError, match="another host"):
        _prepare(tmp_path, client)
    assert all("evil" not in url for url, _params in client.calls)


# --- bars -------------------------------------------------------------------------------------

_NY_MIDNIGHT = {  # Massive stamps a day at New York midnight (04:00 UTC in summer).
    "2026-08-27": 1787803200000,
    "2026-08-28": 1787889600000,
    "2026-08-31": 1788148800000,
    "2026-09-01": 1788235200000,
}


def _day(stamp: str, close: float) -> dict[str, Any]:
    return {
        "t": _NY_MIDNIGHT[stamp],
        "o": close,
        "h": close + 1,
        "l": close - 1,
        "c": close,
        "v": 1e6,
    }


class FakeBars(FakeMassive):
    """Daily bars across a 4:1 split ex 2026-08-31, and minute bars of 2026-09-01."""

    def __init__(self, *, splits=None, refuse_before: str | None = None, **kwargs: Any) -> None:
        super().__init__(splits=_AAPL_SPLIT if splits is None else splits, **kwargs)
        self.refuse_before = refuse_before

    def get(self, url: str, params: dict[str, Any] | None = None) -> _Response:
        if "/v2/aggs/" not in url:
            return super().get(url, params)
        params = dict(params or {})
        self.calls.append((url, params))
        multiplier, span, first, last = url.rsplit("/", 4)[1:]
        if self.refuse_before and first < self.refuse_before:
            return _Response(403, {"status": "NOT_AUTHORIZED"})
        if span == "day":
            raw = [
                ("2026-08-27", 400.0),
                ("2026-08-28", 404.0),
                ("2026-08-31", 101.0),
                ("2026-09-01", 102.0),
            ]
            adjusted = params["adjusted"] == "true"
            rows = [
                _day(day, close / 4 if adjusted and day < "2026-08-31" else close)
                for day, close in raw
                if first <= day <= last
            ]
        else:
            start = 1788264000000  # 2026-09-01 12:00 UTC
            rows = [
                {
                    "t": start + 60_000 * i,
                    "o": 100.0,
                    "h": 101.0,
                    "l": 99.0,
                    "c": 100.0 + i,
                    "v": 10.0,
                }
                for i in range(3)
                if first <= "2026-09-01" <= last
            ]
        return _Response(200, {"status": "OK", "results": rows, "resultsCount": len(rows)})


_AAPL_SPLIT = [
    {
        "execution_date": "2026-08-31",
        "id": "S1",
        "split_from": 1.0,
        "split_to": 4.0,
        "adjustment_type": "forward_split",
        "ticker": "SPY",
    }
]
LATER = datetime(2026, 9, 1, 12, 2, 30, tzinfo=UTC)  # the third minute bar is still forming


def _bars(tmp_path: Path, client: FakeMassive, **options: Any):
    return prepare_massive_update(
        "SPY", data_dir=tmp_path, key=KEY, client=client, policy=FAST, budget=UNBOUNDED, **options
    )


def test_daily_bars_are_stamped_at_the_sessions_utc_midnight_and_checked_for_splits(
    tmp_path: Path,
) -> None:
    from datetime import date

    update = _bars(
        tmp_path, FakeBars(dividends=[]), timeframes=("1d",), start=date(2026, 8, 1), now=NOW
    )

    assert update.bars["date"].dt.strftime("%Y-%m-%d %H:%M").tolist() == [
        "2026-08-27 00:00",
        "2026-08-28 00:00",
        "2026-08-31 00:00",
        "2026-09-01 00:00",
    ]
    assert update.bars["close"].tolist() == [400.0, 404.0, 101.0, 102.0]
    assert update.bars["adjusted_close"].tolist() == pytest.approx([100.0, 101.0, 101.0, 102.0])
    assert update.checked_rows == 4
    written = publish_updates([update], tmp_path)
    assert "massive/us/1d/SPY.parquet" in {p.relative_to(tmp_path).as_posix() for p in written}


def test_daily_bars_whose_split_the_ledger_lacks_are_refused(tmp_path: Path) -> None:
    from datetime import date

    with pytest.raises(EquitySourceError, match="nothing is written"):
        _bars(
            tmp_path,
            FakeBars(splits=[], dividends=[], ticker=True),
            timeframes=("1d",),
            start=date(2026, 8, 1),
            now=NOW,
        )


def test_minute_bars_are_kept_as_opened_and_only_once_closed(tmp_path: Path) -> None:
    from datetime import date

    update = _bars(
        tmp_path, FakeBars(dividends=[]), timeframes=("1m",), start=date(2026, 9, 1), now=LATER
    )

    bars = update.intraday["1m"]
    assert bars["date"].dt.strftime("%H:%M").tolist() == ["12:00", "12:01"]
    assert update.bars is None
    paths = {p.relative_to(tmp_path).as_posix() for p in publish_updates([update], tmp_path)}
    assert "massive/us/1m/SPY.parquet" in paths


def test_minute_history_is_asked_for_in_windows_one_request_can_hold(tmp_path: Path) -> None:
    from datetime import date

    client = FakeBars(dividends=[])
    _bars(tmp_path, client, timeframes=("1m",), start=date(2026, 6, 1), now=LATER)

    windows = [url.rsplit("/", 2)[-2:] for url, _ in client.calls if "/minute/" in url]
    assert len(windows) == 3
    assert windows[0][0] == "2026-06-01" and windows[-1][1] == "2026-09-01"


def test_a_refresh_asks_again_from_the_last_five_stored_sessions(tmp_path: Path) -> None:
    from datetime import date

    publish_updates(
        [
            _bars(
                tmp_path,
                FakeBars(dividends=[]),
                timeframes=("1d",),
                start=date(2026, 8, 1),
                now=NOW,
            )
        ],
        tmp_path,
    )
    client = FakeBars(dividends=[])
    _bars(tmp_path, client, timeframes=("1d",), now=NOW)

    asked = [url.rsplit("/", 2)[-2] for url, _ in client.calls if "/day/" in url]
    assert asked == [
        "2026-08-27",
        "2026-08-27",
    ]  # four stored sessions: all of them, raw and adjusted


def test_history_the_plan_does_not_hold_is_refused_with_a_way_out(tmp_path: Path) -> None:
    from datetime import date

    with pytest.raises(EquitySourceError, match="pass a later --start"):
        _bars(
            tmp_path,
            FakeBars(dividends=[], refuse_before="2024-10-16"),
            timeframes=("1d",),
            start=date(2010, 1, 1),
            now=NOW,
        )


def test_the_download_command_takes_timeframes_and_a_start_for_massive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ohlryn.application import equity_download

    monkeypatch.setenv("MASSIVE_API_KEY", SECRET)
    monkeypatch.setattr(
        "ohlryn.acquisition.massive.open_client", lambda policy: FakeBars(dividends=[])
    )
    monkeypatch.setattr("ohlryn.acquisition.massive.FREE_PLAN_BUDGET", UNBOUNDED)
    args = argparse.Namespace(
        source="massive",
        pair=["SPY"],
        data=tmp_path,
        full=False,
        timeframe=["1d", "1m"],
        start="2026-08-01",
    )

    assert equity_download.run_equity_download(args) == 0
    assert "4 bars" in capsys.readouterr().out
    assert source_file(tmp_path, "massive", "us", "1m", "SPY").is_file()
    assert source_file(tmp_path, "massive", "us", "1d", "SPY").is_file()


def test_a_full_refresh_from_a_start_keeps_what_was_stored_before_it(tmp_path: Path) -> None:
    from datetime import date

    publish_updates(
        [
            _bars(
                tmp_path,
                FakeBars(dividends=[]),
                timeframes=("1d",),
                start=date(2026, 8, 1),
                now=NOW,
            )
        ],
        tmp_path,
    )

    update = _bars(
        tmp_path,
        FakeBars(dividends=[]),
        timeframes=("1d",),
        start=date(2026, 8, 31),
        full=True,
        now=NOW,
    )

    assert update.bars["date"].dt.strftime("%Y-%m-%d").tolist() == [
        "2026-08-27",
        "2026-08-28",
        "2026-08-31",
        "2026-09-01",
    ]
    assert not any("drops them" in note for note in update.notes)


@pytest.mark.parametrize("timeframe", ["2d", "1w"])
def test_bars_longer_than_a_day_are_refused(tmp_path: Path, timeframe: str) -> None:
    with pytest.raises(AcquisitionError, match="minutes, hours or 1d"):
        _bars(tmp_path, FakeBars(dividends=[]), timeframes=(timeframe,), now=NOW)


def test_a_start_without_a_timeframe_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from ohlryn.application import equity_download

    def unexpected_key_lookup(_source: str) -> None:
        pytest.fail("invalid download options must be rejected before looking up credentials")

    monkeypatch.setattr(equity_download, "resolve_source_key", unexpected_key_lookup)
    args = argparse.Namespace(
        source="massive",
        pair=["SPY"],
        data=tmp_path,
        full=False,
        timeframe=None,
        start="2026-01-01",
    )

    assert equity_download.run_equity_download(args) == 2
    assert "--start bounds the bars a --timeframe asks for" in capsys.readouterr().err


def test_a_bar_both_kept_and_restated_by_a_full_refresh_is_stored_once() -> None:
    from ohlryn.acquisition.equity_sources import merge_bar_history

    def frame(stamps: list[str], close: float) -> pd.DataFrame:
        days = pd.to_datetime(stamps, utc=True)
        return pd.DataFrame(
            {
                "date": days,
                **{c: [close] * len(days) for c in ("open", "high", "low", "close")},
                "volume": [1.0] * len(days),
            }
        )

    # The answer starts before the window's first instant (a post-market minute).
    stored = frame(["2026-01-05T23:30Z", "2026-01-06T00:30Z"], 1.0)
    fetched = frame(["2026-01-06T00:30Z", "2026-01-06T15:00Z"], 2.0)

    merged, _notes = merge_bar_history(
        stored, fetched, replace=True, keep_before=pd.Timestamp("2026-01-06T05:00Z")
    )

    assert merged["date"].is_unique
    assert merged["close"].tolist() == [1.0, 2.0, 2.0]
