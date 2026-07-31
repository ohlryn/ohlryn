"""Toy tracer declarative ADD-only position adjustment under candle_event_order_v1."""

from __future__ import annotations

from pathlib import Path

import pytest
from _toy_backtest import build_inputs, entry_and_exit_strategy

_SIGNAL_CANDLE = {"open": 10, "high": 12, "low": 9, "close": 11}
_ENTRY_CANDLE = {"open": 11, "high": 13, "low": 10.5, "close": 12}
_HOLD_CANDLE = {"open": 10.5, "high": 11, "low": 10.2, "close": 10.6}
# open 9.9 == 11 * (1 - 0.1): breaches the 0.1 drawdown trigger from entry.
_DIP_CANDLE = {"open": 9.9, "high": 10.2, "low": 9.7, "close": 10}

_DCA_PAYLOAD = {
    "adjustment_trigger_rate": 0.1,
    "max_position_adjustments": 1,
    "adjustment_stake_amount": 99,
}


def _run(tmp_path, *, candles, strategy_extra=None, **kwargs):
    from ohlryn.backtest import run_backtest

    return run_backtest(
        build_inputs(
            tmp_path,
            candles=candles,
            strategy_extra={**_DCA_PAYLOAD, **(strategy_extra or {})},
            **kwargs,
        )
    )


class TestDeclarativeAdd:
    def test_dip_through_the_trigger_adds_at_the_open(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                _HOLD_CANDLE,
                _DIP_CANDLE,
                {"open": 10, "high": 10.5, "low": 9.8, "close": 10.2},
                {"open": 10.2, "high": 10.6, "low": 10, "close": 10.4},
            ],
            strategy_source=entry_and_exit_strategy(5),
        )

        trade = result.artifact.trades.records[0]
        # entry 9 @ 11, add 10 @ 9.9 -> quantity 19, average 198/19.
        assert trade["adjustment_count"] == 1
        assert trade["quantity"] == pytest.approx(19.0)
        assert trade["entry_execution_price"] == pytest.approx(198 / 19)
        assert trade["entry_commission"] == pytest.approx(0.099 + 0.099)
        assert trade["gross_pnl"] == pytest.approx((10.2 - 198 / 19) * 19)
        assert trade["exit_reason"] == "signal"

    def test_the_add_leaves_the_opening_risk_terms_alone(self, tmp_path: Path) -> None:
        """What the position risked at entry, unmoved by what it grew into.

        The round trip's `quantity` and `entry_execution_price` are aggregates,
        so pricing the opening stop against them would report a risk this
        position never took — nearly double it here.
        """

        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                _HOLD_CANDLE,
                _DIP_CANDLE,
                {"open": 10, "high": 10.5, "low": 9.8, "close": 10.2},
                {"open": 10.2, "high": 10.6, "low": 10, "close": 10.4},
            ],
            strategy_source=entry_and_exit_strategy(5),
            strategy_extra={"stop_loss_rate": 0.5},
        )

        trade = result.artifact.trades.records[0]
        assert trade["adjustment_count"] == 1
        assert trade["quantity"] == pytest.approx(19.0)
        assert trade["initial_quantity"] == pytest.approx(9.0)
        assert trade["initial_entry_price"] == pytest.approx(11.0)
        assert trade["initial_stop_loss"] == pytest.approx(5.5)

    def test_no_add_when_the_trigger_is_not_reached(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                _HOLD_CANDLE,
                {"open": 10, "high": 10.5, "low": 9.95, "close": 10.2},
                {"open": 10.2, "high": 10.6, "low": 10, "close": 10.4},
            ],
            strategy_source=entry_and_exit_strategy(4),
        )

        trade = result.artifact.trades.records[0]
        assert trade["adjustment_count"] == 0
        assert trade["quantity"] == pytest.approx(9.0)

    def test_max_adjustments_caps_repeated_dips(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                _DIP_CANDLE,
                # open 8.8 is below any later average; without the cap this adds again.
                {"open": 8.8, "high": 9.2, "low": 8.6, "close": 9},
                {"open": 9, "high": 9.4, "low": 8.8, "close": 9.2},
                {"open": 9.2, "high": 9.6, "low": 9, "close": 9.4},
            ],
            strategy_source=entry_and_exit_strategy(5),
        )

        trade = result.artifact.trades.records[0]
        assert trade["adjustment_count"] == 1
        assert trade["quantity"] == pytest.approx(19.0)

    def test_second_add_measures_drawdown_from_the_new_average(self, tmp_path: Path) -> None:
        # After the first add the average is 198/19 (~10.4211); a second add
        # requires open <= 0.9 * average (~9.3789), so open 9.5 must not add
        # while open 9.0 must.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                _DIP_CANDLE,
                {"open": 9.5, "high": 9.8, "low": 9.4, "close": 9.6},
                {"open": 9.0, "high": 9.4, "low": 8.8, "close": 9.2},
                {"open": 9.2, "high": 9.8, "low": 9.0, "close": 9.6},
                {"open": 9.6, "high": 10, "low": 9.4, "close": 9.8},
            ],
            strategy_extra={"max_position_adjustments": 2},
            strategy_source=entry_and_exit_strategy(6),
        )

        trade = result.artifact.trades.records[0]
        assert trade["adjustment_count"] == 2
        # adds: 10 @ 9.9 then 11 @ 9.0 -> quantity 30, average 297/30.
        assert trade["quantity"] == pytest.approx(30.0)
        assert trade["entry_execution_price"] == pytest.approx(297 / 30)
        assert trade["exit_time"] == "2026-01-01T06:00:00.000000Z"

    def test_equity_marks_the_full_quantity_after_the_add(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                _DIP_CANDLE,
                {"open": 10, "high": 10.5, "low": 9.8, "close": 10.2},
                {"open": 10.2, "high": 10.6, "low": 10, "close": 10.4},
            ],
            strategy_source=entry_and_exit_strategy(4),
        )

        # Cash after entry and add: 1000 - (99 + 0.099) - (99 + 0.099).
        dip_row = result.artifact.equity.records[2]
        assert dip_row["equity"] == pytest.approx(1000 - 2 * 99.099 + 19 * 10)

    def test_stop_loss_still_precedes_the_adjustment_stage(self, tmp_path: Path) -> None:
        # The dip candle breaches both the stop (11 * 0.9 = 9.9, low 9.7) and
        # the add trigger (open 9.9), and stop_loss ranks before
        # position_adjustment, so the position closes without adding.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                _DIP_CANDLE,
                {"open": 10, "high": 10.5, "low": 9.8, "close": 10.2},
            ],
            strategy_extra={"stop_loss_rate": 0.1},
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "stop_loss"
        assert trade["adjustment_count"] == 0
        assert trade["quantity"] == pytest.approx(9.0)

    def test_no_add_into_the_position_own_signal_exit(self, tmp_path: Path) -> None:
        # The exit signal from candle 1 fills at candle 2's open (9.9), which
        # also breaches the add trigger; adding at the identical open would
        # buy zero-duration exposure for pure commission, so the ladder must
        # skip and let the exit fill alone.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                _DIP_CANDLE,
                {"open": 10, "high": 10.5, "low": 9.8, "close": 10.2},
            ],
            strategy_source=entry_and_exit_strategy(2),
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "signal"
        assert trade["exit_reference_price"] == pytest.approx(9.9)
        assert trade["adjustment_count"] == 0
        assert trade["quantity"] == pytest.approx(9.0)

    def test_pending_exit_skip_survives_a_ladder_that_could_not_pay(
        self, tmp_path: Path
    ) -> None:
        # With stake 990 the account cannot fund the declared add; the run
        # must still complete because the exit-pending candle never requests
        # the adjustment stage.
        from ohlryn.backtest import run_backtest

        inputs = build_inputs(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                _DIP_CANDLE,
                {"open": 10, "high": 10.5, "low": 9.8, "close": 10.2},
            ],
            strategy_source=entry_and_exit_strategy(2),
            strategy_extra={**_DCA_PAYLOAD, "stake_amount": 990},
            stake_amount=990,
        )

        trade = run_backtest(inputs).artifact.trades.records[0]
        assert trade["exit_reason"] == "signal"
        assert trade["adjustment_count"] == 0

    def test_insufficient_cash_for_the_declared_add_fails_fast(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_inputs(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                _DIP_CANDLE,
                {"open": 10, "high": 10.5, "low": 9.8, "close": 10.2},
            ],
            strategy_extra={
                **_DCA_PAYLOAD,
                "stake_amount": 990,
                "adjustment_stake_amount": 99,
            },
            stake_amount=990,
        )

        with pytest.raises(BacktestRunError, match="adjustment rejected"):
            run_backtest(inputs)


class TestIsolatedMarginAdd:
    def test_add_reserves_margin_and_measures_margin_style_equity(
        self, tmp_path: Path
    ) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                _DIP_CANDLE,
                {"open": 10, "high": 10.5, "low": 9.8, "close": 10.2},
                {"open": 10.2, "high": 10.6, "low": 10, "close": 10.4},
            ],
            strategy_source=entry_and_exit_strategy(4),
            margin_policy="isolated",
            leverage=2,
            maintenance_margin_rate=0.005,
        )

        trade = result.artifact.trades.records[0]
        # entry 18 @ 11 (stake 99 x2 leverage), add 20 @ 9.9.
        assert trade["adjustment_count"] == 1
        assert trade["quantity"] == pytest.approx(38.0)
        assert trade["entry_execution_price"] == pytest.approx(396 / 38)


class TestDeclarativeAddValidation:
    @pytest.mark.parametrize(
        "missing",
        sorted(_DCA_PAYLOAD),
    )
    def test_partial_declaration_fails_fast(self, tmp_path: Path, missing: str) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        payload = {key: value for key, value in _DCA_PAYLOAD.items() if key != missing}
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
            ("adjustment_trigger_rate", 0, "adjustment_trigger_rate"),
            ("adjustment_trigger_rate", 1, "adjustment_trigger_rate"),
            ("adjustment_trigger_rate", "0.1", "adjustment_trigger_rate"),
            ("max_position_adjustments", 0, "max_position_adjustments"),
            ("max_position_adjustments", True, "max_position_adjustments"),
            ("max_position_adjustments", 1.5, "max_position_adjustments"),
            ("adjustment_stake_amount", 0, "adjustment_stake_amount"),
            ("adjustment_stake_amount", -1, "adjustment_stake_amount"),
        ],
    )
    def test_invalid_declared_values_fail_fast(
        self, tmp_path: Path, field: str, value: object, message: str
    ) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_inputs(
            tmp_path,
            candles=[_SIGNAL_CANDLE, _ENTRY_CANDLE, _ENTRY_CANDLE | {"open": 12}],
            strategy_extra={**_DCA_PAYLOAD, field: value},
        )

        with pytest.raises(BacktestRunError, match=message):
            run_backtest(inputs)

    def test_plain_run_reports_zero_adjustments(self, tmp_path: Path) -> None:
        from ohlryn.backtest import run_backtest

        inputs = build_inputs(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 12, "high": 14, "low": 11, "close": 13},
                {"open": 14, "high": 16, "low": 13, "close": 15},
            ],
            strategy_source=entry_and_exit_strategy(2),
        )

        trade = run_backtest(inputs).artifact.trades.records[0]
        assert trade["adjustment_count"] == 0

