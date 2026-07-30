"""Cost contracts that keep per-candle work independent of the frame length.

These are mostly assertions about *how often* work happens, plus one
end-to-end wall-clock guard: candle structure validation is owned by
``Candle``/``CandleFrame`` at load time, so nothing on the candle-stepping
path may revalidate an already validated frame, and one analyzed row read
must not materialize every column.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from _toy_backtest import build_inputs, entry_and_exit_strategy

import ohlryn.strategy.data as strategy_data
from ohlryn.data import CandleFrame, InMemoryCandleReader, to_strategy_frame
from ohlryn.strategy import StrategyDataView
from ohlryn.strategy.data import _AnalyzedRow


class _Tally:
    """Mutable call/row counter shared with a monkeypatched callable."""

    def __init__(self) -> None:
        self.calls = 0
        self.rows = 0


def _count_strategy_frame_validations(monkeypatch: pytest.MonkeyPatch) -> _Tally:
    original = strategy_data.validate_strategy_frame
    tally = _Tally()

    def counted(frame: pd.DataFrame) -> pd.DataFrame:
        tally.calls += 1
        tally.rows += len(frame)
        return original(frame)

    monkeypatch.setattr(strategy_data, "validate_strategy_frame", counted)
    return tally


def _count_candle_validations(monkeypatch: pytest.MonkeyPatch) -> _Tally:
    original = CandleFrame.__post_init__
    tally = _Tally()

    def counted(self) -> None:
        tally.calls += 1
        tally.rows += len(self.candles)
        original(self)

    monkeypatch.setattr(CandleFrame, "__post_init__", counted)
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


def _toy_inputs(tmp_path, length: int):
    return build_inputs(
        tmp_path,
        candles=[
            {"open": 100, "high": 110, "low": 90, "close": 105} for _ in range(length)
        ],
        strategy_source=entry_and_exit_strategy(length - 1),
    )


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


def test_toy_run_validates_every_candle_exactly_once(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ohlryn.backtest import run_backtest

    length = 40
    inputs = _toy_inputs(tmp_path, length)
    tally = _count_candle_validations(monkeypatch)

    run_backtest(inputs)

    assert (tally.calls, tally.rows) == (1, length)


def test_toy_run_does_not_revalidate_strategy_frames_while_stepping_candles(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ohlryn.backtest import run_backtest

    inputs = _toy_inputs(tmp_path, 40)
    tally = _count_strategy_frame_validations(monkeypatch)

    run_backtest(inputs)

    assert tally.calls == 0


def test_toy_run_stays_within_the_thousand_candle_budget(tmp_path) -> None:
    from ohlryn.backtest import run_backtest

    inputs = _toy_inputs(tmp_path, 1000)

    started = time.perf_counter()
    run_backtest(inputs)
    elapsed = time.perf_counter() - started

    # The measured cost is 0.06s, down from 2.35s while indicators were
    # recomputed on a growing prefix every candle; 1s leaves headroom for a
    # loaded machine while still failing anything that restores per-candle
    # frame work.
    assert elapsed < 1


def _counting_strategy(record_path) -> str:
    return f"""
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    def _record(self, stage, rows):
        with open({str(record_path)!r}, "a", encoding="utf-8") as handle:
            handle.write(stage + ":" + str(len(rows)) + "\\n")

    async def calculate_indicators(self, pair, dataframe):
        self._record("indicators", dataframe)
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        self._record("entry", dataframe)
        rows = dataframe.copy()
        rows["enter_long"] = [position == 0 for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        self._record("exit", dataframe)
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == 2 for position in range(len(rows))]
        return rows
""".lstrip()


def test_the_callback_pass_runs_once_over_the_whole_frame(tmp_path) -> None:
    """A run's callback cost must not carry a factor of its own length.

    Counting the pass rather than timing it is what makes this a contract: one
    pass is one call per callback whatever the history is, so a reintroduced
    per-candle recomputation fails here by arithmetic rather than by stopwatch.
    """

    from ohlryn.backtest import run_backtest

    length = 200
    records = tmp_path / "callbacks.txt"
    inputs = build_inputs(
        tmp_path,
        candles=[{"open": 100, "high": 110, "low": 90, "close": 105} for _ in range(length)],
        strategy_source=_counting_strategy(records),
    )

    run_backtest(inputs)

    assert records.read_text(encoding="utf-8").splitlines() == [
        f"indicators:{length}",
        f"entry:{length}",
        f"exit:{length}",
    ]


def test_one_run_objectifies_its_candle_frame_once(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rebuilding the strategy frame per candle was the larger half of the old cost."""

    from ohlryn.backtest import run_backtest

    length = 200
    original = strategy_data.to_strategy_frame
    tally = _Tally()

    def counted(candles):
        tally.calls += 1
        tally.rows += len(candles.candles)
        return original(candles)

    monkeypatch.setattr(strategy_data, "to_strategy_frame", counted)

    run_backtest(_toy_inputs(tmp_path, length))

    assert (tally.calls, tally.rows) == (1, length)
