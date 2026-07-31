"""Toy tracer stop-loss/take-profit stage execution under candle_event_order_v1."""

from __future__ import annotations

from pathlib import Path

import pytest
from _toy_backtest import ENTRY_ONLY_STRATEGY, build_inputs, entry_and_exit_strategy

_ENTRY_ONLY_STRATEGY = ENTRY_ONLY_STRATEGY
_ENTRY_AND_EXIT_STRATEGY = entry_and_exit_strategy(2)


def _write_inputs(
    tmp_path: Path,
    *,
    candles: list[dict[str, float]],
    strategy_source: str = _ENTRY_ONLY_STRATEGY,
    strategy_extra: dict[str, object] | None = None,
    slippage_rate: float = 0,
):
    return build_inputs(
        tmp_path,
        candles=candles,
        strategy_source=strategy_source,
        strategy_extra=strategy_extra,
        slippage_rate=slippage_rate,
    )


_SIGNAL_CANDLE = {"open": 10, "high": 12, "low": 9, "close": 11}
_ENTRY_CANDLE = {"open": 11, "high": 13, "low": 10.5, "close": 12}


def _run(tmp_path, **kwargs):
    from ohlryn.backtest import run_backtest

    return run_backtest(_write_inputs(tmp_path, **kwargs))


class TestStopLossExecution:
    def test_intrabar_stop_fills_at_the_stop_price(self, tmp_path: Path) -> None:
        # stop = 11 * (1 - 0.05) = 10.45; candle 2 low breaches it intrabar.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 10.8, "high": 11, "low": 10.2, "close": 10.5},
                {"open": 10.6, "high": 10.9, "low": 10.4, "close": 10.7},
            ],
            strategy_extra={"stop_loss_rate": 0.05},
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "stop_loss"
        assert trade["exit_reference_price"] == pytest.approx(10.45)
        assert trade["exit_time"] == "2026-01-01T02:00:00.000000Z"
        assert trade["gross_pnl"] == pytest.approx((10.45 - 11) * 9)

    def test_the_trade_records_the_stop_it_was_opened_with(self, tmp_path: Path) -> None:
        """What the position risked, fixed at entry, so a report can score in R."""

        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 10.8, "high": 11, "low": 10.2, "close": 10.5},
                {"open": 10.6, "high": 10.9, "low": 10.4, "close": 10.7},
            ],
            strategy_extra={"stop_loss_rate": 0.05},
        )

        trade = result.artifact.trades.records[0]
        # The declared rate anchors on the entry reference open, 11.
        assert trade["initial_stop_loss"] == pytest.approx(10.45)

    def test_gap_below_stop_fills_at_the_open(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 10.0, "high": 10.4, "low": 9.5, "close": 10.2},
                {"open": 10.1, "high": 10.5, "low": 10.0, "close": 10.3},
            ],
            strategy_extra={"stop_loss_rate": 0.05},
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "stop_loss"
        assert trade["exit_reference_price"] == pytest.approx(10.0)

    def test_stop_applies_to_new_exposure_on_the_entry_candle(self, tmp_path: Path) -> None:
        # Entry fills at 11; the same candle trades down through the stop.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                {"open": 11, "high": 11.5, "low": 10.2, "close": 10.4},
                {"open": 10.4, "high": 10.6, "low": 10.2, "close": 10.5},
            ],
            strategy_extra={"stop_loss_rate": 0.05},
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "stop_loss"
        assert trade["entry_time"] == trade["exit_time"] == "2026-01-01T01:00:00.000000Z"
        assert trade["exit_reference_price"] == pytest.approx(10.45)

    def test_stop_wins_over_a_same_candle_exit_signal(self, tmp_path: Path) -> None:
        # Exit signal from candle 1 would fill at candle 2 open, but the risk-first
        # order closes the position at the stop before the signal exit stage.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 10.8, "high": 11, "low": 10.2, "close": 10.5},
                {"open": 10.6, "high": 10.9, "low": 10.4, "close": 10.7},
            ],
            strategy_source=_ENTRY_AND_EXIT_STRATEGY,
            strategy_extra={"stop_loss_rate": 0.05},
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "stop_loss"
        assert trade["exit_reference_price"] == pytest.approx(10.45)


class TestTakeProfitExecution:
    def test_intrabar_reach_fills_at_the_target_price(self, tmp_path: Path) -> None:
        # target = 11 * 1.2 = 13.2; candle 2 high reaches it intrabar.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                {"open": 11, "high": 12, "low": 10.5, "close": 11.5},
                {"open": 12, "high": 13.5, "low": 11.8, "close": 13},
                {"open": 13, "high": 13.4, "low": 12.8, "close": 13.2},
            ],
            strategy_extra={"take_profit_rate": 0.2},
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "take_profit"
        assert trade["exit_reference_price"] == pytest.approx(13.2)
        assert trade["exit_time"] == "2026-01-01T02:00:00.000000Z"
        assert trade["gross_pnl"] == pytest.approx((13.2 - 11) * 9)

    def test_gap_above_target_fills_at_the_open(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                {"open": 11, "high": 12, "low": 10.5, "close": 11.5},
                {"open": 14, "high": 14.5, "low": 13.8, "close": 14.2},
                {"open": 14.2, "high": 14.6, "low": 14.0, "close": 14.4},
            ],
            strategy_extra={"take_profit_rate": 0.2},
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "take_profit"
        assert trade["exit_reference_price"] == pytest.approx(14.0)

    def test_target_applies_on_the_entry_candle(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                {"open": 11, "high": 13.5, "low": 10.8, "close": 13},
                {"open": 13, "high": 13.4, "low": 12.8, "close": 13.2},
            ],
            strategy_extra={"take_profit_rate": 0.2},
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "take_profit"
        assert trade["entry_time"] == trade["exit_time"] == "2026-01-01T01:00:00.000000Z"
        assert trade["exit_reference_price"] == pytest.approx(13.2)

    def test_stop_wins_when_both_trigger_on_one_candle(self, tmp_path: Path) -> None:
        # candle 2 spans both the stop (10.45) and the target (13.2); the
        # risk-first order processes stop_loss before take_profit.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 11, "high": 13.5, "low": 10.2, "close": 12},
                {"open": 12, "high": 12.4, "low": 11.8, "close": 12.2},
            ],
            strategy_extra={"stop_loss_rate": 0.05, "take_profit_rate": 0.2},
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "stop_loss"
        assert trade["exit_reference_price"] == pytest.approx(10.45)


class TestSignalExitReason:
    def test_plain_signal_exit_records_signal_reason(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 12, "high": 14, "low": 11, "close": 13},
                {"open": 14, "high": 16, "low": 13, "close": 15},
            ],
            strategy_source=_ENTRY_AND_EXIT_STRATEGY,
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "signal"

    def test_equity_after_a_risk_exit_is_cash_only(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 10.8, "high": 11, "low": 10.2, "close": 10.5},
                {"open": 10.6, "high": 10.9, "low": 10.4, "close": 10.7},
            ],
            strategy_extra={"stop_loss_rate": 0.05},
        )

        trade = result.artifact.trades.records[0]
        final_rows = result.artifact.equity.records[-2:]
        expected_cash = 1000 + trade["net_pnl"]
        for row in final_rows:
            assert row["equity"] == pytest.approx(expected_cash)


class TestRiskRateValidation:
    @pytest.mark.parametrize(
        ("field", "value", "message"),
        [
            ("stop_loss_rate", 0, "stop_loss_rate"),
            ("stop_loss_rate", 1, "stop_loss_rate"),
            ("stop_loss_rate", "0.05", "stop_loss_rate"),
            ("take_profit_rate", 0, "take_profit_rate"),
            ("take_profit_rate", -0.2, "take_profit_rate"),
        ],
    )
    def test_invalid_risk_rates_fail_fast(
        self, tmp_path: Path, field: str, value: object, message: str
    ) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = _write_inputs(
            tmp_path,
            candles=[_SIGNAL_CANDLE, _ENTRY_CANDLE, _ENTRY_CANDLE | {"open": 12}],
            strategy_extra={field: value},
        )

        with pytest.raises(BacktestRunError, match=message):
            run_backtest(inputs)


class TestRiskExitWithSlippage:
    def test_stop_fill_applies_slippage_to_the_trigger_price(self, tmp_path: Path) -> None:
        # Long close sells, so slippage worsens the stop fill: 10.45 * (1 - 0.001).
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 10.8, "high": 11, "low": 10.2, "close": 10.5},
                {"open": 10.6, "high": 10.9, "low": 10.4, "close": 10.7},
            ],
            strategy_extra={"stop_loss_rate": 0.05},
            slippage_rate=0.001,
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "stop_loss"
        # Stop derives from the entry reference open (11), not the slipped entry fill.
        assert trade["exit_reference_price"] == pytest.approx(10.45)
        assert trade["exit_execution_price"] == pytest.approx(10.45 * (1 - 0.001))
        assert trade["entry_execution_price"] == pytest.approx(11 * (1 + 0.001))
        assert trade["exit_slippage"] > 0
        assert trade["net_pnl"] == pytest.approx(
            trade["gross_pnl"] - trade["entry_commission"] - trade["exit_commission"]
        )


class TestMultiCandleHold:
    def test_position_survives_non_triggering_candles_until_the_target(
        self, tmp_path: Path
    ) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                {"open": 11, "high": 12, "low": 10.6, "close": 11.5},
                {"open": 11.5, "high": 12.5, "low": 11, "close": 12},
                {"open": 12, "high": 13, "low": 11.5, "close": 12.5},
                {"open": 12.5, "high": 13.1, "low": 12, "close": 12.8},
                {"open": 12.8, "high": 13.5, "low": 12.5, "close": 13.3},
            ],
            strategy_extra={"stop_loss_rate": 0.05, "take_profit_rate": 0.2},
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "take_profit"
        assert trade["exit_time"] == "2026-01-01T05:00:00.000000Z"
        assert trade["exit_reference_price"] == pytest.approx(13.2)
        # The position stayed marked to market on every held candle.
        held_rows = result.artifact.equity.records[1:5]
        for row, close in zip(held_rows, (11.5, 12, 12.5, 12.8), strict=True):
            assert row["equity"] == pytest.approx((1000 - 99 - 0.099) + 9 * close)
