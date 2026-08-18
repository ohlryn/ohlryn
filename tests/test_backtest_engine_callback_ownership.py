"""Ownership contracts for the strategy callback working frame."""

from __future__ import annotations

import pytest
from _engine_backtest import _build, _EnterThenExitStrategy


class _InPlaceStrategy(_EnterThenExitStrategy):
    callback_frame_ids: list[int] = []

    async def calculate_indicators(self, pair, dataframe):
        type(self).callback_frame_ids.append(id(dataframe))
        dataframe["indicator"] = dataframe["close"].rolling(2).mean()
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        type(self).callback_frame_ids.append(id(dataframe))
        dataframe["enter_long"] = dataframe["indicator"].notna().astype(int)
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        type(self).callback_frame_ids.append(id(dataframe))
        dataframe["exit_long"] = 0
        return dataframe


def test_callbacks_extend_one_working_frame_in_place_and_in_order():
    strategy_cls = type("_InPlace", (_InPlaceStrategy,), {"callback_frame_ids": []})

    trades, _ = _build(strategy_cls, [100.0, 101.0, 102.0, 103.0]).run()

    assert len(set(strategy_cls.callback_frame_ids)) == 1
    assert len(trades) == 1


def test_raw_candle_mutation_is_rejected_before_the_run_publishes_artifacts():
    class RawMutatingStrategy(_EnterThenExitStrategy):
        async def calculate_indicators(self, pair, dataframe):
            # Keep a valid OHLC envelope so the retained-raw comparison, not
            # ordinary frame validation, is what rejects this mutation.
            dataframe.loc[:, "close"] = dataframe["close"] + 0.1
            return dataframe

    with pytest.raises(ValueError, match="preserve raw candle field close"):
        _build(RawMutatingStrategy, [100.0, 101.0, 102.0, 103.0]).run()
