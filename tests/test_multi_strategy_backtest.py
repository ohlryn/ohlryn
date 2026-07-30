"""Runner orchestration across more than one strategy on one shared account."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _toy_backtest import build_multi_instrument_inputs, entry_and_exit_strategy

_SIGNAL_CANDLE = {"open": 10, "high": 12, "low": 9, "close": 11}
_ENTRY_CANDLE = {"open": 11, "high": 13, "low": 10.5, "close": 12}
_EXIT_CANDLE = {"open": 12, "high": 13, "low": 11.5, "close": 12.5}
_FLAT_CANDLE = {"open": 10.2, "high": 10.4, "low": 10.1, "close": 10.3}

_CYCLE = [_SIGNAL_CANDLE, _ENTRY_CANDLE, _EXIT_CANDLE, _FLAT_CANDLE]

def _capital_assertion_strategy(expected: float) -> str:
    """A strategy that fails the run unless the executor hands it ``expected``.

    What a strategy sees through ``get_capital`` is the only place a capital
    weight is observable, because the toy payload declares its stake outright.
    """

    return f"""
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        seen = self.get_capital()
        if abs(seen - {expected!r}) > 1e-9:
            raise ValueError("capital was " + repr(seen))
        rows["enter_long"] = [position + 1 == (1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == (2) for position in range(len(rows))]
        return rows
""".lstrip()


def _run(tmp_path: Path, **kwargs):
    from ohlryn.backtest import run_backtest

    kwargs.setdefault("strategy_source", entry_and_exit_strategy(2))
    return run_backtest(build_multi_instrument_inputs(tmp_path, **kwargs))


def _trades(result) -> list[dict]:
    payload = result.artifact.serialized_files()["data/trades.jsonl"].decode("utf-8")
    return [json.loads(line) for line in payload.splitlines()]


class TestMultipleStrategies:
    def test_each_strategy_trades_its_own_position(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE)},
            strategies=[{"id": "alpha"}, {"id": "beta"}],
        )

        trades = _trades(result)

        assert sorted(trade["strategy_id"] for trade in trades) == ["alpha", "beta"]
        assert result.report["trade_count"] == 2

    def test_two_strategies_on_one_instrument_keep_their_own_analyzed_frame(
        self, tmp_path: Path
    ) -> None:
        """Analyzed state is strategy-owned, so a shared instrument is not shared state.

        The frame-wide pass publishes once per run instead of republishing before
        every candle, which is what makes this observable: with one view behind
        both strategies, whichever published last would decide what the other
        read for the rest of the run.
        """

        records = tmp_path / "seen.txt"
        source = f"""
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False
    marker = 0.0

    async def calculate_indicators(self, pair, dataframe):
        rows = dataframe.copy()
        rows["marker"] = self.marker
        return rows

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [position == 0 for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == 2 for position in range(len(rows))]
        return rows

    async def bot_end(self):
        published = self.dp.get_analyzed_dataframe("AAA-USDT", self.timeframe)
        seen = published["marker"].iloc[-1]
        with open({str(records)!r}, "a", encoding="utf-8") as handle:
            handle.write(f"{{self.strategy_id}}:{{self.marker}}:{{seen}}\\n")
""".lstrip()

        _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE)},
            strategy_source=source,
            strategies=[
                {"id": "alpha", "strategy_params": {"marker": 1.0}},
                {"id": "beta", "strategy_params": {"marker": 2.0}},
            ],
        )

        assert sorted(records.read_text(encoding="utf-8").splitlines()) == [
            "alpha:1.0:1.0",
            "beta:2.0:2.0",
        ]

    def test_strategies_may_own_different_instruments(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE), "BBB-USDT": list(_CYCLE)},
            strategies=[
                {"id": "alpha", "instrument_ids": ["AAA-USDT"]},
                {"id": "beta", "instrument_ids": ["BBB-USDT"]},
            ],
        )

        owners = {trade["instrument_id"]: trade["strategy_id"] for trade in _trades(result)}

        assert owners == {"AAA-USDT": "alpha", "BBB-USDT": "beta"}

    def test_declaration_order_does_not_change_the_run(self, tmp_path: Path) -> None:
        """Strategy traversal sorts within an instrument, like instruments do."""

        candles = {"AAA-USDT": list(_CYCLE)}
        forward = _run(
            tmp_path / "forward",
            candles_by_instrument=candles,
            strategies=[{"id": "alpha"}, {"id": "beta"}],
        )
        reversed_ = _run(
            tmp_path / "reversed",
            candles_by_instrument=candles,
            strategies=[{"id": "beta"}, {"id": "alpha"}],
        )

        assert (
            forward.artifact.serialized_files()["data/trades.jsonl"]
            == reversed_.artifact.serialized_files()["data/trades.jsonl"]
        )

    def test_the_manifest_fingerprints_every_strategy(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE)},
            strategies=[{"id": "alpha"}, {"id": "beta"}],
        )

        manifest = json.loads(result.artifact.serialized_files()["manifest.json"])

        assert sorted(manifest["strategy_fingerprints"]) == ["alpha", "beta"]

    def test_equity_stays_one_account_wide_stream(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE)},
            strategies=[{"id": "alpha"}, {"id": "beta"}],
        )

        payload = result.artifact.serialized_files()["data/equity.jsonl"].decode("utf-8")

        assert len(payload.splitlines()) == len(_CYCLE)


class TestCapitalWeight:
    def test_the_weight_scales_the_capital_a_strategy_sees(self, tmp_path: Path) -> None:
        """A weight is a share of the one shared pool, not a pre-split slice."""

        result = _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE)},
            strategy_source=_capital_assertion_strategy(250.0),
            initial_cash=1000,
            strategies=[{"id": "alpha", "capital_weight": 0.25}],
        )

        assert result.report["trade_count"] == 1

    def test_an_unweighted_strategy_sees_the_whole_pool(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE)},
            strategy_source=_capital_assertion_strategy(1000.0),
            initial_cash=1000,
            strategies=[{"id": "alpha"}],
        )

        assert result.report["trade_count"] == 1

    def test_the_weight_is_not_silently_ignored(self, tmp_path: Path) -> None:
        """The negative control for the two assertions above."""

        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_multi_instrument_inputs(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE)},
            strategy_source=_capital_assertion_strategy(1000.0),
            initial_cash=1000,
            strategies=[{"id": "alpha", "capital_weight": 0.25}],
        )

        with pytest.raises(BacktestRunError, match="capital was 250"):
            run_backtest(inputs)

    def test_an_add_beyond_the_weighted_share_fails_closed(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_multi_instrument_inputs(
            tmp_path,
            candles_by_instrument={
                "AAA-USDT": [
                    _SIGNAL_CANDLE,
                    _ENTRY_CANDLE,
                    {"open": 9.5, "high": 10, "low": 9.2, "close": 9.6},
                    _FLAT_CANDLE,
                ]
            },
            strategy_source=entry_and_exit_strategy(3),
            strategy_extra={
                "adjustment_trigger_rate": 0.1,
                "adjustment_stake_amount": 95,
                "max_position_adjustments": 1,
            },
            strategies=[{"id": "alpha", "capital_weight": 0.1}],
        )

        with pytest.raises(BacktestRunError, match="capital_weight share allows"):
            run_backtest(inputs)

    def test_a_full_weight_leaves_the_add_path_untouched(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles_by_instrument={
                "AAA-USDT": [
                    _SIGNAL_CANDLE,
                    _ENTRY_CANDLE,
                    {"open": 9.5, "high": 10, "low": 9.2, "close": 9.6},
                    _FLAT_CANDLE,
                ]
            },
            strategy_source=entry_and_exit_strategy(3),
            strategy_extra={
                "adjustment_trigger_rate": 0.1,
                "adjustment_stake_amount": 95,
                "max_position_adjustments": 1,
            },
            strategies=[{"id": "alpha", "capital_weight": 1}],
        )

        assert result.report["trade_count"] == 1

    @pytest.mark.parametrize("weight", [0, -0.5, 1.5, "half"])
    def test_an_invalid_weight_fails_closed(self, tmp_path: Path, weight: object) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_multi_instrument_inputs(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE)},
            strategies=[{"id": "alpha", "capital_weight": weight}],
        )

        with pytest.raises(BacktestRunError, match="capital_weight"):
            run_backtest(inputs)
