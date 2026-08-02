"""What the loop does on a candle: ladders, additions, budgets, liquidation."""

from __future__ import annotations

from datetime import timedelta

import pytest
from _engine_backtest import (
    _EPOCH,
    _PAIR,
    _TIMEFRAME,
    StrategyRun,
    _AdjustingStrategy,
    _build,
    _CappedStrategy,
    _EnterThenExitStrategy,
    _redacted_22519de132dfa21e,
    _LeveredStrategy,
    _WeightedRunStrategy,
)


def test_a_grid_level_the_candle_reaches_opens_a_position_without_an_entry_signal():
    # The ladder is its own entry path: a strategy that only rests levels still
    # trades, so a run that never reaches the grid stage reports a flat account.
    # The candle opens at 92 below the level at 95 and closes back at 94, so a
    # fill at the level, at the close, or at the open are three distinct prices
    # and only the open is a resting order taking its price improvement.
    engine = _build(_redacted_22519de132dfa21e, [100.0, 100.0, 94.0, 94.0], opens=[100.0, 100.0, 92.0, 94.0])

    trades, _ = engine.run()

    assert engine._has_grid["toy"] is True
    assert len(trades) == 1
    assert trades[0].entry_price == pytest.approx(92.0)


def test_a_level_the_market_never_reaches_stays_unfilled():
    engine = _build(_redacted_22519de132dfa21e, [100.0, 100.0, 99.0, 99.0])

    trades, _ = engine.run()

    # Asserting the ladder was consulted separates "the market stayed above the
    # level" from "the grid stage never ran", which look the same from here.
    assert engine._has_grid["toy"] is True
    assert trades == []


def test_a_strategy_that_adds_to_its_position_records_a_second_entry():
    engine = _build(_AdjustingStrategy, [100.0, 100.0, 100.0, 100.0, 100.0])

    trades, _ = engine.run()

    assert len(trades) == 1
    assert trades[0].nr_of_successful_entries == 2


def test_an_adjustment_budget_of_zero_leaves_the_position_as_opened():
    # The cap is counted against entries and exits already recorded, so a
    # strategy that opts in but budgets nothing must not add.
    engine = _build(
        _AdjustingStrategy,
        [100.0, 100.0, 100.0, 100.0, 100.0],
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[_PAIR],
                strategy_cls=_AdjustingStrategy,
                strategy_id="toy",
                strategy_params={"max_position_adjustments": 0},
            )
        ],
    )

    trades, _ = engine.run()

    assert len(trades) == 1
    assert trades[0].nr_of_successful_entries == 1


def _exit_profit_only_run(flag: bool):
    return _build(
        _EnterThenExitStrategy,
        [100.0, 100.0, 100.0, 90.0, 90.0, 90.0, 90.0],
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[_PAIR],
                strategy_cls=_EnterThenExitStrategy,
                strategy_id="toy",
                strategy_params={"exit_profit_only": flag},
            )
        ],
    ).run()


def test_an_exit_signal_is_declined_while_the_position_is_under_water():
    # The signal lands on the fifth candle and the run ends on the seventh, so
    # a declined exit shows up as the position surviving to the end of the run
    # rather than as an account that never closed anything.
    declined, _ = _exit_profit_only_run(True)
    honoured, _ = _exit_profit_only_run(False)

    assert honoured[0].exit_date == _EPOCH + timedelta(hours=4)
    assert declined[0].exit_date == _EPOCH + timedelta(hours=6)


def test_a_ranked_run_fills_its_open_position_budget_in_ranked_order():
    # Both instruments signal on the same candle, so which one trades is
    # decided by the ranking and how many by the cap.
    engine = _build(_CappedStrategy, [100.0, 100.0, 110.0, 120.0], pairs=["AAA/USDT", "BBB/USDT"])

    trades, _ = engine.run()

    assert engine._has_ranking["toy"] is True
    assert [trade.pair for trade in trades] == ["BBB/USDT"]


def test_a_position_cap_of_two_lets_both_instruments_trade():
    # The contrast to the case above: same instruments, same candles, only the
    # budget differs, so a cap that stopped being read shows up as these two
    # agreeing.
    engine = _build(
        _CappedStrategy,
        [100.0, 100.0, 110.0, 120.0],
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=["AAA/USDT", "BBB/USDT"],
                strategy_cls=_CappedStrategy,
                strategy_id="toy",
                strategy_params={"max_open_trades": 2},
            )
        ],
    )

    trades, _ = engine.run()

    assert sorted(trade.pair for trade in trades) == ["AAA/USDT", "BBB/USDT"]


def test_two_strategies_in_one_run_are_capped_by_their_capital_shares():
    engine = _build(
        _WeightedRunStrategy,
        [100.0, 100.0, 110.0, 120.0, 120.0],
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=["AAA/USDT"],
                strategy_cls=_WeightedRunStrategy,
                strategy_id="major",
                capital_weight=0.75,
            ),
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=["BBB/USDT"],
                strategy_cls=_WeightedRunStrategy,
                strategy_id="minor",
                capital_weight=0.25,
            ),
        ],
    )

    trades, _ = engine.run()

    stakes = {trade.strategy_id: trade.stake_amount for trade in trades}
    assert stakes["major"] == pytest.approx(stakes["minor"] * 3)


def test_a_levered_position_is_liquidated_when_the_market_runs_through_its_margin():
    # At fifty times leverage the margin is gone by a two per cent adverse move;
    # the drop here is far past that so the check cannot be missed by a rounding
    # argument. The position has to be closed by the liquidation stage rather
    # than riding the fall down to the exit signal.
    engine = _build(_LeveredStrategy, [100.0, 100.0, 100.0, 60.0, 60.0])

    trades, _ = engine.run()

    assert len(trades) == 1
    assert not trades[0].is_open
    assert trades[0].custom_data.get("exit_tag") == "liquidation"
    assert trades[0].exit_date == _EPOCH + timedelta(hours=3)

