"""Cost contracts that keep per-candle work independent of the frame length.

These are mostly assertions about *how often* work happens, plus one
end-to-end wall-clock guard. A frame is validated where it enters the run, so
nothing on the candle-stepping path may revalidate an already validated frame,
and one analyzed row read must not materialize every column.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from _engine_backtest import _build_on_disk, _EnterThenExitStrategy, _frame

import ohlryn.backtest.engine.data as engine_data
import ohlryn.strategy.data as strategy_data
from ohlryn.data import CandleFrame, InMemoryCandleReader, to_strategy_frame
from ohlryn.strategy import StrategyDataView
from ohlryn.strategy.data import _AnalyzedRow

_PAIR = "EXAMPLE/USDT"


class _Tally:
    """Mutable call/row counter shared with a monkeypatched callable."""

    def __init__(self) -> None:
        self.calls = 0
        self.rows = 0


def _count_strategy_frame_validations(monkeypatch: pytest.MonkeyPatch) -> _Tally:
    """Count validations wherever a run makes them: on load and in the view."""

    original = strategy_data.validate_strategy_frame
    tally = _Tally()

    def counted(frame: pd.DataFrame) -> pd.DataFrame:
        tally.calls += 1
        tally.rows += len(frame)
        return original(frame)

    monkeypatch.setattr(strategy_data, "validate_strategy_frame", counted)
    monkeypatch.setattr(engine_data, "validate_strategy_frame", counted)
    return tally


def _candle_frame(length: int) -> CandleFrame:
    return CandleFrame(
        "BTC-USDT",
        timedelta(hours=1),
        [
            {
                "open_time": datetime(2026, 1, 1, tzinfo=UTC) + timedelta(hours=hour),
                "open": 100.0,
                "high": 110.0,
                "low": 90.0,
                "close": 105.0,
                "volume": 10.0,
            }
            for hour in range(length)
        ],
    )


def _view_over(source: CandleFrame) -> StrategyDataView:
    cutoff = source.candles[-1].open_time + source.timeframe
    return StrategyDataView(InMemoryCandleReader([source]), clock=lambda: cutoff)


def _run_of(tmp_path, length: int, strategy_cls=_EnterThenExitStrategy):
    """One run over ``length`` hourly candles read from disk."""

    frame = _frame([100.0 + step * 0.1 for step in range(length)])
    return _build_on_disk(strategy_cls, {_PAIR: frame}, tmp_path)


def test_publishing_analyzed_does_not_revalidate_the_preserved_raw_candles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _candle_frame(8)
    view = _view_over(source)
    analyzed = view.load_ohlcv_data("BTC-USDT", "1h")
    analyzed["signal"] = range(len(analyzed))
    tally = _count_strategy_frame_validations(monkeypatch)

    view.publish_analyzed("BTC-USDT", "1h", analyzed)

    assert tally.calls == 0


def test_republishing_analyzed_columns_does_not_rescan_the_candle_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _candle_frame(8)
    view = _view_over(source)
    analyzed = view.load_ohlcv_data("BTC-USDT", "1h")
    view.publish_analyzed("BTC-USDT", "1h", analyzed)
    tally = _count_strategy_frame_validations(monkeypatch)

    for column in ("indicator", "enter_long", "exit_long"):
        analyzed[column] = range(len(analyzed))
        view.publish_analyzed("BTC-USDT", "1h", analyzed)

    assert tally.calls == 0


def test_publishing_raw_still_validates_the_untrusted_public_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    view = _view_over(_candle_frame(4))
    raw = to_strategy_frame(_candle_frame(4))
    tally = _count_strategy_frame_validations(monkeypatch)

    view.publish_raw("BTC-USDT", "1h", raw)

    assert tally.calls == 1


def test_analyzed_row_materializes_only_the_requested_columns() -> None:
    class _CountingColumn:
        def __init__(self, values: list[object]) -> None:
            self._values = values
            self.reads = 0

        def __getitem__(self, position: int) -> object:
            self.reads += 1
            return self._values[position]

    columns = {name: _CountingColumn([1.0, 2.0]) for name in ("close", "rsi", "atr")}
    positions = {name: position for position, name in enumerate(columns)}

    row = _AnalyzedRow(positions, tuple(columns.values()), 1)

    assert all(column.reads == 0 for column in columns.values())
    assert row["rsi"] == 2.0
    assert columns["rsi"].reads == 1
    assert columns["close"].reads == 0
    assert columns["atr"].reads == 0


def test_analyzed_row_keeps_the_full_mapping_contract() -> None:
    source = _candle_frame(3)
    view = _view_over(source)
    analyzed = view.load_ohlcv_data("BTC-USDT", "1h")
    analyzed["signal"] = [1, 2, 3]
    view.publish_analyzed("BTC-USDT", "1h", analyzed)

    row = view.get_latest_bar("BTC-USDT", "1h", source.candles[-1].open_time + source.timeframe)

    assert isinstance(row, Mapping)
    assert not isinstance(row, dict)
    assert list(row) == list(analyzed.columns)
    assert len(row) == len(analyzed.columns)
    assert row["signal"] == 3
    assert row.get("missing") is None
    assert "close" in row
    assert dict(row)["close"] == 105.0
    with pytest.raises(TypeError):
        row["signal"] = 9  # type: ignore[index]


def test_a_run_validates_its_strategy_frame_once_not_once_per_candle(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _run_of(tmp_path, 40)
    tally = _count_strategy_frame_validations(monkeypatch)

    engine.run()

    # One validation of the frame a run was served -- when it is loaded -- not
    # one per step across it, and not again at each seam it passes through.
    assert tally.calls == 1


def test_a_run_stays_within_the_thousand_candle_budget(tmp_path) -> None:
    engine = _run_of(tmp_path, 1000)

    started = time.perf_counter()
    engine.run()
    elapsed = time.perf_counter() - started

    # The measured cost is 0.02s. A second leaves room for a loaded machine
    # while still failing anything that restores per-candle frame work.
    assert elapsed < 1


class _CountingStrategy(_EnterThenExitStrategy):
    """Record the length of the frame each callback is handed."""

    seen: list[tuple[str, int]] = []

    async def calculate_indicators(self, pair, dataframe):
        type(self).seen.append(("indicators", len(dataframe)))
        return await super().calculate_indicators(pair, dataframe)

    async def calculate_entry_trend(self, pair, dataframe):
        type(self).seen.append(("entry", len(dataframe)))
        return await super().calculate_entry_trend(pair, dataframe)

    async def calculate_exit_trend(self, pair, dataframe):
        type(self).seen.append(("exit", len(dataframe)))
        return await super().calculate_exit_trend(pair, dataframe)


def test_the_callback_pass_runs_once_over_the_whole_frame(tmp_path) -> None:
    """A run's callback cost must not carry a factor of its own length.

    Counting the pass rather than timing it is what makes this a contract: one
    pass is one call per callback whatever the history is, so a reintroduced
    per-candle recomputation fails here by arithmetic rather than by stopwatch.
    """

    length = 200
    counting = type("_Counting", (_CountingStrategy,), {"seen": []})

    _run_of(tmp_path, length, counting).run()

    assert counting.seen == [
        ("indicators", length),
        ("entry", length),
        ("exit", length),
    ]


def test_reading_at_new_cutoffs_does_not_convert_them_through_pandas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read answers from the snapshot's integer open times, not a Timestamp per cutoff.

    Each candle of a run asks at a new cutoff, so a per-read ``Timestamp``
    subtraction and unit conversion is paid once per candle per series.
    """

    source = _candle_frame(48)
    view = _view_over(source)
    view.publish_analyzed("BTC-USDT", "1h", to_strategy_frame(source))
    tally = _Tally()
    original = strategy_data._complete_prefix_stop

    def counted(index: pd.DatetimeIndex, latest_complete_open: pd.Timestamp) -> int:
        tally.calls += 1
        return original(index, latest_complete_open)

    monkeypatch.setattr(strategy_data, "_complete_prefix_stop", counted)
    for hour in range(48):
        at = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(hours=hour, minutes=30)
        view.get_latest_bar("BTC-USDT", "1h", at)
        view.get_analyzed_dataframe("BTC-USDT", "1h", at)

    assert tally.calls == 0


def test_a_run_reads_its_start_bound_a_fixed_number_of_times(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Normalizing the start bound is per run, not per candle of the timeline."""

    import ohlryn.backtest.engine.loop as loop

    original = loop._as_utc
    counts = []
    for length in (40, 80):
        tally = _Tally()

        def counted(value: datetime, tally: _Tally = tally) -> datetime:
            tally.calls += 1
            return original(value)

        engine = _run_of(tmp_path / str(length), length)
        monkeypatch.setattr(loop, "_as_utc", counted)
        engine.run()
        monkeypatch.setattr(loop, "_as_utc", original)
        counts.append(tally.calls)

    assert counts[0] == counts[1]


def test_a_frame_the_source_did_not_normalize_is_still_normalized() -> None:
    # A caller may stand its own loader in for the source's. What it returns
    # was never normalized by the source, so it cannot be trusted as though it
    # had been: a plain RangeIndex frame is read the way a file would be.
    from _engine_backtest import _build

    engine = _build(_EnterThenExitStrategy, [100.0, 101.0, 102.0, 103.0, 104.0, 105.0])
    raw = _frame([100.0, 101.0, 102.0, 103.0, 104.0, 105.0]).reset_index(drop=True)
    engine.data_provider.load_ohlcv_data = lambda pair, timeframe: raw.copy()

    trades, _ = engine.run()

    assert len(trades) == 1
