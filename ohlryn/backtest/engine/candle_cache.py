"""Column-oriented numpy view of the analyzed frames the loop steps through.

The loop reads a handful of columns at one integer offset per candle. Holding
those columns as numpy arrays instead of stepping a DataFrame removes datetime
hashing and per-candle dict construction from the hot path.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

import numpy as np
import pandas as pd

_SIGNAL_COLS = ("enter_long", "enter_short", "exit_long", "exit_short")
#: The runtime-frame column marking a fill row added after a calendar's close.
AFTER_CLOSE = "_after_close"

Key = tuple[str, str]  # (pair, strategy_id)
IndicatorKey = tuple[str, str, tuple]  # (strategy_id, pair, set_key)


@dataclass
class CandleCache:
    """Pre-computed arrays giving O(1) candle access by step index."""

    n_steps: int

    # OHLC -- float64[n_steps]
    open: dict[Key, np.ndarray] = field(default_factory=dict)
    high: dict[Key, np.ndarray] = field(default_factory=dict)
    low: dict[Key, np.ndarray] = field(default_factory=dict)

    # Signals -- int8[n_steps], NaN read as 0
    enter_long: dict[Key, np.ndarray] = field(default_factory=dict)
    enter_short: dict[Key, np.ndarray] = field(default_factory=dict)
    exit_long: dict[Key, np.ndarray] = field(default_factory=dict)
    exit_short: dict[Key, np.ndarray] = field(default_factory=dict)

    # Entry tags -- object[n_steps]
    enter_tag: dict[Key, np.ndarray] = field(default_factory=dict)

    # Whether the pair has a candle at this step -- bool[n_steps]
    valid: dict[Key, np.ndarray] = field(default_factory=dict)

    # Index of the previous valid step -- int32[n_steps], -1 when there is none
    prev_valid: dict[Key, np.ndarray] = field(default_factory=dict)

    # Whether the step is a fill after its calendar closed -- bool[n_steps]
    # (``after_close_fill: immediate``), where the strategy acts anyway.
    after_close: dict[Key, np.ndarray] = field(default_factory=dict)

    # Indicator variants a parameter schedule switches between:
    # ind_key -> {column: array}
    indicator_cache: dict[IndicatorKey, dict[str, np.ndarray]] = field(default_factory=dict)

    def swap_key(self, key: Key, ind_key: IndicatorKey) -> None:
        """Point a live key at a cached indicator variant (schedule transition)."""
        ind = self.indicator_cache[ind_key]
        self.open[key] = ind["open"]
        self.high[key] = ind["high"]
        self.low[key] = ind["low"]
        self.enter_long[key] = ind["enter_long"]
        self.enter_short[key] = ind["enter_short"]
        self.exit_long[key] = ind["exit_long"]
        self.exit_short[key] = ind["exit_short"]
        self.enter_tag[key] = ind["enter_tag"]
        self.valid[key] = ind["valid"]
        self.prev_valid[key] = ind["prev_valid"]
        self.after_close[key] = ind["after_close"]


def _convert_df(
    df: pd.DataFrame, timestamps: list[datetime], n_steps: int
) -> dict[str, np.ndarray]:
    """Reindex one analyzed frame onto the run timeline and split it by column."""
    if df.empty:
        return {
            "open": np.full(n_steps, np.nan, dtype=np.float64),
            "high": np.full(n_steps, np.nan, dtype=np.float64),
            "low": np.full(n_steps, np.nan, dtype=np.float64),
            "enter_long": np.zeros(n_steps, dtype=np.int8),
            "enter_short": np.zeros(n_steps, dtype=np.int8),
            "exit_long": np.zeros(n_steps, dtype=np.int8),
            "exit_short": np.zeros(n_steps, dtype=np.int8),
            "enter_tag": np.empty(n_steps, dtype=object),
            "valid": np.zeros(n_steps, dtype=bool),
            "prev_valid": np.full(n_steps, -1, dtype=np.int32),
            "after_close": np.zeros(n_steps, dtype=bool),
        }

    reindexed = df.reindex(timestamps)

    # A step counts as valid when the pair actually has an open price there.
    open_arr = reindexed["open"].to_numpy(dtype=np.float64)
    valid_mask = ~np.isnan(open_arr)

    arrays: dict[str, np.ndarray] = {
        "open": open_arr,
        "high": reindexed["high"].to_numpy(dtype=np.float64),
        "low": reindexed["low"].to_numpy(dtype=np.float64),
    }

    for col in _SIGNAL_COLS:
        if col in reindexed.columns:
            arr = reindexed[col].to_numpy(dtype=np.float64)
            arr = np.where(np.isnan(arr), 0, arr).astype(np.int8)
        else:
            arr = np.zeros(n_steps, dtype=np.int8)
        arrays[col] = arr

    if "enter_tag" in reindexed.columns:
        tag_arr = reindexed["enter_tag"].to_numpy(dtype=object).copy()
        mask = pd.isna(tag_arr)
        tag_arr[mask] = None
    else:
        tag_arr = np.empty(n_steps, dtype=object)
    arrays["enter_tag"] = tag_arr

    # Previous valid index per step. Index 0 is never stepped onto as "current",
    # so it is excluded from the candidates -- the first step therefore has no
    # previous candle to read signals from.
    prev_valid = np.full(n_steps, -1, dtype=np.int32)
    last_valid = -1
    for i in range(1, n_steps):
        prev_valid[i] = last_valid
        if valid_mask[i]:
            last_valid = i

    arrays["valid"] = valid_mask
    arrays["prev_valid"] = prev_valid
    arrays["after_close"] = (
        reindexed[AFTER_CLOSE].fillna(False).to_numpy(dtype=bool)
        if AFTER_CLOSE in reindexed.columns
        else np.zeros(n_steps, dtype=bool)
    )

    return arrays


def build_candle_cache(
    dataframes: dict[Key, pd.DataFrame],
    timestamps: list[datetime],
    indicator_dfs: dict[IndicatorKey, pd.DataFrame] | None = None,
) -> CandleCache:
    """Convert analyzed frames into arrays aligned to the run timeline.

    Args:
        dataframes: {(pair, strategy_id): analyzed frame} the loop steps through.
        timestamps: the sorted union timeline of the run.
        indicator_dfs: {(strategy_id, pair, set_key): frame} indicator variants
            a parameter schedule switches between.
    """
    n_steps = len(timestamps)
    cache = CandleCache(n_steps=n_steps)

    for key, df in dataframes.items():
        arrays = _convert_df(df, timestamps, n_steps)
        cache.open[key] = arrays["open"]
        cache.high[key] = arrays["high"]
        cache.low[key] = arrays["low"]
        cache.enter_long[key] = arrays["enter_long"]
        cache.enter_short[key] = arrays["enter_short"]
        cache.exit_long[key] = arrays["exit_long"]
        cache.exit_short[key] = arrays["exit_short"]
        cache.enter_tag[key] = arrays["enter_tag"]
        cache.valid[key] = arrays["valid"]
        cache.prev_valid[key] = arrays["prev_valid"]
        cache.after_close[key] = arrays["after_close"]

    if indicator_dfs:
        for ind_key, df in indicator_dfs.items():
            cache.indicator_cache[ind_key] = _convert_df(df, timestamps, n_steps)

    return cache


__all__ = ["AFTER_CLOSE", "CandleCache", "build_candle_cache"]
