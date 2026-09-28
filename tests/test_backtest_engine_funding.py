"""Funding accrual on the positions a run holds."""

from __future__ import annotations

from datetime import timedelta

import pandas as pd
import pytest
from _engine_backtest import (
    _PAIR,
    _PERPETUAL,
    _TIMEFRAME,
    StrategyRun,
    _build,
    _build_on_disk,
    _EnterThenExitStrategy,
    _frame,
    _SellingStrategy,
)

from ohlryn.backtest.engine.data import MissingSeriesError, resolve_series_file
from ohlryn.backtest.spec import FxConversionSpec, FxRateSpec, InstrumentSpec
from ohlryn.models.trade import PositionSide


def _write_funding_series(root, rates: list[tuple[int, float]]) -> None:
    path = resolve_series_file(
        _PERPETUAL,
        "8h",
        "funding_rate",
        data_dir=root,
        exchange="example-venue",
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    start = _frame([100.0])["date"].iloc[0]
    pd.DataFrame(
        {
            "date": pd.DatetimeIndex(
                [start + timedelta(hours=hour) for hour, _ in rates],
                dtype="datetime64[ns, UTC]",
            ),
            "funding_rate": pd.Series([rate for _, rate in rates], dtype="float64"),
        }
    ).to_feather(path)


def _funded_run(pair, rate, apply_funding_fee=True, leverage=1, closes=None, exit_at=3):
    strategy_cls = _EnterThenExitStrategy if exit_at == 3 else _exiting_at(exit_at)
    return _build(
        strategy_cls,
        closes or [100.0, 100.0, 100.0, 100.0, 100.0],
        pairs=[pair],
        funding_rate=rate,
        apply_funding_fee=apply_funding_fee,
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[pair],
                strategy_cls=strategy_cls,
                strategy_id="example",
                strategy_params={"custom_leverage": leverage},
            )
        ],
    ).run()


def _exiting_at(position: int):
    """The same strategy, holding until a later candle."""

    class _HoldingStrategy(_EnterThenExitStrategy):
        async def calculate_exit_trend(self, pair, dataframe):
            rows = dataframe.copy()
            rows["exit_long"] = [int(row == position) for row in range(len(rows))]
            return rows

    return _HoldingStrategy


def test_a_position_held_across_candles_settles_the_funding_it_accrues():
    # Charged per candle held, against the notional the position controls: two
    # settlements of 0.001 on a notional of 100 is 0.2. Asserting only that
    # something was charged would let a run bill the position once and call it
    # accrual.
    charged, _ = _funded_run(_PERPETUAL, 0.001)

    assert charged[0].funding_fee == pytest.approx(0.2)


def test_the_loop_accrues_the_observed_funding_series(tmp_path):
    _write_funding_series(tmp_path, [(3, 0.001), (4, 0.001)])
    engine = _build_on_disk(
        _EnterThenExitStrategy,
        {_PERPETUAL: _frame([100.0] * 5)},
        tmp_path,
        apply_funding_fee=True,
    )

    trades, _equity = engine.run()

    assert trades[0].funding_fee == pytest.approx(0.2)


def test_dated_fx_values_each_funding_event_at_its_own_publication(tmp_path):
    pair = "EXAMPLE/USD:USD"
    frame = _frame([100.0] * 5, step_hours=24)
    funding_path = resolve_series_file(
        pair, "8h", "funding_rate", data_dir=tmp_path, exchange="example-venue"
    )
    funding_path.parent.mkdir(parents=True, exist_ok=True)
    start = frame["date"].iloc[0]
    pd.DataFrame(
        {
            "date": pd.DatetimeIndex([start + timedelta(hours=56), start + timedelta(hours=64)]),
            "funding_rate": [0.01, 0.01],
        }
    ).to_feather(funding_path)
    fx_dir = tmp_path / "fx"
    fx_dir.mkdir()
    (fx_dir / "usd-usdt.csv").write_text(
        "observed_at,available_at,rate\n"
        "2026-01-01T00:00:00Z,2026-01-01T00:00:00Z,1\n"
        "2026-01-03T12:00:00Z,2026-01-03T12:00:00Z,2\n",
        encoding="utf-8",
    )
    engine = _build_on_disk(
        _SellingStrategy,
        {pair: frame},
        tmp_path,
        timeframe="1d",
        apply_funding_fee=True,
        instruments=[InstrumentSpec(pair, "EXAMPLE", "USD", "perpetual", 1)],
        settlement_currency="USDT",
        fx_conversion=FxConversionSpec(
            "external_series", (FxRateSpec("USD", "USDT", "fx/usd-usdt"),)
        ),
    )
    # Hold a long before the two settlements; the strategy's own short signal
    # cannot replace an already open position.
    import asyncio

    asyncio.run(
        engine.executor.open_position(
            pair,
            PositionSide.LONG,
            100.0,
            (start + timedelta(hours=48)).to_pydatetime(),
            100.0,
            strategy_id="example",
        )
    )
    engine.run()
    funding = [
        event
        for event in engine.executor.recorded_cost_events()
        if event.component.value == "funding"
    ]
    assert [event.timestamp for event in funding] == [
        (start + timedelta(hours=56)).to_pydatetime(),
        (start + timedelta(hours=64)).to_pydatetime(),
    ]
    assert [event.amount for event in funding] == pytest.approx([1, 2])
    assert [event.native_amount for event in funding] == pytest.approx([1, 1])


def test_enabled_funding_refuses_a_missing_observed_series_at_construction(tmp_path):
    with pytest.raises(MissingSeriesError, match="no file for it"):
        _build_on_disk(
            _EnterThenExitStrategy,
            {_PERPETUAL: _frame([100.0] * 5)},
            tmp_path,
            apply_funding_fee=True,
        )


def test_enabled_funding_accepts_a_present_series_with_no_settlements(tmp_path):
    _write_funding_series(tmp_path, [])

    engine = _build_on_disk(
        _EnterThenExitStrategy,
        {_PERPETUAL: _frame([100.0] * 5)},
        tmp_path,
        apply_funding_fee=True,
    )
    trades, _equity = engine.run()

    assert trades[0].funding_fee == 0


def test_disabled_funding_never_requires_a_series_file(tmp_path):
    engine = _build_on_disk(
        _EnterThenExitStrategy,
        {_PERPETUAL: _frame([100.0] * 5)},
        tmp_path,
        apply_funding_fee=False,
    )

    assert engine.applies_funding_fee is False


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


def test_funding_accrues_once_per_carried_candle():
    # The rate is per carried candle, so what a position owes is linear in how
    # many it carried. Pinning one length would pass over a run that charged
    # every candle twice, or charged the whole run once; two lengths of the same
    # position fix the per-candle frequency between them.
    two_candles, _ = _funded_run(_PERPETUAL, 0.001)
    four_candles, _ = _funded_run(_PERPETUAL, 0.001, closes=[100.0] * 7, exit_at=5)

    assert two_candles[0].funding_fee == pytest.approx(0.2)
    assert four_candles[0].funding_fee == pytest.approx(0.4)


def test_only_a_perpetual_accrues_funding():
    # Funding is a perpetual's mechanism for tracking spot. An instrument with
    # no settlement currency in its id has none, whatever rate is on offer.
    perpetual, _ = _funded_run(_PERPETUAL, 0.001)
    spot, _ = _funded_run(_PAIR, 0.001)

    assert perpetual[0].funding_fee > 0
    assert spot[0].funding_fee == 0
