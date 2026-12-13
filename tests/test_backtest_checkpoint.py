import json
from datetime import timedelta

import numpy as np
import pandas as pd
import pytest
from _engine_backtest import _EPOCH, _VENUE, _build, _BuyingStrategy, _frame, _FrameDataSource
from test_engine_assembly import workspace as workspace

from ohlryn.backtest.engine import BacktestCheckpoint
from ohlryn.backtest.engine.data import HistoricalDataSource


class ResumableBuyer(_BuyingStrategy):
    """Owns nothing it changes while running, so the engine checkpoints it."""


@pytest.mark.parametrize("required", [None, 1500])
def test_resume_only_analyzes_required_history_and_new_bars(required):
    observed = []

    class WindowBuyer(ResumableBuyer):
        async def calculate_indicators(self, pair, dataframe):
            observed.append((len(dataframe), dataframe.index[0]))
            result = dataframe.copy()
            result["ema"] = result.close.ewm(span=25, adjust=False).mean()
            return result

        async def calculate_entry_trend(self, pair, dataframe):
            result = dataframe.copy()
            result["enter_long"] = (result.index % 25 == 1).astype(int)
            return result

        async def calculate_exit_trend(self, pair, dataframe):
            result = dataframe.copy()
            result["exit_long"] = (result.index % 25 == 6).astype(int)
            return result

    values = (100 + 5 * np.sin(np.arange(2500) / 13)).tolist()

    def build(prices):
        from dataclasses import replace

        from _engine_backtest import _kwargs

        from ohlryn.backtest.engine import Backtester

        arguments = _kwargs(WindowBuyer, prices)
        if required is not None:
            arguments["strategy_runs"] = [
                replace(run, required_history_bars=required) for run in arguments["strategy_runs"]
            ]
        return Backtester(**arguments)

    first = build(values[:2400]).run_checkpointed(producer_fingerprint="p", generation_id="prefix")
    observed.clear()
    engine = build(values)
    resumed = engine.run_checkpointed(
        producer_fingerprint="p",
        generation_id="final",
        checkpoint=first.checkpoint,
        expected_generation_id="prefix",
    )
    budget = required or 1000
    assert observed == [(budget + 100, 2400 - budget)]
    assert resumed.mode == "resume"
    assert resumed.active_events == 100
    assert len(engine.data_provider.dataframes[("EXAMPLE/USDT", "1h")]) == budget + 100
    full = build(values).run_checkpointed(producer_fingerprint="p", generation_id="final")
    pd.testing.assert_frame_equal(resumed.equity, full.equity)
    assert [t.to_dict() for t in resumed.trades] == [t.to_dict() for t in full.trades]
    assert resumed.checkpoint.to_dict() == full.checkpoint.to_dict()


def test_a_stated_zero_resumes_on_the_new_bars_alone():
    """No history asked for: the window holds the cursor's own bar and the new ones."""

    observed = []

    class Memoryless(ResumableBuyer):
        async def calculate_indicators(self, pair, dataframe):
            observed.append((len(dataframe), dataframe.index[0]))
            return dataframe.copy()

        async def calculate_entry_trend(self, pair, dataframe):
            result = dataframe.copy()
            result["enter_long"] = (result.index % 25 == 1).astype(int)
            return result

        async def calculate_exit_trend(self, pair, dataframe):
            result = dataframe.copy()
            result["exit_long"] = (result.index % 25 == 6).astype(int)
            return result

    values = (100 + 5 * np.sin(np.arange(2500) / 13)).tolist()
    first = _build_declaring(Memoryless, values[:2400], 0).run_checkpointed(
        producer_fingerprint="p", generation_id="prefix"
    )
    observed.clear()
    resumed = _build_declaring(Memoryless, values, 0).run_checkpointed(
        producer_fingerprint="p",
        generation_id="final",
        checkpoint=first.checkpoint,
        expected_generation_id="prefix",
    )

    assert observed == [(101, 1199)]
    assert resumed.mode == "resume", resumed.reason
    full = _build_declaring(Memoryless, values, 0).run_checkpointed(
        producer_fingerprint="p", generation_id="final"
    )
    pd.testing.assert_frame_equal(resumed.equity, full.equity)
    assert [t.to_dict() for t in resumed.trades] == [t.to_dict() for t in full.trades]
    assert resumed.checkpoint.to_dict() == full.checkpoint.to_dict()


def _build_declaring(strategy_cls, prices, required):
    from dataclasses import replace

    from _engine_backtest import _kwargs

    from ohlryn.backtest.engine import Backtester

    arguments = _kwargs(strategy_cls, prices, frame_start_offset=-1200)
    arguments["strategy_runs"] = [
        replace(run, required_history_bars=required) for run in arguments["strategy_runs"]
    ]
    return Backtester(**arguments)


def _resume_and_full(strategy_cls, values, required):
    first = _build_declaring(strategy_cls, values[:-100], required).run_checkpointed(
        producer_fingerprint="p", generation_id="prefix"
    )
    resumed = _build_declaring(strategy_cls, values, required).run_checkpointed(
        producer_fingerprint="p",
        generation_id="final",
        checkpoint=first.checkpoint,
        expected_generation_id="prefix",
    )
    full = _build_declaring(strategy_cls, values, required).run_checkpointed(
        producer_fingerprint="p", generation_id="final"
    )
    return resumed, full


def test_resume_reads_a_declaration_under_the_default_as_stated():
    # 80 declared is 80 bars of warm-up on resume too, not the default 1000.
    # The candles reach 1200 bars back, so a 1000-bar window would show. A
    # rolling maximum reads only its window; a rolling mean's running sum would
    # carry where it started into the last bits, and the resume would run full.
    observed = []

    class WindowBuyer(ResumableBuyer):
        async def calculate_indicators(self, pair, dataframe):
            observed.append((len(dataframe), dataframe.index[0]))
            result = dataframe.copy()
            result["high_20"] = result.close.rolling(20).max()
            return result

    values = (100 + 5 * np.sin(np.arange(2500) / 13)).tolist()
    resumed, full = _resume_and_full(WindowBuyer, values, 80)

    assert resumed.mode == "resume", resumed.reason
    # The run's frame opens 80 bars before its start, so the cursor closes its
    # 1280th row; the resume reads the 80 before it and the 100 after.
    assert observed[1] == (80 + 100, 1280 - 80)
    assert [w["target_bars"] for w in resumed.warmup] == [80]
    pd.testing.assert_frame_equal(resumed.equity, full.equity)
    assert [t.to_dict() for t in resumed.trades] == [t.to_dict() for t in full.trades]


def test_an_indicator_that_carries_its_start_in_its_last_bits_still_resumes():
    # A rolling mean's running sum keeps the rounding of where it began, so the
    # resume's value at the cursor differs from the full run's in its last
    # bits. That is no reason to run full: the trades and state are the same.
    seen = []

    class MeanBuyer(ResumableBuyer):
        async def calculate_indicators(self, pair, dataframe):
            result = dataframe.copy()
            result["mean_20"] = result.close.rolling(20).mean()
            seen.append(result.set_index("date").mean_20)
            return result

    # A seed whose cursor row shows the difference; most rows do not.
    values = np.random.default_rng(4).uniform(1, 10_000, 2500).tolist()
    resumed, full = _resume_and_full(MeanBuyer, values, 80)

    prefix_run, resumed_run, full_run = seen
    cursor = prefix_run.index[-1]
    assert resumed_run[cursor] != full_run[cursor]
    assert resumed_run[cursor] == pytest.approx(full_run[cursor], rel=1e-12)
    assert resumed.mode == "resume", resumed.reason
    pd.testing.assert_frame_equal(resumed.equity, full.equity)
    assert [t.to_dict() for t in resumed.trades] == [t.to_dict() for t in full.trades]
    assert resumed.checkpoint.to_dict() == full.checkpoint.to_dict()


def test_resume_does_not_compare_what_the_strategies_computed():
    # An exponential average over 5000 bars, seeded 80 bars before the cursor,
    # sits far closer to the price there than the full run's, and here it
    # decides the entry. The resume still goes ahead, and enters where the
    # full run does not: whether a strategy's declared history reaches what
    # its indicators remember is for a caller's audit to establish, by
    # comparing a resume with a full run.
    class SlowEmaBuyer(ResumableBuyer):
        async def calculate_indicators(self, pair, dataframe):
            result = dataframe.copy()
            result["slow"] = result.close.ewm(span=5000, adjust=False).mean()
            return result

        async def calculate_entry_trend(self, pair, dataframe):
            result = dataframe.copy()
            # Row 1200 opens the resume's window; before it the full run's
            # average has only just started and would buy at once.
            near = (result.close < result.slow * 1.05) & (result.index >= 1200)
            result["enter_long"] = near.astype(int)
            return result

    values = np.linspace(100, 200, 2500).tolist()
    resumed, full = _resume_and_full(SlowEmaBuyer, values, 80)

    assert resumed.mode == "resume", resumed.reason
    assert not full.trades
    assert resumed.trades


def test_revision_before_the_warmup_window_still_forces_full():
    values = [100.0] * 2500
    first = _build(ResumableBuyer, values[:2400]).run_checkpointed(
        producer_fingerprint="p", generation_id="prefix"
    )
    values[10] = 101.0
    resumed = _build(ResumableBuyer, values).run_checkpointed(
        producer_fingerprint="p",
        generation_id="final",
        checkpoint=first.checkpoint,
        expected_generation_id="prefix",
    )
    assert resumed.mode == "fallback_full"
    assert "data_or_indicator_revision" in resumed.reason


def test_shared_source_retains_the_largest_budget_but_each_strategy_gets_its_own():
    from dataclasses import replace

    from _engine_backtest import _kwargs

    from ohlryn.backtest.engine import Backtester

    observed = []

    class SharedBuyer(ResumableBuyer):
        async def calculate_indicators(self, pair, dataframe):
            observed.append((self.strategy_id, len(dataframe), dataframe.index[0]))
            return dataframe.copy()

    def build(size):
        arguments = _kwargs(SharedBuyer, [100.0] * size)
        base = arguments["strategy_runs"][0]
        arguments["strategy_runs"] = [
            replace(base, strategy_id="small", required_history_bars=1000, capital_weight=0.5),
            replace(base, strategy_id="large", required_history_bars=1500, capital_weight=0.5),
        ]
        return Backtester(**arguments)

    first = build(2400).run_checkpointed(producer_fingerprint="p", generation_id="prefix")
    observed.clear()
    engine = build(2500)
    resumed = engine.run_checkpointed(
        producer_fingerprint="p",
        generation_id="final",
        checkpoint=first.checkpoint,
        expected_generation_id="prefix",
    )
    assert observed == [("small", 1100, 1400), ("large", 1600, 900)]
    assert len(engine.data_provider.dataframes[("EXAMPLE/USDT", "1h")]) == 1600
    assert resumed.mode == "resume", resumed.reason
    full = build(2500).run_checkpointed(producer_fingerprint="p", generation_id="final")
    assert resumed.checkpoint.to_dict() == full.checkpoint.to_dict()
    pd.testing.assert_frame_equal(resumed.equity, full.equity)


def test_indicator_funding_reads_keep_full_validation_bounds():
    from _engine_backtest import _kwargs

    from ohlryn.backtest.engine import Backtester

    class FundingReader(ResumableBuyer):
        async def calculate_indicators(self, pair, dataframe):
            self.dp.load_funding_rate(pair)
            return dataframe.copy()

    def build(size):
        arguments = _kwargs(FundingReader, [100.0] * size)
        source = arguments["data_provider"]

        def funding(pair):
            key = (pair, "8h", "funding_rate")
            if key not in source.dataframes:
                frame = pd.DataFrame(
                    {
                        "date": pd.date_range(_EPOCH, periods=313, freq="8h"),
                        "funding_rate": np.full(313, 0.001),
                    }
                )
                source.dataframes[key] = frame.loc[
                    (frame.date >= source.start_date) & (frame.date <= source.end_date)
                ]
            return source.dataframes[key]

        source.load_funding_rate = funding
        return Backtester(**arguments)

    first = build(2400).run_checkpointed(producer_fingerprint="p", generation_id="prefix")
    resumed = build(2500).run_checkpointed(
        producer_fingerprint="p",
        generation_id="final",
        checkpoint=first.checkpoint,
        expected_generation_id="prefix",
    )
    full = build(2500).run_checkpointed(producer_fingerprint="p", generation_id="final")
    assert resumed.mode == "resume"
    assert resumed.checkpoint.to_dict() == full.checkpoint.to_dict()
    pd.testing.assert_frame_equal(resumed.equity, full.equity)


def test_a_checkpoint_carrying_analyzed_evidence_runs_full_once_then_resumes():
    from ohlryn.backtest.engine import checkpoint as module

    values = [100.0] * 2600
    first = _build(ResumableBuyer, values[:2400]).run_checkpointed(
        producer_fingerprint="p", generation_id="earlier"
    )
    document = first.checkpoint.to_dict()
    document.pop("checksum")
    document["evidence"]["analyzed"] = {"key": {"validation": "warmup_boundary_v1"}}
    document["checksum"] = module._payload_digest(document)
    earlier = BacktestCheckpoint.from_dict(document)

    upgraded = _build(ResumableBuyer, values[:2500]).run_checkpointed(
        producer_fingerprint="p",
        generation_id="upgraded",
        checkpoint=earlier,
        expected_generation_id="earlier",
    )
    assert upgraded.mode == "fallback_full"
    assert upgraded.reason == "analyzed_evidence_retired"
    assert "analyzed" not in upgraded.checkpoint.to_dict()["evidence"]
    resumed = _build(ResumableBuyer, values).run_checkpointed(
        producer_fingerprint="p",
        generation_id="final",
        checkpoint=upgraded.checkpoint,
        expected_generation_id="upgraded",
    )
    full = _build(ResumableBuyer, values).run_checkpointed(
        producer_fingerprint="p", generation_id="final"
    )
    assert resumed.mode == "resume", resumed.reason
    assert resumed.checkpoint.to_dict() == full.checkpoint.to_dict()
    pd.testing.assert_frame_equal(resumed.equity, full.equity)


def test_resume_warmup_counts_calendar_bars_instead_of_elapsed_hours():
    from _engine_backtest import _kwargs

    from ohlryn.backtest.candle_adapter import filter_calendar_overlaps
    from ohlryn.backtest.engine import Backtester
    from ohlryn.calendar import get_calendar

    def build(size):
        frame = filter_calendar_overlaps(
            _frame([100.0] * size),
            get_calendar("nyse_rth"),
            timedelta(hours=1),
            open_time_column="date",
        )
        frame.index = pd.DatetimeIndex(frame["date"])
        arguments = _kwargs(
            ResumableBuyer,
            [100.0] * size,
            session="nyse_rth",
            pair_frames={"EXAMPLE/USDT": frame},
            market_type="stock",
        )
        return Backtester(**arguments), len(frame)

    first_engine, prefix_rows = build(8600)
    first = first_engine.run_checkpointed(producer_fingerprint="p", generation_id="prefix")
    engine, total_rows = build(9000)
    resumed = engine.run_checkpointed(
        producer_fingerprint="p",
        generation_id="final",
        checkpoint=first.checkpoint,
        expected_generation_id="prefix",
    )
    full_engine, _ = build(9000)
    full = full_engine.run_checkpointed(producer_fingerprint="p", generation_id="final")
    assert prefix_rows > 1000
    assert resumed.mode == "resume", resumed.reason
    assert (
        len(engine.data_provider.dataframes[("EXAMPLE/USDT", "1h")])
        == 1000 + total_rows - prefix_rows
    )
    assert resumed.checkpoint.to_dict() == full.checkpoint.to_dict()
    pd.testing.assert_frame_equal(resumed.equity, full.equity)


def test_serialized_resume_keeps_open_position_before_virtual_close_and_matches_full():
    prefix = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0], commission_rate=0.001)
    first = prefix.run_checkpointed(producer_fingerprint="engine-strategy-v1", generation_id="g1")
    checkpoint = BacktestCheckpoint.from_dict(json.loads(json.dumps(first.checkpoint.to_dict())))
    extended = _build(
        ResumableBuyer, [100.0, 101.0, 102.0, 103.0, 104.0, 105.0], commission_rate=0.001
    )
    resumed = extended.run_checkpointed(
        producer_fingerprint="engine-strategy-v1",
        generation_id="g2",
        checkpoint=checkpoint,
        expected_generation_id="g1",
    )
    full_engine = _build(
        ResumableBuyer, [100.0, 101.0, 102.0, 103.0, 104.0, 105.0], commission_rate=0.001
    )
    full = full_engine.run_checkpointed(
        producer_fingerprint="engine-strategy-v1", generation_id="g2"
    )
    assert resumed.mode == "resume"
    assert resumed.active_events == 2
    assert [t.to_dict() for t in resumed.trades] == [t.to_dict() for t in full.trades]
    pd.testing.assert_frame_equal(resumed.equity, full.equity)
    assert extended.executor._ledger.snapshot() == full_engine.executor._ledger.snapshot()
    assert resumed.checkpoint.to_dict()["state"] == full.checkpoint.to_dict()["state"]


def test_fx_strategy_equity_cache_rebuilds_on_checkpoint_resume():
    from ohlryn.backtest.spec import FixedFxRateSpec, FxConversionSpec, InstrumentSpec

    options = {
        "commission_rate": 0.01,
        "instruments": [InstrumentSpec("EXAMPLE/USDT", "EXAMPLE", "USD", "spot", 1)],
        "settlement_currency": "USDT",
        "fx_conversion": FxConversionSpec("fixed_rate", (FixedFxRateSpec("USD", "USDT", 1.1),)),
    }
    prefix = _build(ResumableBuyer, [100, 101, 102, 103], **options)
    first = prefix.run_checkpointed(producer_fingerprint="fx-v1", generation_id="g1")
    checkpoint = BacktestCheckpoint.from_dict(json.loads(json.dumps(first.checkpoint.to_dict())))
    resumed_engine = _build(ResumableBuyer, [100, 101, 102, 103, 104, 105], **options)
    resumed = resumed_engine.run_checkpointed(
        producer_fingerprint="fx-v1",
        generation_id="g2",
        checkpoint=checkpoint,
        expected_generation_id="g1",
    )
    full_engine = _build(ResumableBuyer, [100, 101, 102, 103, 104, 105], **options)
    full = full_engine.run_checkpointed(producer_fingerprint="fx-v1", generation_id="g2")

    assert resumed.mode == "resume"
    assert [trade.to_dict() for trade in resumed.trades] == [
        trade.to_dict() for trade in full.trades
    ]
    pd.testing.assert_frame_equal(resumed.equity, full.equity)
    assert resumed_engine.executor.get_equity("example") == full_engine.executor.get_equity(
        "example"
    )
    assert resumed.checkpoint.to_dict()["state"] == full.checkpoint.to_dict()["state"]


def test_invalid_checkpoint_falls_back_to_clean_full():
    first = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0]).run_checkpointed(
        producer_fingerprint="p1",
        generation_id="g1",
    )
    for field, value, reason in [
        ("producer_fingerprint", "other", "producer_mismatch"),
        ("generation_id", "other", "generation_mismatch"),
        ("checksum", "broken", "checkpoint_corrupt"),
    ]:
        payload = first.checkpoint.to_dict()
        payload[field] = value
        engine = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0, 104.0])
        result = engine.run_checkpointed(
            producer_fingerprint="p1",
            generation_id="g2",
            checkpoint=payload,
            expected_generation_id="g1",
        )
        assert result.mode == "fallback_full"
        assert result.reason == reason
        assert result.active_events == 4
        assert len(result.trades) == 1


def test_prior_candle_revision_falls_back_but_leading_shortfall_resumes():
    first = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0]).run_checkpointed(
        producer_fingerprint="p1",
        generation_id="g1",
    )
    result = _build(ResumableBuyer, [100.0, 101.0, 102.5, 103.0, 104.0]).run_checkpointed(
        producer_fingerprint="p1",
        generation_id="g2",
        checkpoint=first.checkpoint,
        expected_generation_id="g1",
    )
    assert result.mode == "fallback_full"
    assert "data_or_indicator_revision" in result.reason
    assert result.warmup[0]["shortfall_reason"] == "leading_shortfall"


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("failure_phase", ["raw", "restore"])
def test_revised_input_releases_failed_run_before_full_fallback(
    monkeypatch, asynchronous, failure_phase
):
    import asyncio
    import gc
    import sys
    import weakref

    from ohlryn.backtest.engine import Backtester
    from ohlryn.backtest.engine.checkpoint import CheckpointError, CheckpointSession

    class RevisedBuyer(ResumableBuyer):
        async def calculate_indicators(self, pair, dataframe):
            return dataframe.copy()

    first = _build(RevisedBuyer, [100, 101, 102, 103]).run_checkpointed(
        producer_fingerprint="p", generation_id="g1"
    )
    failed_run = []
    timeline_ids = []
    original = Backtester.run_async

    async def observed_run(self, **kwargs):
        session = kwargs["_checkpoint_session"]
        if failed_run:
            gc.collect()
            assert all(ref() is None for ref in failed_run), "failed resume is still retained"
            assert not any(id(value) in timeline_ids for value in gc.get_objects())
        try:
            return await original(self, **kwargs)
        finally:
            if session.saved:
                failed_run.extend(
                    weakref.ref(value)
                    for value in [
                        session,
                        *session.raw_frames.values(),
                        *self.data_provider.dataframes.values(),
                    ]
                )
                error = sys.exception()
                traceback = error.__traceback__
                while traceback:
                    if traceback.tb_frame.f_code.co_name == "run_async":
                        locals_ = traceback.tb_frame.f_locals
                        if "cache" in locals_:
                            failed_run.append(weakref.ref(locals_["cache"]))
                            timeline_ids.append(id(locals_["common_timestamps"]))
                        for name in ("dataframes", "_indicator_dfs", "market_dataframes"):
                            failed_run.extend(
                                weakref.ref(v) for v in locals_.get(name, {}).values()
                            )
                    traceback = traceback.tb_next

    monkeypatch.setattr(Backtester, "run_async", observed_run)
    values = [100, 101, 102, 103, 104]
    if failure_phase == "raw":
        # Found while scanning the old inputs, before anything is analyzed.
        values[2] = 102.5
        expected = "restore_failed:data_or_indicator_revision"
    else:
        # Found once indicators, the candle cache and the timeline exist.
        def unrestorable(self, state):
            raise CheckpointError("executor_state_fields")

        monkeypatch.setattr(CheckpointSession, "_restore_state", unrestorable)
        expected = "restore_failed:executor_state_fields"
    engine = _build(RevisedBuyer, values)
    kwargs = {
        "producer_fingerprint": "p",
        "generation_id": "g2",
        "checkpoint": first.checkpoint,
        "expected_generation_id": "g1",
    }
    result = (
        asyncio.run(engine.run_checkpointed_async(**kwargs))
        if asynchronous
        else engine.run_checkpointed(**kwargs)
    )
    assert failed_run
    assert result.mode == "fallback_full"
    assert result.reason == expected
    monkeypatch.undo()
    full = _build(RevisedBuyer, values).run_checkpointed(
        producer_fingerprint="p", generation_id="g2"
    )
    assert [t.to_dict() for t in result.trades] == [t.to_dict() for t in full.trades]
    pd.testing.assert_frame_equal(result.equity, full.equity)
    assert result.checkpoint.to_dict()["state"] == full.checkpoint.to_dict()["state"]


def test_repeated_resume_and_unchanged_target_do_not_repeat_terminal_costs():
    values = [100.0, 101.0, 102.0, 103.0, 104.0, 105.0, 106.0]
    first = _build(ResumableBuyer, values[:4], slippage_rate=0.002).run_checkpointed(
        producer_fingerprint="p",
        generation_id="a",
    )
    same = _build(ResumableBuyer, values[:4], slippage_rate=0.002).run_checkpointed(
        producer_fingerprint="p",
        generation_id="b",
        checkpoint=first.checkpoint,
        expected_generation_id="a",
    )
    assert same.mode == "resume"
    assert same.active_events == 0
    assert same.checkpoint.to_dict()["state"] == first.checkpoint.to_dict()["state"]
    pd.testing.assert_frame_equal(first.equity, same.equity)
    for end in (5, 7):
        next_result = _build(ResumableBuyer, values[:end], slippage_rate=0.002).run_checkpointed(
            producer_fingerprint="p",
            generation_id=str(end),
            checkpoint=same.checkpoint,
            expected_generation_id=same.checkpoint.to_dict()["generation_id"],
        )
        full_trades, full_equity = _build(ResumableBuyer, values[:end], slippage_rate=0.002).run()
        assert next_result.mode == "resume"
        assert [t.to_dict() for t in next_result.trades] == [t.to_dict() for t in full_trades]
        pd.testing.assert_frame_equal(next_result.equity, full_equity)
        same = next_result


class StatefulBuyer(ResumableBuyer):
    threshold = 1
    parameter_contracts = {
        "threshold": {"kind": "number", "schedulable": True, "effect": "recompute-indicators"},
    }
    param_schedule = [
        {
            "start": "2026-01-01T03:00:00Z",
            "end": "2026-01-01T05:00:00Z",
            "params": {"threshold": 2},
        },
        {
            "start": "2026-01-01T07:00:00Z",
            "end": "2026-01-01T09:00:00Z",
            "params": {"threshold": 3},
        },
    ]

    # What it learns while running goes to the repository, which the checkpoint
    # carries; its own attributes stay as bot_start() left them.
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.starts = 0

    async def bot_start(self):
        self.starts += 1
        await self.repository.set_kv("starts", self.starts)

    async def calculate_indicators(self, pair, dataframe):
        result = dataframe.copy()
        result["ema"] = result["close"].ewm(span=3, adjust=False).mean() * self.threshold
        return result

    async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
        calls = await self.repository.get_kv(f"{self.strategy_id}.active_calls") or []
        calls = [*calls, [current_time.isoformat(), self.threshold, str(context)]]
        await self.repository.set_kv(f"{self.strategy_id}.active_calls", calls)
        return None

    async def after_close_position(self, current_time, pair, trade):
        closes = await self.repository.get_kv(f"{self.strategy_id}.closes") or 0
        await self.repository.set_kv(f"{self.strategy_id}.closes", closes + 1)


def _rich_engine(end, *, strategy_cost_models=None):
    from datetime import timedelta

    from _engine_backtest import _EPOCH, Backtester, StrategyRun, _frame, _FrameDataSource

    from ohlryn.backtest.engine import MarketType

    class FundedSource(_FrameDataSource):
        def load_funding_rate(self, pair):
            return pd.DataFrame(
                {
                    "date": pd.to_datetime(
                        [_EPOCH + timedelta(hours=h) for h in (3, 4, 8, 10)], utc=True
                    ),
                    "funding_rate": [0.001, -0.0003, 0.002, 0.0004],
                }
            )

        def get_funding_rate(self, pair, prev_time, current_time):
            frame = self.load_funding_rate(pair)
            return float(
                frame.loc[
                    (frame.date > prev_time) & (frame.date <= current_time), "funding_rate"
                ].sum()
            )

    prices = [100.0, 102.0, 99.0, 105.0, 95.0, 107.0, 91.0, 110.0, 94.0, 108.0, 97.0, 112.0, 109.0]
    pairs = ["AAA/USDT:USDT", "BBB/USDT:USDT"]
    frames = {
        pairs[0]: _frame(prices[:end]),
        pairs[1]: _frame([80.0, 82.0, 77.0, 85.0][: ((end - 1) // 4 + 1)], step_hours=4),
    }
    source = FundedSource(
        frames[pairs[0]],
        pair_frames=frames,
        start_date=_EPOCH,
        end_date=_EPOCH + timedelta(hours=end),
        data_dir="/nonexistent",
        market_type=MarketType.CRYPTO,
        exchange="fixture",
        pair_session_map=dict.fromkeys(pairs, "always_open"),
    )
    return Backtester(
        _EPOCH,
        _EPOCH + timedelta(hours=end),
        [
            StrategyRun("1h", [pairs[0]], StatefulBuyer, strategy_id="hourly"),
            StrategyRun("4h", [pairs[1]], StatefulBuyer, strategy_id="coarse"),
        ],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange="fixture",
        initial_capital=1000.0,
        commission_rate=0.001,
        slippage_rate=0.002,
        margin_mode="cross",
        maintenance_margin_rate=0.01,
        apply_funding_fee=True,
        pair_session_map=dict.fromkeys(pairs, "always_open"),
        data_provider=source,
        strategy_cost_models=strategy_cost_models,
    )


def _golden(engine, result):
    from dataclasses import asdict

    from ohlryn.backtest.engine.checkpoint import _encode

    return {
        "trades": [t.to_dict() for t in result.trades],
        "equity": json.loads(
            result.equity.to_json(orient="split", date_format="iso", double_precision=15)
        ),
        "ledger": _encode(asdict(engine.executor._ledger.snapshot())),
        "mdd": float(((result.equity.equity / result.equity.equity.cummax()) - 1).min()),
        "strategies": [
            {
                "starts": s.starts,
                "closes": engine.repository._kv_store.get(f"{s.strategy_id}.closes", 0),
                "active_calls": engine.repository._kv_store.get(f"{s.strategy_id}.active_calls"),
            }
            for s in engine.strategies
        ],
        "continuation_digest": __import__("hashlib")
        .sha256(json.dumps(result.checkpoint.to_dict()["state"], sort_keys=True).encode())
        .hexdigest(),
    }


def test_golden_mixed_timeframes_funding_costs_schedule_and_strategy_state():
    from pathlib import Path

    full_engine = _rich_engine(13)
    full = full_engine.run_checkpointed(producer_fingerprint="rich-v1", generation_id="golden")
    expected = json.loads(
        (Path(__file__).parent / "fixtures/backtest-checkpoint-golden.json").read_text()
    )
    assert _golden(full_engine, full) == expected
    first = _rich_engine(5).run_checkpointed(producer_fingerprint="rich-v1", generation_id="prefix")
    assert "hourly.closes" not in first.checkpoint.to_dict()["state"]["repository"]
    next_engine = _rich_engine(13)
    resumed = next_engine.run_checkpointed(
        producer_fingerprint="rich-v1",
        generation_id="golden",
        checkpoint=BacktestCheckpoint.from_dict(first.checkpoint.to_dict()),
        expected_generation_id="prefix",
    )
    assert resumed.mode == "resume"
    assert resumed.active_events == 8
    assert _golden(next_engine, resumed) == expected
    pd.testing.assert_frame_equal(resumed.equity, full.equity)
    assert all(s.starts == 1 for s in next_engine.strategies)


def test_the_cursor_names_only_the_series_with_a_candle_at_it():
    # Hour 5 is a 1h open but not a 4h one.
    first = _rich_engine(6).run_checkpointed(producer_fingerprint="rich-v1", generation_id="p")
    cursor = first.checkpoint.processed_event_cursor
    assert cursor.timestamp == "2026-01-01T05:00:00+00:00"
    assert cursor.participants == (("AAA/USDT:USDT", "hourly", "1h"),)


def test_resume_rebuilds_open_position_cost_models_from_strategy_configuration():
    from ohlryn.backtest.spec import CostComponentSpec, CostModelSpec, FundingCostSpec

    expensive = CostModelSpec(
        commission=CostComponentSpec(True, "proportional", 0.02),
        slippage=CostComponentSpec(True, "proportional", 0.03),
        funding=FundingCostSpec(True),
    )
    models = {"hourly": expensive}
    first = _rich_engine(5, strategy_cost_models=models).run_checkpointed(
        producer_fingerprint="strategy-costs-v1",
        generation_id="prefix",
    )
    resumed_engine = _rich_engine(13, strategy_cost_models=models)
    resumed = resumed_engine.run_checkpointed(
        producer_fingerprint="strategy-costs-v1",
        generation_id="complete",
        checkpoint=first.checkpoint,
        expected_generation_id="prefix",
    )
    full_engine = _rich_engine(13, strategy_cost_models=models)
    full = full_engine.run_checkpointed(
        producer_fingerprint="strategy-costs-v1",
        generation_id="complete",
    )

    assert resumed.mode == "resume"
    assert [trade.to_dict() for trade in resumed.trades] == [
        trade.to_dict() for trade in full.trades
    ]
    assert resumed_engine.executor._ledger.snapshot() == full_engine.executor._ledger.snapshot()
    assert resumed.checkpoint.to_dict()["state"] == full.checkpoint.to_dict()["state"]


def test_restore_failure_discards_partial_mutation_before_full_fallback():
    from ohlryn.backtest.engine.checkpoint import _digest

    first = _build(StatefulBuyer, [100.0, 101.0, 102.0, 103.0]).run_checkpointed(
        producer_fingerprint="p",
        generation_id="a",
    )
    # Executor and ledger are restored before the trades, which then fail.
    payload = first.checkpoint.to_dict()
    payload["state"]["trades"] = {"type": "not.an.engine.type", "fields": {}}
    payload["checksum"] = _digest({k: v for k, v in payload.items() if k != "checksum"})
    engine = _build(StatefulBuyer, [100.0, 101.0, 102.0, 103.0, 104.0])
    result = engine.run_checkpointed(
        producer_fingerprint="p",
        generation_id="b",
        checkpoint=payload,
        expected_generation_id="a",
    )
    baseline, equity = _build(StatefulBuyer, [100.0, 101.0, 102.0, 103.0, 104.0]).run()
    assert result.mode == "fallback_full"
    assert "engine_state_type" in result.reason
    assert engine.strategies[0].starts == 1
    assert [t.to_dict() for t in result.trades] == [t.to_dict() for t in baseline]
    pd.testing.assert_frame_equal(result.equity, equity)


def test_internal_gap_runs_full_without_a_checkpoint_and_leaves_the_input_alone():
    first = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0]).run_checkpointed(
        producer_fingerprint="p",
        generation_id="a",
    )
    before = first.checkpoint.to_dict()

    def gapped():
        engine = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0, 104.0])
        engine.data_provider._frame = engine.data_provider._frame.drop(
            engine.data_provider._frame.index[2]
        )
        return engine

    result = gapped().run_checkpointed(
        producer_fingerprint="p",
        generation_id="b",
        checkpoint=first.checkpoint,
        expected_generation_id="a",
    )
    # The hole is in the prefix the checkpoint pinned, so its digest names it.
    assert result.mode == "fallback_full"
    assert "data_or_indicator_revision" in result.reason
    assert result.checkpoint is None
    trades, equity = gapped().run()
    assert [t.to_dict() for t in result.trades] == [t.to_dict() for t in trades]
    pd.testing.assert_frame_equal(result.equity, equity)
    assert first.checkpoint.to_dict() == before


def test_a_resume_checks_only_the_candles_after_the_prefix_for_holes(monkeypatch):
    from ohlryn.backtest.engine.checkpoint import CheckpointSession

    values = [100.0] * 2600
    first = _build(ResumableBuyer, values[:2400]).run_checkpointed(
        producer_fingerprint="p", generation_id="a"
    )
    checked = []
    original = CheckpointSession._validate_frame

    def validate(self, frame, *args):
        if self.saved:
            checked.append(len(frame))
        return original(self, frame, *args)

    monkeypatch.setattr(CheckpointSession, "_validate_frame", validate)
    resumed = _build(ResumableBuyer, values[:2500]).run_checkpointed(
        producer_fingerprint="p",
        generation_id="b",
        checkpoint=first.checkpoint,
        expected_generation_id="a",
    )
    assert resumed.mode == "resume", resumed.reason
    # Not the 2500-candle series: only the warmup window the run reads, which
    # opens before the last pinned candle and runs through the 100 after it.
    assert checked == [1100]

    # A hole among the new candles, and one where they join the prefix.
    for hole in (2450, 2400):
        engine = _build(ResumableBuyer, values[:2500])
        frame = engine.data_provider._frame
        engine.data_provider._frame = frame.drop(frame.index[hole])
        result = engine.run_checkpointed(
            producer_fingerprint="p",
            generation_id="b",
            checkpoint=first.checkpoint,
            expected_generation_id="a",
        )
        assert result.mode == "fallback_full", hole
        assert "internal_candle_gap" in result.reason, hole


def test_a_first_run_over_an_exchange_gap_publishes_without_a_checkpoint():
    # 거래소가 봉을 안 낸 구간은 체크포인트로 이어 붙일 수 없을 뿐, 백테스트는 된다.
    def gapped():
        engine = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0, 104.0])
        engine.data_provider._frame = engine.data_provider._frame.drop(
            engine.data_provider._frame.index[2]
        )
        return engine

    result = gapped().run_checkpointed(producer_fingerprint="p", generation_id="a")
    assert result.mode == "full"
    assert result.checkpoint is None
    assert result.reason.startswith("checkpoint_declined:internal_candle_gap")
    assert result.warmup == ()
    trades, equity = gapped().run()
    assert trades, "the fixture must trade for the comparison to mean anything"
    assert [t.to_dict() for t in result.trades] == [t.to_dict() for t in trades]
    pd.testing.assert_frame_equal(result.equity, equity)


_HOUR = pd.Timedelta(hours=1)


class _SeriesSource(_FrameDataSource):
    """Serves each (pair, timeframe) its own frame, holes and all."""

    def __init__(self, series, **kwargs):
        super().__init__(next(iter(series.values())), **kwargs)
        self._series = series

    def load_ohlcv_data(self, pair, timeframe):
        key = (pair, timeframe)
        if key not in self.dataframes:
            frame = self._series[key]
            self.dataframes[key] = frame[frame.index >= self.start_date].copy()
        return HistoricalDataSource.load_ohlcv_data(self, pair, timeframe)


class GapCrossingTrader(ResumableBuyer):
    """Trades on a rolling mean of the 4h primary and the last closed 1h candle.

    Both read across the holes, so a resume that treated a hole differently
    from the full run would change a signal.
    """

    async def calculate_indicators(self, pair, dataframe):
        rows = dataframe.copy()
        rows["mean"] = rows["close"].rolling(3, min_periods=1).mean()
        fast = self.dp.load_ohlcv_data(pair, "1h")
        fast = pd.DataFrame(
            {"known": (fast["date"] + _HOUR).to_numpy(), "fast": fast["close"].to_numpy()}
        )
        closed = pd.DataFrame({"closed": (rows["date"] + 4 * _HOUR).to_numpy()})
        merged = pd.merge_asof(closed, fast, left_on="closed", right_on="known")
        rows["fast"] = merged["fast"].to_numpy()
        return rows

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = (rows["fast"] < rows["mean"]).astype(int)
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = (rows["fast"] > rows["mean"]).astype(int)
        return rows


_GAP_PAIRS = ("AAA/USDT", "BBB/USDT")


def _at(hour):
    return pd.Timestamp(_EPOCH) + hour * _HOUR


# Open hours the venue never published: in the warmup, across both timeframes
# of one pair, just before the first run's cursor (hour 60) and after it.
_HOLES = {
    ("AAA/USDT", "4h"): (8, 40, 72),
    ("AAA/USDT", "1h"): (10, 40, 41, 42, 43),
    ("BBB/USDT", "4h"): (56,),
    ("BBB/USDT", "1h"): (57, 58, 70),
}
_ATTESTED = {
    ("AAA/USDT", "4h"): [(_at(8), _at(8)), (_at(40), _at(40)), (_at(72), _at(72))],
    ("AAA/USDT", "1h"): [(_at(10), _at(10)), (_at(40), _at(43))],
    ("BBB/USDT", "4h"): [(_at(56), _at(56))],
    ("BBB/USDT", "1h"): [(_at(57), _at(58)), (_at(70), _at(70))],
}


def _gapped(bars, holes=_HOLES):
    """Two pairs on 4h, ``bars`` of them, reading a 1h informative.

    The informative is the smaller timeframe: a larger one ends before the
    cursor of every run and reads as a cohort revision once it grows, holes
    or not.
    """

    import math

    from ohlryn.backtest.engine import Backtester, StrategyRun
    from ohlryn.backtest.engine.market import MarketType

    frames = {}
    for shift, pair in enumerate(_GAP_PAIRS):
        closes = [100 + 5 * math.sin(0.7 * hour + shift) + 0.1 * hour for hour in range(4 * bars)]
        for timeframe, frame in (
            ("4h", _frame(closes[::4], step_hours=4)),
            ("1h", _frame(closes)),
        ):
            missing = [_at(hour) for hour in holes.get((pair, timeframe), ())]
            frames[(pair, timeframe)] = frame[~frame["date"].isin(missing)]
    start = _EPOCH + timedelta(hours=24)
    end = _EPOCH + timedelta(hours=4 * bars)
    session_map = dict.fromkeys(_GAP_PAIRS, "always_open")
    provider = _SeriesSource(
        frames,
        start_date=start,
        end_date=end,
        data_dir="/nonexistent",
        market_type=MarketType.CRYPTO,
        exchange=_VENUE,
        pair_session_map=session_map,
    )
    return Backtester(
        start_date=start,
        end_date=end,
        strategy_runs=[
            StrategyRun(
                timeframe="4h",
                pairs=list(_GAP_PAIRS),
                strategy_cls=GapCrossingTrader,
                strategy_id="example",
                informative_timeframes=("1h",),
            )
        ],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange=_VENUE,
        initial_capital=1_000.0,
        commission_rate=0.001,
        slippage_rate=0.0,
        margin_mode="cross",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map=session_map,
        data_provider=provider,
    )


def test_long_multi_timeframe_resume_respects_each_window_and_global_cursor():
    prefix = _gapped(1300).run_checkpointed(
        producer_fingerprint="p", generation_id="prefix", source_gaps=_ATTESTED
    )
    engine = _gapped(1310)
    resumed = engine.run_checkpointed(
        producer_fingerprint="p",
        generation_id="final",
        checkpoint=prefix.checkpoint,
        expected_generation_id="prefix",
        source_gaps=_ATTESTED,
    )
    full = _gapped(1310).run_checkpointed(
        producer_fingerprint="p", generation_id="final", source_gaps=_ATTESTED
    )
    assert resumed.mode == "resume", resumed.reason
    assert resumed.active_events == 10
    for (_pair, timeframe), frame in engine.data_provider.dataframes.items():
        assert len(frame) <= 1000 + (10 if timeframe == "4h" else 43)
    assert resumed.checkpoint.to_dict() == full.checkpoint.to_dict()
    pd.testing.assert_frame_equal(resumed.equity, full.equity)


class SlowTrendBuyer(ResumableBuyer):
    """Trades the 1h primary against the last closed candle of a 4h informative.

    The informative is the larger timeframe, as the operating Donchian
    strategies' 1h and 4h are over their 15m: a 4h candle is only read once it
    has closed, at the 1h row that closes with it.
    """

    async def calculate_indicators(self, pair, dataframe):
        rows = dataframe.copy()
        slow = self.dp.load_ohlcv_data(pair, "4h")
        slow = pd.DataFrame(
            {"known": (slow["date"] + 4 * _HOUR).to_numpy(), "slow": slow["close"].to_numpy()}
        )
        closed = pd.DataFrame({"closed": (rows["date"] + _HOUR).to_numpy()})
        merged = pd.merge_asof(closed, slow, left_on="closed", right_on="known")
        rows["slow"] = merged["slow"].to_numpy()
        return rows

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = (rows["close"] < rows["slow"]).astype(int)
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = (rows["close"] > rows["slow"]).astype(int)
        return rows


def _closed_by(hours, revise=None, *, column="close", slow_hours=None):
    """What a venue has published ``hours`` after the epoch: only closed candles.

    The 1h series has every candle that closed by then; the 4h series stops at
    the last 4h candle that closed, so a later read has a 4h candle an earlier
    one did not, opened before the earlier read's cursor. ``slow_hours`` reads
    the 4h series at another moment than the 1h one, as two downloads do.
    ``revise`` changes ``column`` of the 4h candle opening at that hour.
    """

    import math

    from ohlryn.backtest.engine import Backtester, StrategyRun
    from ohlryn.backtest.engine.market import MarketType

    pair = "AAA/USDT"
    slow_hours = hours if slow_hours is None else slow_hours
    closes = [
        100 + 5 * math.sin(0.3 * hour) + 0.01 * hour for hour in range(max(hours, slow_hours))
    ]
    slow = [closes[4 * bar + 3] for bar in range(slow_hours // 4)]
    if revise is not None and column == "close":
        slow[revise // 4] += 1.0
    slow_frame = _frame(slow, step_hours=4)
    if revise is not None and column != "close":
        slow_frame.loc[slow_frame["date"] == _at(revise), column] += 1.0
    frames = {(pair, "1h"): _frame(closes[:hours]), (pair, "4h"): slow_frame}
    start = _EPOCH + timedelta(hours=24)
    end = _EPOCH + timedelta(hours=hours)
    session_map = {pair: "always_open"}
    provider = _SeriesSource(
        frames,
        start_date=start,
        end_date=end,
        data_dir="/nonexistent",
        market_type=MarketType.CRYPTO,
        exchange=_VENUE,
        pair_session_map=session_map,
    )
    return Backtester(
        start_date=start,
        end_date=end,
        strategy_runs=[
            StrategyRun(
                timeframe="1h",
                pairs=[pair],
                strategy_cls=SlowTrendBuyer,
                strategy_id="example",
                informative_timeframes=("4h",),
            )
        ],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange=_VENUE,
        initial_capital=1_000.0,
        commission_rate=0.001,
        slippage_rate=0.0,
        margin_mode="cross",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map=session_map,
        data_provider=provider,
    )


def test_a_larger_informative_candle_closing_after_the_cursor_still_resumes():
    """2026-10-14 demo-bot-west: every reference run after a 1h or 4h close ran full.

    The cursor's 1h candle opened at 4401; the 4h candle opened at 4400 had not
    closed when the prefix was read, and has by the next read. No candle the
    prefix used changed, so the next read resumes.
    """

    prefix = _closed_by(4402).run_checkpointed(producer_fingerprint="p", generation_id="prefix")
    # The 4h series was read a little later than the 1h one: it holds the
    # candle opened at 4408, which has not closed by the final cursor's close.
    engine = _closed_by(4410, slow_hours=4412)
    resumed = engine.run_checkpointed(
        producer_fingerprint="p",
        generation_id="final",
        checkpoint=prefix.checkpoint,
        expected_generation_id="prefix",
    )
    full = _closed_by(4410, slow_hours=4412).run_checkpointed(
        producer_fingerprint="p", generation_id="final"
    )

    assert resumed.mode == "resume", resumed.reason
    assert resumed.active_events == 8
    # The warmup the prefix had read -- 1000 4h candles through the one opened
    # at 4396 -- and the three that came since, not 1000 through 4400. It only
    # tells the two apart while the covered history (1100) outruns the target.
    assert len(engine.data_provider.dataframes[("AAA/USDT", "4h")]) == 1003
    (slow,) = [entry for entry in resumed.warmup if entry["timeframe"] == "4h"]
    assert slow["last"] == _at(4396).isoformat()
    assert full.trades, "the fixture must trade for the comparison to mean anything"
    assert [t.to_dict() for t in resumed.trades] == [t.to_dict() for t in full.trades]
    pd.testing.assert_frame_equal(resumed.equity, full.equity)
    assert resumed.checkpoint.to_dict() == full.checkpoint.to_dict()


def test_a_cursor_one_candle_before_a_4h_close_does_not_cover_that_4h_candle():
    """The cursor's 1h candle closes at 4403; the 4h candle opened at 4400 closes at 4404.

    Covered one primary candle later, the prefix would cover a 4h candle it
    could not have read and that its own read did not have.
    """

    prefix = _closed_by(4403).run_checkpointed(producer_fingerprint="p", generation_id="prefix")
    resumed = _closed_by(4410).run_checkpointed(
        producer_fingerprint="p",
        generation_id="final",
        checkpoint=prefix.checkpoint,
        expected_generation_id="prefix",
    )
    full = _closed_by(4410).run_checkpointed(producer_fingerprint="p", generation_id="final")

    assert resumed.mode == "resume", resumed.reason
    pd.testing.assert_frame_equal(resumed.equity, full.equity)
    assert resumed.checkpoint.to_dict() == full.checkpoint.to_dict()


def test_a_4h_candle_closing_with_the_cursor_is_covered():
    """The cursor's 1h candle and the 4h candle opened at 4400 both close at 4404.

    Its volume, which the strategy never reads, changes: only the candle digest
    can tell, and it must, because the prefix had that candle.
    """

    prefix = _closed_by(4404).run_checkpointed(producer_fingerprint="p", generation_id="prefix")
    revised = _closed_by(4410, revise=4400, column="volume").run_checkpointed(
        producer_fingerprint="p",
        generation_id="final",
        checkpoint=prefix.checkpoint,
        expected_generation_id="prefix",
    )

    assert revised.mode == "fallback_full"
    assert "data_or_indicator_revision" in revised.reason


def test_a_revised_larger_informative_candle_the_prefix_read_still_forces_full():
    """The 4h candle opened at 4392 closed at 4396 and was read before the cursor.

    Not by the cursor's own row, which reads the next one, so only the candle
    digest can tell it changed.
    """

    prefix = _closed_by(4402).run_checkpointed(producer_fingerprint="p", generation_id="prefix")
    revised = _closed_by(4410, revise=4392).run_checkpointed(
        producer_fingerprint="p",
        generation_id="final",
        checkpoint=prefix.checkpoint,
        expected_generation_id="prefix",
    )

    assert revised.mode == "fallback_full"
    assert "data_or_indicator_revision" in revised.reason


def test_attested_venue_holes_checkpoint_and_resume_like_the_full_run():
    first = _gapped(16).run_checkpointed(
        producer_fingerprint="p", generation_id="a", source_gaps=_ATTESTED
    )
    assert first.mode == "full"
    assert first.reason == "fresh"
    assert first.checkpoint is not None
    assert first.checkpoint.processed_event_cursor.timestamp == _at(60).isoformat()
    # BBB skipped the candle just before the cursor and is back for it.
    assert first.checkpoint.processed_event_cursor.participants == (
        ("AAA/USDT", "example", "4h"),
        ("BBB/USDT", "example", "4h"),
    )

    resumed_engine = _gapped(22)
    resumed = resumed_engine.run_checkpointed(
        producer_fingerprint="p",
        generation_id="b",
        checkpoint=BacktestCheckpoint.from_dict(json.loads(json.dumps(first.checkpoint.to_dict()))),
        expected_generation_id="a",
        source_gaps=_ATTESTED,
    )
    full_engine = _gapped(22)
    full = full_engine.run_checkpointed(
        producer_fingerprint="p", generation_id="b", source_gaps=_ATTESTED
    )
    trades, equity = _gapped(22).run()

    assert resumed.mode == "resume", resumed.reason
    assert resumed.active_events == 6
    # Trades open on both sides of the holes and of the cursor, in both pairs.
    opened = [pd.Timestamp(trade.entry_date) for trade in trades]
    assert min(opened) < _at(40) and max(opened) > _at(60)
    assert {trade.pair for trade in trades} == set(_GAP_PAIRS)
    assert [t.to_dict() for t in resumed.trades] == [t.to_dict() for t in trades]
    assert [t.to_dict() for t in full.trades] == [t.to_dict() for t in trades]
    pd.testing.assert_frame_equal(resumed.equity, equity)
    pd.testing.assert_frame_equal(full.equity, equity)
    assert resumed_engine.executor._ledger.snapshot() == full_engine.executor._ledger.snapshot()
    assert resumed.checkpoint.to_dict()["state"] == full.checkpoint.to_dict()["state"]
    assert resumed.checkpoint.to_dict()["evidence"] == full.checkpoint.to_dict()["evidence"]


def test_a_hole_nobody_attested_still_declines_the_checkpoint():
    # AAA's span stops short of the last hour it is missing.
    partial = {**_ATTESTED, ("AAA/USDT", "1h"): [(_at(10), _at(10)), (_at(40), _at(42))]}
    # Attesting one timeframe's holes says nothing about another's, even when
    # the spans would cover them.
    misfiled = {k: v for k, v in _ATTESTED.items() if k != ("AAA/USDT", "1h")}
    misfiled["AAA/USDT", "4h"] = [*_ATTESTED["AAA/USDT", "4h"], *_ATTESTED["AAA/USDT", "1h"]]
    for gaps, key in [
        (None, '["AAA/USDT","example","4h"]'),
        ({k: v for k, v in _ATTESTED.items() if k != ("BBB/USDT", "4h")}, "BBB"),
        (partial, '["AAA/USDT","example","1h"]'),
        (misfiled, '["AAA/USDT","example","1h"]'),
    ]:
        result = _gapped(16).run_checkpointed(
            producer_fingerprint="p", generation_id="a", source_gaps=gaps
        )
        assert result.mode == "full"
        assert result.checkpoint is None
        assert result.reason.startswith("checkpoint_declined:internal_candle_gap"), result.reason
        assert key in result.reason


def test_a_resume_falls_back_when_an_attested_hole_changes():
    first = _gapped(16).run_checkpointed(
        producer_fingerprint="p", generation_id="a", source_gaps=_ATTESTED
    )
    trades, equity = _gapped(22).run()

    filled = {**_HOLES, ("AAA/USDT", "1h"): (40, 41, 42, 43)}
    unattested = {k: v for k, v in _ATTESTED.items() if k != ("AAA/USDT", "1h")}
    for engine, gaps, reason in [
        # The venue later published the warmup candle.
        (_gapped(22, holes=filled), _ATTESTED, "data_or_indicator_revision"),
        # The hole is still there but no longer attested.
        (_gapped(22), unattested, "internal_candle_gap"),
    ]:
        result = engine.run_checkpointed(
            producer_fingerprint="p",
            generation_id="b",
            checkpoint=first.checkpoint,
            expected_generation_id="a",
            source_gaps=gaps,
        )
        assert result.mode == "fallback_full"
        assert reason in result.reason
    # The fallback over the same holes is the full run, and leaves nothing to resume.
    assert [t.to_dict() for t in result.trades] == [t.to_dict() for t in trades]
    pd.testing.assert_frame_equal(result.equity, equity)
    assert result.checkpoint is None


def test_a_strategy_changing_its_own_attributes_runs_full_without_checkpoint():
    class Counting(_BuyingStrategy):
        history: list = []  # appended to through self: the class's list is state too

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.entries = 0

        async def custom_stake_amount(self, current_time, pair, current_rate, side):
            self.entries += 1
            self.history.append(current_time.isoformat())
            return self.stake

    result = _build(Counting, [100.0, 101.0, 102.0]).run_checkpointed(
        producer_fingerprint="p",
        generation_id="a",
    )
    trades, equity = _build(Counting, [100.0, 101.0, 102.0]).run()
    assert result.mode == "full"
    assert result.checkpoint is None
    assert result.reason == "strategy_state_mutated:example.entries,example.history"
    assert [t.to_dict() for t in result.trades] == [t.to_dict() for t in trades]
    pd.testing.assert_frame_equal(result.equity, equity)


def test_a_strategy_with_an_attribute_that_has_no_data_form_runs_full():
    from dataclasses import dataclass, field

    @dataclass
    class Unfinished:
        value: int = field(init=False)  # reading it raises

    class Connected(_BuyingStrategy):
        async def bot_start(self):
            self.client = object()
            self.pending = Unfinished()

    result = _build(Connected, [100.0, 101.0, 102.0]).run_checkpointed(
        producer_fingerprint="p",
        generation_id="a",
    )
    assert result.mode == "full"
    assert result.checkpoint is None
    assert result.reason == (
        "checkpoint_declined:strategy_state_undigestible:example.client,example.pending"
    )
    assert result.trades


def test_settings_bot_start_derives_from_parameters_hold_on_resume():
    class Derived(_BuyingStrategy):
        windows = "2,3"

        async def bot_start(self):
            self._windows = [int(part) for part in self.windows.split(",")]
            self.can_short = False

        async def calculate_indicators(self, pair, dataframe):
            rows = dataframe.copy()
            for window in self._windows:
                rows[f"mean_{window}"] = rows["close"].rolling(window, min_periods=1).mean()
            return rows

        async def custom_stake_amount(self, current_time, pair, current_rate, side):
            return 10.0 * sum(self._windows)

    from dataclasses import replace

    from _engine_backtest import _kwargs

    from ohlryn.backtest.engine.loop import Backtester

    values = [100.0, 101.0, 102.0, 103.0, 104.0, 105.0]

    def build(end):
        args = _kwargs(Derived, values[:end])
        args["strategy_runs"] = [
            replace(run, strategy_params={"windows": "3,5"}) for run in args["strategy_runs"]
        ]
        return Backtester(**args)

    first = build(3).run_checkpointed(producer_fingerprint="p", generation_id="a")
    assert first.checkpoint is not None
    resumed_engine = build(6)
    resumed = resumed_engine.run_checkpointed(
        producer_fingerprint="p",
        generation_id="b",
        checkpoint=first.checkpoint,
        expected_generation_id="a",
    )
    full = build(6).run_checkpointed(producer_fingerprint="p", generation_id="b")
    assert resumed.mode == "resume"
    assert resumed_engine.strategies[0]._windows == [3, 5]
    assert [t.stake_amount for t in resumed.trades] == [80.0]
    assert [t.to_dict() for t in resumed.trades] == [t.to_dict() for t in full.trades]
    pd.testing.assert_frame_equal(resumed.equity, full.equity)
    assert resumed.checkpoint.to_dict()["state"] == full.checkpoint.to_dict()["state"]


def test_a_resume_whose_bot_start_leaves_other_state_falls_back_to_full():
    starts = []

    class Restarted(_BuyingStrategy):
        async def bot_start(self):
            starts.append(None)
            self.started_as = len(starts)

    first = _build(Restarted, [100.0, 101.0, 102.0]).run_checkpointed(
        producer_fingerprint="p",
        generation_id="a",
    )
    assert first.checkpoint is not None
    result = _build(Restarted, [100.0, 101.0, 102.0, 103.0]).run_checkpointed(
        producer_fingerprint="p",
        generation_id="b",
        checkpoint=first.checkpoint,
        expected_generation_id="a",
    )
    assert result.mode == "fallback_full"
    assert result.reason == "strategy_start_revision:example.started_as"


def test_warmup_execution_services_are_blocked_and_cause_full_fallback():
    class SideEffectStrategy(ResumableBuyer):
        async def calculate_indicators(self, pair, dataframe):
            await self.repository.set_kv("analysis", "must not mutate restored state")
            return dataframe

    first = _build(SideEffectStrategy, [100.0, 101.0, 102.0]).run_checkpointed(
        producer_fingerprint="p",
        generation_id="a",
    )
    result = _build(SideEffectStrategy, [100.0, 101.0, 102.0, 103.0]).run_checkpointed(
        producer_fingerprint="p",
        generation_id="b",
        checkpoint=first.checkpoint,
        expected_generation_id="a",
    )
    assert result.mode == "fallback_full"
    assert "warmup_side_effect" in result.reason


def test_disappearing_active_series_cannot_return_successful_empty_resume():
    from datetime import timedelta

    import pytest

    from ohlryn.backtest.engine import CheckpointDataError

    first = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0]).run_checkpointed(
        producer_fingerprint="p",
        generation_id="a",
    )
    engine = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0])
    engine.data_provider._frame.index -= timedelta(days=1)
    engine.data_provider._frame["date"] -= timedelta(days=1)
    with pytest.raises(CheckpointDataError, match="no_active_candles"):
        engine.run_checkpointed(
            producer_fingerprint="p",
            generation_id="b",
            checkpoint=first.checkpoint,
            expected_generation_id="a",
        )


def test_pending_grid_levels_and_partial_adjustment_survive_checkpoint():
    from _engine_backtest import _AdjustingStrategy, _SyntheticGridStrategy

    from ohlryn.models.trade import GridEntry, PositionSide

    class Grid(_SyntheticGridStrategy):
        async def grid_entries(self, current_time, pair):
            return [
                GridEntry(1, 95.0, PositionSide.LONG, 100.0),
                GridEntry(2, 90.0, PositionSide.LONG, 80.0),
            ]

    class Partial(_AdjustingStrategy):
        async def adjust_trade_position(self, current_time, trade, **kwargs):
            if trade.nr_of_successful_entries < 2:
                return 60.0
            if trade.nr_of_successful_exits < 1:
                return -30.0
            return None

    class Protective(ResumableBuyer):
        async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
            return 92.0

        async def custom_take_profit(self, current_time, trade, current_rate, side, context):
            return 108.0

    for strategy in (Grid, Partial, Protective):
        values = [100.0, 100.0, 95.0, 96.0, 89.0, 105.0, 110.0]
        first = _build(strategy, values[:3], commission_rate=0.001).run_checkpointed(
            producer_fingerprint="p",
            generation_id="a",
        )
        assert first.checkpoint is not None
        resumed_engine = _build(strategy, values, commission_rate=0.001)
        resumed = resumed_engine.run_checkpointed(
            producer_fingerprint="p",
            generation_id="b",
            checkpoint=first.checkpoint,
            expected_generation_id="a",
        )
        full_engine = _build(strategy, values, commission_rate=0.001)
        full = full_engine.run_checkpointed(producer_fingerprint="p", generation_id="b")
        assert resumed.mode == "resume"
        assert full.trades
        assert [t.to_dict() for t in resumed.trades] == [t.to_dict() for t in full.trades]
        pd.testing.assert_frame_equal(resumed.equity, full.equity)
        assert resumed_engine.executor._ledger.snapshot() == full_engine.executor._ledger.snapshot()
        assert resumed.checkpoint.to_dict()["state"] == full.checkpoint.to_dict()["state"]


def test_actual_spec_assembly_supports_serialized_checkpoint(request):
    workspace_root = request.getfixturevalue("workspace")
    from test_engine_assembly import _build as assemble
    from test_engine_assembly import _spec_document

    path = workspace_root / "workspace" / "strategies" / "example.py"
    assert "class ShortingStrategy" in path.read_text()
    document = _spec_document()
    document["strategies"][0]["class_name"] = "ShortingStrategy"
    document["account"]["margin"]["short_enabled"] = True
    document["data"]["end"] = "2026-01-01T03:00:00Z"
    first = assemble(workspace_root, document).run_checkpointed(
        producer_fingerprint="p", generation_id="a"
    )
    assert first.checkpoint is not None
    document["data"]["end"] = "2026-01-01T05:00:00Z"
    full = assemble(workspace_root, document).run_checkpointed(
        producer_fingerprint="p", generation_id="b"
    )
    resumed = assemble(workspace_root, document).run_checkpointed(
        producer_fingerprint="p",
        generation_id="b",
        checkpoint=first.checkpoint,
        expected_generation_id="a",
    )
    assert resumed.mode == "resume"
    assert [t.to_dict() for t in resumed.trades] == [t.to_dict() for t in full.trades]
    pd.testing.assert_frame_equal(resumed.equity, full.equity)
    assert resumed.checkpoint.to_dict()["state"] == full.checkpoint.to_dict()["state"]


def test_funding_revision_and_schedule_change_force_full():
    first = _rich_engine(5).run_checkpointed(producer_fingerprint="p", generation_id="a")
    revised = _rich_engine(13)
    original = revised.data_provider.load_funding_rate

    def changed_funding(pair):
        frame = original(pair).copy()
        frame.loc[0, "funding_rate"] = 0.01
        return frame

    revised.data_provider.load_funding_rate = changed_funding
    result = revised.run_checkpointed(
        producer_fingerprint="p",
        generation_id="b",
        checkpoint=first.checkpoint,
        expected_generation_id="a",
    )
    assert result.mode == "fallback_full"
    assert "data_or_indicator_revision" in result.reason

    revised_schedule = _rich_engine(13)
    revised_schedule.strategies[0].param_schedule[1]["params"]["threshold"] = 8
    result = revised_schedule.run_checkpointed(
        producer_fingerprint="p",
        generation_id="b",
        checkpoint=first.checkpoint,
        expected_generation_id="a",
    )
    assert result.mode == "fallback_full"
    assert "identity_mismatch" in result.reason


def test_a_strategy_changing_a_scheduled_parameter_itself_is_not_resumed():
    class MutatingSchedule(ResumableBuyer):
        threshold = 1
        parameter_contracts = {
            "threshold": {"kind": "number", "schedulable": True, "effect": "runtime-only"},
        }
        runtime_only_param_keys = ["threshold"]
        param_schedule = [
            {
                "start": "2026-01-01T00:00:00Z",
                "end": "2026-01-02T00:00:00Z",
                "params": {"threshold": 2},
            },
        ]

        written = 9

        async def custom_stake_amount(self, **kwargs):
            self.threshold = self.written
            return 100.0

    # One candle runs no callback, so nothing but the schedule touched it.
    first_engine = _build(MutatingSchedule, [100.0])
    first = first_engine.run_checkpointed(producer_fingerprint="p", generation_id="a")
    next_engine = _build(MutatingSchedule, [100.0])
    same = next_engine.run_checkpointed(
        producer_fingerprint="p",
        generation_id="b",
        checkpoint=first.checkpoint,
        expected_generation_id="a",
    )
    assert same.mode == "resume"
    assert next_engine.strategies[0].threshold == first_engine.strategies[0].threshold
    assert same.checkpoint.to_dict()["state"] == first.checkpoint.to_dict()["state"]

    # The schedule says 2; the strategy wrote 9, which a resume would not, or
    # something that has no value to compare at all.
    for written in (9, object()):
        MutatingSchedule.written = written
        mutated = _build(MutatingSchedule, [100.0] * 4).run_checkpointed(
            producer_fingerprint="p", generation_id="a"
        )
        assert mutated.checkpoint is None
        assert mutated.reason == "strategy_state_mutated:example.threshold"


def test_instrument_quantity_constraints_survive_serialized_checkpoint():
    from dataclasses import replace

    from ohlryn.backtest.engine.loop import Backtester

    original = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0])
    args = dict(original._constructor_arguments)
    pair = original.strategy_runs[0].pairs[0]
    args["instruments"] = [
        replace(
            original.executor.instrument(pair),
            quantity_step=0.01,
            min_notional=5,
            rule_history=[
                {"effective_from": "2026-01-01T00:00:00Z", "observed_at": "2026-01-02T00:00:00Z"}
            ],
        )
    ]
    engine = Backtester(**args)
    result = engine.run_checkpointed(producer_fingerprint="lots-v1", generation_id="g1")
    assert result.checkpoint is not None
    serialized = BacktestCheckpoint.from_dict(json.loads(json.dumps(result.checkpoint.to_dict())))
    assert serialized.to_dict() == result.checkpoint.to_dict()


_PORTFOLIO_PAIRS = ("AAA/USDT:USDT", "BBB/USDT:USDT", "CCC/USDT:USDT")


def _portfolio_strategy():
    import math

    from ohlryn.models.trade import PositionSide
    from ohlryn.strategy.portfolio import PortfolioWeight
    from ohlryn.strategy.target import (
        IntervalSchedule,
        PortfolioData,
        PortfolioStrategy,
        TargetDecision,
    )

    class Rotation(PortfolioStrategy):
        """Long the strongest, short the weakest; every third cycle keeps the last."""

        can_short = True
        data = PortfolioData(history_bars=3, min_history_bars=3, long_count=1, short_count=1)
        schedule = IntervalSchedule(_EPOCH, timedelta(hours=3))

        async def compute_target(self, context):
            if context.state and (context.as_of - _EPOCH) // timedelta(hours=3) % 3 == 1:
                return TargetDecision.keep()
            cycles = context.state.get("cycles", 0) + 1
            moves = {
                pair: frame["close"].iloc[-1] / frame["close"].iloc[0]
                for pair, frame in context.price_data.items()
            }
            ranked = sorted(moves, key=lambda pair: (moves[pair], pair))
            assert all(math.isfinite(move) for move in moves.values())
            return TargetDecision.allocate(
                (
                    PortfolioWeight(ranked[-1], PositionSide.LONG, 0.4),
                    PortfolioWeight(ranked[0], PositionSide.SHORT, 0.4),
                ),
                cash_weight=0.2,
                state={"cycles": cycles, "leader": ranked[-1]},
            )

    return Rotation


def _portfolio_engine(hours):
    import math

    from ohlryn.backtest.engine.loop import Backtester, StrategyRun

    frames = {
        pair: _frame(
            [100.0 + 8.0 * math.sin(hour / (2.0 + shift) + shift) for hour in range(hours)]
        )
        for shift, pair in enumerate(_PORTFOLIO_PAIRS)
    }
    sessions = dict.fromkeys(_PORTFOLIO_PAIRS, "always_open")
    source = _FrameDataSource(
        frames[_PORTFOLIO_PAIRS[0]],
        pair_frames=frames,
        start_date=_EPOCH,
        end_date=_EPOCH + timedelta(hours=hours),
        data_dir="/nonexistent",
        market_type="crypto",
        exchange=_VENUE,
        pair_session_map=sessions,
    )
    return Backtester(
        _EPOCH,
        _EPOCH + timedelta(hours=hours),
        [StrategyRun("1h", list(_PORTFOLIO_PAIRS), _portfolio_strategy(), strategy_id="rotation")],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange=_VENUE,
        initial_capital=1_000.0,
        commission_rate=0.001,
        slippage_rate=0.0,
        margin_mode="cross",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map=sessions,
        data_provider=source,
    )


def test_a_portfolio_strategy_resumes_like_the_full_run():
    full_engine = _portfolio_engine(30)
    full = full_engine.run_checkpointed(producer_fingerprint="p", generation_id="full")
    assert full.checkpoint is not None, full.reason
    documents = full_engine.repository._kv_store
    assert "portfolio.keep.v1:rotation" in documents, "the fixture must keep a cycle"
    assert documents["portfolio.target.v1:rotation"]["strategy_state"]["cycles"] > 3
    assert len(full.trades) > 4
    # Every cut: before the first decision, inside an allocated cycle with
    # positions open, inside a kept one, and on a rebalance bar itself.
    for cut in range(2, 29):
        first = _portfolio_engine(cut).run_checkpointed(
            producer_fingerprint="p", generation_id=f"cut-{cut}"
        )
        assert first.checkpoint is not None, (cut, first.reason)
        resumed_engine = _portfolio_engine(30)
        resumed = resumed_engine.run_checkpointed(
            producer_fingerprint="p",
            generation_id="full",
            checkpoint=BacktestCheckpoint.from_dict(
                json.loads(json.dumps(first.checkpoint.to_dict()))
            ),
            expected_generation_id=f"cut-{cut}",
        )
        assert resumed.mode == "resume", (cut, resumed.reason)
        assert resumed.active_events == 30 - cut
        assert [t.to_dict() for t in resumed.trades] == [t.to_dict() for t in full.trades], cut
        pd.testing.assert_frame_equal(resumed.equity, full.equity)
        assert resumed_engine.executor._ledger.snapshot() == full_engine.executor._ledger.snapshot()
        assert resumed_engine.repository._kv_store == documents, cut
        assert resumed.checkpoint.to_dict()["state"] == full.checkpoint.to_dict()["state"], cut


class NumpySizer(ResumableBuyer):
    """Sizes, stops and remembers in numpy values, as a pandas-fed strategy does."""

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return np.float64(self.stake)

    async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
        if trade.get_custom_data("width") is None:
            trade.set_custom_data("width", np.float64(0.0))
            trade.set_custom_data("risk", np.float32(0.5))
        # Python float division by the numpy zero defers to numpy and gives
        # inf; a Python 0.0 restored in its place would raise instead.
        with np.errstate(divide="ignore"):
            unbounded = bool(np.isinf(1.0 / trade.get_custom_data("width")))
        seen = await self.repository.get_kv("numbers") or {"calls": np.int64(0)}
        await self.repository.set_kv(
            "numbers",
            {
                "calls": seen["calls"] + 1,
                "unbounded": np.bool_(unbounded),
                "last": [np.float32(current_rate), np.uint8(7)],
            },
        )
        return np.float64(trade.entry_price) * trade.get_custom_data("risk")


def _numpy_engine(end):
    return _build(NumpySizer, [100.0, 101.0, 102.0, 103.0, 104.0, 105.0][:end])


def _types(value):
    if isinstance(value, dict):
        return {key: _types(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_types(item) for item in value]
    return type(value)


def test_numpy_engine_state_checkpoints_and_resumes_like_the_full_run():
    full_engine = _numpy_engine(6)
    full = full_engine.run_checkpointed(producer_fingerprint="np-v1", generation_id="g2")
    assert full.checkpoint is not None, full.reason
    first = _numpy_engine(4).run_checkpointed(producer_fingerprint="np-v1", generation_id="g1")
    assert first.checkpoint is not None, first.reason
    state = first.checkpoint.to_dict()["state"]
    # The fixture has to put numpy values where the engine and strategy keep them.
    assert '"numpy"' in json.dumps(state["executor"]), "no numpy value in the open position"
    assert '"numpy"' in json.dumps(state["repository"]), "no numpy value in the repository"
    resumed_engine = _numpy_engine(6)
    resumed = resumed_engine.run_checkpointed(
        producer_fingerprint="np-v1",
        generation_id="g2",
        checkpoint=BacktestCheckpoint.from_dict(json.loads(json.dumps(first.checkpoint.to_dict()))),
        expected_generation_id="g1",
    )
    assert resumed.mode == "resume", resumed.reason
    assert resumed.active_events == 2
    assert [t.to_dict() for t in resumed.trades] == [t.to_dict() for t in full.trades]
    pd.testing.assert_frame_equal(resumed.equity, full.equity)
    assert resumed_engine.executor._ledger.snapshot() == full_engine.executor._ledger.snapshot()
    assert resumed.checkpoint.to_dict()["state"] == full.checkpoint.to_dict()["state"]
    kv = resumed_engine.repository._kv_store
    assert kv == full_engine.repository._kv_store
    assert _types(kv) == _types(full_engine.repository._kv_store)
    assert kv["numbers"]["calls"] == full_engine.repository._kv_store["numbers"]["calls"] > 2
    custom = [_types(t.custom_data) for t in resumed.trades]
    assert custom == [_types(t.custom_data) for t in full.trades]
    assert custom[0]["width"] is np.float64 and custom[0]["risk"] is np.float32


def test_numpy_scalars_round_trip_with_their_type():
    from ohlryn.backtest.engine.checkpoint import _decode, _durable, _encode

    values = [
        np.bool_(True),
        np.int8(-3),
        np.int64(2**62),
        np.uint64(2**64 - 1),
        np.float16(0.1),
        np.float32(0.1),
        np.float64(0.1),
        np.float64(-0.0),
    ]
    restored = _decode(json.loads(json.dumps(_encode(values))))
    assert [type(v) for v in restored] == [type(v) for v in values]
    assert [v.tobytes() for v in restored] == [v.tobytes() for v in values]
    kv = {"a": values, "b": {"c": np.float64(2.5)}}
    loaded = _durable(json.loads(json.dumps(_durable(kv))), restore=True)
    assert _types(loaded) == _types(kv)
    assert loaded == kv


def test_numpy_scalars_follow_the_float_rule_and_keep_their_tag_unambiguous():
    import pytest

    from ohlryn.backtest.engine.checkpoint import CheckpointError, _durable, _encode

    for value in (np.float64("nan"), np.float32("inf"), float("nan")):
        with pytest.raises(CheckpointError, match="repository_state_not_json"):
            _encode([value])
        with pytest.raises(CheckpointError, match="repository_state_not_json"):
            _durable({"a": value})
    # A long double may share float64's layout, yet it is not a float64.
    for value in (np.datetime64("2026-01-01"), np.complex128(1j), np.longdouble(1) / 3):
        with pytest.raises(CheckpointError, match="unsupported_engine_state"):
            _encode(value)
    # A repository document shaped like the tag would read back as a number.
    with pytest.raises(CheckpointError, match="repository_state_not_json"):
        _durable({"doc": {"numpy": "float64", "value": 1.0}})


def test_a_checkpoint_that_cannot_be_made_says_why(monkeypatch):
    from ohlryn.backtest.engine.checkpoint import CheckpointError, CheckpointSession

    def unsupported(self):
        raise CheckpointError("unsupported_engine_state:example.Thing")

    monkeypatch.setattr(CheckpointSession, "_state", unsupported)
    engine = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0])
    result = engine.run_checkpointed(producer_fingerprint="p", generation_id="g")
    assert result.checkpoint is None
    assert result.reason == (
        "checkpoint_unavailable:CheckpointError:unsupported_engine_state:example.Thing"
    )


@pytest.mark.parametrize("encoding", ["legacy", "packed"])
def test_resume_releases_decoded_checkpoint_state_before_active_events(monkeypatch, encoding):
    import gc
    import weakref

    class SavedState(dict):
        pass

    saved_states = []
    original_decode = None

    def decode(checkpoint):
        document = original_decode(checkpoint)
        document["state"] = SavedState(document["state"])
        saved_states.append(weakref.ref(document["state"]))
        return document

    class ObserveBuyer(ResumableBuyer):
        async def custom_stake_amount(self, *args, **kwargs):
            if saved_states:
                gc.collect()
                assert all(ref() is None for ref in saved_states)
            return await super().custom_stake_amount(*args, **kwargs)

    first = _build(ObserveBuyer, [100.0, 101.0]).run_checkpointed(
        producer_fingerprint="p", generation_id="prefix"
    )
    checkpoint = first.checkpoint
    if encoding == "legacy":
        checkpoint = BacktestCheckpoint.from_dict(checkpoint.to_dict())
    method = "to_dict" if encoding == "legacy" else "_document"
    original_decode = getattr(type(checkpoint), method)
    monkeypatch.setattr(type(checkpoint), method, decode)
    result = _build(ObserveBuyer, [100.0, 101.0, 102.0, 103.0]).run_checkpointed(
        producer_fingerprint="p",
        generation_id="complete",
        checkpoint=checkpoint,
        expected_generation_id="prefix",
    )
    assert result.mode == "resume"
    assert saved_states


def test_checkpoint_capture_avoids_a_json_snapshot_and_keeps_public_projection(monkeypatch):
    def json_snapshot(*args, **kwargs):
        pytest.fail("capture made a JSON checkpoint snapshot")

    monkeypatch.setattr(BacktestCheckpoint, "from_dict", json_snapshot)
    engine = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0])
    engine.repository._kv_store["exact_values"] = [2**100, -(2**100), -0.0, "한글\ud800"]
    result = engine.run_checkpointed(producer_fingerprint="p", generation_id="g")
    assert isinstance(result.checkpoint, BacktestCheckpoint)
    document = result.checkpoint.to_dict()
    assert json.loads(result.checkpoint.payload_json) == document
    legacy = BacktestCheckpoint(result.checkpoint.payload_json)
    assert legacy.to_dict() == document
    document["state"].clear()
    assert result.checkpoint.to_dict()["state"]


def test_checkpoint_capture_can_be_omitted_without_changing_performance():
    full = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0]).run_checkpointed(
        producer_fingerprint="p",
        generation_id="g",
    )
    omitted = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0]).run_checkpointed(
        producer_fingerprint="p",
        generation_id="g",
        capture_checkpoint=False,
    )
    assert omitted.checkpoint is None
    assert [t.to_dict() for t in omitted.trades] == [t.to_dict() for t in full.trades]
    pd.testing.assert_frame_equal(omitted.equity, full.equity)
    assert omitted.active_events == full.active_events
    assert omitted.warmup == full.warmup


def test_native_capture_and_resume_need_no_full_json_checksum(monkeypatch):
    from ohlryn.backtest.engine import checkpoint as module

    def legacy_checksum(*args, **kwargs):
        pytest.fail("native checkpoint constructed a full JSON checksum")

    with monkeypatch.context() as patch:
        patch.setattr(module, "_payload_digest", legacy_checksum)
        first = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0]).run_checkpointed(
            producer_fingerprint="p", generation_id="g1"
        )
        resumed = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0, 104.0]).run_checkpointed(
            producer_fingerprint="p",
            generation_id="g2",
            checkpoint=first.checkpoint,
            expected_generation_id="g1",
        )
    assert resumed.mode == "resume"
    document = resumed.checkpoint.to_dict()
    assert document["checksum"] == module._payload_digest(
        {key: value for key, value in document.items() if key != "checksum"}
    )
    full = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0, 104.0]).run_checkpointed(
        producer_fingerprint="p", generation_id="g2"
    )
    assert document == full.checkpoint.to_dict()
    pd.testing.assert_frame_equal(resumed.equity, full.equity)


def test_native_snapshot_lifetime_is_shared_by_copies_and_released(monkeypatch):
    import copy
    import gc
    import tempfile
    import weakref

    files = []
    original = tempfile.TemporaryFile

    def observe(*args, **kwargs):
        stream = original(*args, **kwargs)
        files.append(weakref.ref(stream))
        return stream

    monkeypatch.setattr(tempfile, "TemporaryFile", observe)
    result = _build(ResumableBuyer, [100.0, 101.0, 102.0]).run_checkpointed(
        producer_fingerprint="p", generation_id="g"
    )
    clone = copy.deepcopy(result.checkpoint)
    del result
    gc.collect()
    assert len(files) == 1
    assert files[0]() is not None and not files[0]().closed
    assert clone.to_dict()["generation_id"] == "g"
    del clone
    gc.collect()
    assert files[0]() is None


def test_capture_disk_failure_closes_its_private_file(monkeypatch):
    import gc
    import tempfile
    import weakref

    from ohlryn.backtest.engine.checkpoint_storage import SnapshotWriter

    files = []
    original = tempfile.TemporaryFile

    def observe(*args, **kwargs):
        stream = original(*args, **kwargs)
        files.append(weakref.ref(stream))
        return stream

    def interrupted(*args):
        raise OSError("temporary disk full")

    monkeypatch.setattr(tempfile, "TemporaryFile", observe)
    monkeypatch.setattr(SnapshotWriter, "pack", interrupted)
    with pytest.raises(OSError, match="temporary disk full"):
        _build(ResumableBuyer, [100.0, 101.0, 102.0]).run_checkpointed(
            producer_fingerprint="p", generation_id="g"
        )
    gc.collect()
    assert files and all(ref() is None or ref().closed for ref in files)


def test_unserializable_repository_omits_checkpoint_without_failing_backtest():
    engine = _build(ResumableBuyer, [100.0, 101.0, 102.0])
    cyclic = []
    cyclic.append(cyclic)
    engine.repository._kv_store["cyclic"] = cyclic
    result = engine.run_checkpointed(producer_fingerprint="p", generation_id="g")
    assert result.mode == "full"
    assert result.checkpoint is None
    assert result.reason.startswith("checkpoint_unavailable:RecursionError")
    assert result.trades


def test_binary_resume_owns_a_snapshot_independent_of_the_published_file(tmp_path):
    from ohlryn.backtest.engine.checkpoint import _PackedBacktestCheckpoint

    first = _build(ResumableBuyer, [100.0, 101.0, 102.0]).run_checkpointed(
        producer_fingerprint="p", generation_id="g1"
    )
    path = tmp_path / "checkpoint.bin"
    with path.open("wb") as stream:
        first.checkpoint._write(stream)
    with path.open("rb") as stream:
        saved = _PackedBacktestCheckpoint._from_stream(stream)
    path.write_bytes(b"replaced after acceptance")
    resumed = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0]).run_checkpointed(
        producer_fingerprint="p",
        generation_id="g2",
        checkpoint=saved,
        expected_generation_id="g1",
    )
    full = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0]).run_checkpointed(
        producer_fingerprint="p", generation_id="g2"
    )
    assert resumed.mode == "resume"
    assert resumed.checkpoint.to_dict() == full.checkpoint.to_dict()
    pd.testing.assert_frame_equal(resumed.equity, full.equity)


def test_packed_checkpoint_preserves_frozen_dataclass_json_compatibility():
    import struct
    from dataclasses import FrozenInstanceError, asdict, replace

    engine = _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0])
    engine.repository._kv_store["exact_values"] = [2**100, -(2**100), -0.0, "한글\ud800"]
    checkpoint = engine.run_checkpointed(producer_fingerprint="p", generation_id="g").checkpoint
    legacy = BacktestCheckpoint.from_dict(checkpoint.to_dict())
    assert checkpoint == legacy
    assert hash(checkpoint) == hash(legacy)
    assert replace(checkpoint, payload_json=legacy.payload_json).to_dict() == legacy.to_dict()
    assert asdict(checkpoint) == {"payload_json": legacy.payload_json}
    with pytest.raises(FrozenInstanceError):
        checkpoint.payload_json = "{}"
    with pytest.raises(FrozenInstanceError):
        checkpoint.extra = 1
    values = checkpoint.to_dict()["state"]["repository"]["exact_values"]
    assert values[:2] == [2**100, -(2**100)]
    assert struct.pack(">d", values[2]) == struct.pack(">d", -0.0)
    assert values[3] == "한글\ud800"


def test_a_full_run_also_checkpoints_a_day_before_its_end_and_resuming_there_ends_where_it_did():
    values = (100 + 5 * np.sin(np.arange(200) / 7)).tolist()

    class CyclingBuyer(ResumableBuyer):
        async def calculate_entry_trend(self, pair, dataframe):
            result = dataframe.copy()
            result["enter_long"] = (result.index % 9 == 1).astype(int)
            return result

        async def calculate_exit_trend(self, pair, dataframe):
            result = dataframe.copy()
            result["exit_long"] = (result.index % 9 == 5).astype(int)
            return result

    full = _build(CyclingBuyer, values).run_checkpointed(
        producer_fingerprint="p", generation_id="g", intermediate_checkpoint_lead=timedelta(days=1)
    )
    intermediate = full.intermediate_checkpoint
    assert intermediate is not None
    end = pd.Timestamp(full.checkpoint.processed_event_cursor.timestamp)
    cursor = intermediate.processed_event_cursor
    assert pd.Timestamp(cursor.timestamp) == end - pd.Timedelta(days=1)
    assert cursor.ordinal == full.checkpoint.processed_event_cursor.ordinal - 24
    # Trades close on both sides of the intermediate cursor.
    closes = [pd.Timestamp(t.exit_date) for t in full.trades if t.exit_date]
    assert any(c <= pd.Timestamp(cursor.timestamp) for c in closes)
    assert any(c > pd.Timestamp(cursor.timestamp) for c in closes)

    resumed = _build(CyclingBuyer, values).run_checkpointed(
        producer_fingerprint="p",
        generation_id="g",
        checkpoint=intermediate,
        expected_generation_id="g",
    )
    assert resumed.mode == "resume", resumed.reason
    assert resumed.active_events == 24
    assert resumed.intermediate_checkpoint is None
    assert [t.to_dict() for t in resumed.trades] == [t.to_dict() for t in full.trades]
    pd.testing.assert_frame_equal(resumed.equity, full.equity)
    assert resumed.checkpoint.to_dict() == full.checkpoint.to_dict()


def test_an_intermediate_checkpoint_is_made_only_by_a_full_run_that_reaches_it():
    values = [100.0] * 60
    lead = timedelta(days=1)
    plain = _build(ResumableBuyer, values).run_checkpointed(
        producer_fingerprint="p", generation_id="a"
    )
    assert plain.intermediate_checkpoint is None
    short = _build(ResumableBuyer, values[:20]).run_checkpointed(
        producer_fingerprint="p", generation_id="a", intermediate_checkpoint_lead=lead
    )
    assert short.checkpoint is not None
    assert short.intermediate_checkpoint is None
    uncaptured = _build(ResumableBuyer, values).run_checkpointed(
        producer_fingerprint="p",
        generation_id="a",
        capture_checkpoint=False,
        intermediate_checkpoint_lead=lead,
    )
    assert uncaptured.intermediate_checkpoint is None

    # The resume replays 40 hourly events, more than a day past its cursor.
    prefix = _build(ResumableBuyer, values[:20]).run_checkpointed(
        producer_fingerprint="p", generation_id="a"
    )
    resumed = _build(ResumableBuyer, values).run_checkpointed(
        producer_fingerprint="p",
        generation_id="b",
        checkpoint=prefix.checkpoint,
        expected_generation_id="a",
        intermediate_checkpoint_lead=lead,
    )
    assert resumed.mode == "resume"
    assert resumed.active_events == 40
    assert resumed.intermediate_checkpoint is None

    revised = list(values)
    revised[5] = 101.0
    fallback = _build(ResumableBuyer, revised).run_checkpointed(
        producer_fingerprint="p",
        generation_id="b",
        checkpoint=prefix.checkpoint,
        expected_generation_id="a",
        intermediate_checkpoint_lead=lead,
    )
    assert fallback.mode == "fallback_full"
    assert fallback.intermediate_checkpoint is not None

    for wrong in (timedelta(0), -lead, 86400):
        with pytest.raises(ValueError, match="intermediate_checkpoint_lead"):
            _build(ResumableBuyer, values).run_checkpointed(
                producer_fingerprint="p", generation_id="a", intermediate_checkpoint_lead=wrong
            )


def _session_backtester(frame, start):
    from test_live_session_candles import _Averaging, _averaging_backtester

    class _Unrecorded(_Averaging):
        """Keeps no record of what it was asked, so it owns nothing that changes."""

        def _read(self, callback, pair, current_time):
            return self.dp.get_latest_bar(pair, "1d", current_time)

    return _averaging_backtester(frame, start, _Unrecorded)


def _session_resume(cut: str):
    """A session-candle strategy's half hours, its start, and its run up to ``cut``."""

    from test_live_session_candles import _open, _placed

    frame = _placed("2025-10-13", "2025-12-12")
    start = _open("2025-10-16")
    prefix = frame[frame.index < pd.Timestamp(cut)]
    first = _session_backtester(prefix, start).run_checkpointed(
        producer_fingerprint="p", generation_id="prefix"
    )
    return frame, start, first


def test_a_session_candle_strategy_resumes_as_its_full_run():
    # Its candles are one per NYSE session, built from half hours that also
    # price it around the clock, and it fills and manages after the close.
    # Made between sessions, a position held over them.
    from test_live_session_candles import PAIR, _open

    frame, start, first = _session_resume("2025-11-13T23:00:00Z")
    assert first.checkpoint is not None, first.reason

    engine = _session_backtester(frame, start)
    resumed = engine.run_checkpointed(
        producer_fingerprint="p",
        generation_id="final",
        checkpoint=first.checkpoint,
        expected_generation_id="prefix",
    )
    full = _session_backtester(frame, start).run_checkpointed(
        producer_fingerprint="p", generation_id="final"
    )

    assert resumed.mode == "resume", resumed.reason
    assert resumed.active_events < full.active_events
    # The half hours are read from the open of the one session it warms up on.
    assert engine.data_provider.dataframes[(PAIR, "30m")]["date"].iloc[0] == _open("2025-11-13")
    assert [t.to_dict() for t in resumed.trades] == [t.to_dict() for t in full.trades]
    pd.testing.assert_frame_equal(resumed.equity, full.equity)
    assert resumed.checkpoint.to_dict() == full.checkpoint.to_dict()


def test_a_resume_reports_the_sessions_missing_before_its_window_too():
    # A session whose half hours have a hole the venue attested has no candle;
    # the run's manifest names it. The resume reads only its warmup window, and
    # still names the ones before it, as the full run does.
    from test_live_session_candles import PAIR, _open, _placed

    from ohlryn.backtest.engine.artifact import missing_sessions

    frame = _placed("2025-10-13", "2025-12-12")
    hole = pd.Timestamp("2025-10-21T15:00:00Z")
    frame = frame.drop(hole)
    gaps = {(PAIR, "30m"): [(hole, hole)]}
    start = _open("2025-10-16")
    prefix = frame[frame.index < pd.Timestamp("2025-11-13T23:00:00Z")]
    first = _session_backtester(prefix, start).run_checkpointed(
        producer_fingerprint="p", generation_id="prefix", source_gaps=gaps
    )
    assert first.checkpoint is not None, first.reason

    engine = _session_backtester(frame, start)
    resumed = engine.run_checkpointed(
        producer_fingerprint="p",
        generation_id="final",
        checkpoint=first.checkpoint,
        expected_generation_id="prefix",
        source_gaps=gaps,
    )
    full_engine = _session_backtester(frame, start)
    full = full_engine.run_checkpointed(
        producer_fingerprint="p", generation_id="final", source_gaps=gaps
    )

    assert resumed.mode == "resume", resumed.reason
    assert missing_sessions(full_engine) == {PAIR: ["2025-10-21"]}
    assert missing_sessions(engine) == missing_sessions(full_engine)
    assert resumed.checkpoint.to_dict() == full.checkpoint.to_dict()
    # A strategy reading its candles again reads only the window: it adds what
    # it finds there and keeps the rest.
    (strategy,) = engine.strategies
    strategy.dp.load_ohlcv_data(PAIR, "1d")
    assert missing_sessions(engine) == missing_sessions(full_engine)


def test_a_checkpoint_made_inside_a_session_is_not_resumed_over():
    # Its run had no candle for the session it stopped in, which is still
    # being written, and so did nothing on that session's opening row; a run
    # over the whole session has that candle and acts there. The data differ
    # under the cursor, and the run goes full.
    frame, start, first = _session_resume("2025-11-25T17:00:00Z")
    assert first.checkpoint is not None, first.reason

    resumed = _session_backtester(frame, start).run_checkpointed(
        producer_fingerprint="p",
        generation_id="final",
        checkpoint=first.checkpoint,
        expected_generation_id="prefix",
    )
    full = _session_backtester(frame, start).run_checkpointed(
        producer_fingerprint="p", generation_id="final"
    )

    assert resumed.mode == "fallback_full"
    assert resumed.reason == "restore_failed:data_or_indicator_revision"
    assert [t.to_dict() for t in resumed.trades] == [t.to_dict() for t in full.trades]


def test_a_revised_half_hour_under_a_session_candle_strategy_forces_full():
    # The half hours price the position as well as building its candles, so
    # the checkpoint pins them: a revised one the prefix read is not resumed over.
    frame, start, first = _session_resume("2025-11-13T23:00:00Z")
    revised = frame.copy()
    # Outside any session: no session candle reads it, only the price does.
    at = pd.Timestamp("2025-11-08T03:00:00Z")
    revised.loc[at, ["open", "high", "low", "close"]] *= 1.01

    resumed = _session_backtester(revised, start).run_checkpointed(
        producer_fingerprint="p",
        generation_id="final",
        checkpoint=first.checkpoint,
        expected_generation_id="prefix",
    )

    assert resumed.mode == "fallback_full"
    assert resumed.reason == "restore_failed:data_or_indicator_revision"
