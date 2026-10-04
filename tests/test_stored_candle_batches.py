"""A feather store is read by record batch: the newest ones for a seed, a window's for a range.

The batch readers must give what reading and normalizing the whole file gives
for the same question, so every case here is held against that whole read, on
files written with small record batches so a boundary falls inside the data.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.feather
import pytest

from ohlryn._validation import SpecValidationError
from ohlryn.application.live.stored_candles import LocalCandleStore
from ohlryn.backtest.engine.data import resolve_data_file
from ohlryn.backtest.engine.market import MarketType
from ohlryn.calendar import CalendarId, get_calendar
from ohlryn.data.sources import tabular
from ohlryn.data.sources.tabular import (
    NoCandlesOpen,
    load_local_feather_candle_tail,
    load_local_feather_candle_window,
    load_local_tabular_candle_frame,
)

HOUR = timedelta(hours=1)
PAIR = "BTC/USDT:USDT"


def _table(opened, *, offset: float = 100.0) -> pd.DataFrame:
    closes = [offset + i + (i % 7) * 0.25 for i in range(len(opened))]
    return pd.DataFrame(
        {
            "date": opened,
            "open": [c - 0.5 for c in closes],
            "high": [c + 1.0 for c in closes],
            "low": [c - 1.0 for c in closes],
            "close": closes,
            "volume": [float(i % 11) + 1.0 for i in range(len(opened))],
        }
    )


def _write(path: Path, table: pd.DataFrame, *, batch_rows: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pyarrow.feather.write_feather(
        pa.Table.from_pandas(table, preserve_index=False),
        path,
        compression="lz4",
        chunksize=batch_rows,
    )
    return path


def _hourly(rows: int, start=datetime(2024, 1, 1, tzinfo=UTC)):
    return pd.date_range(start, periods=rows, freq="1h", tz="UTC")


@pytest.fixture
def read_batches(monkeypatch):
    """The record batches each read opened, in order."""

    opened: list[int] = []
    original = tabular._FeatherBatches.read

    def counting(self, index):
        opened.append(index)
        return original(self, index)

    monkeypatch.setattr(tabular._FeatherBatches, "read", counting)
    return opened


def _whole(path: Path, **kwargs):
    return load_local_tabular_candle_frame(
        path, storage_format="feather", instrument_id=PAIR, timeframe=HOUR, **kwargs
    )


def _tail(path: Path, last: int, **kwargs):
    return load_local_feather_candle_tail(
        path, instrument_id=PAIR, timeframe=HOUR, last=last, **kwargs
    )


@pytest.mark.parametrize("last", [1, 7, 10, 11, 25, 30, 95, 96, 500])
def test_the_tail_equals_the_whole_read_for_an_always_open_file(tmp_path, last):
    path = _write(tmp_path / "f.feather", _table(_hourly(95)), batch_rows=10)

    expected = _whole(path, last=last)
    actual = _tail(path, last, calendar=get_calendar(CalendarId.ALWAYS_OPEN))

    assert actual == expected
    assert actual.fingerprint() == expected.fingerprint()
    assert len(actual) == min(last, 95)


def test_the_tail_reads_only_the_batches_it_needs(tmp_path, read_batches):
    path = _write(tmp_path / "f.feather", _table(_hourly(100)), batch_rows=10)

    # 25 rows: the last two batches and 5 of the one before.
    _tail(path, 25)

    assert read_batches == [9, 8, 7]


def test_the_tail_stops_on_a_batch_boundary_without_reading_further(tmp_path, read_batches):
    path = _write(tmp_path / "f.feather", _table(_hourly(100)), batch_rows=10)

    _tail(path, 20)

    assert read_batches == [9, 8]


def test_the_tail_of_a_file_shorter_than_last_is_the_whole_file(tmp_path, read_batches):
    path = _write(tmp_path / "f.feather", _table(_hourly(35)), batch_rows=10)

    actual = _tail(path, 500)

    assert actual == _whole(path)
    assert sorted(read_batches) == [0, 1, 2, 3]


def test_the_tail_counts_the_calendar_after_the_filter_not_before(tmp_path, read_batches):
    calendar = get_calendar(CalendarId.CME_GLOBEX)
    # Three weeks of hourly bars around the clock; the weekend and the daily
    # break are in the file and not in the calendar.
    opened = _hourly(24 * 21, start=datetime(2024, 1, 1, tzinfo=UTC))
    path = _write(tmp_path / "f.feather", _table(opened), batch_rows=24)

    expected = _whole(path, last=150, calendar=calendar)
    actual = _tail(path, 150, calendar=calendar)

    assert actual == expected
    assert len(actual) == 150
    # The filter dropped bars, so more batches were needed than 150 rows alone
    # would, and still fewer than the file holds.
    assert 150 // 24 + 1 < len(read_batches) < 21
    # The first bar kept is the first open one the whole read keeps.
    assert actual.open_time_at(0) == expected.open_time_at(0)


def test_the_tail_whose_first_bar_is_the_first_open_bar_of_a_short_file(tmp_path):
    calendar = get_calendar(CalendarId.CME_GLOBEX)
    opened = _hourly(24 * 4, start=datetime(2024, 1, 1, tzinfo=UTC))
    path = _write(tmp_path / "f.feather", _table(opened), batch_rows=24)

    expected = _whole(path, last=10_000, calendar=calendar)
    actual = _tail(path, 10_000, calendar=calendar)

    assert actual == expected
    assert actual.open_time_at(0) == expected.open_time_at(0)


def test_a_calendar_that_opens_for_nothing_is_no_candles_open(tmp_path):
    calendar = get_calendar(CalendarId.CME_GLOBEX)
    # Saturday only: the venue is closed for all of it.
    opened = _hourly(10, start=datetime(2024, 1, 6, 6, tzinfo=UTC))
    path = _write(tmp_path / "f.feather", _table(opened), batch_rows=4)

    with pytest.raises(NoCandlesOpen):
        _whole(path, last=5, calendar=calendar)
    with pytest.raises(NoCandlesOpen):
        _tail(path, 5, calendar=calendar)


def test_a_file_whose_batches_overlap_in_time_is_read_whole(tmp_path):
    opened = list(_hourly(40))
    # The newest batch is written first: reading the newest batch would not
    # give the newest rows.
    shuffled = opened[20:30] + opened[:20] + opened[30:]
    path = _write(tmp_path / "f.feather", _table(shuffled), batch_rows=10)

    assert _tail(path, 15) == _whole(path, last=15)


def test_a_duplicate_across_a_seam_of_the_batches_read_is_refused_as_the_whole_read_does(
    tmp_path,
):
    opened = list(_hourly(30))
    opened[20] = opened[19]
    path = _write(tmp_path / "f.feather", _table(opened), batch_rows=10)

    with pytest.raises(SpecValidationError, match="unique"):
        _whole(path, last=15)
    with pytest.raises(SpecValidationError, match="unique"):
        _tail(path, 15)


def test_a_duplicate_wholly_inside_the_unread_batches_is_not_reported(tmp_path):
    opened = list(_hourly(30))
    opened[5] = opened[4]
    path = _write(tmp_path / "f.feather", _table(opened), batch_rows=10)

    with pytest.raises(SpecValidationError, match="unique"):
        _whole(path, last=15)
    # The seed is the newest rows; rows it never reads are not its to validate.
    assert len(_tail(path, 15)) == 15


def test_a_naive_open_time_is_refused_with_the_same_message(tmp_path):
    opened = pd.date_range("2024-01-01", periods=30, freq="1h")
    path = _write(tmp_path / "f.feather", _table(opened), batch_rows=10)

    with pytest.raises(SpecValidationError, match="timezone-aware UTC"):
        _tail(path, 5)


def test_a_file_without_the_open_time_column_is_refused_with_the_same_message(tmp_path):
    path = _write(tmp_path / "f.feather", _table(_hourly(30)).drop(columns=["date"]), batch_rows=10)

    with pytest.raises(SpecValidationError, match="requires column: date"):
        _tail(path, 5)


def test_a_file_that_is_not_feather_is_a_candle_data_error(tmp_path):
    path = tmp_path / "f.feather"
    path.write_bytes(b"not a feather file")

    with pytest.raises(SpecValidationError, match="cannot read explicit data_path"):
        _tail(path, 5)
    with pytest.raises(SpecValidationError, match="cannot read explicit data_path"):
        load_local_feather_candle_window(
            path,
            instrument_id=PAIR,
            timeframe=HOUR,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
        )


def test_a_feather_v1_file_is_read_whole(tmp_path):
    path = tmp_path / "f.feather"
    pyarrow.feather.write_feather(
        pa.Table.from_pandas(_table(_hourly(30)), preserve_index=False), path, version=1
    )

    assert _tail(path, 12) == _whole(path, last=12)


def _window(path: Path, start, end):
    return load_local_feather_candle_window(
        path, instrument_id=PAIR, timeframe=HOUR, start=start, end=end
    )


@pytest.mark.parametrize(
    ("first", "stop"),
    [(0, 5), (8, 13), (10, 20), (25, 26), (95, 200), (0, 100)],
)
def test_a_window_equals_the_same_rows_of_the_whole_read(tmp_path, first, stop):
    opened = _hourly(100)
    path = _write(tmp_path / "f.feather", _table(opened), batch_rows=10)
    start = opened[first].to_pydatetime()
    end = (opened[0] + stop * HOUR).to_pydatetime()
    whole = _whole(path)

    actual = _window(path, start, end)

    assert actual is not None
    last = min(stop, 100)
    assert list(actual.open_time) == list(whole.open_time[first:last])
    assert list(actual.close) == list(whole.close[first:last])


def test_a_window_values_equal_the_whole_reads_values(tmp_path):
    opened = _hourly(100)
    path = _write(tmp_path / "f.feather", _table(opened), batch_rows=10)
    whole = _whole(path)

    actual = _window(path, opened[8].to_pydatetime(), opened[23].to_pydatetime())

    for name in ("open", "high", "low", "close", "volume"):
        assert list(getattr(actual, name)) == list(getattr(whole, name)[8:23])
        assert getattr(actual, name).dtype == getattr(whole, name).dtype
    assert list(actual.open_time) == list(whole.open_time[8:23])


def test_a_window_opens_only_the_batches_it_reaches_into(tmp_path, read_batches):
    opened = _hourly(100)
    path = _write(tmp_path / "f.feather", _table(opened), batch_rows=10)

    _window(path, opened[28].to_pydatetime(), opened[33].to_pydatetime())

    assert read_batches == [2, 3]


def test_a_window_the_file_holds_nothing_in_opens_no_batch(tmp_path, read_batches):
    opened = _hourly(100)
    path = _write(tmp_path / "f.feather", _table(opened), batch_rows=10)

    assert (
        _window(path, opened[0].to_pydatetime() - timedelta(days=9), opened[0].to_pydatetime())
        is None
    )
    assert (
        _window(path, opened[-1].to_pydatetime() + HOUR, opened[-1].to_pydatetime() + 9 * HOUR)
        is None
    )
    assert read_batches == []


def test_a_window_in_a_gap_between_batches_is_none(tmp_path, read_batches):
    first = list(_hourly(10))
    second = list(_hourly(10, start=datetime(2024, 3, 1, tzinfo=UTC)))
    path = _write(tmp_path / "f.feather", _table(first + second), batch_rows=10)

    window = _window(path, datetime(2024, 2, 1, tzinfo=UTC), datetime(2024, 2, 2, tzinfo=UTC))

    assert window is None
    assert read_batches == []


def test_the_store_reads_a_seed_and_a_range_through_the_batches(tmp_path, read_batches):
    opened = _hourly(100)
    path = resolve_data_file(
        PAIR,
        "1h",
        data_dir=tmp_path / "data",
        exchange="binance",
        market_type=MarketType.CRYPTO,
    )
    _write(path, _table(opened), batch_rows=10)
    store = LocalCandleStore(
        directory=tmp_path / "data", exchange="binance", market_type=MarketType.CRYPTO
    )

    seed = store.read(PAIR, "1h", HOUR, last=12, calendar=get_calendar(CalendarId.ALWAYS_OPEN))
    assert seed == _whole(path, last=12)
    assert read_batches == [9, 8]

    read_batches.clear()
    ranged = store.read_range(
        PAIR, "1h", HOUR, start=opened[41].to_pydatetime(), end=opened[44].to_pydatetime()
    )
    assert ranged is not None
    assert len(ranged) == 3
    assert read_batches == [4]


def test_the_store_without_last_reads_the_file_whole(tmp_path, read_batches):
    opened = _hourly(30)
    path = resolve_data_file(
        PAIR,
        "1h",
        data_dir=tmp_path / "data",
        exchange="binance",
        market_type=MarketType.CRYPTO,
    )
    _write(path, _table(opened), batch_rows=10)
    store = LocalCandleStore(
        directory=tmp_path / "data", exchange="binance", market_type=MarketType.CRYPTO
    )

    assert store.read(PAIR, "1h", HOUR) == _whole(path)
    assert read_batches == []


def test_the_arrow_pool_is_released_after_each_read(tmp_path, monkeypatch):
    opened = _hourly(40)
    path = _write(tmp_path / "f.feather", _table(opened), batch_rows=10)
    released: list[int] = []
    monkeypatch.setattr(tabular, "release_arrow_memory", lambda: released.append(1))

    _tail(path, 5)
    _window(path, opened[0].to_pydatetime(), opened[3].to_pydatetime())

    assert released == [1, 1]


def test_a_pool_that_cannot_release_does_not_fail_the_read(tmp_path, monkeypatch):
    path = _write(tmp_path / "f.feather", _table(_hourly(40)), batch_rows=10)

    def broken():
        raise RuntimeError("no release")

    monkeypatch.setattr(tabular.pa, "default_memory_pool", broken)

    assert _tail(path, 5) == _whole(path, last=5)
