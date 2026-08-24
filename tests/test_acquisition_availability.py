"""Source-published availability boundaries own acquisition completeness."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pandas as pd
import pytest

from ohlryn.acquisition import (
    TransferPolicy,
    download_binance_funding_rate,
    download_bybit_candles,
    download_bybit_funding_rate,
    download_okx_candles,
    download_okx_funding_rate,
    resolve_candle_destination,
    resolve_series_destination,
    write_series,
)

_NO_WAIT = TransferPolicy(max_attempts=1, initial_backoff=0, max_backoff=0)


def _bybit_kline(open_time: datetime) -> list[str]:
    return [
        str(int(open_time.timestamp() * 1000)),
        "100",
        "101",
        "99",
        "100.5",
        "10",
        "1000",
    ]


def _okx_kline(open_time: datetime) -> list[str]:
    return [
        str(int(open_time.timestamp() * 1000)),
        "100",
        "101",
        "99",
        "100.5",
        "10",
        "10",
        "1000",
        "1",
    ]


def test_bybit_linear_launch_time_clamps_the_public_candle_download(
    tmp_path: Path,
) -> None:
    requested_start = datetime(2025, 3, 1, tzinfo=UTC)
    listed_at = datetime(2025, 3, 20, tzinfo=UTC)
    end = datetime(2025, 3, 22, tzinfo=UTC)
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v5/market/instruments-info":
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "retMsg": "OK",
                    "result": {
                        "list": [
                            {
                                "symbol": "BTCUSDT",
                                "launchTime": str(int(listed_at.timestamp() * 1000)),
                            }
                        ]
                    },
                },
            )
        start = datetime.fromtimestamp(int(request.url.params["start"]) / 1000, tz=UTC)
        last = datetime.fromtimestamp(int(request.url.params["end"]) / 1000, tz=UTC)
        rows = []
        cursor = max(start, listed_at)
        while cursor <= last:
            rows.append(_bybit_kline(cursor))
            cursor += timedelta(days=1)
        return httpx.Response(
            200,
            json={"retCode": 0, "retMsg": "OK", "result": {"list": list(reversed(rows))}},
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = download_bybit_candles(
            "BTC/USDT:USDT",
            "1d",
            start=requested_start,
            end=end,
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=end + timedelta(days=1),
            client=client,
        )

    kline_requests = [request for request in requests if request.url.path == "/v5/market/kline"]
    assert min(int(request.url.params["start"]) for request in kline_requests) == int(
        listed_at.timestamp() * 1000
    )
    assert result.remaining_gaps == ()
    assert result.complete
    assert result.availability is not None
    assert result.availability.available_from == listed_at


def test_an_interior_gap_after_launch_remains_incomplete(tmp_path: Path) -> None:
    requested_start = datetime(2025, 3, 1, tzinfo=UTC)
    listed_at = datetime(2025, 3, 20, tzinfo=UTC)
    first_candle = datetime(2025, 3, 21, tzinfo=UTC)
    missing = datetime(2025, 3, 22, tzinfo=UTC)
    end = datetime(2025, 3, 23, tzinfo=UTC)
    destination = resolve_candle_destination(
        "BTC/USDT:USDT", "1d", data_dir=tmp_path, venue="bybit"
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "date": [pd.Timestamp("2024-01-01", tz="UTC")],
            "open": [100.0],
            "high": [101.0],
            "low": [99.0],
            "close": [100.5],
            "volume": [10.0],
        }
    ).to_feather(destination)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v5/market/instruments-info":
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "retMsg": "OK",
                    "result": {
                        "list": [
                            {
                                "symbol": "BTCUSDT",
                                "launchTime": str(int(listed_at.timestamp() * 1000)),
                            }
                        ]
                    },
                },
            )
        start = datetime.fromtimestamp(int(request.url.params["start"]) / 1000, tz=UTC)
        last = datetime.fromtimestamp(int(request.url.params["end"]) / 1000, tz=UTC)
        rows = []
        cursor = max(start, first_candle)
        while cursor <= last:
            if cursor != missing:
                rows.append(_bybit_kline(cursor))
            cursor += timedelta(days=1)
        return httpx.Response(
            200,
            json={"retCode": 0, "retMsg": "OK", "result": {"list": list(reversed(rows))}},
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = download_bybit_candles(
            "BTC/USDT:USDT",
            "1d",
            start=requested_start,
            end=end,
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=end + timedelta(days=1),
            client=client,
        )

    assert result.leading_shortfall == ((listed_at, first_candle - timedelta(days=1)))
    assert result.remaining_gaps == ((missing, missing),)
    assert not result.complete


@pytest.mark.parametrize("with_unrelated_stored", [False, True])
def test_an_empty_candle_response_remains_incomplete_after_launch(
    tmp_path: Path,
    with_unrelated_stored: bool,
) -> None:
    requested_start = datetime(2025, 3, 1, tzinfo=UTC)
    listed_at = datetime(2025, 3, 20, tzinfo=UTC)
    end = datetime(2025, 3, 22, tzinfo=UTC)
    if with_unrelated_stored:
        destination = resolve_candle_destination(
            "BTC/USDT:USDT", "1d", data_dir=tmp_path, venue="bybit"
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(
            {
                "date": [pd.Timestamp("2024-01-01", tz="UTC")],
                "open": [100.0],
                "high": [101.0],
                "low": [99.0],
                "close": [100.5],
                "volume": [10.0],
            }
        ).to_feather(destination)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v5/market/instruments-info":
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "retMsg": "OK",
                    "result": {
                        "list": [
                            {
                                "symbol": "BTCUSDT",
                                "launchTime": str(int(listed_at.timestamp() * 1000)),
                            }
                        ]
                    },
                },
            )
        return httpx.Response(
            200,
            json={"retCode": 0, "retMsg": "OK", "result": {"list": []}},
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = download_bybit_candles(
            "BTC/USDT:USDT",
            "1d",
            start=requested_start,
            end=end,
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=end + timedelta(days=1),
            client=client,
        )

    if with_unrelated_stored:
        assert result.frame["date"].max() < pd.Timestamp(listed_at)
    else:
        assert result.frame.empty
    assert result.leading_shortfall is None
    assert result.remaining_gaps == ((listed_at, end),)
    assert not result.complete


def test_okx_list_time_clamps_the_public_candle_download(tmp_path: Path) -> None:
    requested_start = datetime(2025, 3, 1, tzinfo=UTC)
    listed_at = datetime(2025, 3, 20, tzinfo=UTC)
    end = datetime(2025, 3, 22, tzinfo=UTC)
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v5/public/instruments":
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "msg": "",
                    "data": [
                        {
                            "instId": "BTC-USDT-SWAP",
                            "instType": "SWAP",
                            "listTime": str(int(listed_at.timestamp() * 1000)),
                        }
                    ],
                },
            )
        rows = [_okx_kline(listed_at + timedelta(days=offset)) for offset in range(3)]
        return httpx.Response(200, json={"code": "0", "msg": "", "data": list(reversed(rows))})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = download_okx_candles(
            "BTC/USDT:USDT",
            "1d",
            start=requested_start,
            end=end,
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=end + timedelta(days=1),
            client=client,
        )

    candle_requests = [
        request for request in requests if request.url.path == "/api/v5/market/history-candles"
    ]
    assert min(int(request.url.params["before"]) for request in candle_requests) == int(
        (listed_at - timedelta(days=1)).timestamp() * 1000
    )
    assert result.remaining_gaps == ()
    assert result.complete
    assert result.availability is not None
    assert result.availability.available_from == listed_at


def test_bybit_funding_uses_the_same_launch_boundary_for_its_request(
    tmp_path: Path,
) -> None:
    requested_start = datetime(2025, 3, 1, tzinfo=UTC)
    listed_at = datetime(2025, 3, 20, tzinfo=UTC)
    end = datetime(2025, 3, 22, tzinfo=UTC)
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v5/market/instruments-info":
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "retMsg": "OK",
                    "result": {
                        "list": [
                            {
                                "symbol": "BTCUSDT",
                                "launchTime": str(int(listed_at.timestamp() * 1000)),
                            }
                        ]
                    },
                },
            )
        return httpx.Response(
            200,
            json={"retCode": 0, "retMsg": "OK", "result": {"list": []}},
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = download_bybit_funding_rate(
            "BTC/USDT:USDT",
            start=requested_start,
            end=end,
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=end,
            client=client,
        )

    funding_requests = [
        request for request in requests if request.url.path == "/v5/market/funding/history"
    ]
    assert len(funding_requests) == 1
    assert int(funding_requests[0].url.params["startTime"]) == int(listed_at.timestamp() * 1000)
    assert result.complete
    assert result.availability is not None
    assert result.availability.available_from == listed_at


def test_binance_funding_uses_the_same_onboard_boundary_for_its_request(
    tmp_path: Path,
) -> None:
    requested_start = datetime(2025, 3, 1, tzinfo=UTC)
    listed_at = datetime(2025, 3, 20, tzinfo=UTC)
    end = datetime(2025, 3, 22, tzinfo=UTC)
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(
                200,
                json={
                    "symbols": [
                        {
                            "symbol": "BTCUSDT",
                            "onboardDate": int(listed_at.timestamp() * 1000),
                        }
                    ]
                },
            )
        if request.url.host == "data.binance.vision":
            return httpx.Response(404)
        return httpx.Response(200, json=[])

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = download_binance_funding_rate(
            "BTC/USDT:USDT",
            start=requested_start,
            end=end,
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=end,
            client=client,
        )

    funding_requests = [
        request for request in requests if request.url.path == "/fapi/v1/fundingRate"
    ]
    assert len(funding_requests) == 1
    assert int(funding_requests[0].url.params["startTime"]) == int(listed_at.timestamp() * 1000)
    assert result.complete
    assert result.availability is not None
    assert result.availability.available_from == listed_at


def test_binance_funding_resumes_after_stored_data_when_request_predates_listing(
    tmp_path: Path,
) -> None:
    requested_start = datetime(2025, 3, 1, tzinfo=UTC)
    listed_at = datetime(2025, 3, 20, tzinfo=UTC)
    stored_at = datetime(2025, 3, 21, tzinfo=UTC)
    end = datetime(2025, 3, 22, tzinfo=UTC)
    destination = resolve_series_destination(
        "BTC/USDT:USDT",
        "8h",
        "funding_rate",
        data_dir=tmp_path,
        venue="binance",
    )
    write_series(
        pd.DataFrame({"date": [stored_at], "funding_rate": [0.0001]}),
        destination,
        kind="funding_rate",
        timeframe="8h",
    )
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(
                200,
                json={
                    "symbols": [
                        {
                            "symbol": "BTCUSDT",
                            "onboardDate": int(listed_at.timestamp() * 1000),
                        }
                    ]
                },
            )
        if request.url.host == "data.binance.vision":
            return httpx.Response(404)
        return httpx.Response(200, json=[])

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        download_binance_funding_rate(
            "BTC/USDT:USDT",
            start=requested_start,
            end=end,
            data_dir=tmp_path,
            incremental=True,
            policy=_NO_WAIT,
            as_of=end,
            client=client,
        )

    funding_requests = [
        request for request in requests if request.url.path == "/fapi/v1/fundingRate"
    ]
    assert len(funding_requests) == 1
    assert int(funding_requests[0].url.params["startTime"]) == int(stored_at.timestamp() * 1000)


def test_bybit_funding_resumes_after_stored_data_when_request_predates_listing(
    tmp_path: Path,
) -> None:
    requested_start = datetime(2025, 3, 1, tzinfo=UTC)
    listed_at = datetime(2025, 3, 20, tzinfo=UTC)
    stored_at = datetime(2025, 3, 21, tzinfo=UTC)
    end = datetime(2025, 3, 22, tzinfo=UTC)
    destination = resolve_series_destination(
        "BTC/USDT:USDT",
        "8h",
        "funding_rate",
        data_dir=tmp_path,
        venue="bybit",
    )
    write_series(
        pd.DataFrame({"date": [stored_at], "funding_rate": [0.0001]}),
        destination,
        kind="funding_rate",
        timeframe="8h",
    )
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v5/market/instruments-info":
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "retMsg": "OK",
                    "result": {
                        "list": [
                            {
                                "symbol": "BTCUSDT",
                                "launchTime": str(int(listed_at.timestamp() * 1000)),
                            }
                        ]
                    },
                },
            )
        return httpx.Response(
            200,
            json={"retCode": 0, "retMsg": "OK", "result": {"list": []}},
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        download_bybit_funding_rate(
            "BTC/USDT:USDT",
            start=requested_start,
            end=end,
            data_dir=tmp_path,
            incremental=True,
            policy=_NO_WAIT,
            as_of=end,
            client=client,
        )

    funding_requests = [
        request for request in requests if request.url.path == "/v5/market/funding/history"
    ]
    assert len(funding_requests) == 1
    assert int(funding_requests[0].url.params["startTime"]) == int(stored_at.timestamp() * 1000)


def test_binance_incremental_funding_skips_a_window_already_covered_on_disk(
    tmp_path: Path,
) -> None:
    requested_start = datetime(2025, 3, 1, tzinfo=UTC)
    listed_at = datetime(2025, 3, 20, tzinfo=UTC)
    stored_at = datetime(2025, 3, 23, tzinfo=UTC)
    end = datetime(2025, 3, 22, tzinfo=UTC)
    destination = resolve_series_destination(
        "BTC/USDT:USDT",
        "8h",
        "funding_rate",
        data_dir=tmp_path,
        venue="binance",
    )
    write_series(
        pd.DataFrame({"date": [stored_at], "funding_rate": [0.0001]}),
        destination,
        kind="funding_rate",
        timeframe="8h",
    )
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(
                200,
                json={
                    "symbols": [
                        {
                            "symbol": "BTCUSDT",
                            "onboardDate": int(listed_at.timestamp() * 1000),
                        }
                    ]
                },
            )
        raise AssertionError(f"unexpected request for covered window: {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = download_binance_funding_rate(
            "BTC/USDT:USDT",
            start=requested_start,
            end=end,
            data_dir=tmp_path,
            incremental=True,
            policy=_NO_WAIT,
            as_of=end,
            client=client,
        )

    assert [request.url.path for request in requests] == ["/fapi/v1/exchangeInfo"]
    assert result.frame["date"].max() == pd.Timestamp(stored_at)


def test_okx_pre_listing_time_is_not_misreported_as_retention_loss(
    tmp_path: Path,
) -> None:
    requested_start = datetime(2026, 5, 1, tzinfo=UTC)
    listed_at = datetime(2026, 8, 1, tzinfo=UTC)
    end = datetime(2026, 8, 10, tzinfo=UTC)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v5/public/instruments":
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "msg": "",
                    "data": [
                        {
                            "instId": "BTC-USDT-SWAP",
                            "instType": "SWAP",
                            "listTime": str(int(listed_at.timestamp() * 1000)),
                        }
                    ],
                },
            )
        return httpx.Response(200, json={"code": "0", "msg": "", "data": []})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = download_okx_funding_rate(
            "BTC/USDT:USDT",
            start=requested_start,
            end=end,
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=end,
            client=client,
        )

    assert result.unavailable_segments == ()
    assert result.complete
    assert result.availability is not None
    assert result.availability.available_from == listed_at


def test_okx_retention_after_listing_remains_incomplete(tmp_path: Path) -> None:
    requested_start = datetime(2026, 5, 1, tzinfo=UTC)
    listed_at = datetime(2026, 1, 1, tzinfo=UTC)
    end = datetime(2026, 8, 10, tzinfo=UTC)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v5/public/instruments":
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "msg": "",
                    "data": [
                        {
                            "instId": "BTC-USDT-SWAP",
                            "instType": "SWAP",
                            "listTime": str(int(listed_at.timestamp() * 1000)),
                        }
                    ],
                },
            )
        return httpx.Response(200, json={"code": "0", "msg": "", "data": []})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = download_okx_funding_rate(
            "BTC/USDT:USDT",
            start=requested_start,
            end=end,
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=end,
            client=client,
        )

    assert len(result.unavailable_segments) == 1
    assert "three months" in result.unavailable_segments[0].reason
    assert not result.complete


def test_bybit_spot_without_listing_evidence_keeps_the_leading_shortfall(
    tmp_path: Path,
) -> None:
    requested_start = datetime(2025, 3, 1, tzinfo=UTC)
    first_retained = datetime(2025, 3, 20, tzinfo=UTC)
    end = datetime(2025, 3, 22, tzinfo=UTC)
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        start = datetime.fromtimestamp(int(request.url.params["start"]) / 1000, tz=UTC)
        last = datetime.fromtimestamp(int(request.url.params["end"]) / 1000, tz=UTC)
        rows = []
        cursor = max(start, first_retained)
        while cursor <= last:
            rows.append(_bybit_kline(cursor))
            cursor += timedelta(days=1)
        return httpx.Response(
            200,
            json={"retCode": 0, "retMsg": "OK", "result": {"list": list(reversed(rows))}},
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = download_bybit_candles(
            "BTC/USDT",
            "1d",
            start=requested_start,
            end=end,
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=end + timedelta(days=1),
            client=client,
        )

    assert all(request.url.path != "/v5/market/instruments-info" for request in requests)
    assert result.availability is None
    assert result.remaining_gaps == ((requested_start, first_retained - timedelta(days=1)),)
    assert not result.complete


def test_missing_linear_launch_time_fails_closed(tmp_path: Path) -> None:
    requested_start = datetime(2025, 3, 1, tzinfo=UTC)
    first_retained = datetime(2025, 3, 20, tzinfo=UTC)
    end = datetime(2025, 3, 22, tzinfo=UTC)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v5/market/instruments-info":
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "retMsg": "OK",
                    "result": {"list": [{"symbol": "BTCUSDT"}]},
                },
            )
        start = datetime.fromtimestamp(int(request.url.params["start"]) / 1000, tz=UTC)
        last = datetime.fromtimestamp(int(request.url.params["end"]) / 1000, tz=UTC)
        rows = []
        cursor = max(start, first_retained)
        while cursor <= last:
            rows.append(_bybit_kline(cursor))
            cursor += timedelta(days=1)
        return httpx.Response(
            200,
            json={"retCode": 0, "retMsg": "OK", "result": {"list": list(reversed(rows))}},
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = download_bybit_candles(
            "BTC/USDT:USDT",
            "1d",
            start=requested_start,
            end=end,
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=end + timedelta(days=1),
            client=client,
        )

    assert result.availability is None
    assert result.remaining_gaps == ((requested_start, first_retained - timedelta(days=1)),)
    assert not result.complete
