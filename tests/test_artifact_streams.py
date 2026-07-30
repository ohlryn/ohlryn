"""The run publishes the cost and liquidation streams it produced.

The artifact layout has always carried four datasets, and the canonical reader
has been able to project all four, but the runner only ever wrote two: a run's
own artifact reported its cost ledger and its forced closes as unavailable, so a
report rebuilt from it could not tell "this run paid nothing" from "nobody wrote
it down". These tests pin the producer side of that distinction.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from _toy_backtest import build_inputs, entry_and_exit_strategy

# Entry fills at candle 1 open = 100; leverage 5 and stake 100 give quantity 5,
# and a long isolated liquidation price of 100 * (1 - 1/5 + 0.05) = 85.
_SIGNAL_CANDLE = {"open": 98, "high": 101, "low": 96, "close": 100}
_ENTRY_CANDLE = {"open": 100, "high": 104, "low": 97, "close": 102}
_BREACH_CANDLE = {"open": 96, "high": 98, "low": 84, "close": 88}
_CALM_CANDLE = {"open": 88, "high": 90, "low": 86, "close": 89}
# The default stake of 99 buys a whole number of quantity steps at this open.
_FLAT_CANDLE = {"open": 10, "high": 11, "low": 9.5, "close": 10.5}


def _plain_run(tmp_path: Path):
    from ohlryn.backtest import run_backtest

    return run_backtest(
        build_inputs(
            tmp_path,
            candles=[dict(_FLAT_CANDLE) for _ in range(4)],
            strategy_source=entry_and_exit_strategy(2),
        )
    )


def _liquidating_run(tmp_path: Path):
    from ohlryn.backtest import run_backtest

    return run_backtest(
        build_inputs(
            tmp_path,
            candles=[_SIGNAL_CANDLE, _ENTRY_CANDLE, _BREACH_CANDLE, _CALM_CANDLE],
            stake_amount=100,
            margin_policy="isolated",
            leverage=5,
            maintenance_margin_rate=0.05,
        )
    )


class TestCostLedger:
    def test_the_run_publishes_the_costs_it_applied(self, tmp_path: Path) -> None:
        from ohlryn.backtest import ArtifactDatasetState

        artifact = _plain_run(tmp_path).artifact

        assert artifact.costs.state is ArtifactDatasetState.PRESENT
        assert [record["component"] for record in artifact.costs.records] == [
            "commission",
            "slippage",
            "commission",
            "slippage",
        ]

    def test_the_published_ledger_adds_up_to_the_reported_totals(self, tmp_path: Path) -> None:
        """The dataset is the same accounting the run reports, not a second one."""

        result = _plain_run(tmp_path)
        report = result.report

        totals = {"commission": 0.0, "slippage": 0.0, "funding": 0.0}
        for record in result.artifact.costs.records:
            totals[record["component"]] += record["amount"]

        assert totals["commission"] == pytest.approx(report["commission_total"])
        assert totals["slippage"] == pytest.approx(report["slippage_total"])
        assert totals["funding"] == pytest.approx(report["funding_total"])

    def test_every_event_id_is_ordered_and_owned_by_its_run(self, tmp_path: Path) -> None:
        artifact = _plain_run(tmp_path).artifact

        event_ids = [record["event_id"] for record in artifact.costs.records]

        assert event_ids == sorted(event_ids)
        assert len(set(event_ids)) == len(event_ids)
        assert all(event_id.startswith("toy-run:cost:") for event_id in event_ids)


class TestLiquidationStream:
    def test_a_run_that_liquidates_nothing_publishes_an_empty_stream(
        self, tmp_path: Path
    ) -> None:
        """Present and empty is a claim; unavailable is the absence of one."""

        from ohlryn.backtest import ArtifactDatasetState

        artifact = _plain_run(tmp_path).artifact

        assert artifact.liquidations.state is ArtifactDatasetState.PRESENT
        assert artifact.liquidations.records == ()

    def test_a_forced_close_is_published_with_what_it_closed(self, tmp_path: Path) -> None:
        artifact = _liquidating_run(tmp_path).artifact

        assert [
            (record["instrument_id"], record["timestamp"])
            for record in artifact.liquidations.records
        ] == [("TOY-USDT", "2026-01-01T02:00:00.000000Z")]
        assert artifact.liquidations.records[0]["position_id"] == (
            artifact.trades.records[0]["trade_id"]
        )

    def test_an_account_wide_breach_records_each_position_once(self, tmp_path: Path) -> None:
        """The risk decision is account-wide and the stream must not double-count it.

        A candle resolves its stages per run, so the kernel is asked more than
        once at the same timestamp; a position it already closed must not enter
        the stream again on the next ask.
        """

        from _toy_backtest import ENTRY_ONLY_STRATEGY, build_multi_instrument_inputs

        from ohlryn.backtest import run_backtest

        cycle = [_SIGNAL_CANDLE, _ENTRY_CANDLE, _BREACH_CANDLE, _CALM_CANDLE, _CALM_CANDLE]
        # Two 400-stake positions at leverage 10 on 1000 cash: the breach candle
        # takes account equity below maintenance, so cross margin closes both.
        result = run_backtest(
            build_multi_instrument_inputs(
                tmp_path,
                candles_by_instrument={"AAA-USDT": list(cycle), "BBB-USDT": list(cycle)},
                strategy_source=ENTRY_ONLY_STRATEGY,
                strategies=[
                    {"id": "alpha", "instrument_ids": ["AAA-USDT"], "stake_amount": 400},
                    {"id": "beta", "instrument_ids": ["BBB-USDT"], "stake_amount": 400},
                ],
                initial_cash=1000,
                margin_policy="cross",
                leverage=10,
                maintenance_margin_rate=0.05,
            )
        )

        records = result.artifact.liquidations.records
        event_ids = [record["event_id"] for record in records]

        assert result.report["status"] == "account_stopped"
        assert [record["instrument_id"] for record in records] == ["AAA-USDT", "BBB-USDT"]
        assert [record["position_id"] for record in records] == [
            trade["trade_id"] for trade in result.artifact.trades.records
        ]
        assert event_ids == sorted(set(event_ids))

    def test_the_stream_agrees_with_the_trade_it_closed(self, tmp_path: Path) -> None:
        artifact = _liquidating_run(tmp_path).artifact

        assert [record["exit_reason"] for record in artifact.trades.records] == ["liquidation"]
        assert len(artifact.liquidations.records) == 1


def test_the_canonical_reader_projects_the_published_streams(tmp_path: Path) -> None:
    """A run's own artifact must satisfy the reader that reports are built from."""

    from ohlryn.backtest import ArtifactReader, DatasetState, build_generic_summary

    result = _liquidating_run(tmp_path)

    model = ArtifactReader().read(result.artifact_path)
    summary = build_generic_summary(model)

    assert summary.metrics["liquidation_count"].state is DatasetState.PRESENT
    assert summary.metrics["liquidation_count"].value == 1
    assert summary.metrics["cost_total"].state is DatasetState.PRESENT
    assert summary.metrics["cost_total"].value == pytest.approx(
        sum(record.amount for record in model.costs)
    )
