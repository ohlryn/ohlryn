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

from ohlryn.models.trade import PositionEffect


def test_a_grid_level_the_candle_reaches_opens_a_position_without_an_entry_signal():
    # The ladder is its own entry path: a strategy that only rests levels still
    # trades, so a run that never reaches the grid stage reports a flat account.
    # The candle opens at 92 below the level at 95 and closes back at 94, so a
    # fill at the level, at the close, or at the open are three distinct prices
    # and only the open is a resting order taking its price improvement.
    engine = _build(_redacted_22519de132dfa21e, [100.0, 100.0, 94.0, 94.0], opens=[100.0, 100.0, 92.0, 94.0])

    trades, _ = engine.run()

    assert engine._has_grid["example"] is True
    assert len(trades) == 1
    assert trades[0].entry_price == pytest.approx(92.0)


def test_a_level_the_market_never_reaches_stays_unfilled():
    engine = _build(_redacted_22519de132dfa21e, [100.0, 100.0, 99.0, 99.0])

    trades, _ = engine.run()

    # Asserting the ladder was consulted separates "the market stayed above the
    # level" from "the grid stage never ran", which look the same from here.
    assert engine._has_grid["example"] is True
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
                strategy_id="example",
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
                strategy_id="example",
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

    assert engine._has_ranking["example"] is True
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
                strategy_id="example",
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


class _LadderStrategy(_redacted_22519de132dfa21e):
    """Rest several levels below the market and never signal an entry."""

    levels: tuple[float, ...] = (95.0, 90.0)

    async def grid_entries(self, current_time, pair):
        from ohlryn.models.trade import GridEntry, PositionSide

        return [
            GridEntry(
                level=index + 1,
                price=price,
                position_side=PositionSide.LONG,
                stake_amount=100.0,
            )
            for index, price in enumerate(type(self).levels)
        ]


def _ladder(**attributes) -> type:
    return type("_Ladder", (_LadderStrategy,), attributes)


def test_one_candle_reaching_several_levels_fills_all_of_them():
    # A candle that spans the whole ladder fills every level on it. Filling one
    # per candle would spread the entries across a move the market made once.
    engine = _build(
        _ladder(levels=(95.0, 90.0)),
        [100.0, 100.0, 88.0, 88.0],
        opens=[100.0, 100.0, 99.0, 88.0],
    )

    trades, _ = engine.run()

    # Both levels land on the one position the pair holds, so what shows two
    # fills is the entry count rather than a second trade.
    assert len(trades) == 1
    assert trades[0].nr_of_successful_entries == 2


def test_a_level_fills_at_most_once_however_often_the_market_returns_to_it():
    # Three candles cross the same level. A ladder that refilled would open a
    # position per crossing and report an exposure nobody laddered for.
    engine = _build(
        _ladder(levels=(95.0,)),
        [100.0, 100.0, 94.0, 100.0, 94.0, 100.0],
        opens=[100.0, 100.0, 99.0, 94.0, 99.0, 94.0],
    )

    trades, _ = engine.run()

    assert len(trades) == 1


def test_a_candle_that_opens_below_a_level_fills_it_at_the_open():
    # A resting order takes the price the market opened at, not the one it
    # never traded back up to.
    engine = _build(
        _ladder(levels=(95.0,)),
        [100.0, 100.0, 90.0, 90.0],
        opens=[100.0, 100.0, 92.0, 90.0],
    )

    trades, _ = engine.run()

    assert [trade.entry_price for trade in trades] == pytest.approx([92.0])


class _RecordingAdjustingStrategy(_AdjustingStrategy):
    """Add twice, recording the average the position carried at each enquiry."""

    seen_averages: list[float] = []

    async def adjust_trade_position(
        self,
        current_time,
        trade,
        current_rate,
        current_profit,
        min_stake=None,
        max_stake=None,
        **kwargs,
    ):
        type(self).seen_averages.append(trade.current_average_price)
        if trade.nr_of_successful_entries > 2:
            return None
        return 100.0


def test_a_second_addition_measures_from_the_average_the_first_one_made():
    # Each addition moves the average it is judged against, so a strategy that
    # was still shown the opening price would size the second one wrongly.
    strategy_cls = type("_Adding", (_RecordingAdjustingStrategy,), {"seen_averages": []})
    engine = _build(strategy_cls, [100.0, 100.0, 90.0, 80.0, 80.0, 80.0])

    trades, _ = engine.run()

    assert trades[0].nr_of_successful_entries == 3
    # The first enquiry sees the price the position opened at; the later ones
    # see an average that has already moved with the additions.
    assert strategy_cls.seen_averages[0] == pytest.approx(trades[0].entry_price)
    assert strategy_cls.seen_averages[-1] < trades[0].entry_price


def test_equity_is_marked_on_everything_a_position_has_added():
    # Marking only the opening quantity would understate both the gain and the
    # exposure for the whole life of a scaled-in position.
    added, added_equity = _build(_AdjustingStrategy, [100.0, 100.0, 100.0, 110.0, 110.0]).run()
    plain, plain_equity = _build(_EnterThenExitStrategy, [100.0, 100.0, 100.0, 110.0, 110.0]).run()

    assert added[0].nr_of_successful_entries == 2
    assert plain[0].nr_of_successful_entries == 1
    assert added_equity["equity"].iloc[-1] > plain_equity["equity"].iloc[-1]


class _DollarReducingStrategy(_EnterThenExitStrategy):
    """Reduce by a fixed dollar amount on every candle after entry, never exiting."""

    position_adjustment_enable = True
    max_position_adjustments: int | None = None
    reduce_stake = 20.0
    reduce_count = 6

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def adjust_trade_position(
        self,
        current_time,
        trade,
        current_rate,
        current_profit,
        min_stake=None,
        max_stake=None,
        **kwargs,
    ):
        n = trade.nr_of_successful_entries + trade.nr_of_successful_exits - 1
        if n >= self.reduce_count:
            return None
        return -self.reduce_stake


def test_a_reduce_that_would_carry_stake_below_zero_closes_instead():
    """Quantity and dollar stake drift apart once price moves, so both must gate.

    A reduce is promoted to a full close when the requested quantity exceeds
    what remains -- but quantity is tracked at each reduce's own execution
    price while stake is a flat dollar subtraction, so a strategy repeatedly
    reducing by the same dollar amount while price rises can drain the
    position's dollar stake to zero and past it long before the quantity
    check would ever fire. What remained then read as negative stake, and
    every cost the next order booked read as negative slippage with it.
    """

    # Six dollar-sized reduces at a steadily rising price: the position's
    # stake is exhausted by the sixth (100 - 6*20 == -20), well before its
    # quantity is, so the pre-fix quantity-only gate never caught it.
    prices = [100.0, 100.0] + [
        200.0 + 50.0 * i for i in range(_DollarReducingStrategy.reduce_count + 1)
    ]
    engine = _build(_DollarReducingStrategy, prices, slippage_rate=0.0007, commission_rate=0.0001)

    trades, _ = engine.run()

    (trade,) = trades
    assert all(order.slippage >= 0 for order in trade.orders)
    assert all(order.stake_amount >= 0 for order in trade.orders)
    # The would-be sixth reduce is promoted to a close instead of a reduce
    # that would have carried the position's stake below zero.
    assert [order.position_effect for order in trade.orders] == (
        [PositionEffect.OPEN] + [PositionEffect.REDUCE] * 4 + [PositionEffect.CLOSE]
    )
