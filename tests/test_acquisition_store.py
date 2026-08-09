"""Where acquired candles land, and what is checked before they are stored.

The point of these checks is that the writer is bound to the reader: the file a
download produces is at the path the loader resolves, in the shape the loader
validates. A writer that agreed with the reader only by coincidence would pass
its own round-trip and still hand a run something it refuses.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from ohlryn.acquisition import (
    AcquisitionError,
    canonical_candle_frame,
    drop_forming_candles,
    empty_candle_frame,
    find_gaps,
    merge_candles,
    read_stored_candles,
    resolve_candle_destination,
    write_candles,
)
from ohlryn.backtest.engine.data import load_ohlcv_data, resolve_data_file
from ohlryn.backtest.engine.market import MarketType

_HOUR = timedelta(hours=1)


def _candles(count: int, *, start: str = "2025-03-01", freq: str = "1h") -> pd.DataFrame:
    dates = pd.date_range(start, periods=count, freq=freq, tz="UTC")
    return pd.DataFrame(
        {
            "date": dates,
            "open": [100.0] * count,
            "high": [101.0] * count,
            "low": [99.0] * count,
            "close": [100.5] * count,
            "volume": [10.0] * count,
        }
    )


def test_the_destination_is_the_path_the_loader_resolves(tmp_path: Path) -> None:
    for pair in ("BTC/USDT", "BTC/USDT:USDT"):
        assert resolve_candle_destination(
            pair, "1h", data_dir=tmp_path, venue="binance"
        ) == resolve_data_file(
            pair,
            "1h",
            data_dir=tmp_path,
            exchange="binance",
            market_type=MarketType.CRYPTO,
        )


def test_stored_candles_are_the_ones_the_backtest_loader_reads_back(tmp_path: Path) -> None:
    frame = _candles(6)
    destination = resolve_candle_destination(
        "BTC/USDT:USDT", "1h", data_dir=tmp_path, venue="binance"
    )

    write_candles(frame, destination)

    loaded = load_ohlcv_data(
        "BTC/USDT:USDT",
        "1h",
        datetime(2025, 3, 1, tzinfo=UTC),
        datetime(2025, 3, 2, tzinfo=UTC),
        data_dir=tmp_path,
        exchange="binance",
    )
    pd.testing.assert_frame_equal(loaded.reset_index(drop=True), frame)


def test_a_frame_that_is_not_canonical_is_refused_before_anything_is_written(
    tmp_path: Path,
) -> None:
    broken = _candles(2)
    broken.loc[0, "high"] = 1.0  # below the low: not a price envelope
    destination = tmp_path / "binance" / "BTC_USDT-1h.feather"

    with pytest.raises(AcquisitionError, match="not canonical"):
        write_candles(broken, destination)

    assert not destination.exists()
    assert list(destination.parent.glob("*")) == []


def test_a_refused_frame_leaves_the_previously_stored_one_untouched(tmp_path: Path) -> None:
    destination = tmp_path / "binance" / "BTC_USDT-1h.feather"
    write_candles(_candles(3), destination)
    original = destination.read_bytes()

    broken = _candles(2)
    broken.loc[1, "volume"] = -1.0
    with pytest.raises(AcquisitionError):
        write_candles(broken, destination)

    assert destination.read_bytes() == original


def test_a_write_that_fails_midway_leaves_no_partial_file_behind(
    tmp_path: Path, monkeypatch
) -> None:
    # Validation runs before anything is written, so reaching the rename at all
    # takes a failure the frame cannot cause. Without this, the cleanup branch
    # is unreachable from the suite and its absence would go unnoticed.
    destination = tmp_path / "binance" / "BTC_USDT-1h.feather"
    write_candles(_candles(3), destination)
    original = destination.read_bytes()

    def fail_to_rename(self, _target):
        raise OSError("cross-device link")

    monkeypatch.setattr(Path, "replace", fail_to_rename)

    with pytest.raises(OSError, match="cross-device link"):
        write_candles(_candles(5), destination)

    assert destination.read_bytes() == original
    assert list(destination.parent.glob("*.partial")) == []


def test_two_writers_of_one_series_do_not_share_a_temporary_file(tmp_path: Path) -> None:
    # A shared temporary name lets one writer truncate the buffer another is
    # still filling, and then promote the mix to the destination — which is
    # neither the previous file nor a complete new one.
    destination = tmp_path / "binance" / "BTC_USDT-1h.feather"
    seen: list[str] = []
    real_to_feather = pd.DataFrame.to_feather

    def record(self, path, *args, **kwargs):
        seen.append(Path(path).name)
        return real_to_feather(self, path, *args, **kwargs)

    original = pd.DataFrame.to_feather
    pd.DataFrame.to_feather = record  # type: ignore[method-assign]
    try:
        write_candles(_candles(3), destination)
        write_candles(_candles(4), destination)
    finally:
        pd.DataFrame.to_feather = original  # type: ignore[method-assign]

    assert len(set(seen)) == 2
    assert all(name.endswith(".partial") for name in seen)


def test_reading_a_missing_file_reports_no_candles_rather_than_failing(tmp_path: Path) -> None:
    assert read_stored_candles(tmp_path / "absent.feather").empty


def test_a_stored_file_that_is_not_canonical_is_an_error_rather_than_something_to_replace(
    tmp_path: Path,
) -> None:
    # Overwriting it would destroy the evidence of whatever produced it.
    path = tmp_path / "BTC_USDT-1h.feather"
    pd.DataFrame({"date": [1, 2], "close": [1.0, 2.0]}).to_feather(path)

    with pytest.raises(AcquisitionError, match="requires column"):
        read_stored_candles(path)


def test_the_later_statement_of_an_open_time_replaces_the_earlier_one() -> None:
    stored = _candles(3)
    corrected = _candles(1, start="2025-03-01T02:00")
    corrected.loc[0, "close"] = 100.9

    merged = merge_candles([stored, corrected])

    assert len(merged) == 3
    assert merged.loc[2, "close"] == 100.9


def test_merging_nothing_gives_the_canonical_empty_frame() -> None:
    merged = merge_candles([empty_candle_frame(), empty_candle_frame()])

    assert merged.empty
    assert list(merged.columns) == ["date", "open", "high", "low", "close", "volume"]


def test_a_candle_is_stored_once_its_interval_has_ended_and_not_before() -> None:
    frame = _candles(3)  # 00:00, 01:00, 02:00

    at_close = drop_forming_candles(frame, _HOUR, as_of=datetime(2025, 3, 1, 3, tzinfo=UTC))
    mid_candle = drop_forming_candles(
        frame, _HOUR, as_of=datetime(2025, 3, 1, 2, 30, tzinfo=UTC)
    )

    # The rule is the readers' visibility rule, open_time + timeframe <= as_of,
    # so a candle that closed exactly at as_of counts as closed.
    assert len(at_close) == 3
    assert len(mid_candle) == 2


def test_a_complete_final_candle_survives_the_forming_candle_cut() -> None:
    # The migrated implementation dropped the last row unconditionally, which
    # discards a complete candle whenever the source ends on one.
    frame = _candles(3)

    kept = drop_forming_candles(frame, _HOUR, as_of=datetime(2025, 3, 1, 5, tzinfo=UTC))

    assert kept["date"].iloc[-1] == pd.Timestamp("2025-03-01T02:00", tz="UTC")


def test_a_gap_names_the_first_and_last_open_time_that_is_missing() -> None:
    present = pd.concat([_candles(2), _candles(2, start="2025-03-01T05:00")], ignore_index=True)

    gaps = find_gaps(canonical_candle_frame(present), _HOUR)

    assert gaps == (
        (datetime(2025, 3, 1, 2, tzinfo=UTC), datetime(2025, 3, 1, 4, tzinfo=UTC)),
    )


def test_a_contiguous_series_reports_no_gaps() -> None:
    assert find_gaps(_candles(48), _HOUR) == ()
    assert find_gaps(_candles(1), _HOUR) == ()
