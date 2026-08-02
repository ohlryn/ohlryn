"""Funding accrual on the positions a run holds."""

from __future__ import annotations

from datetime import timedelta

import pytest
from _engine_backtest import (
    _PAIR,
    _PERPETUAL,
    _TIMEFRAME,
    StrategyRun,
    _build,
    _EnterThenExitStrategy,
    _SellingStrategy,
)


def _funded_run(pair, rate, apply_funding_fee=True, leverage=1, closes=None):
    return _build(
        _EnterThenExitStrategy,
        closes or [100.0, 100.0, 100.0, 100.0, 100.0],
        pairs=[pair],
        funding_rate=rate,
        apply_funding_fee=apply_funding_fee,
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[pair],
                strategy_cls=_EnterThenExitStrategy,
                strategy_id="example",
                strategy_params={"custom_leverage": leverage},
            )
        ],
    ).run()


def test_a_position_held_across_candles_settles_the_funding_it_accrues():
    # Charged per candle held, against the notional the position controls: two
    # settlements of 0.001 on a notional of 100 is 0.2. Asserting only that
    # something was charged would let a run bill the position once and call it
    # accrual.
    charged, _ = _funded_run(_PERPETUAL, 0.001)

    assert charged[0].funding_fee == pytest.approx(0.2)


def test_funding_is_priced_at_the_candle_it_settles_on():
    # The notional is measured where the market is now, not where the position
    # was opened. Pricing it at entry understates a position that has run up and
    # overstates one that has fallen.
    at_entry_price, _ = _funded_run(_PERPETUAL, 0.001)
    doubled_after_entry, _ = _funded_run(
        _PERPETUAL, 0.001, closes=[100.0, 100.0, 100.0, 200.0, 200.0]
    )

    assert at_entry_price[0].funding_fee == pytest.approx(0.2)
    assert doubled_after_entry[0].funding_fee == pytest.approx(0.4)


def test_funding_is_charged_on_notional_rather_than_on_the_stake_behind_it():
    # Leverage separates the two. A run that billed the stake would charge the
    # same at any leverage, which understates what a levered position owes.
    unlevered, _ = _funded_run(_PERPETUAL, 0.001)
    levered, _ = _funded_run(_PERPETUAL, 0.001, leverage=2)

    assert levered[0].stake_amount == pytest.approx(unlevered[0].stake_amount)
    assert levered[0].funding_fee == pytest.approx(2 * unlevered[0].funding_fee)


def test_funding_is_not_settled_when_the_run_says_not_to():
    charged, _ = _funded_run(_PERPETUAL, 0.001)
    ignored, _ = _funded_run(_PERPETUAL, 0.001, apply_funding_fee=False)

    assert charged[0].funding_fee > 0
    assert ignored[0].funding_fee == 0


def test_a_short_receives_the_funding_a_long_pays():
    # The charge is signed by side. A mirror that lost the sign would still
    # look like funding was settled.
    long_leg, _ = _funded_run(_PERPETUAL, 0.001)
    short_leg, _ = _build(
        _SellingStrategy,
        [100.0, 100.0, 100.0, 100.0, 100.0],
        pairs=[_PERPETUAL],
        funding_rate=0.001,
        apply_funding_fee=True,
    ).run()

    # Asserting only that the two mirror each other would survive a global sign
    # flip, which reverses who pays whom. This settles through the ledger; the
    # ledger-less path that computes the same sign has no caller here.
    assert long_leg[0].funding_fee == pytest.approx(0.2)
    assert short_leg[0].funding_fee == pytest.approx(-0.2)


def test_each_funding_enquiry_covers_exactly_the_candle_just_stepped():
    # A source sums the settlements falling in the interval it is handed, so the
    # interval is the loop's whole obligation to it. Handing the same instant
    # twice, or the two the wrong way round, silently stops funding; handing the
    # run start every time charges every settlement again on every candle.
    engine = _build(
        _EnterThenExitStrategy,
        [100.0, 100.0, 100.0, 100.0, 100.0],
        pairs=[_PERPETUAL],
        funding_rate=0.001,
        apply_funding_fee=True,
    )

    engine.run()

    enquiries = engine.data_provider.funding_enquiries
    assert enquiries, "no funding enquiry was made"
    for _pair, previous, current in enquiries:
        assert current - previous == timedelta(hours=1)
    # One instrument is open, so the records are already one chain; more than
    # one would interleave them and this would have to group by instrument.
    starts = [previous for _pair, previous, _current in enquiries]
    ends = [current for _pair, _previous, current in enquiries]
    assert starts[1:] == ends[:-1]


def test_only_a_perpetual_accrues_funding():
    # Funding is a perpetual's mechanism for tracking spot. An instrument with
    # no settlement currency in its id has none, whatever rate is on offer.
    perpetual, _ = _funded_run(_PERPETUAL, 0.001)
    spot, _ = _funded_run(_PAIR, 0.001)

    assert perpetual[0].funding_fee > 0
    assert spot[0].funding_fee == 0

