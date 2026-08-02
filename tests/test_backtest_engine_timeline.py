"""One account, one timeline, however many instruments and strategies run on it.

A run walks the union of the instants its instruments have candles for, and
marks the account once at each of them. Everything here is a consequence of
that: the equity stream is account-wide rather than per instrument, an
instrument with its own timestamps neither shortens nor duplicates the walk, and
the order the caller happened to list things in decides nothing.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from _engine_backtest import (
    _EPOCH,
    _TIMEFRAME,
    StrategyRun,
    _build,
    _EnterThenExitStrategy,
    _frame,
)


def test_the_account_is_marked_once_per_instant_however_many_instruments_trade():
    # A stream that grew with the instruments would report an equity curve
    # nobody held, and every measure taken over it would inherit the error.
    closes = [100.0, 100.0, 110.0, 120.0, 120.0]

    _, one = _build(_EnterThenExitStrategy, closes).run()
    _, three = _build(
        _EnterThenExitStrategy, closes, pairs=["AAA/USDT", "BBB/USDT", "CCC/USDT"]
    ).run()

    assert len(one) == len(three) == len(closes)
    assert not three.index.has_duplicates


def test_an_instrument_with_its_own_instants_widens_the_timeline_without_repeating_it():
    # AAA runs hourly from the epoch; BBB starts two hours later and runs on the
    # same grid. The union is AAA's, and BBB contributes no instant of its own.
    closes = [100.0] * 6
    engine = _build(
        _EnterThenExitStrategy,
        closes,
        pairs=["AAA/USDT", "BBB/USDT"],
        pair_frames={"BBB/USDT": _frame([100.0] * 4, start_offset=2)},
    )

    _, equity = engine.run()

    assert list(equity.index) == [_EPOCH + timedelta(hours=hour) for hour in range(6)]


def _ordered_run(pairs: list[str]):
    closes = [100.0, 100.0, 110.0, 120.0, 120.0]
    trades, _ = _build(_EnterThenExitStrategy, closes, pairs=pairs).run()
    return sorted(
        (trade.pair, trade.entry_price, trade.exit_price, trade.pnl) for trade in trades
    )


def test_the_order_instruments_are_listed_in_decides_nothing():
    # Traversal order is an implementation detail of how the run is assembled.
    # If it reached the numbers, a configuration would mean two different runs.
    assert _ordered_run(["AAA/USDT", "BBB/USDT"]) == _ordered_run(["BBB/USDT", "AAA/USDT"])


class _EarlyStrategy(_EnterThenExitStrategy):
    """Exit one candle sooner than the shared strategy does."""

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [int(position == 2) for position in range(len(rows))]
        return rows


def test_two_strategies_on_one_instrument_keep_their_own_analyzed_frame():
    # They share candles and an account but not their signals, so a frame held
    # in common would give one of them the other's exits.
    pair = "AAA/USDT"
    engine = _build(
        _EnterThenExitStrategy,
        [100.0, 100.0, 110.0, 120.0, 120.0],
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[pair],
                strategy_cls=_EnterThenExitStrategy,
                strategy_id="late",
            ),
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[pair],
                strategy_cls=_EarlyStrategy,
                strategy_id="early",
            ),
        ],
    )

    trades, equity = engine.run()

    exits = {trade.strategy_id: trade.exit_date for trade in trades}
    assert exits["early"] < exits["late"]
    # And still one account underneath the two of them.
    assert not equity.index.has_duplicates


def test_the_equity_stream_stays_one_account_wide_series_across_strategies():
    closes = [100.0, 100.0, 110.0, 120.0, 120.0]
    pair = "AAA/USDT"

    _, alone = _build(_EnterThenExitStrategy, closes, pairs=[pair]).run()
    _, together = _build(
        _EnterThenExitStrategy,
        closes,
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[pair],
                strategy_cls=_EnterThenExitStrategy,
                strategy_id="late",
            ),
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[pair],
                strategy_cls=_EarlyStrategy,
                strategy_id="early",
            ),
        ],
    ).run()

    assert len(alone) == len(together) == len(closes)
    # Two strategies drew on the same account, so the curve is not the one a
    # single strategy left behind.
    assert together["equity"].iloc[-1] != pytest.approx(alone["equity"].iloc[-1])
