"""Which candles a run is served: calendar profiles, windows and file layout."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from _engine_backtest import (
    _EPOCH,
    _PAIR,
    Backtester,
    HistoricalDataSource,
    _build,
    _EnterThenExitStrategy,
    _frame,
    _kwargs,
)


def test_a_session_profile_is_stated_by_the_caller_not_assumed():
    # Deriving it from the venue would put a calendar policy in the engine and
    # let an unstated pair silently trade a different timeline.
    kwargs = _kwargs(_EnterThenExitStrategy, [100.0, 100.0])
    del kwargs["pair_session_map"]

    with pytest.raises(TypeError, match="pair_session_map"):
        Backtester(**kwargs)


def test_a_pair_without_a_stated_session_profile_is_refused():
    kwargs = _kwargs(_EnterThenExitStrategy, [100.0, 100.0])
    kwargs["pair_session_map"] = {}

    with pytest.raises(ValueError, match="missing a calendar profile"):
        Backtester(**kwargs)


def test_the_candle_file_layout_is_one_convention_for_both_asset_classes():
    from pathlib import Path

    from ohlryn.backtest.engine.data import resolve_data_file

    root = Path("/data")

    assert (
        resolve_data_file(
            "ETH/USDT:USDT", "15m", data_dir=root, exchange="binance", market_type="crypto"
        )
        == root / "binance" / "futures" / "ETH_USDT_USDT-15m-futures.feather"
    )

    assert (
        resolve_data_file(
            "ETH/USDT", "15m", data_dir=root, exchange="binance", market_type="crypto"
        )
        == root / "binance" / "ETH_USDT-15m.feather"
    )

    assert (
        resolve_data_file("AAPL", "1d", data_dir=root, exchange="us", market_type="stocks")
        == root / "stocks" / "us" / "1d" / "AAPL.parquet"
    )


def _write_candles(venue: Path, pair: str, hours: int, start_offset: int) -> None:
    frame = _frame([100.0] * hours, start_offset=start_offset)
    frame = frame[["date", "open", "high", "low", "close", "volume"]]
    frame.reset_index(drop=True).to_feather(venue / f"{pair}-1h.feather")


def test_a_run_window_is_bounded_by_the_pair_that_runs_out_first(tmp_path):
    from ohlryn.backtest.engine import get_data_end_date, get_data_start_date

    venue = tmp_path / "binance"
    venue.mkdir()
    # AAA spans 00:00-05:00, BBB spans 02:00-04:00. No bound is shared, so
    # taking the wrong end of either range gives a different answer.
    _write_candles(venue, "AAA_USDT", hours=6, start_offset=0)
    _write_candles(venue, "BBB_USDT", hours=3, start_offset=2)

    pairs = ["AAA/USDT", "BBB/USDT"]
    common = {"data_dir": tmp_path, "exchange": "binance", "market_type": "crypto"}

    # The earliest instant any pair can be asked about.
    assert get_data_start_date(pairs, "1h", **common) == _EPOCH
    # BBB runs out first, so the window cannot reach AAA's later candles.
    assert get_data_end_date(pairs, "1h", **common) == _EPOCH + timedelta(hours=4)


def test_a_pair_without_a_file_does_not_narrow_the_window_it_says_nothing_about(tmp_path):
    from ohlryn.backtest.engine import get_data_start_date

    venue = tmp_path / "binance"
    venue.mkdir()
    _write_candles(venue, "AAA_USDT", hours=3, start_offset=2)

    common = {"data_dir": tmp_path, "exchange": "binance", "market_type": "crypto"}

    assert get_data_start_date(["AAA/USDT", "GHOST/USDT"], "1h", **common) == _EPOCH + timedelta(
        hours=2
    )
    # With no file at all there is no window to report.
    assert get_data_start_date(["GHOST/USDT"], "1h", **common) is None


def test_a_stated_session_profile_reaches_whatever_loads_the_candles():
    # A profile the caller states has to survive an injected source, or the run
    # trades a timeline nobody asked for.
    engine = _build(_EnterThenExitStrategy, [100.0] * 4, session="us_rth")

    assert engine.data_provider.pair_session_map == {_PAIR: "us_rth"}


def test_a_session_bound_pair_drops_its_out_of_session_candles(tmp_path):
    # The candles are hourly from midnight UTC, outside US regular hours, so
    # a session-bound pair keeps none of them and an always-open pair keeps all.
    from ohlryn.backtest.engine.data import HistoricalDataSource
    from ohlryn.backtest.engine.market import MarketType

    venue = tmp_path / "binance"
    venue.mkdir()
    _write_candles(venue, "AAA_USDT", hours=4, start_offset=0)

    def source(session: str) -> HistoricalDataSource:
        return HistoricalDataSource(
            start_date=_EPOCH,
            end_date=_EPOCH + timedelta(hours=8),
            data_dir=tmp_path,
            market_type=MarketType.CRYPTO,
            exchange="binance",
            pair_session_map={"AAA/USDT": session},
        )

    assert source("us_rth").load_ohlcv_data("AAA/USDT", "1h").empty
    assert not source("always_open").load_ohlcv_data("AAA/USDT", "1h").empty
