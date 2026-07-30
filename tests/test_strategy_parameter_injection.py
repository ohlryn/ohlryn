"""Configuration parameters reaching a strategy instance, and what is refused."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _toy_backtest import build_multi_instrument_inputs

_SIGNAL_CANDLE = {"open": 10, "high": 12, "low": 9, "close": 11}
_ENTRY_CANDLE = {"open": 11, "high": 13, "low": 10.5, "close": 12}
_EXIT_CANDLE = {"open": 12, "high": 13, "low": 11.5, "close": 12.5}
_FLAT_CANDLE = {"open": 10.2, "high": 10.4, "low": 10.1, "close": 10.3}

_CYCLE = [_SIGNAL_CANDLE, _ENTRY_CANDLE, _EXIT_CANDLE, _FLAT_CANDLE]

# The strategy declares its parameters as class attributes and enters on the
# prefix its entry_on parameter names, so an injected value is visible purely
# through which candle the run traded.
_PARAMETERIZED_STRATEGY = """
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False
    entry_on = 1
    exit_on = 2
    threshold = 0.5
    enabled = True
    label = "base"
    weights = {}

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [position + 1 == (self.entry_on) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == (self.exit_on) for position in range(len(rows))]
        return rows
""".lstrip()


def _run(tmp_path: Path, **kwargs):
    from ohlryn.backtest import run_backtest

    kwargs.setdefault("strategy_source", _PARAMETERIZED_STRATEGY)
    return run_backtest(build_multi_instrument_inputs(tmp_path, **kwargs))


def _trades(result) -> list[dict]:
    payload = result.artifact.serialized_files()["data/trades.jsonl"].decode("utf-8")
    return [json.loads(line) for line in payload.splitlines()]


class TestStrategyParams:
    def test_a_declared_parameter_reaches_the_instance(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE)},
            strategies=[{"strategy_params": {"entry_on": 2, "exit_on": 3}}],
        )

        # Entering on the second prefix fills at the third candle's open.
        assert _trades(result)[0]["entry_execution_price"] == _EXIT_CANDLE["open"]

    def test_an_absent_declaration_leaves_the_class_default(self, tmp_path: Path) -> None:
        result = _run(tmp_path, candles_by_instrument={"AAA-USDT": list(_CYCLE)})

        assert _trades(result)[0]["entry_execution_price"] == _ENTRY_CANDLE["open"]

    @pytest.mark.parametrize(
        "params",
        [
            {"threshold": 1},
            {"threshold": 0.25},
            {"enabled": False},
            {"label": "other"},
            {"weights": {"AAA-USDT": 2}},
        ],
    )
    def test_every_declared_shape_is_injectable(
        self, tmp_path: Path, params: dict
    ) -> None:
        result = _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE)},
            strategies=[{"strategy_params": params}],
        )

        assert result.report["trade_count"] == 1


class TestRefusedParameters:
    def _expect(self, tmp_path: Path, params: dict, message: str) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_multi_instrument_inputs(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE)},
            strategy_source=_PARAMETERIZED_STRATEGY,
            strategies=[{"strategy_params": params}],
        )

        with pytest.raises(BacktestRunError, match=message):
            run_backtest(inputs)

    def test_an_undeclared_parameter_fails_closed(self, tmp_path: Path) -> None:
        """A typo or a key left over from an older revision is not silently kept."""

        self._expect(tmp_path, {"entry_onn": 2}, "does not declare")

    @pytest.mark.parametrize(
        ("params", "expected"),
        [
            ({"entry_on": 2.5}, "not a integer"),
            ({"entry_on": True}, "not a integer"),
            ({"enabled": 1}, "not a boolean"),
            ({"threshold": "0.25"}, "not a number"),
            ({"threshold": True}, "not a number"),
            ({"label": 3}, "not a string"),
            ({"weights": [1, 2]}, "not a object"),
        ],
    )
    def test_a_value_of_the_wrong_declared_type_fails_closed(
        self, tmp_path: Path, params: dict, expected: str
    ) -> None:
        self._expect(tmp_path, params, expected)

    def test_a_callable_cannot_be_replaced(self, tmp_path: Path) -> None:
        self._expect(tmp_path, {"calculate_indicators": 1}, "cannot replace the callable")

    def test_a_private_attribute_cannot_be_set(self, tmp_path: Path) -> None:
        self._expect(tmp_path, {"_secret": 1}, "private attribute")

    def test_an_injected_parameter_cannot_enable_an_unimplemented_axis(
        self, tmp_path: Path
    ) -> None:
        """Neutrality is checked after injection, not before it."""

        self._expect(tmp_path, {"can_short": True}, "must retain its neutral value")


class TestPairParams:
    def test_an_override_applies_to_only_its_instrument(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE), "BBB-USDT": list(_CYCLE)},
            strategies=[
                {
                    "strategy_params": {"entry_on": 1, "exit_on": 2},
                    "pair_params": {"BBB-USDT": {"entry_on": 2, "exit_on": 3}},
                }
            ],
        )

        entries = {
            trade["instrument_id"]: trade["entry_execution_price"] for trade in _trades(result)
        }

        assert entries == {
            "AAA-USDT": _ENTRY_CANDLE["open"],
            "BBB-USDT": _EXIT_CANDLE["open"],
        }

    def test_an_override_merges_onto_the_base_parameters(self, tmp_path: Path) -> None:
        series = [*_CYCLE, {"open": 10.5, "high": 10.7, "low": 10.4, "close": 10.6}]
        result = _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(series), "BBB-USDT": list(series)},
            strategies=[
                {
                    "strategy_params": {"entry_on": 2, "exit_on": 3},
                    "pair_params": {"BBB-USDT": {"exit_on": 4}},
                }
            ],
        )
        trades = {trade["instrument_id"]: trade for trade in _trades(result)}

        # Both entered on the base entry_on of 2; only exit_on was replaced.
        assert {name: trade["entry_execution_price"] for name, trade in trades.items()} == {
            "AAA-USDT": _EXIT_CANDLE["open"],
            "BBB-USDT": _EXIT_CANDLE["open"],
        }
        assert {name: trade["exit_execution_price"] for name, trade in trades.items()} == {
            "AAA-USDT": _FLAT_CANDLE["open"],
            "BBB-USDT": series[4]["open"],
        }

    def test_an_override_for_an_untraded_instrument_fails_closed(
        self, tmp_path: Path
    ) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_multi_instrument_inputs(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE)},
            strategy_source=_PARAMETERIZED_STRATEGY,
            strategies=[{"pair_params": {"GHOST-USDT": {"entry_on": 2}}}],
        )

        with pytest.raises(BacktestRunError, match="untraded instrument GHOST-USDT"):
            run_backtest(inputs)

    def test_an_override_is_held_to_the_same_declaration_rule(
        self, tmp_path: Path
    ) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_multi_instrument_inputs(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE)},
            strategy_source=_PARAMETERIZED_STRATEGY,
            strategies=[{"pair_params": {"AAA-USDT": {"entry_onn": 2}}}],
        )

        with pytest.raises(BacktestRunError, match="pair_params for AAA-USDT"):
            run_backtest(inputs)


class TestParameterContracts:
    _CONTRACT_STRATEGY = """
from types import MappingProxyType

from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False
    entry_on = 1
    parameter_contracts = MappingProxyType({
        "entry_on": {
            "kind": "number",
            "schedulable": True,
            "effect": "recompute-indicators",
        },
    })

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [position + 1 == (self.entry_on) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == (2) for position in range(len(rows))]
        return rows
""".lstrip()

    def test_a_coherent_contract_may_be_declared(self, tmp_path: Path) -> None:
        """Declaring a contract is allowed even though nothing consumes it yet."""

        result = _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE)},
            strategy_source=self._CONTRACT_STRATEGY,
        )

        assert result.report["trade_count"] == 1

    def test_a_contract_for_an_undeclared_parameter_fails_closed(
        self, tmp_path: Path
    ) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_multi_instrument_inputs(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE)},
            strategy_source=self._CONTRACT_STRATEGY.replace('"entry_on": {', '"missing": {'),
        )

        with pytest.raises(BacktestRunError, match="does not declare"):
            run_backtest(inputs)

    def test_a_malformed_contract_fails_closed(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_multi_instrument_inputs(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE)},
            strategy_source=self._CONTRACT_STRATEGY.replace('"kind": "number"', '"kind": "text"'),
        )

        with pytest.raises(BacktestRunError, match="kind must be number or boolean"):
            run_backtest(inputs)
