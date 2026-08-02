"""How a book is marked when its legs offset each other."""

from __future__ import annotations

from datetime import timedelta

import pytest
from _engine_backtest import (
    _EPOCH,
    _LONG_LEG,
    _SHORT_LEG,
    _TIMEFRAME,
    StrategyRun,
    _build,
    _BuyingStrategy,
    _EnterThenExitStrategy,
    _SellingStrategy,
    _toy_frame,
)


def _hedged_equity(portfolio_margin: bool, long_stake=100.0, short_stake=100.0, short_band=0.01):
    """Worst and best equity while a long and a short are held at once.

    The two legs are different instruments on one underlying -- the case the
    netting rule names -- so a rule keyed by instrument id rather than by
    underlying leaves them unnetted. ``short_band`` widens the short leg's
    candle range; with equal ranges a flat book cancels under any common mark,
    which would hide where that mark was taken.
    """
    closes = [100.0, 100.0, 100.0, 100.0]
    _, equity = _build(
        _BuyingStrategy,
        closes,
        portfolio_margin=portfolio_margin,
        pair_frames={_SHORT_LEG: _toy_frame(closes, band=short_band)},
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[_LONG_LEG],
                strategy_cls=_BuyingStrategy,
                strategy_id="long_leg",
                strategy_params={"stake": long_stake},
            ),
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[_SHORT_LEG],
                strategy_cls=_SellingStrategy,
                strategy_id="short_leg",
                strategy_params={"stake": short_stake},
            ),
        ],
    ).run()
    # Both legs open on the candle the entries execute on. A hedge nets to no
    # profit, so the row cannot be found by looking for one -- name the candle.
    held = equity.loc[_EPOCH + timedelta(hours=2)]
    return held["min_equity"], held["max_equity"]


def test_a_flat_hedge_takes_no_intra_candle_shock_under_netting():
    # Leg by leg the long is marked at the low and the short at the high, which
    # charges the candle range twice for exposure that is not there: two marks
    # of one per cent on a hundred of notional each. Netted, a flat book has no
    # adverse move to take, and no favourable one either.
    # The short leg swings three times as far here, so a flat book only shows
    # no shock if the mark is the current price; equal ranges would cancel under
    # any common mark and hide where it was taken.
    assert _hedged_equity(False, short_band=0.03) == pytest.approx((996.0, 1_004.0))
    assert _hedged_equity(True, short_band=0.03) == pytest.approx((1_000.0, 1_000.0))


def test_a_hedge_that_is_not_flat_is_marked_by_the_side_it_leans():
    # Netting is not "cancel everything": what survives is the residual, and it
    # is marked in the direction the book leans -- worst at the low when long,
    # at the high when short. Asserting only the flat case would let a rule that
    # marks everything at its current price pass, since a flat book has no shock
    # under that rule either.
    assert _hedged_equity(True, long_stake=100.0, short_stake=50.0) == pytest.approx(
        (999.5, 1_000.5)
    )
    assert _hedged_equity(True, long_stake=50.0, short_stake=100.0) == pytest.approx(
        (999.5, 1_000.5)
    )
    # Leg by leg the same book takes the whole range of both legs instead.
    assert _hedged_equity(False, long_stake=100.0, short_stake=50.0) == pytest.approx(
        (998.5, 1_001.5)
    )


def test_leg_by_leg_valuation_is_what_a_run_gets_without_asking():
    # The conservative reading is the default; opting in is the whole point of
    # the flag, so a default that already netted would hide the choice.
    engine = _build(_EnterThenExitStrategy, [100.0] * 3)

    assert engine.portfolio_margin is False

