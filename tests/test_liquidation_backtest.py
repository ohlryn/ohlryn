"""Toy tracer isolated-margin liquidation execution under candle_event_order_v1."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _toy_backtest import ENTRY_ONLY_STRATEGY, build_inputs, entry_and_exit_strategy

_ENTRY_ONLY_STRATEGY = ENTRY_ONLY_STRATEGY
_ENTRY_AND_EXIT_STRATEGY = entry_and_exit_strategy(3)


def _write_inputs(
    tmp_path: Path,
    *,
    candles: list[dict[str, float]],
    strategy_source: str = _ENTRY_ONLY_STRATEGY,
    strategy_extra: dict[str, object] | None = None,
    leverage: int | float = 5,
    maintenance_margin_rate: float = 0.05,
    slippage_rate: float = 0,
):
    return build_inputs(
        tmp_path,
        candles=candles,
        strategy_source=strategy_source,
        strategy_extra=strategy_extra,
        stake_amount=100,
        margin_policy="isolated",
        leverage=leverage,
        maintenance_margin_rate=maintenance_margin_rate,
        slippage_rate=slippage_rate,
    )


# Entry fills at candle 1 open = 100; leverage 5 and stake 100 give quantity 5.
# Long isolated liquidation price = 100 * (1 - 1/5 + 0.05) = 85.
_SIGNAL_CANDLE = {"open": 98, "high": 101, "low": 96, "close": 100}
_ENTRY_CANDLE = {"open": 100, "high": 104, "low": 97, "close": 102}


def _run(tmp_path, **kwargs):
    from ohlryn.backtest import run_backtest

    return run_backtest(_write_inputs(tmp_path, **kwargs))


class TestIsolatedLiquidation:
    def test_breach_closes_at_the_liquidation_price(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 96, "high": 98, "low": 84, "close": 88},
                {"open": 88, "high": 90, "low": 86, "close": 89},
            ],
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "liquidation"
        assert trade["exit_reference_price"] == pytest.approx(85.0)
        assert trade["exit_time"] == "2026-01-01T02:00:00.000000Z"
        assert trade["quantity"] == pytest.approx(5.0)
        assert trade["gross_pnl"] == pytest.approx((85 - 100) * 5)

    def test_liquidation_processes_before_a_safer_stop_loss(self, tmp_path: Path) -> None:
        # The declared stop (95) is safer than the liquidation price (85), but
        # candle_event_order_v1 runs liquidation first and never skips it.
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 96, "high": 98, "low": 80, "close": 88},
                {"open": 88, "high": 90, "low": 86, "close": 89},
            ],
            strategy_extra={"stop_loss_rate": 0.05},
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "liquidation"
        assert trade["exit_reference_price"] == pytest.approx(85.0)

    def test_liquidation_applies_to_new_exposure_on_the_entry_candle(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                {"open": 100, "high": 101, "low": 83, "close": 86},
                {"open": 86, "high": 88, "low": 84, "close": 87},
            ],
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "liquidation"
        assert trade["entry_time"] == trade["exit_time"] == "2026-01-01T01:00:00.000000Z"

    def test_survival_and_signal_exit_use_margin_style_accounting(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 102, "high": 105, "low": 100, "close": 104},
                {"open": 106, "high": 108, "low": 104, "close": 107},
            ],
            strategy_source=_ENTRY_AND_EXIT_STRATEGY,
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "signal"
        assert trade["exit_reference_price"] == 106
        entry_commission = 100 * 5 * 0.001
        exit_commission = 106 * 5 * 0.001
        realized = (106 - 100) * 5
        expected_final = 1000 - entry_commission + realized - exit_commission
        assert result.report["final_cash"] == pytest.approx(expected_final)
        # Held candles mark equity as cash + unrealized, not cash + market value.
        held_row = result.artifact.equity.records[2]
        assert held_row["equity"] == pytest.approx((1000 - entry_commission) + (104 - 100) * 5)

    def test_cash_margin_scope_still_requires_leverage_one(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = _write_inputs(
            tmp_path,
            candles=[_SIGNAL_CANDLE, _ENTRY_CANDLE, _ENTRY_CANDLE],
        )
        config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
        config["account"]["margin"]["policy"] = "cash"
        config["liquidation_policy"]["maintenance_margin_rate"] = 0
        inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

        with pytest.raises(BacktestRunError, match="leverage"):
            run_backtest(inputs)


class TestIsolatedEdgeCoverage:
    def test_breach_exactly_at_the_low_triggers_liquidation(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 96, "high": 98, "low": 85, "close": 88},
                {"open": 88, "high": 90, "low": 86, "close": 89},
            ],
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "liquidation"
        assert trade["exit_reference_price"] == pytest.approx(85.0)

    def test_liquidation_fill_applies_slippage(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 96, "high": 98, "low": 80, "close": 88},
                {"open": 88, "high": 90, "low": 86, "close": 89},
            ],
            slippage_rate=0.001,
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "liquidation"
        # The liquidation price derives from the slipped entry execution price.
        liquidation_price = (100 * 1.001) * 0.85
        assert trade["exit_reference_price"] == pytest.approx(liquidation_price)
        assert trade["exit_execution_price"] == pytest.approx(liquidation_price * (1 - 0.001))

    def test_take_profit_closes_an_isolated_position(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 103, "high": 106, "low": 101, "close": 104},
                {"open": 104, "high": 105, "low": 103, "close": 104},
            ],
            strategy_extra={"take_profit_rate": 0.05},
        )

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "take_profit"
        assert trade["exit_reference_price"] == pytest.approx(105.0)
        entry_commission = 100 * 5 * 0.001
        exit_commission = 105 * 5 * 0.001
        expected_final = 1000 - entry_commission + (105 - 100) * 5 - exit_commission
        assert result.report["final_cash"] == pytest.approx(expected_final)

    def test_entry_beyond_free_margin_fails_fast_through_the_runner(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        # Slippage lifts the margin requirement above the whole account cash.
        inputs = _write_inputs(
            tmp_path,
            candles=[_SIGNAL_CANDLE, _ENTRY_CANDLE, _ENTRY_CANDLE | {"open": 100}],
            strategy_extra={"stake_amount": 1000},
        )
        config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
        config["cost_model"]["slippage"] = {
            "enabled": True,
            "model": "proportional",
            "rate": 0.001,
        }
        inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

        with pytest.raises(BacktestRunError, match="free margin"):
            run_backtest(inputs)


class TestFundingStage:
    def _funding_inputs(self, tmp_path, candles, rate=0.0001, extra=None, source=None):
        inputs = _write_inputs(
            tmp_path,
            candles=candles,
            strategy_source=source or _ENTRY_AND_EXIT_STRATEGY,
            strategy_extra=extra,
        )
        config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
        config["cost_model"]["funding"] = {
            "enabled": True,
            "model": "fixed_rate",
            "rate": rate,
        }
        inputs.config_path.write_text(json.dumps(config), encoding="utf-8")
        return inputs

    def test_funding_accrues_per_carried_candle_before_price_events(self, tmp_path: Path) -> None:
        from ohlryn.backtest import run_backtest

        # Entry fills at candle 1 open (100); funding stage runs first per
        # candle, so only candles 2 and 3 (position carried in) accrue funding
        # at their opens before the exit fill on candle 3.
        inputs = self._funding_inputs(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 102, "high": 105, "low": 100, "close": 104},
                {"open": 106, "high": 108, "low": 104, "close": 107},
            ],
        )
        result = run_backtest(inputs)

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "signal"
        entry_commission = 100 * 5 * 0.001
        exit_commission = 106 * 5 * 0.001
        realized = (106 - 100) * 5
        funding = (102 * 5 * 0.0001) + (106 * 5 * 0.0001)
        expected_final = 1000 - entry_commission + realized - exit_commission - funding
        assert result.report["final_cash"] == pytest.approx(expected_final)
        # Funding never contaminates trade PnL.
        assert trade["net_pnl"] == pytest.approx(
            trade["gross_pnl"] - trade["entry_commission"] - trade["exit_commission"]
        )

    def test_negative_funding_rate_credits_the_account(self, tmp_path: Path) -> None:
        from ohlryn.backtest import run_backtest

        inputs = self._funding_inputs(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 102, "high": 105, "low": 100, "close": 104},
                {"open": 106, "high": 108, "low": 104, "close": 107},
            ],
            rate=-0.0001,
        )
        result = run_backtest(inputs)

        funding_credit = (102 * 5 * 0.0001) + (106 * 5 * 0.0001)
        entry_commission = 100 * 5 * 0.001
        exit_commission = 106 * 5 * 0.001
        realized = (106 - 100) * 5
        expected_final = 1000 - entry_commission + realized - exit_commission + funding_credit
        assert result.report["final_cash"] == pytest.approx(expected_final)

    def test_cash_margin_with_enabled_funding_still_fails_fast(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = self._funding_inputs(
            tmp_path,
            candles=[_SIGNAL_CANDLE, _ENTRY_CANDLE, _ENTRY_CANDLE | {"open": 102}],
        )
        config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
        config["account"]["margin"] = {
            "policy": "cash",
            "leverage": 1,
            "borrow_enabled": False,
            "naked_short_enabled": False,
        }
        config["liquidation_policy"]["maintenance_margin_rate"] = 0
        inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

        with pytest.raises(BacktestRunError, match="funding"):
            run_backtest(inputs)

    def test_funding_accrues_before_a_same_candle_liquidation(self, tmp_path: Path) -> None:
        from ohlryn.backtest import run_backtest

        inputs = self._funding_inputs(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 96, "high": 98, "low": 84, "close": 88},
                {"open": 88, "high": 90, "low": 86, "close": 89},
            ],
            source=_ENTRY_ONLY_STRATEGY,
        )
        result = run_backtest(inputs)

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "liquidation"
        # Funding (rank 0) accrued at the breach candle's open before the
        # liquidation stage closed the position.
        funding = 96 * 5 * 0.0001
        assert result.report["funding_total"] == pytest.approx(funding)
        entry_commission = 100 * 5 * 0.001
        exit_commission = 85 * 5 * 0.001
        realized = (85 - 100) * 5
        expected_final = 1000 - entry_commission + realized - exit_commission - funding
        assert result.report["final_cash"] == pytest.approx(expected_final)


class TestCrossLiquidation:
    def _cross_inputs(self, tmp_path, candles, source=None):
        inputs = _write_inputs(
            tmp_path,
            candles=candles,
            strategy_source=source or _ENTRY_ONLY_STRATEGY,
            strategy_extra={"stake_amount": 1000},
        )
        config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
        config["account"]["margin"]["policy"] = "cross"
        inputs.config_path.write_text(json.dumps(config), encoding="utf-8")
        return inputs

    def test_breach_closes_all_wipes_equity_and_stops_the_run(self, tmp_path: Path) -> None:
        from ohlryn.backtest import run_backtest

        # stake 1000, leverage 5 -> quantity 50 at entry 100. With mmr 0.05 a
        # candle low of 84 pushes worst-mark equity below maintenance.
        inputs = self._cross_inputs(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 96, "high": 98, "low": 84, "close": 88},
                {"open": 88, "high": 90, "low": 86, "close": 89},
                {"open": 89, "high": 91, "low": 87, "close": 90},
            ],
        )
        result = run_backtest(inputs)

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "liquidation"
        # Cross closes at the worst-case mark (the candle low).
        assert trade["exit_reference_price"] == pytest.approx(84.0)
        assert result.report["status"] == "account_stopped"
        assert result.report["final_cash"] == 0
        # The equity series ends with the terminal zero on the breach candle;
        # later candles are never processed.
        rows = result.artifact.equity.records
        assert rows[-1]["equity"] == 0
        assert rows[-1]["timestamp"] == "2026-01-01T02:00:00.000000Z"
        assert len(rows) == 3

    def test_surviving_cross_run_completes_normally(self, tmp_path: Path) -> None:
        from ohlryn.backtest import run_backtest

        inputs = self._cross_inputs(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 102, "high": 105, "low": 100, "close": 104},
                {"open": 106, "high": 108, "low": 104, "close": 107},
            ],
            source=_ENTRY_AND_EXIT_STRATEGY,
        )
        result = run_backtest(inputs)

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "signal"
        assert result.report["status"] == "completed"
        entry_commission = 100 * 50 * 0.001
        exit_commission = 106 * 50 * 0.001
        realized = (106 - 100) * 50
        expected_final = 1000 - entry_commission + realized - exit_commission
        assert result.report["final_cash"] == pytest.approx(expected_final)

    def test_stopped_artifact_round_trips_through_the_reader(self, tmp_path: Path) -> None:
        from ohlryn.backtest import ArtifactReader, build_generic_summary, run_backtest

        inputs = self._cross_inputs(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 96, "high": 98, "low": 84, "close": 88},
                {"open": 88, "high": 90, "low": 86, "close": 89},
            ],
        )
        result = run_backtest(inputs)

        model = ArtifactReader().read(result.artifact_path)
        summary = build_generic_summary(model)

        assert model.equity[-1].equity == 0
        assert summary.metrics["roi"].value == pytest.approx(-100.0)
        assert summary.metrics["mtm_mdd"].value == pytest.approx(-100.0)

    def test_entry_candle_cross_breach_stops_on_the_same_candle(self, tmp_path: Path) -> None:
        from ohlryn.backtest import run_backtest

        # The entry candle's own low breaches the cross maintenance level, so
        # the post-entry re-application closes and stops on the fill candle.
        inputs = self._cross_inputs(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                {"open": 100, "high": 101, "low": 84, "close": 86},
                {"open": 86, "high": 88, "low": 84, "close": 87},
            ],
        )
        result = run_backtest(inputs)

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "liquidation"
        assert trade["entry_time"] == trade["exit_time"] == "2026-01-01T01:00:00.000000Z"
        assert result.report["status"] == "account_stopped"
        rows = result.artifact.equity.records
        assert len(rows) == 2
        assert rows[-1]["equity"] == 0

    def test_liquidation_beats_a_declared_stop_on_the_cross_breach_candle(
        self, tmp_path: Path
    ) -> None:
        from ohlryn.backtest import run_backtest

        inputs = self._cross_inputs(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 96, "high": 98, "low": 80, "close": 85},
                {"open": 85, "high": 87, "low": 83, "close": 86},
            ],
        )
        config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
        config["strategies"][0]["stop_loss_rate"] = 0.05
        inputs.config_path.write_text(json.dumps(config), encoding="utf-8")
        result = run_backtest(inputs)

        trade = result.artifact.trades.records[0]
        assert trade["exit_reason"] == "liquidation"
        assert trade["exit_reference_price"] == pytest.approx(80.0)
        assert result.report["status"] == "account_stopped"

    def test_cross_position_accrues_funding_on_carried_candles(self, tmp_path: Path) -> None:
        from ohlryn.backtest import run_backtest

        inputs = self._cross_inputs(
            tmp_path,
            candles=[
                _SIGNAL_CANDLE,
                _ENTRY_CANDLE,
                {"open": 102, "high": 105, "low": 100, "close": 104},
                {"open": 106, "high": 108, "low": 104, "close": 107},
            ],
            source=_ENTRY_AND_EXIT_STRATEGY,
        )
        config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
        config["cost_model"]["funding"] = {
            "enabled": True,
            "model": "fixed_rate",
            "rate": 0.0001,
        }
        inputs.config_path.write_text(json.dumps(config), encoding="utf-8")
        result = run_backtest(inputs)

        funding = (102 * 50 * 0.0001) + (106 * 50 * 0.0001)
        assert result.report["status"] == "completed"
        assert result.report["funding_total"] == pytest.approx(funding)
