"""Captured derivative-series responses pin each exchange's current contract."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pandas as pd
import pytest
from _venue_fixtures import captured_bytes

from ohlryn.acquisition import (
    AcquisitionError,
    TransferPolicy,
    download_binance_funding_rate,
    download_binance_open_interest,
    download_binance_taker_volume,
    download_bybit_funding_rate,
    download_okx_funding_rate,
    merge_series,
)
from ohlryn.acquisition.binance._archive import ArchiveSegment
from ohlryn.acquisition.binance._series import (
    fetch_funding_rates,
    fetch_open_interest,
    fetch_taker_volume,
    read_funding_archive,
    read_metrics_archive,
    read_taker_archive,
)
from ohlryn.acquisition.bybit import read_funding_rates as read_bybit_funding_rates
from ohlryn.acquisition.okx import read_funding_rates as read_okx_funding_rates

FIXTURES = Path(__file__).parent / "fixtures"
_NO_WAIT = TransferPolicy(max_attempts=1, initial_backoff=0, max_backoff=0)


def _utc(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


def _zip_fixture(name: str, member: str) -> bytes:
    body = (FIXTURES / "binance_archive" / name).read_bytes()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(member, body)
    return buffer.getvalue()


def _segment(name: str, start: datetime, end: datetime) -> ArchiveSegment:
    return ArchiveSegment(f"https://example.test/{name}", name, start, end)


def _client(body: bytes) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body))
    )


def _sequence_client(*bodies: bytes) -> httpx.Client:
    responses = iter(bodies)

    def handle(request: httpx.Request) -> httpx.Response:
        try:
            body = next(responses)
        except StopIteration as exc:  # pragma: no cover - a failing test only
            raise AssertionError(f"unexpected extra request: {request.url}") from exc
        return httpx.Response(200, content=body)

    return httpx.Client(transport=httpx.MockTransport(handle))


def _archive_client(
    *,
    archive_name: str,
    payload: bytes,
    rest_body: object,
    omit_checksum: bool = False,
) -> httpx.Client:
    checksum = f"{hashlib.sha256(payload).hexdigest()}  {archive_name}\n".encode()

    def handle(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        if name == archive_name:
            return httpx.Response(200, content=payload)
        if name == f"{archive_name}.CHECKSUM":
            return httpx.Response(404 if omit_checksum else 200, content=checksum)
        if request.url.host == "data.binance.vision":
            return httpx.Response(404)
        return httpx.Response(200, json=rest_body)

    return httpx.Client(transport=httpx.MockTransport(handle))


def test_captured_binance_funding_archive_reads_the_actual_settlement_rate() -> None:
    name = "BTCUSDT-fundingRate-2025-03.zip"
    payload = _zip_fixture(
        "futures_um-BTCUSDT-fundingRate-2025-03.csv",
        name.removesuffix(".zip") + ".csv",
    )

    frame = read_funding_archive(
        payload,
        segment=_segment(name, _utc("2025-03-01"), _utc("2025-04-01")),
    )

    assert frame["date"].iloc[2] == pd.Timestamp("2025-03-01T16:00:00Z")
    assert frame["funding_rate"].iloc[0] == -0.00000014


def test_captured_binance_metrics_archive_resamples_to_the_last_snapshot() -> None:
    name = "BTCUSDT-metrics-2025-03-05.zip"
    payload = _zip_fixture(
        "futures_um-BTCUSDT-metrics-2025-03-05.csv",
        name.removesuffix(".zip") + ".csv",
    )

    frame = read_metrics_archive(
        payload,
        segment=_segment(name, _utc("2025-03-05"), _utc("2025-03-06")),
        timeframe=timedelta(minutes=15),
    )

    assert list(frame["date"]) == [
        pd.Timestamp("2025-03-05T00:00:00Z"),
        pd.Timestamp("2025-03-05T00:15:00Z"),
    ]
    assert list(frame["open_interest"]) == [67804.642, 67792.161]
    assert "open_interest_value" in frame


def test_captured_binance_kline_archive_keeps_taker_companion_columns() -> None:
    name = "BTCUSDT-1d-2025-03.zip"
    payload = _zip_fixture(
        "futures_um-BTCUSDT-1d-2025-03.csv",
        name.removesuffix(".zip") + ".csv",
    )

    frame = read_taker_archive(
        payload,
        segment=_segment(name, _utc("2025-03-01"), _utc("2025-04-01")),
        timeframe=timedelta(days=1),
    )

    assert frame["taker_buy_volume"].iloc[0] == 74405.406
    assert frame["taker_buy_quote_volume"].iloc[0] == 6335243654.4102
    assert frame["volume"].iloc[0] == 146996.671


@pytest.mark.parametrize(
    ("fixture", "reader", "value_column", "first_value", "extra"),
    [
        ("funding-rate.json", fetch_funding_rates, "funding_rate", 0.00005557, {}),
        (
            "open-interest-5m.json",
            fetch_open_interest,
            "open_interest",
            106964.058,
            {"timeframe": "5m"},
        ),
        (
            "taker-klines-5m.json",
            fetch_taker_volume,
            "taker_buy_volume",
            53.518,
            {"timeframe": "5m", "interval": "5m"},
        ),
    ],
)
def test_captured_binance_rest_series_are_filtered_and_normalized(
    fixture: str,
    reader,
    value_column: str,
    first_value: float,
    extra: dict[str, str],
) -> None:
    body = (FIXTURES / "binance_rest" / fixture).read_bytes()
    with _client(body) as client:
        frame = reader(
            client,
            symbol="BTCUSDT",
            start=_utc("2026-08-08T00:00"),
            end=_utc("2026-08-08T00:05"),
            policy=_NO_WAIT,
            **extra,
        )

    assert frame["date"].iloc[0] == pd.Timestamp("2026-08-08T00:00:00Z")
    assert frame[value_column].iloc[0] == first_value


def test_binance_oi_period_end_is_normalized_to_canonical_interval_open() -> None:
    body = (FIXTURES / "binance_rest" / "open-interest-5m.json").read_bytes()
    with _client(body) as client:
        frame = fetch_open_interest(
            client,
            symbol="BTCUSDT",
            timeframe="5m",
            start=_utc("2026-08-07T23:55"),
            end=_utc("2026-08-08T00:05"),
            policy=_NO_WAIT,
        )

    assert list(frame["date"]) == [
        pd.Timestamp("2026-08-07T23:55Z"),
        pd.Timestamp("2026-08-08T00:00Z"),
        pd.Timestamp("2026-08-08T00:05Z"),
    ]


def test_binance_oi_archive_open_time_and_rest_end_time_share_one_slot() -> None:
    name = "BTCUSDT-metrics-2026-08-08.zip"
    payload = _zip_fixture(
        "futures_um-BTCUSDT-metrics-2026-08-08.csv",
        name.removesuffix(".zip") + ".csv",
    )
    archive = read_metrics_archive(
        payload,
        segment=_segment(name, _utc("2026-08-08"), _utc("2026-08-09")),
        timeframe=timedelta(minutes=5),
    )
    with _client(
        (FIXTURES / "binance_rest" / "open-interest-5m.json").read_bytes()
    ) as client:
        rest = fetch_open_interest(
            client,
            symbol="BTCUSDT",
            timeframe="5m",
            start=_utc("2026-08-08T00:00"),
            end=_utc("2026-08-08T00:05"),
            policy=_NO_WAIT,
        )

    overlap = archive.merge(rest, on="date", suffixes=("_archive", "_rest"))
    assert list(overlap["date"]) == [
        pd.Timestamp("2026-08-08T00:00Z"),
        pd.Timestamp("2026-08-08T00:05Z"),
    ]
    assert list(overlap["open_interest_archive"]) == list(
        overlap["open_interest_rest"]
    )
    merged = merge_series((archive, rest), kind="oi", timeframe="5m")
    assert len(merged) == 3


@pytest.mark.parametrize(
    ("reader", "body", "kwargs"),
    [
        (
            fetch_funding_rates,
            (FIXTURES / "binance_rest" / "funding-rate.json").read_bytes(),
            {"symbol": "BTCUSDT"},
        ),
        (
            fetch_open_interest,
            (FIXTURES / "binance_rest" / "open-interest-5m.json").read_bytes(),
            {"symbol": "BTCUSDT", "timeframe": "5m"},
        ),
        (
            fetch_taker_volume,
            (FIXTURES / "binance_rest" / "taker-klines-5m.json").read_bytes(),
            {"symbol": "BTCUSDT", "timeframe": "5m", "interval": "5m"},
        ),
        (
            read_bybit_funding_rates,
            captured_bytes("bybit-funding-history"),
            {"symbol": "BTCUSDT", "category": "linear"},
        ),
        (
            read_okx_funding_rates,
            captured_bytes("okx-funding-history"),
            {"inst_id": "BTC-USDT-SWAP"},
        ),
    ],
)
def test_a_repeated_page_is_a_source_failure_not_partial_success(
    reader,
    body: bytes,
    kwargs: dict[str, str],
) -> None:
    with _client(body) as client:
        with pytest.raises(AcquisitionError, match="did not advance"):
            reader(
                client,
                start=_utc("2026-08-07"),
                end=_utc("2026-08-10"),
                policy=_NO_WAIT,
                **kwargs,
            )


def test_bybit_funding_rows_arrive_newest_first_but_store_oldest_first() -> None:
    with _client(captured_bytes("bybit-funding-history")) as client:
        frame = read_bybit_funding_rates(
            client,
            symbol="BTCUSDT",
            category="linear",
            start=_utc("2026-08-08T08:00"),
            end=_utc("2026-08-09"),
            policy=_NO_WAIT,
        )

    assert frame["date"].is_monotonic_increasing
    assert frame["funding_rate"].iloc[-1] == -0.00000648


def test_bybit_funding_paginates_two_distinct_pages_to_the_requested_start() -> None:
    def page(*rows: tuple[str, str]) -> bytes:
        return json.dumps(
            {
                "retCode": 0,
                "retMsg": "OK",
                "result": {
                    "category": "linear",
                    "list": [
                        {
                            "symbol": "BTCUSDT",
                            "fundingRate": rate,
                            "fundingRateTimestamp": timestamp,
                        }
                        for timestamp, rate in rows
                    ],
                },
            }
        ).encode()

    with _sequence_client(
        page(("1786320000000", "0.0003"), ("1786291200000", "0.0002")),
        page(("1786262400000", "0.0001")),
    ) as client:
        frame = read_bybit_funding_rates(
            client,
            symbol="BTCUSDT",
            category="linear",
            start=_utc("2026-08-09T08:00"),
            end=_utc("2026-08-10"),
            policy=_NO_WAIT,
        )

    assert list(frame["funding_rate"]) == [0.0001, 0.0002, 0.0003]


def test_a_stalled_funding_source_does_not_publish_a_false_empty_file(
    tmp_path: Path,
) -> None:
    with _client(captured_bytes("bybit-funding-history")) as client:
        result = download_bybit_funding_rate(
            "BTC/USDT:USDT",
            start=_utc("2026-08-07"),
            end=_utc("2026-08-10"),
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=_utc("2026-08-10"),
            client=client,
        )

    assert not result.complete
    assert not result.path.exists()
    assert "did not advance" in result.unavailable_segments[0].reason


def test_okx_stores_the_realized_rate_not_the_predicted_rate() -> None:
    payload = json.loads(captured_bytes("okx-funding-history"))
    payload["data"][0]["fundingRate"] = "0.9"
    with _client(json.dumps(payload).encode()) as client:
        frame = read_okx_funding_rates(
            client,
            inst_id="BTC-USDT-SWAP",
            start=_utc("2026-08-09T08:00"),
            end=_utc("2026-08-10"),
            policy=_NO_WAIT,
        )

    assert frame["funding_rate"].iloc[-1] == 0.0000922148908769


def test_okx_refuses_a_row_that_cannot_attest_an_actual_settlement() -> None:
    payload = json.loads(captured_bytes("okx-funding-history"))
    del payload["data"][0]["realizedRate"]
    with _client(json.dumps(payload).encode()) as client:
        with pytest.raises(AcquisitionError, match="realizedRate"):
            read_okx_funding_rates(
                client,
                inst_id="BTC-USDT-SWAP",
                start=_utc("2026-08-09T08:00"),
                end=_utc("2026-08-10"),
                policy=_NO_WAIT,
            )


def test_binance_funding_archive_publishes_to_the_reader_path(tmp_path: Path) -> None:
    name = "BTCUSDT-fundingRate-2025-03.zip"
    payload = _zip_fixture(
        "futures_um-BTCUSDT-fundingRate-2025-03.csv",
        name.removesuffix(".zip") + ".csv",
    )
    with _archive_client(archive_name=name, payload=payload, rest_body=[]) as client:
        result = download_binance_funding_rate(
            "BTC/USDT:USDT",
            start=_utc("2025-03-01"),
            end=_utc("2025-03-31"),
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=_utc("2026-08-10"),
            client=client,
        )

    assert result.complete
    assert result.path == (
        tmp_path / "binance" / "futures" / "BTC_USDT_USDT-8h-funding_rate.feather"
    )
    assert result.row_count == 4
    assert result.path.exists()


def test_a_failed_archive_digest_is_reported_without_attesting_a_false_empty_answer(
    tmp_path: Path,
) -> None:
    name = "BTCUSDT-fundingRate-2025-03.zip"
    payload = _zip_fixture(
        "futures_um-BTCUSDT-fundingRate-2025-03.csv",
        name.removesuffix(".zip") + ".csv",
    )
    with _archive_client(
        archive_name=name,
        payload=payload,
        rest_body=[],
        omit_checksum=True,
    ) as client:
        result = download_binance_funding_rate(
            "BTC/USDT:USDT",
            start=_utc("2025-03-01"),
            end=_utc("2025-03-31"),
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=_utc("2026-08-10"),
            client=client,
        )

    assert not result.complete
    assert result.row_count == 0
    assert not result.written
    assert not result.path.exists()
    assert "checksum" in result.unavailable_segments[0].reason


def test_binance_open_interest_archive_is_resampled_and_published(tmp_path: Path) -> None:
    name = "BTCUSDT-metrics-2025-03-05.zip"
    payload = _zip_fixture(
        "futures_um-BTCUSDT-metrics-2025-03-05.csv",
        name.removesuffix(".zip") + ".csv",
    )
    with _archive_client(archive_name=name, payload=payload, rest_body=[]) as client:
        result = download_binance_open_interest(
            "BTC/USDT:USDT",
            "15m",
            start=_utc("2025-03-05"),
            end=_utc("2025-03-05T00:15"),
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=_utc("2026-08-10"),
            client=client,
        )

    assert result.complete
    assert result.path.name == "BTC_USDT_USDT-15m-oi.feather"
    assert list(result.frame["open_interest"]) == [67804.642, 67792.161]


def test_old_missing_oi_archive_is_unavailable_not_a_successful_empty_answer(
    tmp_path: Path,
) -> None:
    with _archive_client(
        archive_name="unused.zip",
        payload=b"unused",
        rest_body=[],
    ) as client:
        result = download_binance_open_interest(
            "BTC/USDT:USDT",
            "5m",
            start=_utc("2025-03-05"),
            end=_utc("2025-03-05T00:05"),
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=_utc("2026-08-10"),
            client=client,
        )

    assert not result.complete
    assert result.row_count == 0
    assert not result.path.exists()
    assert "latest one month" in result.unavailable_segments[0].reason


def test_binance_taker_volume_preserves_archive_companions(tmp_path: Path) -> None:
    name = "BTCUSDT-1d-2025-03.zip"
    payload = _zip_fixture(
        "futures_um-BTCUSDT-1d-2025-03.csv",
        name.removesuffix(".zip") + ".csv",
    )
    with _archive_client(archive_name=name, payload=payload, rest_body=[]) as client:
        result = download_binance_taker_volume(
            "BTC/USDT:USDT",
            "1d",
            start=_utc("2025-03-01"),
            end=_utc("2025-03-31"),
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=_utc("2026-08-10"),
            client=client,
        )

    assert not result.complete
    assert result.path.name == "BTC_USDT_USDT-1d-taker_volume.feather"
    assert "taker_buy_quote_volume" in result.frame
    assert result.remaining_gaps == (
        (_utc("2025-03-04"), _utc("2025-03-31")),
    )


@pytest.mark.parametrize(
    ("download", "fixture", "venue", "start"),
    [
        (
            download_bybit_funding_rate,
            "bybit-funding-history",
            "bybit",
            "2026-08-08T08:00",
        ),
        (
            download_okx_funding_rate,
            "okx-funding-history",
            "okx",
            "2026-08-09T08:00",
        ),
    ],
)
def test_rest_only_funding_downloaders_publish_the_canonical_file(
    tmp_path: Path,
    download,
    fixture: str,
    venue: str,
    start: str,
) -> None:
    with _client(captured_bytes(fixture)) as client:
        result = download(
            "BTC/USDT:USDT",
            start=_utc(start),
            end=_utc("2026-08-10"),
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=_utc("2026-08-10"),
            client=client,
        )

    assert result.complete
    assert result.path.parent.parent.name == venue
    assert result.path.name == "BTC_USDT_USDT-8h-funding_rate.feather"


def test_okx_names_the_documented_three_month_retention_shortfall(tmp_path: Path) -> None:
    with _client(captured_bytes("okx-funding-history")) as client:
        result = download_okx_funding_rate(
            "BTC/USDT:USDT",
            start=_utc("2026-01-01"),
            end=_utc("2026-08-10"),
            data_dir=tmp_path,
            policy=_NO_WAIT,
            as_of=_utc("2026-08-10"),
            client=client,
        )

    assert not result.complete
    assert "three months" in result.unavailable_segments[0].reason
