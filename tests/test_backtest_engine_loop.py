"""The loop's own contract: what a run does with the signals it is given."""

from __future__ import annotations

from datetime import timedelta

import pytest
from _engine_backtest import (
    _EPOCH,
    _PAIR,
    _TIMEFRAME,
    _build,
    _EnterThenExitStrategy,
    _RankingStrategy,
)

from ohlryn.backtest.engine.loop import _declares_own
from ohlryn.strategy import IStrategy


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

    assert engine._has_ranking["example"] is False
    assert engine._has_grid["example"] is False


def test_a_strategy_declaring_its_own_candidate_ranking_is_detected():
    engine = _build(_RankingStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])

    assert engine._has_ranking["example"] is True


def test_capability_detection_reads_the_declaring_class_not_one_named_base():
    # A strategy on any base inherits the contract default, so only a class
    # that declares the name itself counts as overriding it.
    assert _declares_own(_EnterThenExitStrategy, "rank_candidates") is False
    assert _declares_own(_RankingStrategy, "rank_candidates") is True
    assert _declares_own(IStrategy, "rank_candidates") is False


def test_a_cash_account_is_refused_rather_than_skipping_liquidation():
    with pytest.raises(ValueError, match="cross or isolated"):
        _build(_EnterThenExitStrategy, [100.0, 100.0], margin_mode="cash")


def test_a_missing_bar_answers_empty_rather_than_absent():
    # Callers ask `bar.empty`; answering None would invert that branch.
    engine = _build(_EnterThenExitStrategy, [100.0, 101.0, 102.0])
    proxy = engine.strategy_map[(_PAIR, "example")].dp
    proxy.load_ohlcv_data(_PAIR, _TIMEFRAME)

    bar = proxy.get_latest_bar(_PAIR, _TIMEFRAME, _EPOCH - timedelta(days=1))

    assert bar is not None
    assert bar.empty


class _LifecycleStrategy(_EnterThenExitStrategy):
    """Record what the run had told it by the time it was started."""

    started: list[object] = []

    async def bot_start(self):
        type(self).started.append(self.dp.get_latest_bar(_PAIR, _TIMEFRAME, _EPOCH))


def test_a_strategy_is_started_before_the_run_has_any_market_time_to_offer():
    # `bot_start` is the strategy's chance to set itself up, and it happens
    # before the walk. A run that had already served a candle by then would let
    # a strategy read the market outside the causal path everything else takes.
    strategy_cls = type("_Lifecycle", (_LifecycleStrategy,), {"started": []})

    _build(strategy_cls, [100.0, 100.0, 110.0, 120.0, 120.0]).run()

    assert len(strategy_cls.started) == 1
    bar = strategy_cls.started[0]
    assert bar is None or bar.empty
