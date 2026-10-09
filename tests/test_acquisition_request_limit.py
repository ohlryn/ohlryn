"""A klines request asks for the candles its window can hold, not for a full page.

Binance bills a futures klines request by its ``limit`` (1 for two candles, 10
for 1500), and a daily refresh is mostly a tail of one or two candles across
hundreds of symbols on an IP the live bots share. The limit is therefore sized
to the window, on every venue, through one helper.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pandas as pd
import pytest
from _binance_fixtures import FakeBinance
from _venue_fixtures import recording

from ohlryn.acquisition import TransferPolicy, download_binance_candles
from ohlryn.acquisition.binance import BinanceCandleBatch
from ohlryn.acquisition.binance._rest import FUTURES_KLINES_URL, fetch_klines
from ohlryn.acquisition.bybit import (
    MAX_CANDLES_PER_REQUEST,
    BybitCategory,
    download_bybit_candles,
    read_klines,
)
from ohlryn.acquisition.coverage import ensure_candle_coverage
from ohlryn.acquisition.pipeline import window_candle_limit

_NO_WAIT = TransferPolicy(initial_backoff=0.0, max_backoff=0.0)
_DAY = timedelta(days=1)
_HOUR = timedelta(hours=1)
_MARCH_1 = datetime(2025, 3, 1, tzinfo=UTC)


def _limits(requests: list[httpx.Request]) -> list[int]:
    return [int(request.url.params["limit"]) for request in requests]


# --------------------------------------------------------------------------
# The helper
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        (_MARCH_1, _MARCH_1, 1),
        (_MARCH_1, _MARCH_1 + _DAY, 2),
        (_MARCH_1, _MARCH_1 + 1499 * _DAY, 1500),
        (_MARCH_1, _MARCH_1 + 2000 * _DAY, 1500),
        # Off the candle grid the window can hold fewer candles than the
        # formula says, never more: 00:30..02:30 holds 01:00 and 02:00.
        (_MARCH_1 + timedelta(minutes=30), _MARCH_1 + timedelta(hours=2, minutes=30), 3),
    ],
)
def test_the_limit_is_the_most_candles_the_window_can_hold(
    start: datetime, end: datetime, expected: int
) -> None:
    timeframe = _HOUR if expected == 3 else _DAY
    assert window_candle_limit(start, end, timeframe=timeframe, ceiling=1500) == expected


def test_an_inverted_window_still_asks_for_a_valid_limit() -> None:
    assert window_candle_limit(_MARCH_1 + _DAY, _MARCH_1, timeframe=_DAY, ceiling=1500) == 1


# --------------------------------------------------------------------------
# Binance
# --------------------------------------------------------------------------


def test_a_binance_tail_of_two_candles_asks_for_two() -> None:
    fake = FakeBinance(
        archives={},
        checksums={},
        klines_first=_MARCH_1,
        klines_last=_MARCH_1 + 10 * _DAY,
    )

    with fake.client() as client:
        frame = fetch_klines(
            client,
            url=FUTURES_KLINES_URL,
            symbol="BTCUSDT",
            interval="1d",
            start=_MARCH_1 + 8 * _DAY,
            end=_MARCH_1 + 9 * _DAY,
            timeframe=_DAY,
            page_size=1500,
            policy=_NO_WAIT,
        )

    assert fake.requests is not None
    assert _limits(fake.requests) == [2]
    assert len(frame) == 2


def test_a_binance_gap_beyond_one_page_is_paged_and_the_remainder_is_sized() -> None:
    fake = FakeBinance(
        archives={},
        checksums={},
        klines_first=_MARCH_1,
        klines_last=_MARCH_1 + timedelta(hours=1999),
        klines_step=_HOUR,
    )

    with fake.client() as client:
        frame = fetch_klines(
            client,
            url=FUTURES_KLINES_URL,
            symbol="BTCUSDT",
            interval="1h",
            start=_MARCH_1,
            end=_MARCH_1 + timedelta(hours=1999),
            timeframe=_HOUR,
            page_size=1500,
            policy=_NO_WAIT,
        )

    assert fake.requests is not None
    assert _limits(fake.requests) == [1500, 500]
    assert len(frame) == 2000
    assert frame["date"].is_unique


def test_a_rerun_overwrites_the_last_stored_binance_candle_and_stays_small(
    tmp_path: Path,
) -> None:
    # The last stored candle is requested again so one saved before it closed
    # is corrected. Asking for fewer candles must not turn that into a skip.
    pair = "BTC/USDT:USDT"
    fake = FakeBinance(
        archives={},
        checksums={},
        klines_first=_MARCH_1,
        klines_last=_MARCH_1 + 9 * _DAY,
    )
    with fake.client() as client:
        download_binance_candles(
            pair,
            "1d",
            start=_MARCH_1,
            end=_MARCH_1 + 9 * _DAY,
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=_MARCH_1 + 9 * _DAY,
            client=client,
        )

    corrected = FakeBinance(
        archives={},
        checksums={},
        klines_first=_MARCH_1,
        klines_last=_MARCH_1 + 10 * _DAY,
    )

    def correcting(request: httpx.Request) -> httpx.Response:
        response = corrected.handle(request)
        if request.url.path != "/fapi/v1/klines":
            return response
        rows = json.loads(response.content)
        for row in rows:
            row[2], row[4] = "300.00", "250.00"
        return httpx.Response(200, json=rows)

    with httpx.Client(transport=httpx.MockTransport(correcting)) as client:
        result = download_binance_candles(
            pair,
            "1d",
            start=_MARCH_1,
            end=_MARCH_1 + 10 * _DAY,
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=_MARCH_1 + 10 * _DAY,
            client=client,
        )

    assert corrected.requests is not None
    klines = [r for r in corrected.requests if r.url.path == "/fapi/v1/klines"]
    # Resumed at the last stored candle (day 8) through the requested end (day
    # 10, still forming and dropped afterwards): three candles, not a page.
    assert _limits(klines) == [3]
    closes = result.frame.set_index("date")["close"]
    assert closes[pd.Timestamp(_MARCH_1 + 8 * _DAY)] == 250.0
    assert closes[pd.Timestamp(_MARCH_1 + 7 * _DAY)] == 100.5
    assert len(result.frame) == 10  # day 10 is still forming


# --------------------------------------------------------------------------
# Bybit
# --------------------------------------------------------------------------


def _bybit_row(open_time: datetime) -> list[str]:
    return [str(int(open_time.timestamp() * 1000)), "100", "101", "99", "100.5", "10", "1000"]


def _bybit_answering_like_the_venue(grid: timedelta, *, first: datetime, last: datetime):
    """Candles on ``grid``; a window larger than ``limit`` comes from its newest end."""

    def handle(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        start, end, limit = int(params["start"]), int(params["end"]), int(params["limit"])
        in_window = []
        moment = first
        while moment <= last:
            if start <= int(moment.timestamp() * 1000) <= end:
                in_window.append(moment)
            moment += grid
        newest_first = [_bybit_row(m) for m in reversed(in_window)][:limit]
        return httpx.Response(
            200, json={"retCode": 0, "retMsg": "OK", "result": {"list": newest_first}}
        )

    return handle


def test_a_bybit_tail_of_two_candles_asks_for_two() -> None:
    client, seen = recording(
        _bybit_answering_like_the_venue(_DAY, first=_MARCH_1, last=_MARCH_1 + 9 * _DAY)
    )
    with client:
        frame = read_klines(
            client,
            symbol="BTCUSDT",
            category=BybitCategory.SPOT,
            interval="D",
            timeframe=_DAY,
            start=_MARCH_1 + 8 * _DAY,
            end=_MARCH_1 + 9 * _DAY,
            policy=_NO_WAIT,
        )

    assert _limits(seen) == [2]
    assert len(frame) == 2


def test_a_bybit_window_off_the_grid_loses_no_candle_to_the_limit() -> None:
    # 00:30..02:30 holds the 01:00 and 02:00 candles. The venue answers an
    # over-small limit from the newest end, so an under-count would drop 01:00.
    client, seen = recording(
        _bybit_answering_like_the_venue(_HOUR, first=_MARCH_1, last=_MARCH_1 + 10 * _HOUR)
    )
    with client:
        frame = read_klines(
            client,
            symbol="BTCUSDT",
            category=BybitCategory.SPOT,
            interval="60",
            timeframe=_HOUR,
            start=_MARCH_1 + timedelta(minutes=30),
            end=_MARCH_1 + timedelta(hours=2, minutes=30),
            policy=_NO_WAIT,
        )

    assert _limits(seen) == [3]
    assert list(frame["date"]) == [
        pd.Timestamp(_MARCH_1 + _HOUR),
        pd.Timestamp(_MARCH_1 + 2 * _HOUR),
    ]


def test_bybit_windows_beyond_the_ceiling_are_sized_and_complete(tmp_path: Path) -> None:
    hours = 2300
    last = _MARCH_1 + timedelta(hours=hours - 1)
    client, seen = recording(_bybit_answering_like_the_venue(_HOUR, first=_MARCH_1, last=last))
    with client:
        result = download_bybit_candles(
            "BTC/USDT",
            "1h",
            start=_MARCH_1,
            end=last,
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=last + _DAY,
            client=client,
        )

    limits = _limits(seen)
    assert limits[0] == MAX_CANDLES_PER_REQUEST
    assert max(limits) <= MAX_CANDLES_PER_REQUEST
    assert limits[-1] < MAX_CANDLES_PER_REQUEST
    assert len(result.frame) == hours
    assert result.frame["date"].is_unique


# --------------------------------------------------------------------------
# One client and one exchangeInfo per refresh
# --------------------------------------------------------------------------

_PAIRS = ("AAA/USDT:USDT", "BBB/USDT:USDT", "CCC/USDT:USDT", "DDD/USDT:USDT")


def _exchange_info_requests(requests: list[httpx.Request]) -> list[httpx.Request]:
    return [r for r in requests if r.url.path == "/fapi/v1/exchangeInfo"]


def test_a_candle_batch_reads_exchange_info_once_however_many_pairs_it_serves(
    tmp_path: Path,
) -> None:
    fake = FakeBinance(
        archives={},
        checksums={},
        klines_first=_MARCH_1,
        klines_last=_MARCH_1 + 9 * _DAY,
    )

    with fake.client() as client:
        batch = BinanceCandleBatch(policy=_NO_WAIT, client=client)
        for pair in _PAIRS:
            # The shape coverage calls a downloader with.
            ensure_candle_coverage(
                pair,
                "1d",
                data_dir=tmp_path,
                venue="binance",
                as_of=_MARCH_1 + 9 * _DAY,
                start=_MARCH_1,
                download=batch.download,
            )

    assert fake.requests is not None
    assert len(_exchange_info_requests(fake.requests)) == 1
    assert len([r for r in fake.requests if r.url.path == "/fapi/v1/klines"]) == len(_PAIRS)


def test_an_exchange_info_failure_is_asked_once_and_leaves_the_candles_downloadable(
    tmp_path: Path,
) -> None:
    fake = FakeBinance(
        archives={},
        checksums={},
        klines_first=_MARCH_1,
        klines_last=_MARCH_1 + 9 * _DAY,
    )

    def failing_exchange_info(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/exchangeInfo":
            assert fake.requests is not None
            fake.requests.append(request)
            return httpx.Response(500)
        return fake.handle(request)

    with httpx.Client(transport=httpx.MockTransport(failing_exchange_info)) as client:
        batch = BinanceCandleBatch(
            policy=TransferPolicy(max_attempts=1, initial_backoff=0.0, max_backoff=0.0),
            client=client,
        )
        results = [
            batch.download(
                pair,
                "1d",
                start=_MARCH_1,
                end=_MARCH_1 + 9 * _DAY,
                data_dir=tmp_path,
                as_of=_MARCH_1 + 10 * _DAY,
            )
            for pair in _PAIRS
        ]

    assert fake.requests is not None
    assert len(_exchange_info_requests(fake.requests)) == 1
    assert all(len(result.frame) == 10 for result in results)
    assert all(result.availability is None for result in results)


def test_a_batch_it_did_not_open_the_client_for_leaves_that_client_open() -> None:
    fake = FakeBinance(archives={}, checksums={})
    client = fake.client()

    with BinanceCandleBatch(policy=_NO_WAIT, client=client):
        pass

    assert not client.is_closed
    client.close()


def test_a_batch_that_downloads_nothing_never_opens_a_client(monkeypatch) -> None:
    # A refresh whose plans all skip must not need the optional httpx extra.
    from ohlryn.acquisition import binance as binance_module

    def refuse(_policy):  # pragma: no cover - failing is the point
        raise AssertionError("a client was opened without a download")

    monkeypatch.setattr(binance_module, "open_client", refuse)

    with BinanceCandleBatch():
        pass


def test_a_batch_opens_one_client_for_all_its_downloads_and_closes_it(
    tmp_path: Path, monkeypatch
) -> None:
    from ohlryn.acquisition import binance as binance_module

    fake = FakeBinance(
        archives={},
        checksums={},
        klines_first=_MARCH_1,
        klines_last=_MARCH_1 + 9 * _DAY,
    )
    opened: list[httpx.Client] = []

    def open_one(_policy):
        opened.append(fake.client())
        return opened[-1]

    monkeypatch.setattr(binance_module, "open_client", open_one)

    with BinanceCandleBatch(policy=_NO_WAIT) as batch:
        for pair in _PAIRS:
            batch.download(
                pair,
                "1d",
                start=_MARCH_1,
                end=_MARCH_1 + 9 * _DAY,
                data_dir=tmp_path,
                as_of=_MARCH_1 + 10 * _DAY,
            )

    (client,) = opened
    assert client.is_closed
