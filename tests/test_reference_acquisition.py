from datetime import UTC, datetime

import pandas as pd
import pytest

from ohlryn.acquisition import resolve_candle_destination
from ohlryn.acquisition.coverage import ensure_candle_coverage
from ohlryn.acquisition.store import write_candles

NOW = datetime(2026, 9, 21, 3, 15, tzinfo=UTC)
PAIR = "XRP/USDT:USDT"


def candles(dates):
    return pd.DataFrame(
        {
            "date": pd.to_datetime(dates, utc=True),
            "open": 1.0,
            "high": 2.0,
            "low": 0.5,
            "close": 1.0,
            "volume": 1.0,
        }
    )


def test_already_complete_closed_candles_make_zero_download_requests(tmp_path):
    path = resolve_candle_destination(PAIR, "1h", data_dir=tmp_path, venue="bybit")
    write_candles(candles(["2026-09-21T00:00Z", "2026-09-21T01:00Z", "2026-09-21T02:00Z"]), path)

    def forbidden(*args, **kwargs):
        raise AssertionError("complete data must not touch the network")

    result = ensure_candle_coverage(
        PAIR, "1h", data_dir=tmp_path, venue="bybit", as_of=NOW, download=forbidden
    )
    assert result.complete
    assert result.frame["date"].iloc[-1] == pd.Timestamp("2026-09-21T02:00Z")


def test_only_missing_tail_and_interior_ranges_are_requested(tmp_path):
    from ohlryn.acquisition.result import CandleAcquisitionResult
    from ohlryn.acquisition.store import merge_candles, read_stored_candles

    path = resolve_candle_destination(PAIR, "1h", data_dir=tmp_path, venue="bybit")
    write_candles(candles(["2026-09-20T23:00Z", "2026-09-21T01:00Z"]), path)
    calls = []

    def download(*args, **kwargs):
        calls.append((kwargs["start"], kwargs["end"]))
        frame = merge_candles(
            [
                read_stored_candles(path),
                candles(pd.date_range(kwargs["start"], kwargs["end"], freq="h")),
            ]
        )
        write_candles(frame, path)
        return CandleAcquisitionResult(path, frame, True)

    result = ensure_candle_coverage(
        PAIR, "1h", data_dir=tmp_path, venue="bybit", as_of=NOW, download=download
    )
    assert result.complete
    assert calls == [
        (datetime(2026, 9, 21, 0, tzinfo=UTC), datetime(2026, 9, 21, 0, tzinfo=UTC)),
        (datetime(2026, 9, 21, 2, tzinfo=UTC), datetime(2026, 9, 21, 2, tzinfo=UTC)),
    ]


def test_source_failure_is_not_success_even_if_disk_has_data(tmp_path):
    import pytest

    from ohlryn.acquisition import AcquisitionError

    path = resolve_candle_destination(PAIR, "1h", data_dir=tmp_path, venue="bybit")
    write_candles(candles(["2026-09-21T00:00Z"]), path)

    def failure(*args, **kwargs):
        raise AcquisitionError("HTTP 403")

    with pytest.raises(AcquisitionError, match="HTTP 403"):
        ensure_candle_coverage(
            PAIR, "1h", data_dir=tmp_path, venue="bybit", as_of=NOW, download=failure
        )


def test_empty_success_response_leaves_missing_data_incomplete(tmp_path):
    from ohlryn.acquisition.result import CandleAcquisitionResult
    from ohlryn.acquisition.store import read_stored_candles

    path = resolve_candle_destination(PAIR, "1h", data_dir=tmp_path, venue="bybit")
    write_candles(candles(["2026-09-21T00:00Z"]), path)

    def empty(*args, **kwargs):
        return CandleAcquisitionResult(path, read_stored_candles(path), False)

    result = ensure_candle_coverage(
        PAIR, "1h", data_dir=tmp_path, venue="bybit", as_of=NOW, download=empty
    )
    assert not result.complete
    assert result.remaining_gaps


def test_forming_candle_is_not_returned_as_coverage(tmp_path):
    path = resolve_candle_destination(PAIR, "1h", data_dir=tmp_path, venue="bybit")
    write_candles(candles(["2026-09-21T01:00Z", "2026-09-21T02:00Z", "2026-09-21T03:00Z"]), path)
    result = ensure_candle_coverage(PAIR, "1h", data_dir=tmp_path, venue="bybit", as_of=NOW)
    assert result.complete
    assert result.frame.date.max() == pd.Timestamp("2026-09-21T02:00Z")


def test_newly_listed_source_boundary_does_not_create_prelisting_gap(tmp_path):
    from ohlryn.acquisition import AvailabilityBoundary
    from ohlryn.acquisition.result import CandleAcquisitionResult

    path = resolve_candle_destination(PAIR, "1h", data_dir=tmp_path, venue="bybit")

    def listed(*args, **kwargs):
        frame = candles(["2026-09-21T01:00Z", "2026-09-21T02:00Z"])
        write_candles(frame, path)
        return CandleAcquisitionResult(
            path,
            frame,
            True,
            availability=AvailabilityBoundary(
                datetime(2026, 9, 21, 1, tzinfo=UTC), "bybit.launchTime"
            ),
        )

    result = ensure_candle_coverage(
        PAIR, "1h", data_dir=tmp_path, venue="bybit", as_of=NOW, download=listed
    )
    assert result.complete
    assert result.availability.evidence == "bybit.launchTime"


def test_incremental_ranges_reach_real_bybit_pagination_and_repeat_is_offline(tmp_path):
    from functools import partial

    import httpx

    from ohlryn.acquisition import TransferPolicy, download_bybit_candles

    path = resolve_candle_destination(PAIR, "1h", data_dir=tmp_path, venue="bybit")
    write_candles(candles(["2026-09-20T23:00Z", "2026-09-21T01:00Z"]), path)
    requests = []

    def response(request):
        requests.append(request)
        if request.url.path.endswith("instruments-info"):
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "result": {"list": [{"symbol": "XRPUSDT", "launchTime": "1577836800000"}]},
                },
            )
        start, end = int(request.url.params["start"]), int(request.url.params["end"])
        values = [
            [str(ts), "1", "2", "0.5", "1", "1", "1"] for ts in range(start, end + 1, 3600000)
        ]
        return httpx.Response(200, json={"retCode": 0, "result": {"list": list(reversed(values))}})

    with httpx.Client(transport=httpx.MockTransport(response)) as client:
        download = partial(
            download_bybit_candles,
            client=client,
            policy=TransferPolicy(initial_backoff=0, max_backoff=0),
        )
        result = ensure_candle_coverage(
            PAIR, "1h", data_dir=tmp_path, venue="bybit", as_of=NOW, download=download
        )
        assert result.complete
        kline = [r for r in requests if r.url.path.endswith("/kline")]
        assert len(kline) == 2
        assert [(r.url.params["start"], r.url.params["end"]) for r in kline] == [
            ("1789948800000", "1789948800000"),
            ("1789956000000", "1789956000000"),
        ]
        requests.clear()
        assert ensure_candle_coverage(
            PAIR, "1h", data_dir=tmp_path, venue="bybit", as_of=NOW, download=download
        ).complete
        assert requests == []


def test_source_confirmed_prefix_after_launch_is_preserved_as_evidence(tmp_path):
    from ohlryn.acquisition import AvailabilityBoundary
    from ohlryn.acquisition.result import CandleAcquisitionResult

    path = resolve_candle_destination(PAIR, "1h", data_dir=tmp_path, venue="bybit")

    def listed(*args, **kwargs):
        frame = candles(["2026-09-21T02:00Z"])
        write_candles(frame, path)
        return CandleAcquisitionResult(
            path,
            frame,
            True,
            availability=AvailabilityBoundary(
                datetime(2026, 9, 21, tzinfo=UTC), "bybit.launchTime"
            ),
            leading_shortfall=(
                datetime(2026, 9, 21, tzinfo=UTC),
                datetime(2026, 9, 21, 1, tzinfo=UTC),
            ),
        )

    result = ensure_candle_coverage(
        PAIR, "1h", data_dir=tmp_path, venue="bybit", as_of=NOW, download=listed
    )
    assert result.complete
    assert result.leading_shortfall is not None


@pytest.mark.parametrize("archive_available", [False, True])
def test_existing_first_candle_anchors_a_listing_day_prefix_check(tmp_path, archive_available):
    from ohlryn.acquisition import AvailabilityBoundary
    from ohlryn.acquisition.pipeline import BulkOutcome, acquire_candles

    pair = "1000PEPE/USDT:USDT"
    timeframe = "15m"
    listed_at = datetime(2023, 5, 5, tzinfo=UTC)
    first_candle = datetime(2023, 5, 5, 16, 30, tzinfo=UTC)
    archive = candles(["2023-05-05T16:30Z", "2023-05-05T16:45Z", "2023-05-05T17:00Z"])
    path = resolve_candle_destination(pair, timeframe, data_dir=tmp_path, venue="binance")
    write_candles(archive, path)
    requested = []

    def download(pair, timeframe, *, start, end, data_dir, venue, as_of):
        requested.append((start, end))
        return acquire_candles(
            pair=pair,
            timeframe=timeframe,
            start=start,
            end=end,
            data_dir=data_dir,
            venue=venue,
            read_range=lambda left, right: archive.loc[
                (archive["date"] >= pd.Timestamp(left)) & (archive["date"] <= pd.Timestamp(right))
            ].reset_index(drop=True),
            max_candles_per_window=None,
            bulk=lambda _left, _right: BulkOutcome(frames=[archive] if archive_available else []),
            availability=AvailabilityBoundary(listed_at, "Binance USD-M exchangeInfo onboardDate"),
            as_of=as_of,
        )

    result = ensure_candle_coverage(
        pair,
        timeframe,
        data_dir=tmp_path,
        venue="binance",
        start=datetime(2017, 1, 1, tzinfo=UTC),
        as_of=datetime(2023, 5, 5, 17, 15, tzinfo=UTC),
        download=download,
    )

    assert requested == [(datetime(2017, 1, 1, tzinfo=UTC), first_candle)]
    assert result.complete
    assert result.frame["date"].iloc[0] == pd.Timestamp(first_candle)
    assert result.leading_shortfall == (listed_at, datetime(2023, 5, 5, 16, 15, tzinfo=UTC))

    def unexpected_download(*args, **kwargs):
        raise AssertionError("an observed listing-day prefix must not be queried again")

    repeated = ensure_candle_coverage(
        pair,
        timeframe,
        data_dir=tmp_path,
        venue="binance",
        start=datetime(2017, 1, 1, tzinfo=UTC),
        as_of=datetime(2023, 5, 5, 17, 15, tzinfo=UTC),
        download=unexpected_download,
    )
    assert repeated.complete
    assert repeated.leading_shortfall == result.leading_shortfall

    tail_requests = []

    def download_tail(pair, timeframe, *, start, end, data_dir, venue, as_of):
        from ohlryn.acquisition.result import CandleAcquisitionResult

        tail_requests.append((start, end))
        updated = candles(
            ["2023-05-05T16:30Z", "2023-05-05T16:45Z", "2023-05-05T17:00Z", "2023-05-05T17:15Z"]
        )
        write_candles(updated, path)
        return CandleAcquisitionResult(path, updated, True)

    extended = ensure_candle_coverage(
        pair,
        timeframe,
        data_dir=tmp_path,
        venue="binance",
        start=datetime(2017, 1, 1, tzinfo=UTC),
        as_of=datetime(2023, 5, 5, 17, 30, tzinfo=UTC),
        download=download_tail,
    )
    assert extended.complete
    assert tail_requests == [
        (datetime(2023, 5, 5, 17, 15, tzinfo=UTC), datetime(2023, 5, 5, 17, 15, tzinfo=UTC))
    ]

    write_candles(
        candles(
            [
                "2023-05-05T16:15Z",
                "2023-05-05T16:30Z",
                "2023-05-05T16:45Z",
                "2023-05-05T17:00Z",
            ]
        ),
        path,
    )
    with pytest.raises(AssertionError, match="must not be queried again"):
        ensure_candle_coverage(
            pair,
            timeframe,
            data_dir=tmp_path,
            venue="binance",
            start=datetime(2017, 1, 1, tzinfo=UTC),
            as_of=datetime(2023, 5, 5, 17, 15, tzinfo=UTC),
            download=unexpected_download,
        )


def test_rest_only_candle_days_after_listing_does_not_attest_missing_prefix(tmp_path):
    from ohlryn.acquisition import AvailabilityBoundary
    from ohlryn.acquisition.pipeline import BulkOutcome, acquire_candles

    listed_at = datetime(2023, 5, 5, tzinfo=UTC)
    first_candle = datetime(2023, 5, 7, 16, 30, tzinfo=UTC)
    frame = candles(["2023-05-07T16:30Z"])

    result = acquire_candles(
        pair="1000PEPE/USDT:USDT",
        timeframe="15m",
        start=listed_at,
        end=first_candle,
        data_dir=tmp_path,
        venue="binance",
        read_range=lambda left, right: frame.loc[
            (frame["date"] >= pd.Timestamp(left)) & (frame["date"] <= pd.Timestamp(right))
        ].reset_index(drop=True),
        max_candles_per_window=None,
        bulk=lambda _left, _right: BulkOutcome(),
        availability=AvailabilityBoundary(listed_at, "Binance USD-M exchangeInfo onboardDate"),
        as_of=datetime(2023, 5, 7, 17, tzinfo=UTC),
    )

    assert not result.complete
    assert result.leading_shortfall is None
    assert result.remaining_gaps == ((listed_at, datetime(2023, 5, 7, 16, 15, tzinfo=UTC)),)


def _answered_download(path, *, answered=True, unavailable=()):
    """A downloader that completes but leaves its span empty, as a hole at the source does."""
    from ohlryn.acquisition.result import CandleAcquisitionResult
    from ohlryn.acquisition.store import read_stored_candles

    def download(*args, **kwargs):
        span = (kwargs["start"], kwargs["end"])
        return CandleAcquisitionResult(
            path,
            read_stored_candles(path),
            False,
            tuple(unavailable),
            (span,),
            source_answered_gaps=answered,
        )

    return download


def test_a_hole_the_source_answered_empty_is_attested(tmp_path):
    path = resolve_candle_destination(PAIR, "1h", data_dir=tmp_path, venue="bybit")
    write_candles(candles(["2026-09-21T00:00Z", "2026-09-21T02:00Z"]), path)

    result = ensure_candle_coverage(
        PAIR,
        "1h",
        data_dir=tmp_path,
        venue="bybit",
        as_of=NOW,
        download=_answered_download(path),
    )

    assert result.remaining_gaps == (
        (datetime(2026, 9, 21, 1, tzinfo=UTC), datetime(2026, 9, 21, 1, tzinfo=UTC)),
    )
    assert result.source_answered_gaps


def test_a_download_that_does_not_attest_its_gaps_leaves_them_unattested(tmp_path):
    path = resolve_candle_destination(PAIR, "1h", data_dir=tmp_path, venue="bybit")
    write_candles(candles(["2026-09-21T00:00Z", "2026-09-21T02:00Z"]), path)

    result = ensure_candle_coverage(
        PAIR,
        "1h",
        data_dir=tmp_path,
        venue="bybit",
        as_of=NOW,
        download=_answered_download(path, answered=False),
    )

    assert result.remaining_gaps
    assert not result.source_answered_gaps


def test_a_hole_beyond_the_fifty_requested_spans_is_not_attested(tmp_path):
    # 52 one-hour holes: the coverage pass downloads the first 50 only, so the
    # last two spans were never put to the source however the 50 answered.
    path = resolve_candle_destination(PAIR, "1h", data_dir=tmp_path, venue="bybit")
    dates = pd.date_range("2026-09-10T00:00Z", periods=104, freq="h")[::2]
    write_candles(candles(dates), path)

    result = ensure_candle_coverage(
        PAIR,
        "1h",
        data_dir=tmp_path,
        venue="bybit",
        as_of=datetime(2026, 9, 14, 8, 30, tzinfo=UTC),
        download=_answered_download(path),
    )

    assert len(result.remaining_gaps) >= 52
    assert not result.source_answered_gaps


def test_an_unattempted_tail_keeps_an_answered_interior_hole_unattested(tmp_path):
    # The tail since the last stored candle was downloaded as nothing (the
    # fake returns no gap for it), so it is not an answered hole.
    from ohlryn.acquisition.result import CandleAcquisitionResult
    from ohlryn.acquisition.store import read_stored_candles

    path = resolve_candle_destination(PAIR, "1h", data_dir=tmp_path, venue="bybit")
    write_candles(candles(["2026-09-21T00:00Z", "2026-09-21T02:00Z"]), path)

    def download(*args, **kwargs):
        interior = kwargs["start"] == datetime(2026, 9, 21, 1, tzinfo=UTC)
        gaps = ((kwargs["start"], kwargs["end"]),) if interior else ()
        return CandleAcquisitionResult(
            path, read_stored_candles(path), False, (), gaps, source_answered_gaps=True
        )

    result = ensure_candle_coverage(
        PAIR,
        "1h",
        data_dir=tmp_path,
        venue="bybit",
        as_of=datetime(2026, 9, 21, 4, 30, tzinfo=UTC),
        download=download,
    )

    assert datetime(2026, 9, 21, 3, tzinfo=UTC) in [first for first, _last in result.remaining_gaps]
    assert not result.source_answered_gaps
