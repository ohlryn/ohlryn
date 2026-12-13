"""Canonical pandas views over validated candle values."""

from __future__ import annotations

import numpy as np
import pandas as pd
from pandas.api.types import is_bool_dtype, is_numeric_dtype

from ohlryn.data.candles import CandleFrame

STRATEGY_CANDLE_COLUMNS = ("date", "open", "high", "low", "close", "volume")


def parse_dates(values: pd.Series) -> pd.Series:
    """``pd.to_datetime(values)``, skipped when the column already holds datetimes.

    Parsing a datetime column returns the same instants in the same dtype, but
    pandas still hashes every value deciding whether to cache the parse. A
    loaded or already-canonical column pays that on every validation, so it is
    returned as it is; callers derive new series from it and never write to it.

    Only a Series in numpy ``datetime64`` or pandas' tz-aware dtype is skipped.
    Anything else -- a pyarrow timestamp, which ``pd.to_datetime`` converts to
    numpy, or the frame a duplicated column name selects -- is parsed as before.
    """

    if isinstance(values, pd.Series):
        dtype = values.dtype
        if isinstance(dtype, pd.DatetimeTZDtype) or (
            isinstance(dtype, np.dtype) and dtype.kind == "M"
        ):
            return values
    return pd.to_datetime(values)


def to_strategy_frame(frame: CandleFrame) -> pd.DataFrame:
    """Project a CandleFrame into the stable strategy callback shape."""

    # Built from copies: the frame's columns are read-only and shared, and the
    # strategy owns what it is handed.
    result = pd.DataFrame(
        {
            "date": pd.to_datetime(frame.open_time, utc=True),
            **{name: getattr(frame, name).copy() for name in STRATEGY_CANDLE_COLUMNS[1:]},
        },
        columns=STRATEGY_CANDLE_COLUMNS,
    )
    result.index = pd.DatetimeIndex(result["date"])
    result.index.name = None
    return result


def empty_strategy_frame() -> pd.DataFrame:
    """Return an empty callback frame with the canonical columns and UTC index."""

    result = pd.DataFrame(columns=STRATEGY_CANDLE_COLUMNS)
    result["date"] = pd.to_datetime(result["date"], utc=True)
    result.index = pd.DatetimeIndex(result["date"])
    result.index.name = None
    return result


def validate_strategy_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Validate the stable candle portion of a possibly analyzed strategy frame."""

    if not isinstance(frame, pd.DataFrame):
        raise ValueError("strategy candle view must be a pandas DataFrame")
    if any(type(name) is not str for name in frame.columns):
        raise ValueError("strategy candle view column names must be exact strings")
    if not frame.columns.is_unique:
        raise ValueError("strategy candle view columns must be unique")
    missing = [name for name in STRATEGY_CANDLE_COLUMNS if name not in frame.columns]
    if missing:
        raise ValueError(f"strategy candle view requires column: {missing[0]}")
    result = frame.copy(deep=False)
    try:
        dates = parse_dates(result["date"])
    except (TypeError, ValueError) as exc:
        raise ValueError("strategy candle view date must contain UTC timestamps") from exc
    if dates.isna().any():
        raise ValueError("strategy candle view date must not contain missing values")
    if dates.dt.tz is None:
        raise ValueError("strategy candle view date must contain UTC timestamps")
    dates = dates.dt.tz_convert("UTC")
    index = pd.DatetimeIndex(result.index)
    if index.tz is None:
        raise ValueError("strategy candle view index must be timezone-aware UTC")
    index = index.tz_convert("UTC")
    if not index.equals(pd.DatetimeIndex(dates)):
        raise ValueError("strategy candle view index must match the date column")
    if not index.is_monotonic_increasing or not index.is_unique:
        raise ValueError("strategy candle view dates must be strictly ascending and unique")
    if not result.empty:
        for name in ("open", "high", "low", "close", "volume"):
            values = result[name]
            if (
                not is_numeric_dtype(values.dtype)
                or is_bool_dtype(values.dtype)
                or not np.isfinite(values.to_numpy()).all()
            ):
                raise ValueError(f"strategy candle view {name} must contain finite numbers")
        if (
            (result["high"] < result["low"]).any()
            or (result["low"] > result[["open", "close"]].min(axis=1)).any()
            or (result["high"] < result[["open", "close"]].max(axis=1)).any()
        ):
            raise ValueError("strategy candle view OHLC values must form a valid price envelope")
        if (result["volume"] < 0).any():
            raise ValueError("strategy candle view volume must not be negative")
    result["date"] = dates
    result.index = index
    result.index.name = None
    return result


__all__ = [
    "STRATEGY_CANDLE_COLUMNS",
    "empty_strategy_frame",
    "parse_dates",
    "to_strategy_frame",
    "validate_strategy_frame",
]
