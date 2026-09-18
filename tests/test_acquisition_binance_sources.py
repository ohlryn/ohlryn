"""Decoding what Binance actually publishes, archive and REST.

Both source formats have moved underneath this code — the archive changed its
header row and its epoch unit at different times, and the two REST endpoints
disagree about how large a page they will return. The checks here fix the
captured evidence for each so a future change shows up as a failing decode
rather than as a plausible wrong number.
"""

from __future__ import annotations

import io
import zipfile
from datetime import UTC, date, datetime, timedelta

import httpx
import pandas as pd
import pytest

from ohlryn.acquisition import AcquisitionError, TransferPolicy
from ohlryn.acquisition.binance._archive import (
    ArchiveSegment,
    plan_archive_segments,
    read_archive_frame,
    verify_checksum,
)
from ohlryn.acquisition.binance._rest import SPOT_KLINES_URL, fetch_klines
from tests._binance_fixtures import (
    CAPTURED_ARCHIVES,
    FIXTURES,
    CapturedArchive,
    FakeBinance,
    archive_payload,
    captured_klines,
    captured_rows,
    checksum_body,
    responding,
)

_DAY = timedelta(days=1)
_NO_WAIT = TransferPolicy(initial_backoff=0.0, max_backoff=0.0)


def _segment(archive: CapturedArchive) -> ArchiveSegment:
    return ArchiveSegment(
        url=f"https://data.binance.vision/data/{archive.market_segment}/x/{archive.zip_name}",
        name=archive.zip_name,
        start=archive.span_start,
        end=archive.span_end,
    )


def _ids(archive: CapturedArchive) -> str:
    header = "header" if archive.has_header_row else "no-header"
    return f"{archive.market_segment}-{header}-{archive.epoch_unit}"


@pytest.mark.parametrize("archive", CAPTURED_ARCHIVES, ids=_ids)
def test_every_published_archive_format_decodes_to_the_same_canonical_shape(
    archive: CapturedArchive,
) -> None:
    frame = read_archive_frame(archive_payload(archive), segment=_segment(archive), timeframe=_DAY)

    assert list(frame.columns) == ["date", "open", "high", "low", "close", "volume"]
    # A header read as data loses no candle; a header read as a candle loses one.
    # The count is what separates those two, so it is the assertion that matters.
    assert len(frame) == archive.candle_count
    assert frame["date"].iloc[0] == pd.Timestamp(archive.first_open_time)
    assert frame["date"].dt.tz is not None


def test_the_2025_spot_archive_is_read_in_microseconds_rather_than_the_year_57000() -> None:
    # Spot open times moved to microseconds on 2025-01-01 while futures did not.
    # Read as milliseconds, this file's first candle lands in the year 57,143.
    spot_2025 = next(a for a in CAPTURED_ARCHIVES if a.epoch_unit == "us")

    frame = read_archive_frame(
        archive_payload(spot_2025), segment=_segment(spot_2025), timeframe=_DAY
    )

    assert frame["date"].iloc[0] == pd.Timestamp("2025-03-01", tz="UTC")


def test_a_futures_archive_older_than_the_header_row_keeps_its_first_candle() -> None:
    # 2021 futures files have no header. A rule that assumes futures files do
    # would consume this file's first candle as column names.
    futures_2021 = next(
        a for a in CAPTURED_ARCHIVES if a.market_segment == "futures/um" and not a.has_header_row
    )

    frame = read_archive_frame(
        archive_payload(futures_2021), segment=_segment(futures_2021), timeframe=_DAY
    )

    assert frame["date"].iloc[0] == pd.Timestamp("2021-03-01", tz="UTC")
    assert len(frame) == 3


def test_open_times_outside_the_span_the_file_names_are_refused() -> None:
    # The archive declares its own span in its name, which is what makes the
    # epoch unit decidable instead of guessable.
    archive = CAPTURED_ARCHIVES[1]
    mislabelled = ArchiveSegment(
        url="https://data.binance.vision/data/futures/um/x/BTCUSDT-1d-2019-01.zip",
        name="BTCUSDT-1d-2019-01.zip",
        start=datetime(2019, 1, 1, tzinfo=UTC),
        end=datetime(2019, 2, 1, tzinfo=UTC),
    )

    with pytest.raises(AcquisitionError, match="do not fall inside"):
        read_archive_frame(archive_payload(archive), segment=mislabelled, timeframe=_DAY)


def test_an_archive_with_no_rows_is_refused_rather_than_read_as_no_candles() -> None:
    empty = ArchiveSegment(
        url="https://data.binance.vision/data/spot/x/BTCUSDT-1d-2025-03.zip",
        name="BTCUSDT-1d-2025-03.zip",
        start=datetime(2025, 3, 1, tzinfo=UTC),
        end=datetime(2025, 4, 1, tzinfo=UTC),
    )
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as published:
        published.writestr("BTCUSDT-1d-2025-03.csv", b"")

    with pytest.raises(AcquisitionError, match="is empty"):
        read_archive_frame(raw.getvalue(), segment=empty, timeframe=_DAY)


@pytest.mark.parametrize(
    "published",
    ["published-with-newline.CHECKSUM", "published-without-newline.CHECKSUM"],
)
def test_both_published_checksum_spellings_state_a_digest(published: str) -> None:
    # Captured bodies: futures files end with a newline, spot files do not.
    body = (FIXTURES / "binance_archive" / published).read_bytes()
    digest = body.decode("ascii").split()[0]

    payload = b"whatever bytes hash to something else"
    with pytest.raises(AcquisitionError, match=f"expected {digest}"):
        verify_checksum(payload, body, name="BTCUSDT-1d-2025-03.zip")


@pytest.mark.parametrize(
    "body,digest",
    [
        (
            b"a71f8fa2f1fd547ba8cf6d2a64fb57ed009686bccf95883f310ffbbbdef7edfb"
            b"  \xe9\xbe\x99\xe8\x99\xbeUSDT-1d-2026-09-16.zip\n",
            "a71f8fa2f1fd547ba8cf6d2a64fb57ed009686bccf95883f310ffbbbdef7edfb",
        ),
        (
            b"8c80fadd094acd35aab8dbb444f9a961f63d928eb71e7fc65a3f509ff9343b4e"
            b"  \xe5\xb8\x81\xe5\xae\x89\xe4\xba\xba\xe7\x94\x9fUSDT-1d-2026-09-16.zip",
            "8c80fadd094acd35aab8dbb444f9a961f63d928eb71e7fc65a3f509ff9343b4e",
        ),
    ],
    ids=["futures-trailing-newline-cjk-name", "spot-no-newline-cjk-name"],
)
def test_a_non_ascii_filename_does_not_block_the_digest(body: bytes, digest: str) -> None:
    # Captured from live Binance Vision archives for 龙虾USDT and 币安人生USDT
    # (2026-09-16): the digest is ASCII, the filename it labels is not. The
    # parser only reads the digest field, so it makes no claim either way
    # about the filename's encoding.
    payload = b"whatever bytes hash to something else"
    with pytest.raises(AcquisitionError, match=f"expected {digest}"):
        verify_checksum(payload, body, name="whatever.zip")


def test_an_archive_matching_its_published_digest_is_accepted() -> None:
    archive = CAPTURED_ARCHIVES[0]
    payload = archive_payload(archive)

    verify_checksum(payload, checksum_body(payload, archive.zip_name), name=archive.zip_name)
    verify_checksum(
        payload,
        checksum_body(payload, archive.zip_name, trailing_newline=False),
        name=archive.zip_name,
    )


def test_a_checksum_body_that_states_no_digest_is_refused() -> None:
    with pytest.raises(AcquisitionError, match="does not state a sha256 digest"):
        verify_checksum(b"payload", b"not-a-digest  BTCUSDT-1d-2025-03.zip", name="x.zip")


def test_whole_months_are_one_request_and_the_edges_are_daily_ones() -> None:
    segments = plan_archive_segments(
        symbol="BTCUSDT",
        interval="1d",
        market_segment="futures/um",
        start=date(2025, 2, 27),
        end=date(2025, 4, 2),
    )

    names = [segment.name for segment in segments]
    assert names == [
        "BTCUSDT-1d-2025-02-27.zip",
        "BTCUSDT-1d-2025-02-28.zip",
        "BTCUSDT-1d-2025-03.zip",
        "BTCUSDT-1d-2025-04-01.zip",
        "BTCUSDT-1d-2025-04-02.zip",
    ]
    monthly = segments[2]
    assert monthly.start == datetime(2025, 3, 1, tzinfo=UTC)
    assert monthly.end == datetime(2025, 4, 1, tzinfo=UTC)
    assert monthly.checksum_url.endswith("BTCUSDT-1d-2025-03.zip.CHECKSUM")


def test_a_window_that_ends_before_it_starts_plans_nothing() -> None:
    assert (
        plan_archive_segments(
            symbol="BTCUSDT",
            interval="1d",
            market_segment="spot",
            start=date(2025, 3, 5),
            end=date(2025, 3, 1),
        )
        == ()
    )


@pytest.mark.parametrize("market_segment", ["spot", "futures/um"])
def test_a_captured_klines_response_decodes_in_milliseconds(market_segment: str) -> None:
    # The archive moved spot to microseconds; the REST endpoints did not. Both
    # sources feed the same merge, so each has to normalise on its own.
    page = captured_klines(market_segment)
    fake = FakeBinance(archives={}, checksums={}, responses=[httpx.Response(200, json=page)])

    with fake.client() as client:
        frame = fetch_klines(
            client,
            url=SPOT_KLINES_URL,
            symbol="BTCUSDT",
            interval="1d",
            start=datetime(2025, 3, 1, tzinfo=UTC),
            end=datetime(2025, 3, 2, tzinfo=UTC),
            timeframe=_DAY,
            page_size=1000,
            policy=_NO_WAIT,
        )

    assert frame["date"].iloc[0] == pd.Timestamp("2025-03-01", tz="UTC")
    assert frame["date"].iloc[-1] == pd.Timestamp("2025-03-02", tz="UTC")
    assert frame["close"].iloc[0] == float(page[0][4])


def test_pagination_continues_when_the_endpoint_clamps_the_page_it_was_asked_for() -> None:
    # The spot endpoint answers limit=1500 with 1000 rows and no error, so a
    # loop that reads a short page as the end stops after the first page.
    fake = FakeBinance(
        archives={},
        checksums={},
        klines_first=datetime(2025, 3, 1, tzinfo=UTC),
        klines_last=datetime(2025, 3, 10, tzinfo=UTC),
        page_ceiling=3,
    )

    with fake.client() as client:
        frame = fetch_klines(
            client,
            url=SPOT_KLINES_URL,
            symbol="BTCUSDT",
            interval="1d",
            start=datetime(2025, 3, 1, tzinfo=UTC),
            end=datetime(2025, 3, 10, tzinfo=UTC),
            timeframe=_DAY,
            page_size=1500,
            policy=_NO_WAIT,
        )

    assert len(frame) == 10
    assert frame["date"].iloc[-1] == pd.Timestamp("2025-03-10", tz="UTC")


def test_an_endpoint_that_never_moves_forward_ends_the_read_instead_of_looping() -> None:
    stuck = [
        [
            int(datetime(2025, 3, 1, tzinfo=UTC).timestamp() * 1000),
            "1",
            "2",
            "0.5",
            "1.5",
            "10",
        ]
    ]
    fake = FakeBinance(
        archives={},
        checksums={},
        responses=[httpx.Response(200, json=stuck)] * 10,
    )

    with fake.client() as client:
        frame = fetch_klines(
            client,
            url=SPOT_KLINES_URL,
            symbol="BTCUSDT",
            interval="1d",
            start=datetime(2025, 3, 1, tzinfo=UTC),
            end=datetime(2025, 12, 31, tzinfo=UTC),
            timeframe=_DAY,
            page_size=1000,
            policy=_NO_WAIT,
        )

    assert len(frame) == 1


@pytest.mark.parametrize(
    ("page", "message"),
    [
        # Every row short: caught reading the open time off the page.
        ([[1740787200000, "1", "2", "0.5", "1.5"]], "six candle fields"),
        # One row short: pandas pads it, and the padding is not a finite price.
        (
            [
                [1740787200000, "1", "2", "0.5", "1.5"],
                [1740873600000, "1", "2", "0.5", "1.5", "10"],
            ],
            "not canonical",
        ),
    ],
    ids=["uniformly-short", "ragged"],
)
def test_a_response_row_that_is_not_a_candle_is_refused(page, message: str) -> None:
    # Whichever way the shape is wrong, the caller sees an AcquisitionError
    # rather than something raised from inside pandas.
    fake = FakeBinance(archives={}, checksums={}, responses=[httpx.Response(200, json=page)])

    with fake.client() as client, pytest.raises(AcquisitionError, match=message):
        fetch_klines(
            client,
            url=SPOT_KLINES_URL,
            symbol="BTCUSDT",
            interval="1d",
            start=datetime(2025, 3, 1, tzinfo=UTC),
            end=datetime(2025, 3, 2, tzinfo=UTC),
            timeframe=_DAY,
            page_size=1000,
            policy=_NO_WAIT,
        )


def test_a_rate_limited_request_waits_the_number_of_seconds_it_was_told_to() -> None:
    waits: list[float] = []
    page = captured_klines("spot")
    transport = httpx.MockTransport(
        responding(
            httpx.Response(429, headers={"Retry-After": "7"}),
            httpx.Response(200, json=page),
        )
    )

    with httpx.Client(transport=transport) as client:
        frame = fetch_klines(
            client,
            url=SPOT_KLINES_URL,
            symbol="BTCUSDT",
            interval="1d",
            start=datetime(2025, 3, 1, tzinfo=UTC),
            end=datetime(2025, 3, 2, tzinfo=UTC),
            timeframe=_DAY,
            page_size=1000,
            policy=TransferPolicy(initial_backoff=0.0, max_backoff=60.0),
            sleep=waits.append,
        )

    assert waits == [7.0]
    assert len(frame) == 2


def test_the_captured_rows_are_the_bytes_the_archive_published() -> None:
    # A guard on the fixtures themselves: reformatting them would quietly turn
    # this suite's evidence into something the archive never served.
    assert captured_rows("futures_um-BTCUSDT-1d-2025-03.csv").startswith(
        b"open_time,open,high,low,close,volume,close_time,"
    )
    assert captured_rows("spot-BTCUSDT-1d-2025-03.csv").startswith(b"1740787200000000,")
    assert captured_rows("futures_um-BTCUSDT-1d-2021-03.csv").startswith(b"1614556800000,")
