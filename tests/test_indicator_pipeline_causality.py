"""The frame-wide callback pass must agree with a per-candle recomputation.

Indicators and signals are computed once over an instrument's whole timeline
rather than once per candle, because recomputing a growing prefix every step
made a run quadratic in its own length. A callback therefore no longer receives
a frame that structurally cannot contain its future, and the guarantee that used
to come from that shape has to come from somewhere else.

It comes from here. For every candle, the row the frame-wide pass publishes must
equal the row a recomputation bounded at that candle would have produced. A
callback that reads past its own row breaks that equality, which the last test
demonstrates on a deliberately non-causal strategy rather than assuming.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pandas as pd
import pytest
from _toy_backtest import ENTRY_ONLY_STRATEGY, entry_and_exit_strategy

from ohlryn.data import STRATEGY_CANDLE_COLUMNS

_EPOCH = pd.Timestamp("2026-01-01", tz="UTC")
# A closing series with its extreme in the middle, so a callback that reduces
# over the whole column lands on a different row than one bounded at each step.
_CLOSES = (11.0, 12.5, 18.0, 10.0, 13.0, 12.0, 9.5, 14.0)
_SIGNALS = ("enter_long", "exit_long", "enter_short", "exit_short")

_ROLLING_STRATEGY = """
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        rows = dataframe.copy()
        rows["mean3"] = rows["close"].rolling(3).mean()
        rows["highest"] = rows["close"].cummax()
        return rows

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = (rows["close"] > rows["mean3"]).fillna(False)
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = rows["close"] < rows["highest"]
        return rows
"""

_LOOKAHEAD_STRATEGY = """
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        # Reduces over every row it was handed, including rows that are still in
        # the future of the row it writes.
        rows["enter_long"] = rows["close"] == rows["close"].max()
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = False
        return rows
"""


def _canonical_frame() -> pd.DataFrame:
    index = pd.DatetimeIndex(
        [_EPOCH + pd.Timedelta(hours=hour) for hour in range(len(_CLOSES))]
    )
    return pd.DataFrame(
        {
            "date": index,
            "open": [close - 0.5 for close in _CLOSES],
            "high": [close + 1.0 for close in _CLOSES],
            "low": [close - 1.0 for close in _CLOSES],
            "close": list(_CLOSES),
            "volume": [100.0] * len(_CLOSES),
        },
        index=index,
        columns=list(STRATEGY_CANDLE_COLUMNS),
    )


def _strategy(source: str) -> Any:
    """Build one toy strategy from its source, with only its callbacks reachable."""

    namespace: dict[str, Any] = {}
    exec(compile(source, "<toy-strategy>", "exec"), namespace)  # noqa: S102
    return namespace["ToyStrategy"]("1h", None, None, None)


def _publish(source: str, frame: pd.DataFrame) -> pd.DataFrame:
    async def run() -> pd.DataFrame:
        strategy = _strategy(source)
        analyzed = await strategy.calculate_indicators("TOY-USDT", frame.copy(deep=True))
        analyzed = await strategy.calculate_entry_trend("TOY-USDT", analyzed)
        return await strategy.calculate_exit_trend("TOY-USDT", analyzed)

    return asyncio.run(run())


def _signal_row(analyzed: pd.DataFrame, position: int) -> dict[str, Any]:
    return {
        name: bool(analyzed[name].iloc[position])
        for name in _SIGNALS
        if name in analyzed.columns
    }


def _per_candle_rows(source: str, frame: pd.DataFrame) -> list[dict[str, Any]]:
    """Recompute at every candle and keep the row each recomputation ends on."""

    return [
        _signal_row(_publish(source, frame.iloc[:stop]), -1)
        for stop in range(1, len(frame) + 1)
    ]


@pytest.mark.parametrize(
    ("label", "source"),
    [
        ("entry_only_fixture", ENTRY_ONLY_STRATEGY),
        ("entry_and_exit_fixture", entry_and_exit_strategy(3)),
        ("rolling_indicators", _ROLLING_STRATEGY),
    ],
)
def test_a_frame_wide_pass_publishes_the_per_candle_rows(label: str, source: str) -> None:
    frame = _canonical_frame()
    whole = _publish(source, frame)

    published = [_signal_row(whole, position) for position in range(len(frame))]

    assert published == _per_candle_rows(source, frame)


def test_the_toy_fixtures_signal_on_their_declared_candle() -> None:
    """The comparison above is only meaningful where the signals actually fire."""

    frame = _canonical_frame()

    whole = _publish(entry_and_exit_strategy(3), frame)
    rows = [_signal_row(whole, position) for position in range(len(frame))]

    assert [position for position, row in enumerate(rows) if row["enter_long"]] == [0]
    assert [position for position, row in enumerate(rows) if row["exit_long"]] == [2]


def test_a_callback_that_reduces_over_its_whole_frame_is_detected() -> None:
    """A non-causal callback must fail the comparison, or it proves nothing."""

    frame = _canonical_frame()
    whole = _publish(_LOOKAHEAD_STRATEGY, frame)

    published = [_signal_row(whole, position) for position in range(len(frame))]

    assert published != _per_candle_rows(_LOOKAHEAD_STRATEGY, frame)
