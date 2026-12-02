"""Funding for a wide universe without spending the venue's allowance on it.

the ranking example's reference asked Binance ``fundingRate`` once per pair -- about 530
pairs against 500 requests per five minutes -- and was refused with 403 on
every refresh. The endpoint answers for every symbol at once when asked
without one, so a refresh reads the current month once and splits it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pandas as pd
import pytest

from ohlryn.acquisition.binance import BinanceFundingBatch, download_binance_funding_rate
from ohlryn.acquisition.binance._series import (
    FundingPagesStalled,
    fetch_all_funding_rates,
)
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.transfer import RequestBudget, TransferPolicy, fetch

_NO_WAIT = TransferPolicy(max_attempts=3, initial_backoff=0, max_backoff=0)
_START = datetime(2026, 9, 1, tzinfo=UTC)
_END = datetime(2026, 9, 3, tzinfo=UTC)
_MS = 1000


def _settlements(symbols: tuple[str, ...], start: datetime, end: datetime) -> list[dict]:
    """Every 8h settlement for these symbols, oldest first, venue order."""

    rows = []
    at = start
    while at <= end:
        for index, symbol in enumerate(symbols):
            rows.append(
                {
                    "symbol": symbol,
                    "fundingTime": int(at.timestamp() * _MS),
                    "fundingRate": f"0.000{index + 1}",
                    "markPrice": "1",
                }
            )
        at += timedelta(hours=8)
    return rows


class _Venue:
    """A Binance that pages ``fundingRate`` the way the real one does."""

    def __init__(self, rows: list[dict], *, status: int = 200) -> None:
        self.rows = rows
        self.status = status
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json={"symbols": []})
        if request.url.host == "data.binance.vision":
            return httpx.Response(404)
        if self.status != 200:
            return httpx.Response(self.status, json={"code": -1003, "msg": "Too many"})
        params = request.url.params
        start, end = int(params["startTime"]), int(params["endTime"])
        limit = int(params["limit"])
        matching = [
            row
            for row in self.rows
            if start <= row["fundingTime"] <= end
            and ("symbol" not in params or row["symbol"] == params["symbol"])
        ]
        return httpx.Response(200, json=matching[:limit])

    def funding_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == "/fapi/v1/fundingRate"]


def test_one_bulk_read_matches_reading_every_symbol_on_its_own(monkeypatch) -> None:
    from ohlryn.acquisition.binance import _series

    monkeypatch.setattr(_series, "_FUNDING_PAGE_SIZE", 5)
    symbols = ("S0USDT", "S1USDT", "S2USDT")
    venue = _Venue(_settlements(symbols, _START, _END))
    with httpx.Client(transport=httpx.MockTransport(venue.handle)) as client:
        bulk = fetch_all_funding_rates(client, start=_START, end=_END, policy=_NO_WAIT)
    # Pages of five over three symbols per instant: every page ends part-way
    # through an instant, and the next starts at that instant again, so rows
    # repeat on the wire and must not repeat here.
    assert {symbol: len(rows) for symbol, rows in bulk.items()} == dict.fromkeys(symbols, 7)
    assert len(venue.funding_requests()) > 4
    assert all("symbol" not in r.url.params for r in venue.funding_requests())
    for symbol, rows in bulk.items():
        expected = [row for row in venue.rows if row["symbol"] == symbol]
        assert rows == expected


def test_a_full_page_at_one_instant_is_refused_rather_than_skipped(monkeypatch) -> None:
    from ohlryn.acquisition.binance import _series

    monkeypatch.setattr(_series, "_FUNDING_PAGE_SIZE", 3)
    symbols = tuple(f"S{i}USDT" for i in range(7))
    venue = _Venue(_settlements(symbols, _START, _START))
    with (
        httpx.Client(transport=httpx.MockTransport(venue.handle)) as client,
        pytest.raises(FundingPagesStalled),
    ):
        fetch_all_funding_rates(client, start=_START, end=_END, policy=_NO_WAIT)


def _download(batch_or_none, pair: str, tmp_path: Path, client) -> object:
    if batch_or_none is None:
        return download_binance_funding_rate(
            pair,
            start=_START,
            end=_END,
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=_END,
            client=client,
        )
    return batch_or_none.download(pair, start=_START, end=_END, data_dir=tmp_path, as_of=_END)


def test_a_batch_reads_the_tail_once_for_every_pair_and_agrees_with_each(tmp_path: Path) -> None:
    symbols = ("AUSDT", "BUSDT", "CUSDT")
    pairs = ("A/USDT:USDT", "B/USDT:USDT", "C/USDT:USDT")
    rows = _settlements(symbols, _START, _END)

    single = _Venue(rows)
    with httpx.Client(transport=httpx.MockTransport(single.handle)) as client:
        expected = {
            pair: _download(None, pair, tmp_path / "single", client).frame for pair in pairs
        }

    shared = _Venue(rows)
    with httpx.Client(transport=httpx.MockTransport(shared.handle)) as client:
        batch = BinanceFundingBatch(policy=_NO_WAIT, client=client)
        results = {pair: _download(batch, pair, tmp_path / "batch", client) for pair in pairs}

    for pair in pairs:
        assert results[pair].complete
        pd.testing.assert_frame_equal(results[pair].frame, expected[pair])
    assert len(single.funding_requests()) == 3
    assert len(shared.funding_requests()) == 1
    exchange_info = [r for r in shared.requests if r.url.path == "/fapi/v1/exchangeInfo"]
    assert len(exchange_info) == 1


def test_a_refused_bulk_read_is_not_asked_again_for_the_next_pair(tmp_path: Path) -> None:
    venue = _Venue([], status=403)
    with httpx.Client(transport=httpx.MockTransport(venue.handle)) as client:
        batch = BinanceFundingBatch(policy=_NO_WAIT, client=client)
        first = _download(batch, "A/USDT:USDT", tmp_path, client)
        second = _download(batch, "B/USDT:USDT", tmp_path, client)

    assert not first.complete and not second.complete
    # One request in all: a 403 is not retried, and the batch remembers it.
    assert len(venue.funding_requests()) == 1


def test_a_403_is_raised_at_once_and_a_budget_counts_the_attempt() -> None:
    calls = []

    class Counting(RequestBudget):
        def acquire(self) -> None:
            calls.append(1)

    venue = _Venue([], status=403)
    with (
        httpx.Client(transport=httpx.MockTransport(venue.handle)) as client,
        pytest.raises(AcquisitionError, match="HTTP 403"),
    ):
        fetch(
            client,
            "https://fapi.binance.com/fapi/v1/fundingRate",
            policy=_NO_WAIT,
            params={"startTime": 0, "endTime": 1, "limit": 1},
            budget=Counting(1, 1.0),
        )
    assert len(venue.requests) == 1
    assert calls == [1]


def test_a_request_budget_waits_out_its_window() -> None:
    now = [0.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    budget = RequestBudget(2, 10.0, clock=lambda: now[0], sleep=sleep)
    budget.acquire()
    now[0] = 3.0
    budget.acquire()
    budget.acquire()  # the third in ten seconds waits for the first to leave

    assert slept == [7.0]
    assert now[0] == 10.0


def _funding_archive(month_start: datetime, month_end: datetime, name: str) -> bytes:
    import io
    import zipfile

    lines = ["calc_time,funding_interval_hours,last_funding_rate"]
    at = month_start
    while at < month_end:
        lines.append(f"{int(at.timestamp() * _MS)},8,0.0001")
        at += timedelta(hours=8)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as published:
        published.writestr(name.removesuffix(".zip") + ".csv", "\n".join(lines) + "\n")
    return buffer.getvalue()


class _ArchivedVenue(_Venue):
    """Months before September are in the archive; September only over REST."""

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "data.binance.vision":
            self.requests.append(request)
            name = request.url.path.rsplit("/", 1)[-1]
            year, month = name.removesuffix(".zip").rsplit("-", 2)[-2:]
            first = datetime(int(year), int(month), 1, tzinfo=UTC)
            following = datetime(
                first.year + first.month // 12, first.month % 12 + 1, 1, tzinfo=UTC
            )
            if following > datetime(2026, 9, 1, tzinfo=UTC):
                return httpx.Response(404)
            return httpx.Response(200, content=_funding_archive(first, following, name))
        return super().handle(request)


def test_a_pair_first_asked_for_mid_month_reads_its_history_from_the_archive(
    tmp_path: Path,
) -> None:
    """Archives are whole months; a start on the 14th used to plan none at all.

    Every pair's first funding read starts at its first candle, which is almost
    never the first of a month -- so its whole history went over REST, and in a
    bulk batch the whole market's history with it.
    """

    start = datetime(2026, 7, 14, 8, tzinfo=UTC)
    end = datetime(2026, 9, 3, tzinfo=UTC)
    venue = _ArchivedVenue(_settlements(("AUSDT",), datetime(2026, 9, 1, tzinfo=UTC), end))
    with httpx.Client(transport=httpx.MockTransport(venue.handle)) as client:
        result = download_binance_funding_rate(
            "A/USDT:USDT",
            start=start,
            end=end,
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=end,
            client=client,
            verify_checksums=False,
        )

    assert result.complete
    rest = venue.funding_requests()
    # REST starts right after the archive's last August settlement, not in July.
    after_archive = int(datetime(2026, 8, 31, 16, tzinfo=UTC).timestamp() * _MS)
    assert rest and all(int(r.url.params["startTime"]) > after_archive for r in rest)
    assert result.frame["date"].min() == pd.Timestamp(start)
    assert result.frame["date"].max() == pd.Timestamp(end)


def test_a_batch_reads_a_long_tail_and_a_symbol_it_did_not_hear_from_on_their_own(
    tmp_path: Path,
) -> None:
    rows = _settlements(("AUSDT",), _START, _END)
    venue = _Venue(rows)
    with httpx.Client(transport=httpx.MockTransport(venue.handle)) as client:
        batch = BinanceFundingBatch(policy=_NO_WAIT, client=client)
        present = _download(batch, "A/USDT:USDT", tmp_path, client)
        # Bulk heard nothing from B across two days: its own read decides.
        absent = _download(batch, "B/USDT:USDT", tmp_path, client)
        # A tail from long before the archive's horizon is one pair's gap.
        long = batch.download(
            "A/USDT:USDT",
            start=_END - timedelta(days=90),
            end=_END,
            data_dir=tmp_path / "long",
            as_of=_END,
        )

    assert present.complete and absent.complete and long.complete
    symbols = [r.url.params.get("symbol") for r in venue.funding_requests()]
    assert symbols.count(None) == 1  # the one bulk read
    assert "BUSDT" in symbols and "AUSDT" in symbols


def test_a_first_month_the_archive_lacks_does_not_pull_rest_back_before_the_start(
    tmp_path: Path,
) -> None:
    class JulyMissing(_ArchivedVenue):
        def handle(self, request: httpx.Request) -> httpx.Response:
            if request.url.host == "data.binance.vision" and "2026-07" in request.url.path:
                self.requests.append(request)
                return httpx.Response(404)
            return super().handle(request)

    start = datetime(2026, 7, 14, 8, tzinfo=UTC)
    end = datetime(2026, 9, 3, tzinfo=UTC)
    venue = JulyMissing(_settlements(("AUSDT",), start, end))
    with httpx.Client(transport=httpx.MockTransport(venue.handle)) as client:
        download_binance_funding_rate(
            "A/USDT:USDT",
            start=start,
            end=end,
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=end,
            client=client,
            verify_checksums=False,
        )

    # July's hole is read over REST from the start asked for, not from July 1st.
    first = min(int(r.url.params["startTime"]) for r in venue.funding_requests())
    assert first == int(start.timestamp() * _MS)


def test_a_403_on_one_symbol_s_own_read_stops_the_batch_asking_again(tmp_path: Path) -> None:
    class RefusesSymbols(_Venue):
        def handle(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/fapi/v1/fundingRate" and "symbol" in request.url.params:
                self.requests.append(request)
                return httpx.Response(403, json={"code": -1003, "msg": "banned"})
            return super().handle(request)

    venue = RefusesSymbols(_settlements(("AUSDT",), _START, _END))
    with httpx.Client(transport=httpx.MockTransport(venue.handle)) as client:
        batch = BinanceFundingBatch(policy=_NO_WAIT, client=client)
        results = [
            _download(batch, pair, tmp_path, client)
            for pair in ("A/USDT:USDT", "B/USDT:USDT", "C/USDT:USDT")
        ]

    assert [result.complete for result in results] == [True, False, False]
    symbols = [r.url.params.get("symbol") for r in venue.funding_requests()]
    assert symbols == [None, "BUSDT"]  # C is not asked after B's refusal


def test_a_request_budget_spaces_its_calls_evenly() -> None:
    now = [0.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    budget = RequestBudget(200, 300.0, spacing=1.5, clock=lambda: now[0], sleep=sleep)
    for _ in range(3):
        budget.acquire()

    # Not three at once: a burst is what the venue's firewall refused.
    assert slept == [1.5, 1.5]


def test_a_delisted_pair_s_old_tail_is_read_alone_not_by_widening_the_bulk_window(
    tmp_path: Path,
) -> None:
    """A delisted pair's tail is short but years old.

    Measured against its own end it looked recent, so the bulk window was
    widened back to it -- to 2022, for the ranking example's first refresh -- and the whole
    market's history was read for one pair until Binance refused with 403.
    """

    now = _END
    retired_start, retired_end = (
        datetime(2026, 1, 31, 20, tzinfo=UTC),
        datetime(2026, 2, 7, tzinfo=UTC),
    )
    rows = _settlements(("AUSDT",), _START, now) + _settlements(
        ("GONEUSDT",), retired_start, retired_end
    )
    venue = _Venue(rows)
    with httpx.Client(transport=httpx.MockTransport(venue.handle)) as client:
        batch = BinanceFundingBatch(policy=_NO_WAIT, client=client)
        active = batch.download("A/USDT:USDT", start=_START, end=now, data_dir=tmp_path, as_of=now)
        retired = batch.download(
            "GONE/USDT:USDT",
            start=retired_start,
            end=retired_end,
            data_dir=tmp_path,
            as_of=now,
        )

    assert active.complete and retired.complete
    bulk = [r for r in venue.funding_requests() if "symbol" not in r.url.params]
    assert min(int(r.url.params["startTime"]) for r in bulk) >= int(_START.timestamp() * _MS)
    assert [r.url.params.get("symbol") for r in venue.funding_requests()][-1] == "GONEUSDT"


def test_a_month_long_tail_is_read_symbol_by_symbol_in_light_pages(tmp_path: Path) -> None:
    """Bulk is for the daily increment; a month is read in light pages instead.

    From a test environment, a stream of 1000-row funding reads was refused by the load
    balancer for about ten minutes while reads of 200 rows still passed. A day
    of every symbol is about six bulk pages; a month is about 170.
    """

    month_start, as_of = datetime(2026, 9, 1, tzinfo=UTC), datetime(2026, 9, 29, tzinfo=UTC)
    venue = _Venue(_settlements(("AUSDT", "BUSDT"), month_start, as_of))
    with httpx.Client(transport=httpx.MockTransport(venue.handle)) as client:
        batch = BinanceFundingBatch(policy=_NO_WAIT, client=client)
        results = [
            batch.download(pair, start=month_start, end=as_of, data_dir=tmp_path, as_of=as_of)
            for pair in ("A/USDT:USDT", "B/USDT:USDT")
        ]

    assert all(result.complete for result in results)
    assert all(len(result.frame) == 85 for result in results)
    requests = venue.funding_requests()
    assert all("symbol" in r.url.params for r in requests)
    assert {r.url.params["limit"] for r in requests} == {"200"}
