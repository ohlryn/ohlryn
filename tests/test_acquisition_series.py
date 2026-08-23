"""Acquiring non-price series without collapsing absence into an empty value."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest

from ohlryn.acquisition import (
    AcquisitionError,
    SeriesAcquisitionResult,
    publish_series,
    read_stored_series,
    resolve_series_destination,
)
from ohlryn.acquisition.series import series_resume_point


def _utc(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


def test_an_empty_answer_publishes_a_file_distinct_from_an_absent_series(
    tmp_path: Path,
) -> None:
    result = publish_series(
        pair="BTC/USDT:USDT",
        timeframe="8h",
        kind="funding_rate",
        start=_utc("2025-03-01"),
        end=_utc("2025-03-02"),
        data_dir=tmp_path,
        venue="binance",
        frames=(),
        as_of=_utc("2025-03-03"),
    )

    assert isinstance(result, SeriesAcquisitionResult)
    assert result.complete
    assert result.row_count == 0
    assert result.written
    assert result.path.exists()
    assert list(read_stored_series(result.path, kind="funding_rate", timeframe="8h")) == [
        "date",
        "funding_rate",
    ]


def test_the_writer_uses_the_exact_path_the_reader_resolves(tmp_path: Path) -> None:
    destination = resolve_series_destination(
        "BTC/USDT:USDT",
        "1h",
        "oi",
        data_dir=tmp_path,
        venue="bybit",
    )

    assert destination == (tmp_path / "bybit" / "futures" / "BTC_USDT_USDT-1h-oi.feather")


def test_interval_series_store_only_closed_rows_and_report_real_internal_gaps(
    tmp_path: Path,
) -> None:
    frame = pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-03-01T00:00Z", "2025-03-01T02:00Z", "2025-03-01T03:00Z"]),
            "open_interest": [10.0, 12.0, 13.0],
            "open_interest_value": [100.0, 120.0, 130.0],
        }
    )

    result = publish_series(
        pair="BTC/USDT:USDT",
        timeframe="1h",
        kind="oi",
        start=_utc("2025-03-01T00:00"),
        end=_utc("2025-03-01T03:00"),
        data_dir=tmp_path,
        venue="binance",
        frames=(frame,),
        # The 03:00 observation belongs to [03:00, 04:00) and is not closed.
        as_of=_utc("2025-03-01T03:30"),
    )

    assert list(result.frame["date"]) == [
        pd.Timestamp("2025-03-01T00:00Z"),
        pd.Timestamp("2025-03-01T02:00Z"),
    ]
    assert result.remaining_gaps == ((_utc("2025-03-01T01:00"), _utc("2025-03-01T01:00")),)
    assert not result.complete


def test_funding_is_an_event_series_so_a_long_interval_is_not_an_invented_gap(
    tmp_path: Path,
) -> None:
    frame = pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-03-01T00:00Z", "2025-03-01T16:00Z"]),
            "funding_rate": [-0.0001, 0.0002],
        }
    )

    result = publish_series(
        pair="BTC/USDT:USDT",
        timeframe="8h",
        kind="funding_rate",
        start=_utc("2025-03-01T00:00"),
        end=_utc("2025-03-01T16:00"),
        data_dir=tmp_path,
        venue="okx",
        frames=(frame,),
        as_of=_utc("2025-03-01T16:00"),
    )

    assert result.remaining_gaps == ()
    assert result.complete
    assert list(result.frame["funding_rate"]) == [-0.0001, 0.0002]


@pytest.mark.parametrize("invalid_rate", [float("nan"), float("inf")])
def test_funding_acquisition_uses_the_canonical_finite_value_contract(
    tmp_path: Path,
    invalid_rate: float,
) -> None:
    frame = pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-03-01T00:00Z"]),
            "funding_rate": [invalid_rate],
        }
    )

    with pytest.raises(AcquisitionError, match="funding_rate must contain finite numbers"):
        publish_series(
            pair="BTC/USDT:USDT",
            timeframe="8h",
            kind="funding_rate",
            start=_utc("2025-03-01T00:00"),
            end=_utc("2025-03-01T00:00"),
            data_dir=tmp_path,
            venue="okx",
            frames=(frame,),
            as_of=_utc("2025-03-01T00:00"),
        )


def test_an_empty_interval_answer_reports_the_closed_requested_prefix_as_a_gap(
    tmp_path: Path,
) -> None:
    result = publish_series(
        pair="BTC/USDT:USDT",
        timeframe="1h",
        kind="oi",
        start=_utc("2025-03-01T00:00"),
        end=_utc("2025-03-01T03:00"),
        data_dir=tmp_path,
        venue="binance",
        frames=(),
        as_of=_utc("2025-03-01T03:30"),
    )

    assert not result.path.exists()
    assert result.remaining_gaps == ((_utc("2025-03-01T00:00"), _utc("2025-03-01T02:00")),)
    assert not result.complete


def test_a_closed_trailing_interval_suffix_is_reported_as_a_gap(tmp_path: Path) -> None:
    result = publish_series(
        pair="BTC/USDT:USDT",
        timeframe="1h",
        kind="taker_volume",
        start=_utc("2025-03-01T00:00"),
        end=_utc("2025-03-01T03:00"),
        data_dir=tmp_path,
        venue="binance",
        frames=(
            pd.DataFrame(
                {
                    "date": pd.to_datetime(["2025-03-01T00:00Z"]),
                    "taker_buy_volume": [5.0],
                }
            ),
        ),
        as_of=_utc("2025-03-01T04:00"),
    )

    assert result.remaining_gaps == ((_utc("2025-03-01T01:00"), _utc("2025-03-01T03:00")),)
    assert not result.complete


def test_gap_detection_uses_observation_grid_for_an_unaligned_request(
    tmp_path: Path,
) -> None:
    result = publish_series(
        pair="BTC/USDT:USDT",
        timeframe="1h",
        kind="oi",
        start=_utc("2025-03-01T00:30"),
        end=_utc("2025-03-01T03:30"),
        data_dir=tmp_path,
        venue="binance",
        frames=(
            pd.DataFrame(
                {
                    "date": pd.to_datetime(["2025-03-01T01:00Z", "2025-03-01T03:00Z"]),
                    "open_interest": [10.0, 12.0],
                }
            ),
        ),
        as_of=_utc("2025-03-01T04:00"),
    )

    assert result.remaining_gaps == ((_utc("2025-03-01T02:00"), _utc("2025-03-01T02:00")),)


def test_an_earlier_run_does_not_delete_later_rows_already_on_disk(tmp_path: Path) -> None:
    later = pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-03-02T00:00Z"]),
            "funding_rate": [0.0002],
        }
    )
    publish_series(
        pair="BTC/USDT:USDT",
        timeframe="8h",
        kind="funding_rate",
        start=_utc("2025-03-02"),
        end=_utc("2025-03-02"),
        data_dir=tmp_path,
        venue="binance",
        frames=(later,),
        as_of=_utc("2025-03-03"),
    )
    earlier = pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-03-01T00:00Z"]),
            "funding_rate": [0.0001],
        }
    )

    result = publish_series(
        pair="BTC/USDT:USDT",
        timeframe="8h",
        kind="funding_rate",
        start=_utc("2025-03-01"),
        end=_utc("2025-03-01"),
        data_dir=tmp_path,
        venue="binance",
        frames=(earlier,),
        as_of=_utc("2025-03-01T01:00"),
    )

    assert list(result.frame["date"]) == [
        pd.Timestamp("2025-03-01T00:00Z"),
        pd.Timestamp("2025-03-02T00:00Z"),
    ]


def test_new_companion_values_do_not_invent_values_for_legacy_rows(
    tmp_path: Path,
) -> None:
    destination = resolve_series_destination(
        "BTC/USDT:USDT",
        "1h",
        "oi",
        data_dir=tmp_path,
        venue="binance",
    )
    destination.parent.mkdir(parents=True)
    pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-03-01T00:00Z"]),
            "open_interest": [10.0],
        }
    ).to_feather(destination)

    result = publish_series(
        pair="BTC/USDT:USDT",
        timeframe="1h",
        kind="oi",
        start=_utc("2025-03-01T00:00"),
        end=_utc("2025-03-01T01:00"),
        data_dir=tmp_path,
        venue="binance",
        frames=(
            pd.DataFrame(
                {
                    "date": pd.to_datetime(["2025-03-01T01:00Z"]),
                    "open_interest": [11.0],
                    "open_interest_value": [110.0],
                }
            ),
        ),
        as_of=_utc("2025-03-01T02:00"),
    )

    assert pd.isna(result.frame["open_interest_value"].iloc[0])
    assert result.frame["open_interest_value"].iloc[1] == 110.0


def test_incremental_series_refresh_resumes_at_latest_observation() -> None:
    stored = pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-03-20T08:00:00Z", "2025-03-21T00:00:00Z"]),
            "funding_rate": [0.0001, 0.0002],
        }
    )

    assert series_resume_point(
        stored,
        datetime(2025, 3, 1, tzinfo=UTC),
        incremental=True,
    ) == datetime(2025, 3, 21, tzinfo=UTC)


def test_explicit_series_backfill_honours_an_older_start() -> None:
    stored = pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-03-20T08:00:00Z", "2025-03-21T00:00:00Z"]),
            "funding_rate": [0.0001, 0.0002],
        }
    )
    requested = datetime(2025, 3, 1, tzinfo=UTC)

    assert series_resume_point(stored, requested, incremental=False) == requested
