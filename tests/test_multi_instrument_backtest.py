"""Runner orchestration across more than one instrument in a single run."""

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


def _run(tmp_path: Path, **kwargs):
    from ohlryn.backtest import run_backtest

    kwargs.setdefault("strategy_source", entry_and_exit_strategy(2))
    return run_backtest(build_multi_instrument_inputs(tmp_path, **kwargs))


def _trades(result) -> list[dict]:
    payload = result.artifact.serialized_files()["data/trades.jsonl"].decode("utf-8")
    return [json.loads(line) for line in payload.splitlines()]


class TestMultipleInstruments:
    def test_every_referenced_instrument_trades_its_own_cycle(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE), "BBB-USDT": list(_CYCLE)},
        )

        trades = _trades(result)

        assert [trade["instrument_id"] for trade in trades] == ["AAA-USDT", "BBB-USDT"]
        assert result.report["trade_count"] == 2

    def test_the_run_marks_equity_once_per_timestamp(self, tmp_path: Path) -> None:
        """Equity is an account observation, not a per-instrument one."""

        result = _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE), "BBB-USDT": list(_CYCLE)},
        )

        payload = result.artifact.serialized_files()["data/equity.jsonl"].decode("utf-8")
        timestamps = [json.loads(line)["timestamp"] for line in payload.splitlines()]

        assert len(timestamps) == len(_CYCLE)
        assert timestamps == sorted(set(timestamps))

    def test_an_instrument_without_a_signal_simply_never_trades(self, tmp_path: Path) -> None:
        quiet = [_FLAT_CANDLE] * len(_CYCLE)

        result = _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE), "ZZZ-USDT": quiet},
            strategy_source=entry_and_exit_strategy(2).replace(
                "position == 0 for position",
                'position == 0 and pair == "AAA-USDT" for position',
            ),
        )

        assert [trade["instrument_id"] for trade in _trades(result)] == ["AAA-USDT"]

    def test_instruments_may_run_on_different_timestamps(self, tmp_path: Path) -> None:
        """A shorter history contributes only its own timestamps to the timeline."""

        result = _run(
            tmp_path,
            candles_by_instrument={
                "AAA-USDT": list(_CYCLE),
                "BBB-USDT": list(_CYCLE[:3]),
            },
        )

        payload = result.artifact.serialized_files()["data/equity.jsonl"].decode("utf-8")

        assert len(payload.splitlines()) == len(_CYCLE)
        assert len(_trades(result)) == 2


class TestTraversalOrder:
    def test_declaration_order_does_not_change_the_run(self, tmp_path: Path) -> None:
        """Instrument traversal sorts by id, so config ordering cannot leak in.

        The manifest still differs between the two runs because it snapshots the
        configuration itself; what must not differ is what the run did.
        """

        candles = {"AAA-USDT": list(_CYCLE), "BBB-USDT": list(_CYCLE)}
        ascending = _run(
            tmp_path / "ascending",
            candles_by_instrument=candles,
            declaration_order=["AAA-USDT", "BBB-USDT"],
        )
        descending = _run(
            tmp_path / "descending",
            candles_by_instrument=candles,
            declaration_order=["BBB-USDT", "AAA-USDT"],
        )

        for stream in ("data/trades.jsonl", "data/equity.jsonl"):
            assert (
                ascending.artifact.serialized_files()[stream]
                == descending.artifact.serialized_files()[stream]
            )

    def test_trade_ids_follow_the_sorted_instrument_order(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles_by_instrument={"BBB-USDT": list(_CYCLE), "AAA-USDT": list(_CYCLE)},
            declaration_order=["BBB-USDT", "AAA-USDT"],
        )

        trades = {trade["instrument_id"]: trade["trade_id"] for trade in _trades(result)}

        assert trades["AAA-USDT"] == "toy-run:trade:00000001"
        assert trades["BBB-USDT"] == "toy-run:trade:00000002"

    def test_a_repeated_run_publishes_identical_bytes(self, tmp_path: Path) -> None:
        from test_runner_golden import artifact_digest  # noqa: PLC0415

        candles = {"AAA-USDT": list(_CYCLE), "BBB-USDT": list(_CYCLE)}
        first = _run(tmp_path / "first", candles_by_instrument=candles)
        second = _run(tmp_path / "second", candles_by_instrument=candles)

        assert artifact_digest(first.artifact) == artifact_digest(second.artifact)


class TestAccountStop:
    _BOTH_SIDES_STRATEGY = """
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [position + 1 == (1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == (3) for position in range(len(rows))]
        return rows
""".lstrip()

    def test_a_stop_abandons_the_signals_queued_on_other_instruments(
        self, tmp_path: Path
    ) -> None:
        """The account ends the run, so no instrument owes a completed cycle.

        The stop lands while resolving the first instrument, before the second
        one's queued entry could fill. That queued signal is abandoned rather
        than failing the run for having nowhere to fill.
        """

        from ohlryn.backtest import run_backtest

        swing = [
            {"open": 100, "high": 101, "low": 99, "close": 100},
            {"open": 100, "high": 160, "low": 40, "close": 100},
            {"open": 100, "high": 101, "low": 99, "close": 100},
            {"open": 100, "high": 101, "low": 99, "close": 100},
        ]
        result = run_backtest(
            build_multi_instrument_inputs(
                tmp_path,
                candles_by_instrument={"AAA-BTC": list(swing), "ZZZ-BTC": list(swing)},
                strategy_source=self._BOTH_SIDES_STRATEGY,
                strategies=[
                    {"id": "big", "instrument_ids": ["AAA-BTC"], "stake_amount": 900},
                    {"id": "small", "instrument_ids": ["ZZZ-BTC"], "stake_amount": 50},
                ],
                initial_cash=1000,
                margin_policy="cross",
                leverage=2,
                maintenance_margin_rate=0.1,
            )
        )

        assert result.report["status"] == "account_stopped"
        assert [trade["instrument_id"] for trade in _trades(result)] == ["AAA-BTC"]


class TestStrategyInstances:
    _COUNTING_STRATEGY = """
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False
    seen = 0

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        self.seen += 1
        rows["enter_long"] = [position == 0 and self.seen == 1 for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == (2) for position in range(len(rows))]
        return rows
""".lstrip()

    def test_each_instrument_gets_its_own_instance(self, tmp_path: Path) -> None:
        """Isolation does not depend on whether an override happens to exist.

        A strategy that counts its own callbacks must count each instrument
        separately; one shared object would let the first instrument's state
        decide what the second one sees.
        """

        result = _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE), "BBB-USDT": list(_CYCLE)},
            strategy_source=self._COUNTING_STRATEGY,
        )

        assert [trade["instrument_id"] for trade in _trades(result)] == [
            "AAA-USDT",
            "BBB-USDT",
        ]


class TestCandleDataDirectory:
    def test_a_multi_instrument_run_rejects_a_single_candle_document(
        self, tmp_path: Path
    ) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_multi_instrument_inputs(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE), "BBB-USDT": list(_CYCLE)},
            write_data_directory=False,
        )

        with pytest.raises(BacktestRunError, match="candle data directory"):
            run_backtest(inputs)

    def test_a_missing_instrument_document_fails_closed(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_multi_instrument_inputs(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE), "BBB-USDT": list(_CYCLE)},
        )
        (inputs.data_path / "BBB-USDT.json").unlink()

        with pytest.raises(BacktestRunError, match="no document for BBB-USDT"):
            run_backtest(inputs)

    def test_a_single_instrument_run_still_names_its_document(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE)},
            write_data_directory=False,
        )

        assert result.report["trade_count"] == 1

    def test_the_manifest_fingerprints_every_instrument(self, tmp_path: Path) -> None:
        result = _run(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE), "BBB-USDT": list(_CYCLE)},
        )

        manifest = json.loads(result.artifact.serialized_files()["manifest.json"])

        assert sorted(manifest["data_fingerprints"]) == ["AAA-USDT", "BBB-USDT"]


class TestInstrumentReferences:
    def test_a_declared_but_untraded_instrument_fails_closed(self, tmp_path: Path) -> None:
        """Candle data the run would never read is a configuration mistake."""

        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_multi_instrument_inputs(
            tmp_path,
            candles_by_instrument={"AAA-USDT": list(_CYCLE), "BBB-USDT": list(_CYCLE)},
        )
        config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
        config["strategies"][0]["instrument_ids"] = ["AAA-USDT"]
        inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

        with pytest.raises(BacktestRunError, match="BBB-USDT is referenced by no strategy"):
            run_backtest(inputs)

    def test_an_empty_reference_list_fails_closed(self, tmp_path: Path) -> None:
        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_multi_instrument_inputs(
            tmp_path, candles_by_instrument={"AAA-USDT": list(_CYCLE)}
        )
        config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
        config["strategies"][0]["instrument_ids"] = []
        inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

        with pytest.raises(BacktestRunError, match="at least one instrument"):
            run_backtest(inputs)
