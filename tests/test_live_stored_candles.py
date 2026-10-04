"""`LocalCandleStore.read_range`: a console scroll's stored-file fallback."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from ohlryn.application.live import stored_candles as stored_candles_module
from ohlryn.application.live.stored_candles import LocalCandleStore
from ohlryn.backtest.engine.data import resolve_data_file
from ohlryn.backtest.engine.market import MarketType


def _write_feather(tmp_path, instrument_id, label, opened, closes):
    path = resolve_data_file(
        instrument_id,
        label,
        data_dir=tmp_path / "data",
        exchange="binance",
        market_type=MarketType.CRYPTO,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "date": opened,
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1.0] * len(closes),
        }
    ).to_feather(path)
    return path


@pytest.fixture(autouse=True)
def _clear_range_cache():
    stored_candles_module._RANGE_FRAME_CACHE.clear()
    yield
    stored_candles_module._RANGE_FRAME_CACHE.clear()


def _store(tmp_path):
    return LocalCandleStore(
        directory=tmp_path / "data", exchange="binance", market_type=MarketType.CRYPTO
    )


def _series(n, step=timedelta(hours=1), start=datetime(2024, 1, 1, tzinfo=UTC)):
    opened = pd.date_range(start, periods=n, freq=step, tz="UTC")
    closes = [float(100 + i) for i in range(n)]
    return opened, closes


def test_read_range_gives_only_the_rows_inside_the_half_open_window(tmp_path):
    opened, closes = _series(10)
    _write_feather(tmp_path, "BTC/USDT:USDT", "1h", opened, closes)
    store = _store(tmp_path)

    frame = store.read_range(
        "BTC/USDT:USDT",
        "1h",
        timedelta(hours=1),
        start=opened[2].to_pydatetime(),
        end=opened[5].to_pydatetime(),
    )

    assert frame is not None
    assert len(frame) == 3
    assert frame.open_time_at(0) == opened[2].to_pydatetime()
    assert frame.open_time_at(2) == opened[4].to_pydatetime()


def test_read_range_is_none_for_a_window_the_file_holds_nothing_in(tmp_path):
    opened, closes = _series(10)
    _write_feather(tmp_path, "BTC/USDT:USDT", "1h", opened, closes)
    store = _store(tmp_path)

    before_the_file = store.read_range(
        "BTC/USDT:USDT",
        "1h",
        timedelta(hours=1),
        start=opened[0].to_pydatetime() - timedelta(days=10),
        end=opened[0].to_pydatetime() - timedelta(days=9),
    )

    assert before_the_file is None


def test_read_range_is_none_for_a_missing_file(tmp_path):
    store = _store(tmp_path)

    assert (
        store.read_range(
            "BTC/USDT:USDT",
            "1h",
            timedelta(hours=1),
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
        )
        is None
    )


def test_read_range_is_none_and_logged_for_a_corrupt_file(tmp_path, caplog):
    path = resolve_data_file(
        "BTC/USDT:USDT",
        "1h",
        data_dir=tmp_path / "data",
        exchange="binance",
        market_type=MarketType.CRYPTO,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    # Not a feather file at all.
    path.write_bytes(b"not a feather file")
    store = _store(tmp_path)

    with caplog.at_level("WARNING"):
        result = store.read_range(
            "BTC/USDT:USDT",
            "1h",
            timedelta(hours=1),
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
        )

    assert result is None
    assert "unreadable" in caplog.text


def _stock_store(tmp_path):
    return LocalCandleStore(
        directory=tmp_path / "data", exchange="nasdaq", market_type=MarketType.STOCK
    )


def _write_stock_parquet(tmp_path, instrument_id, label, opened, closes):
    path = resolve_data_file(
        instrument_id,
        label,
        data_dir=tmp_path / "data",
        exchange="nasdaq",
        market_type=MarketType.STOCK,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "date": opened,
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1.0] * len(closes),
        }
    ).to_parquet(path)
    return path


def test_read_range_does_not_renormalize_a_parquet_file_on_a_second_request(tmp_path, monkeypatch):
    opened, closes = _series(10)
    _write_stock_parquet(tmp_path, "AAPL", "1h", opened, closes)
    store = _stock_store(tmp_path)
    calls = []
    original = stored_candles_module.load_local_tabular_candle_frame

    def counting(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(stored_candles_module, "load_local_tabular_candle_frame", counting)

    store.read_range(
        "AAPL",
        "1h",
        timedelta(hours=1),
        start=opened[0].to_pydatetime(),
        end=opened[5].to_pydatetime(),
    )
    store.read_range(
        "AAPL",
        "1h",
        timedelta(hours=1),
        start=opened[5].to_pydatetime(),
        end=opened[9].to_pydatetime(),
    )

    assert len(calls) == 1


def test_read_range_rereads_once_the_file_changes(tmp_path, monkeypatch):
    opened, closes = _series(10)
    path = _write_stock_parquet(tmp_path, "AAPL", "1h", opened, closes)
    store = _stock_store(tmp_path)
    calls = []
    original = stored_candles_module.load_local_tabular_candle_frame

    def counting(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(stored_candles_module, "load_local_tabular_candle_frame", counting)

    store.read_range(
        "AAPL",
        "1h",
        timedelta(hours=1),
        start=opened[0].to_pydatetime(),
        end=opened[5].to_pydatetime(),
    )

    more_opened, more_closes = _series(12)
    pd.DataFrame(
        {
            "date": more_opened,
            "open": more_closes,
            "high": more_closes,
            "low": more_closes,
            "close": more_closes,
            "volume": [1.0] * len(more_closes),
        }
    ).to_parquet(path)

    store.read_range(
        "AAPL",
        "1h",
        timedelta(hours=1),
        start=opened[0].to_pydatetime(),
        end=opened[5].to_pydatetime(),
    )

    assert len(calls) == 2


def test_read_range_is_thread_safe_under_concurrent_cache_misses(tmp_path, monkeypatch):
    """동시 cache miss가 LRU dict를 레이스로 깨지 않는다 (C6-R S-M3).

    여러 `to_thread` 워커가 동시에 서로 다른 키로 미스를 내면 `move_to_end`/
    `popitem`이 경합해 KeyError가 날 수 있다 -- lock 없이는 재현되고, lock이
    있으면 재현되지 않는다. 로더에 지연을 둬 경합 창을 넓힌다.
    """

    import threading
    import time

    opened, closes = _series(10)
    pairs = [f"PAIR{i}" for i in range(8)]
    for pair in pairs:
        _write_stock_parquet(tmp_path, pair, "1h", opened, closes)
    store = _stock_store(tmp_path)
    original = stored_candles_module.load_local_tabular_candle_frame

    def slow(*args, **kwargs):
        time.sleep(0.01)
        return original(*args, **kwargs)

    monkeypatch.setattr(stored_candles_module, "load_local_tabular_candle_frame", slow)

    errors: list[BaseException] = []

    def worker(pair):
        try:
            store.read_range(
                pair,
                "1h",
                timedelta(hours=1),
                start=opened[0].to_pydatetime(),
                end=opened[5].to_pydatetime(),
            )
        except BaseException as exc:  # noqa: BLE001 - a race must surface here, not crash the thread silently
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(pair,)) for pair in pairs * 3]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert (
        len(stored_candles_module._RANGE_FRAME_CACHE)
        <= stored_candles_module._RANGE_FRAME_CACHE_MAX
    )
