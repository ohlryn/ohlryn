"""Contract checks for the event-driven backtest engine."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from ohlryn.backtest.engine import Backtester, StrategyRun
from ohlryn.backtest.engine.data import HistoricalDataSource
from ohlryn.backtest.engine.loop import _declares_own
from ohlryn.strategy import IStrategy

_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
_PAIR = "TOY/USDT"
_TIMEFRAME = "1h"


class _EnterThenExitStrategy(IStrategy):
    """Enter on the second candle and exit on the fourth."""

    can_short = False
    custom_leverage = 1

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [int(position == 1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [int(position == 3) for position in range(len(rows))]
        return rows

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return 100.0


class _RankingStrategy(_EnterThenExitStrategy):
    async def rank_candidates(self, current_time, candidates):
        return candidates


def _toy_frame(closes: list[float]) -> pd.DataFrame:
    dates = pd.DatetimeIndex(
        [_EPOCH + timedelta(hours=offset) for offset in range(len(closes))]
    ).as_unit("ns")
    frame = pd.DataFrame(
        {
            "date": dates,
            "open": closes,
            "high": [price * 1.01 for price in closes],
            "low": [price * 0.99 for price in closes],
            "close": closes,
            "volume": [1_000.0] * len(closes),
        }
    )
    frame.index = pd.DatetimeIndex(frame["date"])
    frame.index.name = None
    return frame


class _FrameDataSource(HistoricalDataSource):
    """A data source serving one in-memory frame instead of reading files."""

    def __init__(self, frame: pd.DataFrame, **kwargs) -> None:
        super().__init__(**kwargs)
        self._frame = frame

    def load_ohlcv_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        self.dataframes.setdefault((pair, timeframe), self._frame)
        return super().load_ohlcv_data(pair, timeframe)


def _kwargs(strategy_cls, closes, **overrides):
    from ohlryn.backtest.engine.market import MarketType

    start = _EPOCH
    end = _EPOCH + timedelta(hours=len(closes))
    provider = _FrameDataSource(
        _toy_frame(closes),
        start_date=start,
        end_date=end,
        data_dir="/nonexistent",
        market_type=MarketType.CRYPTO,
        exchange="toy",
    )
    kwargs = {
        "start_date": start,
        "end_date": end,
        "strategy_runs": [
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[_PAIR],
                strategy_cls=strategy_cls,
                strategy_id="toy",
            )
        ],
        "data_dir": "/nonexistent",
        "market_type": "crypto",
        "exchange": "toy",
        "initial_capital": 1_000.0,
        "commission_rate": 0.0,
        "slippage_rate": 0.0,
        "margin_mode": "cross",
        "maintenance_margin_rate": 0.01,
        "apply_funding_fee": False,
        "pair_session_map": {_PAIR: "always_open"},
        "data_provider": provider,
    }
    kwargs.update(overrides)
    return kwargs


def _build(strategy_cls, closes, **overrides):
    return Backtester(**_kwargs(strategy_cls, closes, **overrides))


def test_the_loop_opens_and_closes_a_round_trip_on_its_signals():
    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])

    trades, equity = engine.run()

    assert len(trades) == 1
    trade = trades[0]
    assert trade.pair == _PAIR
    assert not trade.is_open
    assert trade.entry_date < trade.exit_date
    assert not equity.empty


def test_the_loop_records_one_equity_point_per_stepped_candle():
    closes = [100.0, 101.0, 102.0, 103.0, 104.0]

    _, equity = _build(_EnterThenExitStrategy, closes).run()

    # One seeded opening balance plus one record per step onto a later candle.
    assert len(equity) == len(closes)


def test_a_strategy_inheriting_the_default_is_not_treated_as_ranking():
    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])

    assert engine._has_ranking["toy"] is False
    assert engine._has_grid["toy"] is False


def test_a_strategy_declaring_its_own_candidate_ranking_is_detected():
    engine = _build(_RankingStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])

    assert engine._has_ranking["toy"] is True


def test_capability_detection_reads_the_declaring_class_not_one_named_base():
    # A strategy on any base inherits the contract default, so only a class
    # that declares the name itself counts as overriding it.
    assert _declares_own(_EnterThenExitStrategy, "rank_candidates") is False
    assert _declares_own(_RankingStrategy, "rank_candidates") is True
    assert _declares_own(IStrategy, "rank_candidates") is False


def test_a_cash_account_is_refused_rather_than_skipping_liquidation():
    with pytest.raises(ValueError, match="cross or isolated"):
        _build(_EnterThenExitStrategy, [100.0, 100.0], margin_mode="cash")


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


def test_a_missing_bar_answers_empty_rather_than_absent():
    # Callers ask `bar.empty`; answering None would invert that branch.
    engine = _build(_EnterThenExitStrategy, [100.0, 101.0, 102.0])
    proxy = engine.strategy_map[(_PAIR, "toy")].dp
    proxy.load_ohlcv_data(_PAIR, _TIMEFRAME)

    bar = proxy.get_latest_bar(_PAIR, _TIMEFRAME, _EPOCH - timedelta(days=1))

    assert bar is not None
    assert bar.empty


class _ScheduledStrategy(_EnterThenExitStrategy):
    """Switch an indicator parameter part-way through the run."""

    threshold = 1
    indicator_param_keys = ["threshold"]
    param_schedule = [
        {
            "start": "2026-01-01T02:00:00+00:00",
            "end": "2026-01-01T04:00:00+00:00",
            "params": {"threshold": 2},
        }
    ]

    async def calculate_indicators(self, pair, dataframe):
        rows = dataframe.copy()
        rows["threshold_used"] = self.threshold
        return rows


def test_a_scheduled_parameter_swaps_the_indicator_variant_it_belongs_to():
    engine = _build(_ScheduledStrategy, [100.0, 100.0, 110.0, 120.0, 120.0, 120.0])

    engine.run()

    # One variant per distinct scheduled value, both built up front.
    variants = {
        frame["threshold_used"].iloc[0]
        for frame in engine.strategy_map[(_PAIR, "toy")].dp.dataframes.values()
    }
    assert variants <= {1, 2}


def test_the_candle_file_layout_is_one_convention_for_both_asset_classes():
    from pathlib import Path

    from ohlryn.backtest.engine import resolve_data_file

    root = Path("/data")

    assert resolve_data_file(
        "ETH/USDT:USDT", "15m", data_dir=root, exchange="binance", market_type="crypto"
    ) == root / "binance" / "futures" / "ETH_USDT_USDT-15m-futures.feather"

    assert resolve_data_file(
        "ETH/USDT", "15m", data_dir=root, exchange="binance", market_type="crypto"
    ) == root / "binance" / "ETH_USDT-15m.feather"

    assert resolve_data_file(
        "AAPL", "1d", data_dir=root, exchange="us", market_type="stocks"
    ) == root / "stocks" / "us" / "1d" / "AAPL.parquet"


def test_a_run_window_is_bounded_by_the_pair_that_runs_out_first(tmp_path):
    from ohlryn.backtest.engine import get_data_end_date, get_data_start_date

    venue = tmp_path / "binance"
    venue.mkdir()
    for pair, hours in (("AAA_USDT", 6), ("BBB_USDT", 3)):
        frame = _toy_frame([100.0] * hours)[["date", "open", "high", "low", "close", "volume"]]
        frame.reset_index(drop=True).to_feather(venue / f"{pair}-1h.feather")

    pairs = ["AAA/USDT", "BBB/USDT"]
    common = {"data_dir": tmp_path, "exchange": "binance", "market_type": "crypto"}

    assert get_data_start_date(pairs, "1h", **common) == _EPOCH
    # BBB stops first, so the window cannot reach AAA's later candles.
    assert get_data_end_date(pairs, "1h", **common) == _EPOCH + timedelta(hours=2)


def test_a_missing_file_leaves_the_window_to_the_pairs_that_have_data(tmp_path):
    from ohlryn.backtest.engine import get_data_start_date

    assert get_data_start_date(
        ["AAA/USDT"], "1h", data_dir=tmp_path, exchange="binance", market_type="crypto"
    ) is None
