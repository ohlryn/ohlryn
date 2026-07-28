"""Toy tracer short_only direction execution across the declared stages."""

from __future__ import annotations

from pathlib import Path

import pytest
from _toy_backtest import build_inputs

_SHORT_STRATEGY = """
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows.loc[rows.index[-1], "enter_short"] = len(rows) == 1
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows.loc[rows.index[-1], "exit_short"] = False
        return rows
""".lstrip()


def _short_exit_strategy(exit_on_prefix_length: int) -> str:
    return _SHORT_STRATEGY.replace(
        'rows.loc[rows.index[-1], "exit_short"] = False',
        f'rows.loc[rows.index[-1], "exit_short"] = len(rows) == {exit_on_prefix_length}',
    )


_SIGNAL_CANDLE = {"open": 10, "high": 12, "low": 9, "close": 11}
_ENTRY_CANDLE = {"open": 11, "high": 11.5, "low": 10.5, "close": 11.2}


def _run(tmp_path, *, candles, strategy_extra=None, strategy_source=_SHORT_STRATEGY, **kw):
    from ohlryn.backtest import run_backtest

    arguments = {
        "margin_policy": "isolated",
        "leverage": 2,
        "naked_short": True,
        "direction": "short_only",
        "maintenance_margin_rate": 0.005,
    }
    arguments.update(kw)
    return run_backtest(
        build_inputs(
            tmp_path,
            candles=candles,
            strategy_extra=strategy_extra or {},
            strategy_source=strategy_source,
            **arguments,
        )
    )


class TestShortRoundTrip:
    def test_short_entry_and_signal_exit(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 10, "high": 10.4, "low": 9.6, "close": 10.2},
                {"open": 9.8, "high": 10.2, "low": 9.5, "close": 10},
            ],
            strategy_source=_short_exit_strategy(2),
        )

        trade = result.artifact.trades.records[0]
        # stake 99 x2 leverage at 11 -> 18 short; exit at candle 2 open 10.
        assert trade["side"] == "short"
        assert trade["quantity"] == pytest.approx(18.0)
        assert trade["gross_pnl"] == pytest.approx((11 - 10) * 18)
        assert trade["exit_reason"] == "signal"

    def test_short_stop_sits_above_and_fills_on_a_rally(self, tmp_path: Path) -> None:
        # stop = 11 * 1.05 = 11.55; candle 2 high breaches it.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 11.2, "high": 11.8, "low": 11, "close": 11.6},
                {"open": 11.6, "high": 11.9, "low": 11.4, "close": 11.7},
            ],
            strategy_extra={"stop_loss_rate": 0.05},
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "stop_loss"
        assert trade["exit_reference_price"] == pytest.approx(11.55)
        assert trade["gross_pnl"] == pytest.approx((11 - 11.55) * 18)

    def test_short_target_sits_below_and_fills_on_a_drop(self, tmp_path: Path) -> None:
        # target = 11 * 0.9 = 9.9; candle 2 low reaches it.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 10.5, "high": 10.8, "low": 9.8, "close": 10},
                {"open": 10, "high": 10.3, "low": 9.7, "close": 10.1},
            ],
            strategy_extra={"take_profit_rate": 0.1},
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "take_profit"
        assert trade["exit_reference_price"] == pytest.approx(9.9)

    def test_short_adjustment_adds_on_a_rally(self, tmp_path: Path) -> None:
        # Entry at 10; trigger = 10 * 1.25 = 12.5 (binary-exact); candle 2
        # opens exactly there -> add.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                {"open": 10, "high": 10.5, "low": 9.5, "close": 10.2},
                {"open": 12.5, "high": 12.8, "low": 12.2, "close": 12.4},
                {"open": 12.4, "high": 12.6, "low": 12.1, "close": 12.3},
                {"open": 12.2, "high": 12.4, "low": 12, "close": 12.1},
            ],
            strategy_extra={
                "adjustment_trigger_rate": 0.25,
                "max_position_adjustments": 1,
                "adjustment_stake_amount": 62.5,
            },
            strategy_source=_short_exit_strategy(4),
        )

        trade = result.artifact.trades.records[0]
        # entry 99x2/10 = 19.8 short; add 62.5x2/12.5 = 10 -> quantity 29.8.
        assert trade["adjustment_count"] == 1
        assert trade["quantity"] == pytest.approx(29.8)
        assert trade["entry_execution_price"] == pytest.approx((198 + 125) / 29.8)

    def test_short_grid_ladder_sits_above_the_entry(self, tmp_path: Path) -> None:
        # Entry at 10; levels at 10 * 1.25 = 12.5 and 10 * 1.5 = 15 (both
        # binary-exact); candle 2 trades through the first level only.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                {"open": 10, "high": 10.5, "low": 9.5, "close": 10.2},
                {"open": 12.2, "high": 12.6, "low": 12, "close": 12.4},
                {"open": 12.4, "high": 12.7, "low": 12.1, "close": 12.5},
                {"open": 12.3, "high": 12.5, "low": 12, "close": 12.2},
            ],
            strategy_extra={
                "grid_step_rate": 0.25,
                "grid_levels": 2,
                "grid_stake_amount": 62.5,
            },
            strategy_source=_short_exit_strategy(4),
        )

        trade = result.artifact.trades.records[0]
        # entry 19.8 @ 10, grid add 10 @ 12.5.
        assert trade["adjustment_count"] == 1
        assert trade["quantity"] == pytest.approx(29.8)


class TestShortScopeValidation:
    def test_short_only_requires_margin_style(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_inputs(
            tmp_path,
            candles=[_SIGNAL_CANDLE, _ENTRY_CANDLE],
            strategy_source=_SHORT_STRATEGY,
            direction="short_only",
        )

        with pytest.raises(BacktestRunError, match="isolated or cross"):
            run_backtest(inputs)

    def test_short_only_requires_naked_short_enabled(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_inputs(
            tmp_path,
            candles=[_SIGNAL_CANDLE, _ENTRY_CANDLE],
            strategy_source=_SHORT_STRATEGY,
            direction="short_only",
            margin_policy="isolated",
            leverage=2,
            maintenance_margin_rate=0.005,
        )

        with pytest.raises(BacktestRunError, match="naked_short"):
            run_backtest(inputs)

    def test_unknown_direction_fails_fast(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_inputs(
            tmp_path,
            candles=[_SIGNAL_CANDLE, _ENTRY_CANDLE],
            direction="both",
        )

        with pytest.raises(BacktestRunError, match="direction"):
            run_backtest(inputs)


class TestShortRiskPaths:
    def test_isolated_short_liquidation_on_a_rally(self, tmp_path: Path) -> None:
        # liq price = 11 * (1 + 1/2 - 0.005) = 16.445; candle 2 high breaches.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 15, "high": 16.6, "low": 14.8, "close": 16},
                {"open": 16, "high": 16.4, "low": 15.6, "close": 16.2},
            ],
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "liquidation"
        assert trade["exit_reference_price"] == pytest.approx(11 * (1 + 0.5 - 0.005))

    def test_cross_short_account_stop_on_a_rally(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 40, "high": 70, "low": 39, "close": 60},
                {"open": 60, "high": 62, "low": 58, "close": 61},
            ],
            margin_policy="cross",
        )

        trade = result.artifact.trades.records[0]
        report = result.report
        assert trade["exit_reason"] == "liquidation"
        assert report["status"] == "account_stopped"
        assert result.artifact.equity.records[-1]["equity"] == 0

    def test_short_partial_take_profit_reduces_with_positive_realized(
        self, tmp_path: Path
    ) -> None:
        # target = 11 * 0.9 = 9.9; reduce half of 18 at 9.9, then exit at 10.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 10.5, "high": 10.8, "low": 9.8, "close": 10},
                {"open": 10, "high": 10.3, "low": 9.7, "close": 10.1},
                {"open": 10, "high": 10.2, "low": 9.8, "close": 10.1},
            ],
            strategy_extra={"take_profit_rate": 0.1, "take_profit_percent": 0.5},
            strategy_source=_short_exit_strategy(4),
        )

        trade = result.artifact.trades.records[0]
        assert trade["reduce_count"] == 1
        assert trade["reduced_quantity"] == pytest.approx(9.0)
        assert trade["gross_pnl"] == pytest.approx((11 - 9.9) * 9 + (11 - 10) * 9)

    def test_short_only_rejects_take_profit_rate_at_or_above_one(
        self, tmp_path: Path
    ) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_inputs(
            tmp_path,
            candles=[_SIGNAL_CANDLE, _ENTRY_CANDLE],
            strategy_source=_SHORT_STRATEGY,
            strategy_extra={"take_profit_rate": 1},
            margin_policy="isolated",
            leverage=2,
            naked_short=True,
            direction="short_only",
            maintenance_margin_rate=0.005,
        )

        with pytest.raises(BacktestRunError, match="take_profit_rate"):
            run_backtest(inputs)
