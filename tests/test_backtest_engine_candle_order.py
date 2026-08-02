"""What resolves first when one candle triggers more than one thing.

The loop states a fixed order for a candle -- funding, liquidation, stop losses,
entries, additions, exits, grid levels, take profits -- and a candle that
touches several of those has exactly one right answer. These checks pin the
order where it is observable, and the price each stage fills at, because that is
the other half of the same claim: a stage that ran at the wrong price is as
wrong as one that ran at the wrong time.

Two rules recur. A trigger the candle trades through fills at the trigger, and a
candle that opens already past it fills at the open -- the account does not take
an improvement the market never offered. Both are stated here against runs that
would land on a different number under any other rule.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from _engine_backtest import _EPOCH, _build, _EnterThenExitStrategy

from ohlryn.models.trade import PositionSide, TakeProfitRequest

# The entry signal is on the second candle, so the position opens at the third
# candle's open and every trigger below is reached after that.
_ENTRY_FILL = _EPOCH + timedelta(hours=2)


class _StoppedStrategy(_EnterThenExitStrategy):
    """Hold a stop at a stated price and never signal an exit."""

    stop_price: float | None = 90.0
    target_price: float | None = None

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
        return type(self).stop_price

    async def custom_take_profit(self, current_time, trade, current_rate, side, context):
        price = type(self).target_price
        return None if price is None else TakeProfitRequest(price=price)


def _strategy(**attributes) -> type:
    return type("_Configured", (_StoppedStrategy,), attributes)


def _one_trade(closes, opens=None, **overrides):
    strategy_cls = overrides.pop("strategy_cls", _StoppedStrategy)
    trades, _ = _build(strategy_cls, closes, opens=opens, **overrides).run()
    assert len(trades) == 1, trades
    return trades[0]


def _exit_tag(trade) -> str | None:
    return trade.custom_data.get("exit_tag")


def test_a_candle_that_trades_through_the_stop_fills_at_the_stop():
    # The candle spans the stop without opening past it, so the stop price is
    # the only one of open, low and close that the account can be given.
    trade = _one_trade(
        [100.0, 100.0, 100.0, 85.0, 85.0],
        opens=[100.0, 100.0, 100.0, 99.0, 85.0],
        strategy_cls=_strategy(stop_price=90.0),
    )

    assert trade.exit_price == pytest.approx(90.0)
    assert _exit_tag(trade) == "stop_loss"


def test_a_candle_that_opens_below_the_stop_fills_at_the_open():
    # The market never offered the stop price, so filling there would credit the
    # account with an improvement that did not exist.
    trade = _one_trade(
        [100.0, 100.0, 100.0, 80.0, 80.0],
        opens=[100.0, 100.0, 100.0, 82.0, 80.0],
        strategy_cls=_strategy(stop_price=90.0),
    )

    assert trade.exit_price == pytest.approx(82.0)
    assert _exit_tag(trade) == "stop_loss"


def test_a_candle_that_trades_through_the_target_fills_at_the_target():
    trade = _one_trade(
        [100.0, 100.0, 100.0, 115.0, 115.0],
        opens=[100.0, 100.0, 100.0, 101.0, 115.0],
        strategy_cls=_strategy(stop_price=None, target_price=110.0),
    )

    assert trade.exit_price == pytest.approx(110.0)


def test_a_candle_that_opens_above_the_target_fills_at_the_open():
    trade = _one_trade(
        [100.0, 100.0, 100.0, 120.0, 120.0],
        opens=[100.0, 100.0, 100.0, 118.0, 120.0],
        strategy_cls=_strategy(stop_price=None, target_price=110.0),
    )

    assert trade.exit_price == pytest.approx(118.0)


def test_the_stop_wins_when_one_candle_reaches_the_stop_and_the_target():
    # A candle whose range covers both says nothing about which came first, so
    # the loop resolves the loss before the gain rather than choosing the
    # outcome that flatters the account. It opens between the two, so neither
    # was gapped past and only the order decides which one closes the position.
    trade = _one_trade(
        [100.0, 100.0, 100.0, 109.5, 100.0],
        opens=[100.0, 100.0, 100.0, 90.5, 100.0],
        strategy_cls=_strategy(stop_price=90.0, target_price=110.0),
    )

    assert trade.exit_price == pytest.approx(90.0)
    assert _exit_tag(trade) == "stop_loss"


class _SignallingStoppedStrategy(_StoppedStrategy):
    """Signal an exit on the very candle the stop is reached."""

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [int(position == 3) for position in range(len(rows))]
        return rows


def test_a_stop_resolves_before_an_exit_signalled_on_the_same_candle():
    # A signal fills on the candle after it is given, so a stop reached on the
    # signalling candle is the earlier event and has to be the one that closes.
    trade = _one_trade(
        [100.0, 100.0, 100.0, 85.0, 85.0],
        opens=[100.0, 100.0, 100.0, 99.0, 85.0],
        strategy_cls=_strategy(stop_price=90.0),
    )
    signalled = _one_trade(
        [100.0, 100.0, 100.0, 85.0, 85.0],
        opens=[100.0, 100.0, 100.0, 99.0, 85.0],
        strategy_cls=type("_Signalling", (_SignallingStoppedStrategy,), {"stop_price": 90.0}),
    )

    assert signalled.exit_date == trade.exit_date
    assert _exit_tag(signalled) == "stop_loss"


class _LeveredStoppedStrategy(_StoppedStrategy):
    """Hold a stop the account would reach only after its margin is gone."""

    custom_leverage = 50


def test_liquidation_resolves_before_a_stop_that_sits_further_away():
    # At fifty times leverage the margin is exhausted around 98, well before a
    # stop at 90, so a run that reported the stop would have skipped the
    # liquidation stage entirely.
    trade = _one_trade(
        [100.0, 100.0, 100.0, 60.0, 60.0],
        strategy_cls=type(
            "_LeveredStopped", (_LeveredStoppedStrategy,), {"stop_price": 90.0}
        ),
        margin_mode="isolated",
    )

    assert _exit_tag(trade) == "liquidation"
    assert trade.exit_price > 90.0


def test_a_stop_applies_to_exposure_opened_on_the_candle_that_reaches_it():
    # The position opens on this candle and the same candle runs through the
    # stop. A stop that only armed from the next candle would carry the loss
    # further than the strategy asked to.
    trade = _one_trade(
        [100.0, 100.0, 85.0, 85.0],
        opens=[100.0, 100.0, 100.0, 85.0],
        strategy_cls=_strategy(stop_price=90.0),
    )

    assert trade.entry_date == _ENTRY_FILL
    assert trade.exit_date == _ENTRY_FILL
    assert trade.exit_price == pytest.approx(90.0)


def test_slippage_is_applied_to_the_price_the_stop_triggered_at():
    # Without it a stop would be the one fill in a run that costs nothing, and
    # the cost of leaving on a trigger is exactly what a stop is priced for.
    clean = _one_trade(
        [100.0, 100.0, 100.0, 85.0, 85.0],
        opens=[100.0, 100.0, 100.0, 99.0, 85.0],
        strategy_cls=_strategy(stop_price=90.0),
    )
    slipped = _one_trade(
        [100.0, 100.0, 100.0, 85.0, 85.0],
        opens=[100.0, 100.0, 100.0, 99.0, 85.0],
        strategy_cls=_strategy(stop_price=90.0),
        slippage_rate=0.01,
    )

    assert clean.exit_price == pytest.approx(90.0)
    assert slipped.exit_price == pytest.approx(90.0 * 0.99)


def test_a_short_stops_above_its_entry_and_targets_below():
    # The same two rules read the other way round, which is the only way to see
    # that the side is consulted rather than the direction of the move.
    class _ShortStopped(_StoppedStrategy):
        can_short = True
        stop_price = 110.0
        target_price = None

        async def calculate_entry_trend(self, pair, dataframe):
            rows = dataframe.copy()
            rows["enter_long"] = 0
            rows["enter_short"] = [int(position == 1) for position in range(len(rows))]
            return rows

        async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
            assert side is PositionSide.SHORT
            return type(self).stop_price

    trade = _one_trade(
        [100.0, 100.0, 100.0, 115.0, 115.0],
        opens=[100.0, 100.0, 100.0, 101.0, 115.0],
        strategy_cls=_ShortStopped,
    )

    assert trade.side is PositionSide.SHORT
    assert trade.exit_price == pytest.approx(110.0)
