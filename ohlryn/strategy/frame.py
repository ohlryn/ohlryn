"""Frame helpers used by DataFrame strategies in backtest and live runs."""

from __future__ import annotations

import pandas as pd


def timeframe_to_minutes(timeframe: str) -> int:
    """Return the historical strategy duration in whole minutes."""

    amount = int(timeframe[:-1])
    unit = timeframe[-1]
    if unit == "y":
        scale = 60 * 60 * 24 * 365
    elif unit == "M":
        scale = 60 * 60 * 24 * 30
    elif unit == "w":
        scale = 60 * 60 * 24 * 7
    elif unit == "d":
        scale = 60 * 60 * 24
    elif unit == "h":
        scale = 60 * 60
    elif unit == "m":
        scale = 60
    elif unit == "s":
        scale = 1
    else:
        raise ValueError(f"timeframe unit {unit} is not supported")
    return amount * scale // 60


def merge_informative_pair(
    dataframe: pd.DataFrame,
    informative: pd.DataFrame,
    timeframe: str,
    timeframe_inf: str,
    ffill: bool = True,
    append_timeframe: bool = True,
    date_column: str = "date",
    suffix: str | None = None,
) -> pd.DataFrame:
    """Merge an informative frame once its candle has closed."""

    informative = informative.copy()
    minutes_inf = timeframe_to_minutes(timeframe_inf)
    minutes = timeframe_to_minutes(timeframe)
    if minutes == minutes_inf:
        informative["date_merge"] = informative[date_column]
    elif minutes < minutes_inf:
        if not informative.empty:
            if timeframe_inf == "1M":
                informative["date_merge"] = (
                    informative[date_column] + pd.offsets.MonthBegin(1)
                ) - pd.to_timedelta(minutes, "m")
            else:
                informative["date_merge"] = (
                    informative[date_column] + pd.to_timedelta(minutes_inf, "m")
                ) - pd.to_timedelta(minutes, "m")
        else:
            informative["date_merge"] = informative[date_column]
    else:
        raise ValueError(
            "Tried to merge a faster timeframe to a slower timeframe."
            "This would create new rows, and can throw off your regular indicators."
        )

    date_merge = "date_merge"
    if suffix and append_timeframe:
        raise ValueError("You can not specify `append_timeframe` as True and a `suffix`.")
    if append_timeframe:
        date_merge = f"date_merge_{timeframe_inf}"
        informative.columns = [f"{column}_{timeframe_inf}" for column in informative.columns]
    elif suffix:
        date_merge = f"date_merge_{suffix}"
        informative.columns = [f"{column}_{suffix}" for column in informative.columns]

    if ffill:
        dataframe = pd.merge_ordered(
            dataframe,
            informative,
            fill_method="ffill",
            left_on="date",
            right_on=date_merge,
            how="left",
        )
    else:
        dataframe = pd.merge(
            dataframe,
            informative,
            left_on="date",
            right_on=date_merge,
            how="left",
        )
    return dataframe.drop(date_merge, axis=1)


__all__ = ["merge_informative_pair", "timeframe_to_minutes"]
