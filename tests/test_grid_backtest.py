"""Toy tracer declarative grid ladder and partial take-profit execution."""

from __future__ import annotations

from pathlib import Path

import pytest
from _toy_backtest import build_inputs, entry_and_exit_strategy

_SIGNAL_CANDLE = {"open": 10, "high": 12, "low": 9, "close": 11}
_ENTRY_CANDLE = {"open": 11, "high": 13, "low": 10.5, "close": 12}
_FLAT_CANDLE = {"open": 10.2, "high": 10.4, "low": 10.1, "close": 10.3}

# entry reference 11, step 0.1, 2 levels -> grid prices 9.9 and 8.8.
_GRID_PAYLOAD = {"grid_step_rate": 0.1, "grid_levels": 2, "grid_stake_amount": 99}


def _run(tmp_path, *, candles, strategy_extra=None, strategy_source, **kwargs):
    from ohlryn.backtest import run_backtest

    return run_backtest(
        build_inputs(
            tmp_path,
            candles=candles,
            strategy_extra=strategy_extra or {},
            strategy_source=strategy_source,
            **kwargs,
        )
    )


class TestGridLadder:
    def test_level_fills_at_the_level_price_when_traded_through(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 10.2, "high": 10.4, "low": 9.85, "close": 10},
                _FLAT_CANDLE,
                _FLAT_CANDLE,
            ],
            strategy_extra=_GRID_PAYLOAD,
            strategy_source=entry_and_exit_strategy(4),
        )

        trade = result.artifact.trades.records[0]
        # entry 9 @ 11 plus grid level 1: 10 @ 9.9; level 2 (8.8) untouched.
        assert trade["adjustment_count"] == 1
        assert trade["quantity"] == pytest.approx(19.0)
        assert trade["entry_execution_price"] == pytest.approx(198 / 19)

    def test_each_level_fills_at_most_once(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 10.2, "high": 10.4, "low": 9.85, "close": 10},
                {"open": 10, "high": 10.3, "low": 9.8, "close": 10.1},
                _FLAT_CANDLE,
            ],
            strategy_extra=_GRID_PAYLOAD,
            strategy_source=entry_and_exit_strategy(4),
        )

        assert result.artifact.trades.records[0]["adjustment_count"] == 1

    def test_gap_below_levels_fills_them_at_the_open(self, tmp_path: Path) -> None:
        # The candle opens below both levels, so each resting buy fills at
        # the improved open (8.5); 99/8.5 floors to 11.64 per level.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 8.5, "high": 8.7, "low": 8.3, "close": 8.6},
                {"open": 8.6, "high": 8.8, "low": 8.4, "close": 8.7},
                {"open": 8.7, "high": 8.9, "low": 8.5, "close": 8.8},
            ],
            strategy_extra=_GRID_PAYLOAD,
            strategy_source=entry_and_exit_strategy(4),
        )

        trade = result.artifact.trades.records[0]
        assert trade["adjustment_count"] == 2
        assert trade["quantity"] == pytest.approx(9 + 2 * 11.64)
        expected_avg = (99 + 2 * 11.64 * 8.5) / (9 + 2 * 11.64)
        assert trade["entry_execution_price"] == pytest.approx(expected_avg)

    def test_one_candle_can_fill_multiple_levels(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 10, "high": 10.5, "low": 8.7, "close": 9},
                _FLAT_CANDLE,
                _FLAT_CANDLE,
            ],
            strategy_extra=_GRID_PAYLOAD,
            strategy_source=entry_and_exit_strategy(4),
        )

        trade = result.artifact.trades.records[0]
        # entry 9 @ 11, 10 @ 9.9, 11.25 @ 8.8 -> 30.25 total, stake 99 each.
        assert trade["adjustment_count"] == 2
        assert trade["quantity"] == pytest.approx(30.25)
        assert trade["entry_execution_price"] == pytest.approx(297 / 30.25)

    def test_signal_exit_precedes_the_grid_stage(self, tmp_path: Path) -> None:
        # Exit fills at candle 2's open before the grid stage runs, so the
        # in-range level 9.9 must not add to a closed position.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 10.2, "high": 10.4, "low": 9.85, "close": 10},
                _FLAT_CANDLE,
            ],
            strategy_extra=_GRID_PAYLOAD,
            strategy_source=entry_and_exit_strategy(2),
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "signal"
        assert trade["adjustment_count"] == 0
        assert trade["quantity"] == pytest.approx(9.0)


class TestPartialTakeProfit:
    def test_partial_take_profit_reduces_once_and_disarms(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 12.8, "high": 13.5, "low": 12.5, "close": 13},
                {"open": 13, "high": 13.6, "low": 12.8, "close": 13.2},
                {"open": 13.2, "high": 13.8, "low": 13, "close": 13.4},
                {"open": 13.4, "high": 13.6, "low": 13.2, "close": 13.5},
            ],
            strategy_extra={"take_profit_rate": 0.2, "take_profit_percent": 0.5},
            strategy_source=entry_and_exit_strategy(5),
        )

        trade = result.artifact.trades.records[0]
        # target 13.2 hits on candle 2: reduce 4.5 of 9 at 13.2; the ladder
        # is one-shot, so candles 3-4 (high >= 13.2) must not fire again.
        assert trade["reduce_count"] == 1
        assert trade["reduced_quantity"] == pytest.approx(4.5)
        assert trade["quantity"] == pytest.approx(4.5)
        assert trade["exit_reason"] == "signal"
        expected_gross = (13.2 - 11) * 4.5 + (13.4 - 11) * 4.5
        assert trade["gross_pnl"] == pytest.approx(expected_gross)

    def test_the_reduce_leaves_the_opening_risk_terms_alone(self, tmp_path: Path) -> None:
        """The round trip's own numbers cannot price the opening stop after a reduce.

        `quantity` ends at the residual 4.5 while `gross_pnl` covers all nine
        units, so a risk priced off the closing size would be half the risk taken
        and would double the reported result per unit of risk.
        """

        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 12.8, "high": 13.5, "low": 12.5, "close": 13},
                {"open": 13, "high": 13.6, "low": 12.8, "close": 13.2},
                {"open": 13.2, "high": 13.8, "low": 13, "close": 13.4},
                {"open": 13.4, "high": 13.6, "low": 13.2, "close": 13.5},
            ],
            strategy_extra={
                "take_profit_rate": 0.2,
                "take_profit_percent": 0.5,
                "stop_loss_rate": 0.5,
            },
            strategy_source=entry_and_exit_strategy(5),
        )

        trade = result.artifact.trades.records[0]
        assert trade["reduce_count"] == 1
        assert trade["quantity"] == pytest.approx(4.5)
        assert trade["initial_quantity"] == pytest.approx(9.0)
        assert trade["initial_entry_price"] == pytest.approx(11.0)
        assert trade["initial_stop_loss"] == pytest.approx(5.5)

    def test_full_take_profit_still_closes_without_percent(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 12.8, "high": 13.5, "low": 12.5, "close": 13},
                _FLAT_CANDLE,
            ],
            strategy_extra={"take_profit_rate": 0.2},
            strategy_source=entry_and_exit_strategy(3),
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "take_profit"
        assert trade["reduce_count"] == 0


class TestGridValidation:
    @pytest.mark.parametrize("missing", sorted(_GRID_PAYLOAD))
    def test_partial_grid_declaration_fails_fast(self, tmp_path: Path, missing: str) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        payload = {key: value for key, value in _GRID_PAYLOAD.items() if key != missing}
        inputs = build_inputs(
            tmp_path,
            candles=[_SIGNAL_CANDLE, _ENTRY_CANDLE, _ENTRY_CANDLE | {"open": 12}],
            strategy_extra=payload,
        )

        with pytest.raises(BacktestRunError, match=missing):
            run_backtest(inputs)

    @pytest.mark.parametrize(
        ("field", "value", "message"),
        [
            ("grid_step_rate", 0, "grid_step_rate"),
            ("grid_step_rate", 1, "grid_step_rate"),
            ("grid_levels", 0, "grid_levels"),
            ("grid_levels", True, "grid_levels"),
            ("grid_levels", 1.5, "grid_levels"),
            ("grid_stake_amount", 0, "grid_stake_amount"),
        ],
    )
    def test_invalid_grid_values_fail_fast(
        self, tmp_path: Path, field: str, value: object, message: str
    ) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_inputs(
            tmp_path,
            candles=[_SIGNAL_CANDLE, _ENTRY_CANDLE, _ENTRY_CANDLE | {"open": 12}],
            strategy_extra={**_GRID_PAYLOAD, field: value},
        )

        with pytest.raises(BacktestRunError, match=message):
            run_backtest(inputs)

    def test_ladder_must_keep_level_prices_positive(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_inputs(
            tmp_path,
            candles=[_SIGNAL_CANDLE, _ENTRY_CANDLE, _ENTRY_CANDLE | {"open": 12}],
            strategy_extra={**_GRID_PAYLOAD, "grid_step_rate": 0.4, "grid_levels": 3},
        )

        with pytest.raises(BacktestRunError, match="grid_step_rate"):
            run_backtest(inputs)

    def test_percent_without_take_profit_rate_fails_fast(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_inputs(
            tmp_path,
            candles=[_SIGNAL_CANDLE, _ENTRY_CANDLE, _ENTRY_CANDLE | {"open": 12}],
            strategy_extra={"take_profit_percent": 0.5},
        )

        with pytest.raises(BacktestRunError, match="take_profit_percent"):
            run_backtest(inputs)

    @pytest.mark.parametrize("value", [0, 1, 1.5, "0.5"])
    def test_invalid_percent_fails_fast(self, tmp_path: Path, value: object) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_inputs(
            tmp_path,
            candles=[_SIGNAL_CANDLE, _ENTRY_CANDLE, _ENTRY_CANDLE | {"open": 12}],
            strategy_extra={"take_profit_rate": 0.2, "take_profit_percent": value},
        )

        with pytest.raises(BacktestRunError, match="take_profit_percent"):
            run_backtest(inputs)


class TestGridWithPartialTakeProfit:
    def test_partial_target_quantizes_the_grid_grown_quantity(self, tmp_path: Path) -> None:
        # Grid fills grow the position to 30.25 (9 + 10 + 11.25); half of it
        # (15.125) is not step aligned, so the reduce quantizes down to 15.12
        # at the resolved target 13.2.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 10, "high": 10.5, "low": 8.7, "close": 9},
                {"open": 12.8, "high": 13.5, "low": 12.5, "close": 13},
                _FLAT_CANDLE,
            ],
            strategy_extra={
                **_GRID_PAYLOAD,
                "take_profit_rate": 0.2,
                "take_profit_percent": 0.5,
            },
            strategy_source=entry_and_exit_strategy(4),
        )

        trade = result.artifact.trades.records[0]
        assert trade["adjustment_count"] == 2
        assert trade["reduce_count"] == 1
        assert trade["reduced_quantity"] == pytest.approx(15.12)
        assert trade["quantity"] == pytest.approx(30.25 - 15.12)

    def test_grid_level_can_fill_on_the_entry_candle(self, tmp_path: Path) -> None:
        # The entry candle itself trades down through level 1 (9.9), so the
        # ladder anchored at the entry open fills in the same candle.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                {"open": 11, "high": 11.5, "low": 9.5, "close": 10},
                _FLAT_CANDLE,
                _FLAT_CANDLE,
            ],
            strategy_extra=_GRID_PAYLOAD,
            strategy_source=entry_and_exit_strategy(3),
        )

        trade = result.artifact.trades.records[0]
        assert trade["adjustment_count"] == 1
        assert trade["quantity"] == pytest.approx(19.0)


class TestQuantizeFloors:
    def test_grid_stake_flooring_to_zero_fails_fast(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_inputs(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 10.2, "high": 10.4, "low": 9.85, "close": 10},
            ],
            strategy_extra={**_GRID_PAYLOAD, "grid_stake_amount": 0.001},
        )

        with pytest.raises(BacktestRunError, match="floors to zero"):
            run_backtest(inputs)

    def test_partial_target_flooring_to_zero_fails_fast(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        # 9 units * 0.001 = 0.009 floors below the 0.01 quantity_step.
        inputs = build_inputs(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 12.8, "high": 13.5, "low": 12.5, "close": 13},
                _FLAT_CANDLE,
            ],
            strategy_extra={"take_profit_rate": 0.2, "take_profit_percent": 0.001},
        )

        with pytest.raises(BacktestRunError, match="floors to zero"):
            run_backtest(inputs)
