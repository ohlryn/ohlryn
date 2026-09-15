from math import comb

import numpy as np
import pandas as pd

__all__ = (
    "atr",
    "sma",
    "ema",
    "wma",
    "hma",
    "t3",
    "vwma",
    "smma",
    "tema",
    "dema",
    "zlema",
    "kama",
    "natr",
    "alma",
    "trima",
    "swma",
    "sinma",
    "rma",
    "pwma",
    "linreg",
    "fwma",
    "chop",
    "macd",
    "rsi",
    "bollinger_bands",
    "stochastic",
    "dmi",
    "awesome_oscillator",
    "bear_power",
    "ultimate_oscillator",
    "momentum",
    "supertrend",
    "mpi",
    "fibonacci_bollinger_bands",
    "williams_percent_range",
    "stochastic_k",
    "linreg_channel",
    "efi",
    "stochastic_kd",
    "svapo",
    "vhf",
    "cti",
    "kdj",
    "kst",
    "pgo",
    "ppo",
    "psl",
    "pvo",
    "qqe",
    "roc",
    "rsx",
    "rvgi",
    "slope",
    "adx",
    "ker",
    "hl2",
    "hlc3",
    "hlcc4",
    "ohlc4",
    "avgdev",
    "heikin_ashi",
    "obv",
    "ad",
    "chaikin_oscillator",
    "cmf",
    "mfi",
    "vwap",
    "pvt",
    "nvi",
    "pvi",
    "rvol",
    "stdev",
    "variance",
    "correlation",
    "beta",
    "linreg_slope",
    "linreg_intercept",
    "linreg_angle",
    "tsf",
    "percentile",
    "percent_rank",
    "adr",
    "cvi",
    "mass_index",
    "rvi",
    "cci",
    "aroon",
    "trix",
    "tsi",
    "stochastic_rsi",
    "vortex",
    "cmo",
    "bop",
    "dpo",
    "adxr",
    "donchian",
    "keltner",
    "squeeze",
    "bull_power",
    "percent_b",
    "bandwidth",
    "zscore",
)


def _ema_with_sma_seed(values: np.ndarray, length: int) -> np.ndarray:
    result = np.full(values.shape, np.nan, dtype=float)
    valid = np.flatnonzero(~np.isnan(values))
    if len(valid) == 0:
        return result
    start = int(valid[0])
    seed_end = start + length
    if seed_end > len(values):
        return result
    result[seed_end - 1] = np.mean(values[start:seed_end])
    alpha = 2.0 / (length + 1.0)
    for index in range(seed_end, len(values)):
        result[index] = alpha * values[index] + (1.0 - alpha) * result[index - 1]
    return result


def _windows(values: pd.Series, length: int) -> np.ndarray:
    """Every rolling window of `values` as one 2-D view, oldest column first.

    Rows before the first full window are NaN, so the result lines up with the
    input and the reductions below can stay whole-array.
    """

    raw = values.to_numpy(dtype=float)
    if length > len(raw):
        return np.full((len(raw), length), np.nan)
    view = np.lib.stride_tricks.sliding_window_view(raw, length)
    return np.vstack([np.full((length - 1, length), np.nan), view])


def _mean_absolute_deviation(values: pd.Series, length: int) -> np.ndarray:
    windows = _windows(values, length)
    return np.abs(windows - windows.mean(axis=1, keepdims=True)).mean(axis=1)


def _weighted_mean(values: pd.Series, weights: np.ndarray, name: str | None = None) -> pd.Series:
    """A rolling mean under fixed weights, oldest first, as one matrix product."""

    normalized = weights / weights.sum()
    result = _windows(values, len(weights)) @ normalized
    return pd.Series(result, index=values.index, name=name)


def _symmetric_weights(length: int) -> np.ndarray:
    """Triangular weights that rise to the middle of the window and fall back."""

    rising = np.arange(1, (length + 1) // 2 + 1, dtype=float)
    return np.concatenate([rising, rising[::-1][length % 2 :]])


def _extremes(dataframe: pd.DataFrame, length: int) -> tuple[pd.Series, pd.Series]:
    """The highest high and the lowest low the window held."""

    return (
        dataframe["high"].rolling(window=length).max(),
        dataframe["low"].rolling(window=length).min(),
    )


def _position_in_range(source: pd.Series, highest: pd.Series, lowest: pd.Series) -> pd.Series:
    """Where `source` sits between two bounds, from 0 at the low to 100 at the high.

    A window whose bounds have met has no inside, so the reading is undefined
    rather than pinned to either end.
    """

    span = highest - lowest
    return 100 * (source - lowest) / span.where(span != 0)


def _efficiency_ratio(close: pd.Series, length: int) -> pd.Series:
    """How much of the distance travelled went in one direction.

    One over the window's straight-line move against the sum of its steps, so a
    clean trend approaches one and a round trip approaches zero.
    """

    direction = (close - close.shift(length)).abs()
    travelled = close.diff().abs().rolling(window=length).sum()
    return direction.div(travelled).where(travelled.ne(0), 0.0)


def _regression_sums(close: pd.Series, length: int) -> tuple[pd.Series, pd.Series]:
    """Least-squares slope and intercept, from rolling sums rather than a fit.

    Fitting each window separately made this the most expensive family in the
    module. The normal equations need only the four sums below, and a window's
    `sum(k * y)` follows from the same sum taken against the frame's own
    positions, shifted back to where the window starts.
    """

    positions = np.arange(length, dtype=float)
    sum_x = float(positions.sum())
    sum_xx = float((positions**2).sum())
    divisor = length * sum_xx - sum_x**2
    index = pd.Series(np.arange(len(close), dtype=float), index=close.index)
    sum_y = close.rolling(length).sum()
    # sum over the window of (global position * y), then rebased to window-local
    # positions by subtracting the window's own starting offset.
    sum_iy = (index * close).rolling(length).sum()
    start = index - (length - 1)
    sum_xy = sum_iy - start * sum_y
    slope = (length * sum_xy - sum_x * sum_y) / divisor
    intercept = (sum_y - slope * sum_x) / length
    return slope, intercept


def _true_range(dataframe: pd.DataFrame) -> pd.Series:
    """True range needs the previous close, so the first bar does not have one."""

    previous_close = dataframe["close"].shift(1)
    return (
        pd.DataFrame(
            {
                "high_low": dataframe["high"] - dataframe["low"],
                "high_close": (dataframe["high"] - previous_close).abs(),
                "low_close": (dataframe["low"] - previous_close).abs(),
            }
        )
        .max(axis=1)
        .where(previous_close.notna())
    )


def _wilder(values: pd.Series, length: int) -> pd.Series:
    """Wilder's smoothing: a simple mean seeds it, then each bar moves it 1/length."""

    raw = values.to_numpy(dtype=float)
    result = np.full(len(raw), np.nan, dtype=float)
    present = np.flatnonzero(~np.isnan(raw))
    if present.size == 0 or present[0] + length > len(raw):
        return pd.Series(result, index=values.index)
    start = int(present[0])
    result[start + length - 1] = raw[start : start + length].mean()
    for index in range(start + length, len(raw)):
        result[index] = result[index - 1] + (raw[index] - result[index - 1]) / length
    return pd.Series(result, index=values.index)


def atr(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    return _wilder(_true_range(dataframe), length).rename("atr")


def sma(dataframe: pd.DataFrame, length: int = 10) -> pd.Series:
    return dataframe["close"].rolling(window=length).mean().rename("sma")


def ema(dataframe: pd.DataFrame, length: int = 10) -> pd.Series:
    return dataframe["close"].ewm(span=length, adjust=False).mean().rename("ema")


def wma(dataframe: pd.DataFrame, length: int = 10) -> pd.Series:
    """Linearly weighted mean, and the one member of the family that stops.

    Its siblings resume once a missing close falls out of the window. This one
    does not: a gap in the input ends the series. That has been its behavior
    since the module was extracted and callers test for it, so it stays until
    somebody decides otherwise rather than because a refactor dropped it.
    """

    close = dataframe["close"]
    result = _weighted_mean(close, np.arange(1, length + 1, dtype=float), "wma")
    raw = close.to_numpy(dtype=float)
    if np.isnan(raw).any():
        result.iloc[int(np.flatnonzero(np.isnan(raw))[0]) :] = np.nan
    return result


def hma(dataframe: pd.DataFrame, length: int = 10) -> pd.Series:
    wma1 = wma(dataframe, length // 2) * 2
    wma2 = wma(dataframe, length)
    smoothing_length = int(round(np.sqrt(length)))
    weights = np.arange(1, smoothing_length + 1, dtype=float)
    return (
        (wma1 - wma2)
        .rolling(smoothing_length)
        .apply(
            lambda values: np.dot(values, weights) / weights.sum(),
            raw=True,
        )
        .rename("hma")
    )


def t3(dataframe: pd.DataFrame, length: int = 10, vfactor: float = 0.7) -> pd.Series:
    close = dataframe["close"].to_numpy(dtype=float)
    ema_values = [close]
    for _ in range(6):
        ema_values.append(_ema_with_sma_seed(ema_values[-1], length))
    c1 = -(vfactor**3)
    c2 = 3 * vfactor**2 + 3 * vfactor**3
    c3 = -6 * vfactor**2 - 3 * vfactor - 3 * vfactor**3
    c4 = 1 + 3 * vfactor + 3 * vfactor**2 + vfactor**3
    result = c1 * ema_values[6] + c2 * ema_values[5] + c3 * ema_values[4] + c4 * ema_values[3]
    return pd.Series(result, index=dataframe.index, name="t3")


def vwma(dataframe: pd.DataFrame, length: int = 10) -> pd.Series:
    volume_weighted_price = dataframe["close"] * dataframe["volume"]
    return (
        volume_weighted_price.rolling(window=length).sum()
        / dataframe["volume"].rolling(window=length).sum()
    ).rename("vwma")


def smma(dataframe: pd.DataFrame, length: int = 10) -> pd.Series:
    return dataframe["close"].ewm(alpha=1 / length, adjust=False).mean().rename("smma")


def tema(dataframe: pd.DataFrame, length: int = 10) -> pd.Series:
    ema1 = dataframe["close"].ewm(span=length, adjust=False).mean()
    ema2 = ema1.ewm(span=length, adjust=False).mean()
    ema3 = ema2.ewm(span=length, adjust=False).mean()
    return (3 * ema1 - 3 * ema2 + ema3).rename("tema")


def dema(dataframe: pd.DataFrame, length: int = 10) -> pd.Series:
    ema1 = dataframe["close"].ewm(span=length, adjust=False).mean()
    ema2 = ema1.ewm(span=length, adjust=False).mean()
    return (2 * ema1 - ema2).rename("dema")


def zlema(dataframe: pd.DataFrame, length: int = 10) -> pd.Series:
    lag = (length - 1) // 2
    price = 2 * dataframe["close"] - dataframe["close"].shift(lag)
    return price.ewm(span=length, adjust=False).mean().rename("zlema")


def kama(
    dataframe: pd.DataFrame, length: int = 10, fast_length: int = 2, slow_length: int = 30
) -> pd.Series:
    er = _efficiency_ratio(dataframe["close"], length)
    fast_alpha = 2 / (fast_length + 1)
    slow_alpha = 2 / (slow_length + 1)
    sc = (er * (fast_alpha - slow_alpha) + slow_alpha) ** 2
    if len(dataframe) <= length:
        return pd.Series(index=dataframe.index, dtype=float, name="kama")
    close = dataframe["close"].to_numpy(dtype=float)
    constants = sc.to_numpy(dtype=float)
    result = np.full(len(close), np.nan, dtype=float)
    previous = close[length - 1]
    for i in range(length, len(close)):
        previous = previous + constants[i] * (close[i] - previous)
        result[i] = previous
    return pd.Series(result, index=dataframe.index, name="kama")


def natr(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    close = dataframe["close"]
    return (100.0 * atr(dataframe, length) / close.where(close != 0)).rename("natr")


def alma(
    dataframe: pd.DataFrame, length: int = 10, offset: float = 0.85, sigma: float = 6
) -> pd.Series:
    m = int(offset * (length - 1))
    s = length / sigma
    weights = np.exp(-((np.arange(length, dtype=float) - m) ** 2) / (2 * s * s))
    return _weighted_mean(dataframe["close"], weights, "alma")


def trima(dataframe: pd.DataFrame, length: int = 10) -> pd.Series:
    if length % 2 == 0:
        half_length = length // 2
        sma1 = dataframe["close"].rolling(window=half_length).mean()
        return sma1.rolling(window=half_length + 1).mean().rename("trima")
    half_length = (length + 1) // 2
    sma1 = dataframe["close"].rolling(window=half_length).mean()
    return sma1.rolling(window=half_length).mean().rename("trima")


def swma(dataframe: pd.DataFrame, length: int = 10) -> pd.Series:
    return _weighted_mean(
        dataframe["close"], np.sin(np.arange(1, length + 1) * np.pi / (length + 1)), "swma"
    )


def sinma(dataframe: pd.DataFrame, length: int = 10) -> pd.Series:
    return _weighted_mean(
        dataframe["close"], np.sin(np.arange(1, length + 1) * (np.pi / 2) / length), "sinma"
    )


def rma(dataframe: pd.DataFrame, length: int = 10) -> pd.Series:
    alpha = 1.0 / length
    return dataframe["close"].ewm(alpha=alpha, adjust=False).mean().rename("rma")


def pwma(dataframe: pd.DataFrame, length: int = 10) -> pd.Series:
    return _weighted_mean(
        dataframe["close"],
        np.array([comb(length - 1, k) for k in range(length)], dtype=float),
        "pwma",
    )


def linreg(dataframe: pd.DataFrame, length: int = 10) -> pd.Series:
    slope, intercept = _regression_sums(dataframe["close"], length)
    return (intercept + slope * (length - 1)).rename("linreg")


def fwma(dataframe: pd.DataFrame, length: int = 10) -> pd.Series:
    def fibonacci_weights(n):
        fib = [1, 1]
        for i in range(2, n):
            fib.append(fib[i - 1] + fib[i - 2])
        return np.array(fib[-n:])

    return _weighted_mean(dataframe["close"], fibonacci_weights(length).astype(float), "fwma")


def chop(
    dataframe: pd.DataFrame,
    length: int = 14,
    atr_length: int = 1,
    ln: bool = False,
    scalar: float = 100,
) -> pd.Series:
    high, low = dataframe["high"], dataframe["low"]
    diff = high.rolling(length).max() - low.rolling(length).min()
    atr_sum = _true_range(dataframe).rolling(window=atr_length).mean().rolling(length).sum()
    if ln:
        result = scalar * (np.log(atr_sum) - np.log(diff)) / np.log(length)
    else:
        result = scalar * (np.log10(atr_sum) - np.log10(diff)) / np.log10(length)
    return result.rename("chop")


def macd(
    dataframe: pd.DataFrame,
    fast_length: int = 12,
    slow_length: int = 26,
    signal_length: int = 9,
) -> pd.DataFrame:
    fast_ema = dataframe["close"].ewm(span=fast_length, adjust=False).mean()
    slow_ema = dataframe["close"].ewm(span=slow_length, adjust=False).mean()
    macd_line = fast_ema - slow_ema
    signal_line = macd_line.ewm(span=signal_length, adjust=False).mean()
    histogram = macd_line - signal_line
    return pd.DataFrame(
        {"macd": macd_line, "signal": signal_line, "histogram": histogram}, index=dataframe.index
    )


def rsi(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    change = dataframe["close"].diff()
    gain = _wilder(change.clip(lower=0), length)
    loss = _wilder((-change).clip(lower=0), length)
    result = 100 - 100 / (1 + gain / loss)
    # Gains with no losses is an unbounded ratio the definition sends to 100.
    # No movement either way is not an extreme reading, it is no reading.
    result = result.mask((loss == 0) & (gain > 0), 100.0)
    return result.mask((loss == 0) & (gain == 0)).rename("rsi")


def bollinger_bands(
    dataframe: pd.DataFrame, length: int = 20, multiplier: float = 2
) -> pd.DataFrame:
    basis = dataframe["close"].rolling(window=length).mean()
    deviation = dataframe["close"].rolling(length).std(ddof=0)
    return pd.DataFrame(
        {
            "upper": basis + deviation * multiplier,
            "middle": basis,
            "lower": basis - deviation * multiplier,
        },
        index=dataframe.index,
    )


def stochastic(
    dataframe: pd.DataFrame,
    k_length: int = 14,
    d_length: int = 3,
    smooth_k: int = 1,
    stoch_type: str = "fast",
) -> pd.DataFrame:
    highest, lowest = _extremes(dataframe, k_length)
    raw_k = _position_in_range(dataframe["close"], highest, lowest)
    fast_k = raw_k
    fast_d = fast_k.rolling(window=d_length).mean()
    if stoch_type.lower() == "fast":
        return pd.DataFrame({"fast_k": fast_k, "fast_d": fast_d}, index=dataframe.index)
    slow_k = raw_k.rolling(window=3).mean()
    slow_d = slow_k.rolling(window=d_length).mean()
    if stoch_type.lower() == "slow":
        return pd.DataFrame({"slow_k": slow_k, "slow_d": slow_d}, index=dataframe.index)
    full_k = raw_k.rolling(window=smooth_k).mean()
    full_d = full_k.rolling(window=d_length).mean()
    if stoch_type.lower() == "full":
        return pd.DataFrame({"full_k": full_k, "full_d": full_d}, index=dataframe.index)
    return pd.DataFrame(
        {
            "fast_k": fast_k,
            "fast_d": fast_d,
            "slow_k": slow_k,
            "slow_d": slow_d,
            "full_k": full_k,
            "full_d": full_d,
        },
        index=dataframe.index,
    )


def dmi(dataframe: pd.DataFrame, length: int = 14) -> pd.DataFrame:
    """Wilder's directional pair -- the same two columns `adx` reports."""

    return adx(dataframe, length)[["plus_di", "minus_di"]]


def awesome_oscillator(
    dataframe: pd.DataFrame, fast_length: int = 5, slow_length: int = 34
) -> pd.Series:
    median_price = (dataframe["high"] + dataframe["low"]) / 2
    fast_sma = median_price.rolling(window=fast_length).mean()
    slow_sma = median_price.rolling(window=slow_length).mean()
    return (fast_sma - slow_sma).rename("awesome_oscillator")


def bear_power(dataframe: pd.DataFrame, length: int = 13) -> pd.Series:
    ema = dataframe["close"].ewm(span=length, adjust=False).mean()
    return (dataframe["low"] - ema).rename("bear_power")


def ultimate_oscillator(
    dataframe: pd.DataFrame,
    length_1: int = 7,
    length_2: int = 14,
    length_3: int = 28,
    weight_1: int = 4,
    weight_2: int = 2,
    weight_3: int = 1,
) -> pd.Series:
    close = dataframe["close"]
    low = dataframe["low"]
    tr = _true_range(dataframe)
    bp = close - pd.DataFrame({"low": low, "prev_close": close.shift(1)}).min(axis=1)
    avg1 = bp.rolling(window=length_1).sum() / tr.rolling(window=length_1).sum()
    avg2 = bp.rolling(window=length_2).sum() / tr.rolling(window=length_2).sum()
    avg3 = bp.rolling(window=length_3).sum() / tr.rolling(window=length_3).sum()
    uo = (
        100
        * (weight_1 * avg1 + weight_2 * avg2 + weight_3 * avg3)
        / (weight_1 + weight_2 + weight_3)
    )
    return uo.rename("ultimate_oscillator")


def momentum(dataframe: pd.DataFrame, length: int = 10) -> pd.Series:
    return (dataframe["close"] - dataframe["close"].shift(length)).rename("momentum")


def supertrend(dataframe: pd.DataFrame, length: int = 10, multiplier: float = 3.0) -> pd.DataFrame:
    high = dataframe["high"].to_numpy(dtype=float)
    low = dataframe["low"].to_numpy(dtype=float)
    close = dataframe["close"].to_numpy(dtype=float)
    atr_values = atr(dataframe=dataframe, length=length).to_numpy(dtype=float)
    hl2 = (high + low) / 2
    basic_up = hl2 + atr_values * multiplier
    basic_dn = hl2 - atr_values * multiplier
    upper = np.full(len(close), np.nan, dtype=float)
    lower = np.full(len(close), np.nan, dtype=float)
    uptrend = np.zeros(len(close), dtype=bool)
    started = np.zeros(len(close), dtype=bool)
    supertrend_values = np.full(len(close), np.nan, dtype=float)
    valid = np.flatnonzero(~np.isnan(atr_values))
    if len(valid) == 0:
        return pd.DataFrame(
            {
                "upper": upper,
                "lower": lower,
                "in_uptrend": pd.Series(pd.NA, index=dataframe.index, dtype="boolean"),
                "supertrend": supertrend_values,
            },
            index=dataframe.index,
        )
    start = int(valid[0])
    upper[start] = basic_up[start]
    lower[start] = basic_dn[start]
    uptrend[start] = True
    started[start] = True
    supertrend_values[start] = lower[start]
    for i in range(start + 1, len(close)):
        if basic_up[i] < upper[i - 1] or close[i - 1] > upper[i - 1]:
            upper[i] = basic_up[i]
        else:
            upper[i] = upper[i - 1]
        if basic_dn[i] > lower[i - 1] or close[i - 1] < lower[i - 1]:
            lower[i] = basic_dn[i]
        else:
            lower[i] = lower[i - 1]
        started[i] = True
        if uptrend[i - 1]:
            if close[i] < lower[i]:
                uptrend[i] = False
                supertrend_values[i] = upper[i]
            else:
                uptrend[i] = True
                supertrend_values[i] = lower[i]
        elif close[i] > upper[i]:
            uptrend[i] = True
            supertrend_values[i] = lower[i]
        else:
            uptrend[i] = False
            supertrend_values[i] = upper[i]
    # Before the first bar ATR covers there is no trend, which is a third state
    # the nullable dtype can carry and a plain bool array cannot.
    in_uptrend = pd.array(uptrend, dtype="boolean")
    in_uptrend[~started] = pd.NA
    return pd.DataFrame(
        {
            "upper": upper,
            "lower": lower,
            "in_uptrend": in_uptrend,
            "supertrend": supertrend_values,
        },
        index=dataframe.index,
    )


def mpi(dataframe: pd.DataFrame, volume_length: int = 14, price_length: int = 14) -> pd.Series:
    price_change = dataframe["close"].pct_change() * 100
    avg_volume = dataframe["volume"].rolling(window=volume_length).mean()
    relative_volume = dataframe["volume"] / avg_volume
    pressure = price_change * relative_volume
    return pressure.rolling(window=price_length).mean().rename("mpi")


def fibonacci_bollinger_bands(
    dataframe: pd.DataFrame, length: int = 200, multiplier: float = 3.0
) -> pd.DataFrame:
    def volume_weighted(price, volume, window):
        return (price * volume).rolling(window=window).sum() / volume.rolling(window=window).sum()

    hlc3 = (dataframe["high"] + dataframe["low"] + dataframe["close"]) / 3
    basis = volume_weighted(hlc3, dataframe["volume"], length)
    deviation = multiplier * hlc3.rolling(window=length).std(ddof=0)
    fib_levels = [0.236, 0.382, 0.5, 0.618, 0.764, 1]
    upper_bands = {f"upper_{int(level * 1000)}": basis + level * deviation for level in fib_levels}
    lower_bands = {f"lower_{int(level * 1000)}": basis - level * deviation for level in fib_levels}
    bands = {**upper_bands, **lower_bands, "hlc3": hlc3, "basis": basis, "deviation": deviation}
    return pd.DataFrame(bands, index=dataframe.index)


def williams_percent_range(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    highest, lowest = _extremes(dataframe, length)
    # The same position the stochastic reports, read from the top down.
    return (_position_in_range(dataframe["close"], highest, lowest) - 100).rename(
        "williams_percent_range"
    )


def stochastic_k(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    highest, lowest = _extremes(dataframe, length)
    return _position_in_range(dataframe["close"], highest, lowest).rename("stochastic_k")


def linreg_channel(
    dataframe: pd.DataFrame,
    length: int = 30,
    multiplier_1: float = 0.5,
    multiplier_2: float = 1.0,
    multiplier_3: float = 1.5,
) -> pd.DataFrame:
    close = dataframe["close"]
    slope, intercept = _regression_sums(close, length)
    lr = intercept + slope * (length - 1)
    # Residual spread about a fitted line is the series' own spread less the part
    # the line explains, so the windows do not have to be walked a second time.
    spread_x = (length**2 - 1) / 12.0
    residual = close.rolling(length).var(ddof=0) - slope**2 * spread_x
    stdev = np.sqrt(residual.clip(lower=0))
    return pd.DataFrame(
        {
            "upper_1": lr + multiplier_1 * stdev,
            "lower_1": lr - multiplier_1 * stdev,
            "upper_2": lr + multiplier_2 * stdev,
            "lower_2": lr - multiplier_2 * stdev,
            "upper_3": lr + multiplier_3 * stdev,
            "lower_3": lr - multiplier_3 * stdev,
        },
        index=dataframe.index,
    )


def efi(
    dataframe: pd.DataFrame, length: int = 13, mamode: str = "ema", drift: int = 1
) -> pd.Series:
    close, volume = (dataframe["close"], dataframe["volume"])
    pv_diff = close.diff(drift) * volume
    if mamode == "sma":
        result = pv_diff.rolling(window=length).mean()
    else:
        result = pv_diff.ewm(span=length, adjust=False).mean()
    return result.rename("efi")


def stochastic_kd(
    dataframe: pd.DataFrame, k_length: int = 14, d_length: int = 3, smooth_k: int = 1
) -> pd.DataFrame:
    highest, lowest = _extremes(dataframe, k_length)
    k = _position_in_range(dataframe["close"], highest, lowest)
    k_smooth = k.rolling(window=smooth_k).mean()
    d = k_smooth.rolling(window=d_length).mean()
    return pd.DataFrame({"k": k_smooth, "d": d}, index=dataframe.index)


def svapo(
    dataframe: pd.DataFrame,
    length: int = 8,
    cutoff: float = 1,
    upper_multiplier: float = 1.5,
    lower_multiplier: float = 1.3,
    stdev_length: int = 100,
) -> pd.DataFrame:
    def calc_tema(s, window):
        ema1 = s.ewm(span=window, adjust=False).mean()
        ema2 = ema1.ewm(span=window, adjust=False).mean()
        ema3 = ema2.ewm(span=window, adjust=False).mean()
        return 3 * (ema1 - ema2) + ema3

    def calc_OR2(x):
        return x | x.shift(1)

    ha_open = (
        dataframe[["open", "high", "low", "close"]].mean(axis=1).shift(1)
        + dataframe["open"].shift(1)
    ) / 2
    ha_cl = (
        dataframe[["open", "high", "low", "close"]].mean(axis=1)
        + ha_open
        + dataframe[["high", "open"]].max(axis=1)
        + dataframe[["low", "open"]].min(axis=1)
    ) / 4
    ha_c = calc_tema(ha_cl, round(length / 1.6))
    vma = dataframe["volume"].rolling(window=length * 5).mean()
    vave = vma.shift(1)
    vmax = 2 * vave
    vc = dataframe["volume"].where(dataframe["volume"] < vmax, vmax)
    vtr = calc_tema(_regression_sums(dataframe["volume"], length)[0].dropna(), length)
    condition1 = (ha_c > ha_c.shift(1) * (1 + cutoff / 1000)) & calc_OR2(vtr >= vtr.shift(1))
    condition2 = (ha_c < ha_c.shift(1) * (1 - cutoff / 1000)) & calc_OR2(vtr < vtr.shift(1))
    svapo_sum = vc.where(condition1, -vc.where(condition2, 0)).rolling(window=length).sum()
    svapo_line = calc_tema(svapo_sum / (vave + 1), length)
    upper = svapo_line.rolling(window=stdev_length).std() * upper_multiplier
    lower = -svapo_line.rolling(window=stdev_length).std() * lower_multiplier
    return pd.DataFrame(
        {"svapo": svapo_line, "upper": upper, "lower": lower},
        index=dataframe.index,
    )


def vhf(dataframe: pd.DataFrame, length: int = 28) -> pd.Series:
    close = dataframe["close"]
    travelled = close.diff().abs().rolling(window=length).sum()
    spanned = close.rolling(window=length).max() - close.rolling(window=length).min()
    return (spanned / travelled.where(travelled != 0)).rename("vhf")


def cti(dataframe: pd.DataFrame, length: int = 12) -> pd.Series:
    close = dataframe["close"]
    positions = np.arange(length, dtype=float)
    spread_x = float(((positions - positions.mean()) ** 2).sum())
    index = pd.Series(np.arange(len(close), dtype=float), index=close.index)
    sum_y = close.rolling(length).sum()
    sum_yy = (close * close).rolling(length).sum()
    sum_xy = (index * close).rolling(length).sum() - (index - (length - 1)) * sum_y
    covariance = sum_xy - positions.mean() * sum_y
    spread_y = sum_yy - sum_y**2 / length
    denominator = np.sqrt(spread_x * spread_y)
    return (covariance / denominator.where(denominator > 0)).rename("cti")


def kdj(dataframe: pd.DataFrame, length: int = 9, signal_length: int = 3) -> pd.DataFrame:
    highest, lowest = _extremes(dataframe, length)
    rsv = _position_in_range(dataframe["close"], highest, lowest)
    k = rsv.ewm(alpha=1 / signal_length, adjust=False).mean()
    d = k.ewm(alpha=1 / signal_length, adjust=False).mean()
    j = 3 * k - 2 * d
    return pd.DataFrame({"k": k, "d": d, "j": j}, index=dataframe.index)


def kst(
    dataframe: pd.DataFrame,
    roc_length_1: int = 10,
    roc_length_2: int = 15,
    roc_length_3: int = 20,
    roc_length_4: int = 30,
    sma_length_1: int = 10,
    sma_length_2: int = 10,
    sma_length_3: int = 10,
    sma_length_4: int = 15,
    signal_length: int = 9,
) -> pd.DataFrame:
    close = dataframe["close"]

    def rate_of_change(series, window):
        return (series / series.shift(window) - 1) * 100

    rocma1 = rate_of_change(close, roc_length_1).rolling(sma_length_1).mean()
    rocma2 = rate_of_change(close, roc_length_2).rolling(sma_length_2).mean()
    rocma3 = rate_of_change(close, roc_length_3).rolling(sma_length_3).mean()
    rocma4 = rate_of_change(close, roc_length_4).rolling(sma_length_4).mean()
    kst_line = rocma1 + 2 * rocma2 + 3 * rocma3 + 4 * rocma4
    signal_line = kst_line.rolling(signal_length).mean()
    return pd.DataFrame({"kst": kst_line, "signal": signal_line}, index=dataframe.index)


def pgo(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    close = dataframe["close"]
    sma = close.rolling(window=length).mean()
    atr = _true_range(dataframe).ewm(span=length, adjust=False).mean()
    return ((close - sma) / atr).rename("pgo")


def ppo(
    dataframe: pd.DataFrame,
    fast_length: int = 12,
    slow_length: int = 26,
    signal_length: int = 9,
    scalar: float = 100,
    mamode: str = "ema",
) -> pd.DataFrame:
    close = dataframe["close"]
    if mamode.lower() == "sma":
        fast_ma = close.rolling(window=fast_length).mean()
        slow_ma = close.rolling(window=slow_length).mean()
    elif mamode.lower() == "ema":
        fast_ma = close.ewm(span=fast_length, adjust=False).mean()
        slow_ma = close.ewm(span=slow_length, adjust=False).mean()
    else:
        raise ValueError("mamode must be either 'sma' or 'ema'")
    ppo_line = scalar * (fast_ma - slow_ma) / slow_ma
    signal_line = ppo_line.ewm(span=signal_length, adjust=False).mean()
    histogram = ppo_line - signal_line
    return pd.DataFrame(
        {"ppo": ppo_line, "signal": signal_line, "histogram": histogram}, index=dataframe.index
    )


def psl(
    dataframe: pd.DataFrame, length: int = 12, scalar: float = 100, drift: int = 1
) -> pd.Series:
    change = dataframe["close"].diff(drift)
    rising = (change > 0).astype(float).where(change.notna())
    return (scalar * rising.rolling(length).sum() / length).rename("psl")


def pvo(
    dataframe: pd.DataFrame,
    fast_length: int = 12,
    slow_length: int = 26,
    signal_length: int = 9,
    scalar: float = 100,
) -> pd.DataFrame:
    volume = dataframe["volume"]
    fastma = volume.ewm(span=fast_length, adjust=False).mean()
    slowma = volume.ewm(span=slow_length, adjust=False).mean()
    pvo_line = scalar * (fastma - slowma) / slowma
    signal_line = pvo_line.ewm(span=signal_length, adjust=False).mean()
    histogram = pvo_line - signal_line
    return pd.DataFrame(
        {"pvo": pvo_line, "signal": signal_line, "histogram": histogram}, index=dataframe.index
    )


def qqe(
    dataframe: pd.DataFrame,
    length: int = 14,
    smooth_length: int = 5,
    factor: float = 4.236,
    mamode: str = "ema",
    drift: int = 1,
) -> pd.DataFrame:
    """Wilder's smoothed RSI inside a band that ratchets rather than one that floats.

    The band only ever tightens while price stays on its side of it, which is
    what makes the crossing meaningful: a loose band would be re-crossed on
    noise. `trend` flips on a crossing and holds between them, so an upward
    crossing and a downward one cannot both read as the same direction.
    """

    rsi_ = rsi(dataframe, length)
    if mamode.lower() == "ema":
        rsi_ma = rsi_.ewm(span=smooth_length, adjust=False).mean()
    else:
        rsi_ma = rsi_.rolling(window=smooth_length).mean()
    wilders_length = 2 * length - 1
    smoothed = rsi_ma.diff(drift).abs().ewm(span=wilders_length, adjust=False).mean()
    dar = factor * smoothed.ewm(span=wilders_length, adjust=False).mean()

    values = rsi_ma.to_numpy(dtype=float)
    widths = dar.to_numpy(dtype=float)
    size = len(values)
    lower = np.full(size, np.nan, dtype=float)
    upper = np.full(size, np.nan, dtype=float)
    trend = np.full(size, np.nan, dtype=float)
    qqe_line = np.full(size, np.nan, dtype=float)

    previous_lower = previous_upper = previous_value = np.nan
    previous_trend = 1.0
    for index in range(size):
        value, width = values[index], widths[index]
        if np.isnan(value) or np.isnan(width):
            continue
        new_lower, new_upper = value - width, value + width
        if np.isnan(previous_value):
            lower[index], upper[index], trend[index] = new_lower, new_upper, 1.0
        else:
            lower[index] = (
                max(previous_lower, new_lower)
                if previous_value > previous_lower and value > previous_lower
                else new_lower
            )
            upper[index] = (
                min(previous_upper, new_upper)
                if previous_value < previous_upper and value < previous_upper
                else new_upper
            )
            if value > previous_upper:
                trend[index] = 1.0
            elif value < previous_lower:
                trend[index] = -1.0
            else:
                trend[index] = previous_trend
        qqe_line[index] = lower[index] if trend[index] == 1.0 else upper[index]
        previous_lower, previous_upper = lower[index], upper[index]
        previous_trend, previous_value = trend[index], value

    return pd.DataFrame(
        {
            "qqe": qqe_line,
            "rsi": rsi_,
            "rsi_ma": rsi_ma,
            "upper": upper,
            "lower": lower,
            "trend": trend,
        },
        index=dataframe.index,
    )


def roc(dataframe: pd.DataFrame, length: int = 10, scalar: float = 100) -> pd.Series:
    close = dataframe["close"]
    return (scalar * (close - close.shift(length)) / close.shift(length)).rename("roc")


def rsx(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    close = dataframe["close"].to_numpy(dtype=float)
    values = np.full(len(close), np.nan, dtype=float)
    f0, f8, f10, f18, f20, f28, f30, f38 = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    f40, f48, f50, f58, f60, f68, f70, f78 = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    f80, f88, f90 = (0.0, 0.0, 0.0)
    for i in range(length - 1, len(close)):
        if f90 == 0:
            f90 = 1.0
            f0 = 0.0
            f88 = max(length - 1.0, 5.0)
            f8 = 100.0 * close[i]
            f18 = 3.0 / (length + 2.0)
            f20 = 1.0 - f18
        else:
            if f88 <= f90:
                f90 = f88 + 1
            else:
                f90 += 1
            f10 = f8
            f8 = 100 * close[i]
            v8 = f8 - f10
            f28 = f20 * f28 + f18 * v8
            f30 = f18 * f28 + f20 * f30
            vC = 1.5 * f28 - 0.5 * f30
            f38 = f20 * f38 + f18 * vC
            f40 = f18 * f38 + f20 * f40
            v10 = 1.5 * f38 - 0.5 * f40
            f48 = f20 * f48 + f18 * v10
            f50 = f18 * f48 + f20 * f50
            v14 = 1.5 * f48 - 0.5 * f50
            f58 = f20 * f58 + f18 * abs(v8)
            f60 = f18 * f58 + f20 * f60
            v18 = 1.5 * f58 - 0.5 * f60
            f68 = f20 * f68 + f18 * v18
            f70 = f18 * f68 + f20 * f70
            v1C = 1.5 * f68 - 0.5 * f70
            f78 = f20 * f78 + f18 * v1C
            f80 = f18 * f78 + f20 * f80
            v20 = 1.5 * f78 - 0.5 * f80
            if f88 >= f90 and f8 != f10:
                f0 = 1.0
            if f88 == f90 and f0 == 0.0:
                f90 = 0.0
        if f88 < f90 and v20 > 1e-10:
            v4 = (v14 / v20 + 1.0) * 50.0
            values[i] = max(0.0, min(100.0, v4))
    return pd.Series(values, index=dataframe.index, name="rsx")


def rvgi(dataframe: pd.DataFrame, length: int = 14, swma_length: int = 4) -> pd.DataFrame:
    open_ = dataframe["open"]
    high = dataframe["high"]
    low = dataframe["low"]
    close = dataframe["close"]

    weights = _symmetric_weights(swma_length)

    def weighted(series, window):
        return _weighted_mean(series, weights)

    close_open_range = close - open_
    high_low_range = high - low
    numerator = weighted(close_open_range, swma_length).rolling(length).sum()
    denominator = weighted(high_low_range, swma_length).rolling(length).sum()
    rvgi_line = numerator / denominator
    signal_line = weighted(rvgi_line, swma_length)
    return pd.DataFrame({"rvgi": rvgi_line, "signal": signal_line}, index=dataframe.index)


def slope(
    dataframe: pd.DataFrame, length: int = 1, as_angle: bool = False, to_degrees: bool = False
) -> pd.Series:
    close = dataframe["close"]
    slope_line = close.diff(length) / length
    if as_angle:
        slope_line = np.arctan(slope_line)
        if to_degrees:
            slope_line = np.degrees(slope_line)
    return slope_line.rename("slope")


def adx(dataframe: pd.DataFrame, length: int = 14) -> pd.DataFrame:
    high = dataframe["high"].to_numpy(dtype=float)
    low = dataframe["low"].to_numpy(dtype=float)
    close = dataframe["close"].to_numpy(dtype=float)
    size = len(dataframe)
    plus_di = np.full(size, np.nan, dtype=float)
    minus_di = np.full(size, np.nan, dtype=float)
    adx_values = np.full(size, np.nan, dtype=float)
    if size <= length:
        return pd.DataFrame(
            {"adx": adx_values, "plus_di": plus_di, "minus_di": minus_di},
            index=dataframe.index,
        )

    true_range = np.full(size, np.nan, dtype=float)
    true_range[1:] = np.maximum(
        high[1:] - low[1:],
        np.maximum(np.abs(high[1:] - close[:-1]), np.abs(low[1:] - close[:-1])),
    )
    up_move = high[1:] - high[:-1]
    down_move = low[:-1] - low[1:]
    plus_dm = np.zeros(size, dtype=float)
    minus_dm = np.zeros(size, dtype=float)
    plus_dm[1:] = np.where((up_move > down_move) & (up_move > 0), up_move, 0)
    minus_dm[1:] = np.where((down_move > up_move) & (down_move > 0), down_move, 0)

    smoothed_tr = np.sum(true_range[1:length])
    smoothed_plus_dm = np.sum(plus_dm[1:length])
    smoothed_minus_dm = np.sum(minus_dm[1:length])
    dx = np.full(size, np.nan, dtype=float)
    for index in range(length, size):
        smoothed_tr = smoothed_tr - smoothed_tr / length + true_range[index]
        smoothed_plus_dm = smoothed_plus_dm - smoothed_plus_dm / length + plus_dm[index]
        smoothed_minus_dm = smoothed_minus_dm - smoothed_minus_dm / length + minus_dm[index]
        if smoothed_tr == 0:
            plus_di[index] = 0
            minus_di[index] = 0
            dx[index] = 0
            continue
        plus_di[index] = 100 * smoothed_plus_dm / smoothed_tr
        minus_di[index] = 100 * smoothed_minus_dm / smoothed_tr
        sum_di = plus_di[index] + minus_di[index]
        dx[index] = 0 if sum_di == 0 else 100 * abs(plus_di[index] - minus_di[index]) / sum_di

    first_adx = 2 * length - 1
    if size > first_adx:
        adx_values[first_adx] = np.nanmean(dx[length : first_adx + 1])
        for index in range(first_adx + 1, size):
            if np.isnan(dx[index]):
                adx_values[index] = adx_values[index - 1]
            else:
                adx_values[index] = (adx_values[index - 1] * (length - 1) + dx[index]) / length

    return pd.DataFrame(
        {"adx": adx_values, "plus_di": plus_di, "minus_di": minus_di},
        index=dataframe.index,
    )


def ker(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    return _efficiency_ratio(dataframe["close"], length).clip(0, 1).rename("ker")


# --- price transforms ------------------------------------------------------


def hl2(dataframe: pd.DataFrame) -> pd.Series:
    return ((dataframe["high"] + dataframe["low"]) / 2).rename("hl2")


def hlc3(dataframe: pd.DataFrame) -> pd.Series:
    return ((dataframe["high"] + dataframe["low"] + dataframe["close"]) / 3).rename("hlc3")


def hlcc4(dataframe: pd.DataFrame) -> pd.Series:
    return ((dataframe["high"] + dataframe["low"] + 2 * dataframe["close"]) / 4).rename("hlcc4")


def ohlc4(dataframe: pd.DataFrame) -> pd.Series:
    return (dataframe[["open", "high", "low", "close"]].sum(axis=1) / 4).rename("ohlc4")


def avgdev(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    return pd.Series(
        _mean_absolute_deviation(dataframe["close"], length), index=dataframe.index, name="avgdev"
    )


def heikin_ashi(dataframe: pd.DataFrame) -> pd.DataFrame:
    """Candles smoothed against their own previous body.

    The columns are prefixed because an unprefixed `close` would collide with
    the caller's own on a concat, which is the whole reason a returned series
    is named after its callable.
    """

    open_ = dataframe["open"].to_numpy(dtype=float)
    high = dataframe["high"].to_numpy(dtype=float)
    low = dataframe["low"].to_numpy(dtype=float)
    close = dataframe["close"].to_numpy(dtype=float)
    ha_close = (open_ + high + low + close) / 4
    ha_open = np.empty(len(close), dtype=float)
    if len(close):
        ha_open[0] = (open_[0] + close[0]) / 2
    for index in range(1, len(close)):
        ha_open[index] = (ha_open[index - 1] + ha_close[index - 1]) / 2
    return pd.DataFrame(
        {
            "ha_open": ha_open,
            "ha_high": np.maximum.reduce([high, ha_open, ha_close]),
            "ha_low": np.minimum.reduce([low, ha_open, ha_close]),
            "ha_close": ha_close,
        },
        index=dataframe.index,
    )


# --- volume and flow -------------------------------------------------------


def _money_flow_multiplier(dataframe: pd.DataFrame) -> pd.Series:
    """Where the close sat inside the bar, from -1 at the low to +1 at the high."""

    span = dataframe["high"] - dataframe["low"]
    moved = (dataframe["close"] - dataframe["low"]) - (dataframe["high"] - dataframe["close"])
    return (moved / span).where(span != 0, 0.0)


def obv(dataframe: pd.DataFrame) -> pd.Series:
    volume = dataframe["volume"]
    direction = np.sign(dataframe["close"].diff()).fillna(0)
    return (volume.iloc[:1].sum() + (volume * direction).cumsum()).rename("obv")


def ad(dataframe: pd.DataFrame) -> pd.Series:
    return (_money_flow_multiplier(dataframe) * dataframe["volume"]).cumsum().rename("ad")


def chaikin_oscillator(
    dataframe: pd.DataFrame, fast_length: int = 3, slow_length: int = 10
) -> pd.Series:
    line = ad(dataframe)
    fast = line.ewm(span=fast_length, adjust=False).mean()
    slow = line.ewm(span=slow_length, adjust=False).mean()
    return (fast - slow).rename("chaikin_oscillator")


def cmf(dataframe: pd.DataFrame, length: int = 20) -> pd.Series:
    flow = _money_flow_multiplier(dataframe) * dataframe["volume"]
    volume = dataframe["volume"].rolling(length).sum()
    return (flow.rolling(length).sum() / volume.where(volume != 0)).rename("cmf")


def mfi(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    typical = hlc3(dataframe)
    raw = typical * dataframe["volume"]
    change = typical.diff()
    positive = raw.where(change > 0, 0.0).where(change.notna()).rolling(length).sum()
    negative = raw.where(change < 0, 0.0).where(change.notna()).rolling(length).sum()
    return (100 * positive / (positive + negative)).rename("mfi")


def vwap(dataframe: pd.DataFrame) -> pd.Series:
    """Volume-weighted average price over everything seen so far.

    This is the running form, which has no window to choose. Anchoring it to a
    session is the caller's decision, because only the caller knows where the
    session starts.
    """

    typical = hlc3(dataframe)
    volume = dataframe["volume"]
    return ((typical * volume).cumsum() / volume.cumsum()).rename("vwap")


def pvt(dataframe: pd.DataFrame) -> pd.Series:
    close = dataframe["close"]
    step = (close.diff() / close.shift(1)) * dataframe["volume"]
    return step.fillna(0).cumsum().rename("pvt")


def _volume_index(dataframe: pd.DataFrame, rising: bool) -> pd.Series:
    close = dataframe["close"]
    change = close.diff() / close.shift(1)
    volume_change = dataframe["volume"].diff()
    counted = change.where(volume_change > 0 if rising else volume_change < 0, 0.0)
    return 1000.0 * (1.0 + counted.fillna(0)).cumprod()


def nvi(dataframe: pd.DataFrame) -> pd.Series:
    """Where price went on the days the crowd was not trading."""

    return _volume_index(dataframe, rising=False).rename("nvi")


def pvi(dataframe: pd.DataFrame) -> pd.Series:
    return _volume_index(dataframe, rising=True).rename("pvi")


def rvol(dataframe: pd.DataFrame, length: int = 20) -> pd.Series:
    volume = dataframe["volume"]
    # Measured against the bars before it, so a spike cannot dilute its own baseline.
    average = volume.rolling(length).mean().shift(1)
    return (volume / average.where(average != 0)).rename("rvol")


# --- statistics ------------------------------------------------------------


def stdev(dataframe: pd.DataFrame, length: int = 5, multiplier: float = 1.0) -> pd.Series:
    return (multiplier * dataframe["close"].rolling(length).std(ddof=0)).rename("stdev")


def variance(dataframe: pd.DataFrame, length: int = 5, multiplier: float = 1.0) -> pd.Series:
    return (multiplier * dataframe["close"].rolling(length).var(ddof=0)).rename("variance")


def correlation(dataframe: pd.DataFrame, length: int = 30) -> pd.Series:
    return dataframe["high"].rolling(length).corr(dataframe["low"]).rename("correlation")


def beta(dataframe: pd.DataFrame, length: int = 5) -> pd.Series:
    """How far the low moves for a given move in the high, fitted over `length`."""

    high = dataframe["high"].pct_change()
    low = dataframe["low"].pct_change()
    covariance = low.rolling(length).cov(high, ddof=0)
    spread = high.rolling(length).var(ddof=0)
    return (covariance / spread.where(spread != 0)).rename("beta")


def linreg_slope(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    return _regression_sums(dataframe["close"], length)[0].rename("linreg_slope")


def linreg_intercept(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    return _regression_sums(dataframe["close"], length)[1].rename("linreg_intercept")


def linreg_angle(dataframe: pd.DataFrame, length: int = 14, to_degrees: bool = True) -> pd.Series:
    angle = np.arctan(_regression_sums(dataframe["close"], length)[0])
    return (np.degrees(angle) if to_degrees else angle).rename("linreg_angle")


def tsf(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    """The regression line carried one bar past the window it was fitted on."""

    slope, intercept = _regression_sums(dataframe["close"], length)
    return (intercept + slope * length).rename("tsf")


def percentile(dataframe: pd.DataFrame, length: int = 30, percent: float = 50.0) -> pd.Series:
    # Nearest-rank: the reported value is one the window actually held.
    return (
        dataframe["close"]
        .rolling(length)
        .quantile(percent / 100.0, interpolation="lower")
        .rename("percentile")
    )


def percent_rank(dataframe: pd.DataFrame, length: int = 100) -> pd.Series:
    """What share of the window the latest close stands above, in percent."""

    windows = _windows(dataframe["close"], length + 1)
    ranked = (windows[:, :-1] < windows[:, -1, None]).mean(axis=1) * 100.0
    ranked[np.isnan(windows).any(axis=1)] = np.nan
    return pd.Series(ranked, index=dataframe.index, name="percent_rank")


# --- volatility ------------------------------------------------------------


def adr(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    return (dataframe["high"] - dataframe["low"]).rolling(length).mean().rename("adr")


def cvi(dataframe: pd.DataFrame, length: int = 10, roc_length: int = 10) -> pd.Series:
    """How fast the high-low range itself is widening."""

    spread = (dataframe["high"] - dataframe["low"]).ewm(span=length, adjust=False).mean()
    return (100 * (spread - spread.shift(roc_length)) / spread.shift(roc_length)).rename("cvi")


def mass_index(dataframe: pd.DataFrame, fast_length: int = 9, slow_length: int = 25) -> pd.Series:
    spread = dataframe["high"] - dataframe["low"]
    single = spread.ewm(span=fast_length, adjust=False).mean()
    double = single.ewm(span=fast_length, adjust=False).mean()
    return (single / double).rolling(slow_length).sum().rename("mass_index")


def rvi(dataframe: pd.DataFrame, length: int = 14, stdev_length: int = 10) -> pd.Series:
    """Wilder's relative strength, applied to volatility rather than to price.

    Not `rvgi`, which is the relative vigor index.
    """

    close = dataframe["close"]
    deviation = close.rolling(stdev_length).std(ddof=0)
    change = close.diff()
    usable = deviation.notna() & change.notna()
    up = deviation.where(change > 0, 0.0).where(usable)
    down = deviation.where(change < 0, 0.0).where(usable)
    smoothed_up = _wilder(up, length)
    smoothed_down = _wilder(down, length)
    total = smoothed_up + smoothed_down
    return (100 * smoothed_up / total.where(total != 0)).rename("rvi")


# --- momentum --------------------------------------------------------------


def cci(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    typical = hlc3(dataframe)
    average = typical.rolling(length).mean()
    deviation = pd.Series(_mean_absolute_deviation(typical, length), index=dataframe.index)
    return ((typical - average) / (0.015 * deviation.where(deviation != 0))).rename("cci")


def aroon(dataframe: pd.DataFrame, length: int = 14) -> pd.DataFrame:
    """How recently the window's extremes were set, as a percentage of its length."""

    def since(values: pd.Series, extreme) -> pd.Series:
        windows = _windows(values, length + 1)
        missing = np.isnan(windows).any(axis=1)
        positions = extreme(np.where(missing[:, None], 0.0, windows), axis=1).astype(float)
        positions[missing] = np.nan
        return pd.Series(100.0 * positions / length, index=dataframe.index)

    return pd.DataFrame(
        {
            "aroon_down": since(dataframe["low"], np.argmin),
            "aroon_up": since(dataframe["high"], np.argmax),
        },
        index=dataframe.index,
    )


def trix(dataframe: pd.DataFrame, length: int = 30) -> pd.Series:
    """The one-bar rate of change of a triple exponential average."""

    smoothed = dataframe["close"]
    for _ in range(3):
        smoothed = smoothed.ewm(span=length, adjust=False).mean()
    return (100 * smoothed.diff() / smoothed.shift(1)).rename("trix")


def tsi(dataframe: pd.DataFrame, long_length: int = 25, short_length: int = 13) -> pd.Series:
    change = dataframe["close"].diff()

    def double(series: pd.Series) -> pd.Series:
        return (
            series.ewm(span=long_length, adjust=False)
            .mean()
            .ewm(span=short_length, adjust=False)
            .mean()
        )

    magnitude = double(change.abs())
    return (100 * double(change) / magnitude.where(magnitude != 0)).rename("tsi")


def stochastic_rsi(
    dataframe: pd.DataFrame, length: int = 14, k_length: int = 5, d_length: int = 3
) -> pd.DataFrame:
    """Where RSI sits inside its own recent range, rather than inside 0..100."""

    strength = rsi(dataframe, length)
    k = _position_in_range(
        strength, strength.rolling(k_length).max(), strength.rolling(k_length).min()
    )
    return pd.DataFrame({"k": k, "d": k.rolling(d_length).mean()}, index=dataframe.index)


def vortex(dataframe: pd.DataFrame, length: int = 14) -> pd.DataFrame:
    high, low = dataframe["high"], dataframe["low"]
    true_range = _true_range(dataframe).rolling(length).sum()
    plus = (high - low.shift(1)).abs().rolling(length).sum()
    minus = (low - high.shift(1)).abs().rolling(length).sum()
    return pd.DataFrame(
        {"plus_vi": plus / true_range, "minus_vi": minus / true_range},
        index=dataframe.index,
    )


def cmo(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    """Chande's momentum: the net of up and down movement over their total."""

    change = dataframe["close"].diff()
    up = _wilder(change.clip(lower=0), length)
    down = _wilder((-change).clip(lower=0), length)
    total = up + down
    return (100 * (up - down) / total.where(total != 0)).rename("cmo")


def bop(dataframe: pd.DataFrame) -> pd.Series:
    """How much of the bar's range the body claimed, and for which side."""

    span = dataframe["high"] - dataframe["low"]
    return ((dataframe["close"] - dataframe["open"]) / span.where(span != 0)).rename("bop")


def dpo(dataframe: pd.DataFrame, length: int = 20) -> pd.Series:
    """Price against a moving average shifted back under its own centre."""

    close = dataframe["close"]
    return (close.shift(length // 2 + 1) - close.rolling(length).mean()).rename("dpo")


def adxr(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    strength = adx(dataframe, length)["adx"]
    return ((strength + strength.shift(length - 1)) / 2).rename("adxr")


def donchian(dataframe: pd.DataFrame, length: int = 20) -> pd.DataFrame:
    """The highest high and lowest low the window held.

    The simplest breakout primitive there is: price leaving the channel is the
    signal, and the channel is only ever made of prices that actually traded.
    """

    upper, lower = _extremes(dataframe, length)
    return pd.DataFrame(
        {"upper": upper, "middle": (upper + lower) / 2, "lower": lower},
        index=dataframe.index,
    )


def keltner(
    dataframe: pd.DataFrame,
    length: int = 20,
    atr_length: int = 10,
    multiplier: float = 2.0,
) -> pd.DataFrame:
    """A corridor set by how far price actually ranges, not by how far it scatters.

    Where Bollinger's width comes from the deviation of the close, this one
    comes from average true range, so a gap widens it and a quiet drift does
    not.
    """

    basis = hlc3(dataframe).ewm(span=length, adjust=False).mean()
    width = multiplier * atr(dataframe, atr_length)
    return pd.DataFrame(
        {"upper": basis + width, "middle": basis, "lower": basis - width},
        index=dataframe.index,
    )


def squeeze(
    dataframe: pd.DataFrame,
    length: int = 20,
    bollinger_multiplier: float = 2.0,
    keltner_multiplier: float = 1.5,
    atr_length: int = 10,
) -> pd.DataFrame:
    """Whether Bollinger's bands have contracted inside Keltner's channel.

    Deviation collapses faster than range does, so the two corridors crossing
    marks a market coiling rather than one merely quiet. `momentum` is the
    detrended close fitted over the same window, which says which way the coil
    is leaning while it is still shut.

    `squeezed` and `released` are the two crossings, not each other's negation:
    between them the corridors overlap and neither is true.
    """

    bands = bollinger_bands(dataframe, length, bollinger_multiplier)
    channel = keltner(dataframe, length, atr_length, keltner_multiplier)
    inside = (bands["upper"] < channel["upper"]) & (bands["lower"] > channel["lower"])
    outside = (bands["upper"] > channel["upper"]) & (bands["lower"] < channel["lower"])
    known = bands["upper"].notna() & channel["upper"].notna()

    highest, lowest = _extremes(dataframe, length)
    baseline = ((highest + lowest) / 2 + dataframe["close"].rolling(window=length).mean()) / 2
    slope, intercept = _regression_sums(dataframe["close"] - baseline, length)

    return pd.DataFrame(
        {
            "momentum": intercept + slope * (length - 1),
            "squeezed": inside.astype("boolean").where(known),
            "released": outside.astype("boolean").where(known),
        },
        index=dataframe.index,
    )


def bull_power(dataframe: pd.DataFrame, length: int = 13) -> pd.Series:
    """How far buyers pushed past the consensus, the other half of Elder's pair.

    `bear_power` measures the same distance from the low, and a reading is only
    worth much next to its opposite.
    """

    ema = dataframe["close"].ewm(span=length, adjust=False).mean()
    return (dataframe["high"] - ema).rename("bull_power")


def percent_b(dataframe: pd.DataFrame, length: int = 20, multiplier: float = 2.0) -> pd.Series:
    """Where the close sits inside its Bollinger bands, from 0 to 1.

    The bands themselves are in price, so two instruments cannot be compared
    through them. This can be: it is the same reading with the price divided out.
    """

    bands = bollinger_bands(dataframe, length, multiplier)
    return (
        _position_in_range(dataframe["close"], bands["upper"], bands["lower"])
        .div(100)
        .rename("percent_b")
    )


def bandwidth(dataframe: pd.DataFrame, length: int = 20, multiplier: float = 2.0) -> pd.Series:
    """How wide the Bollinger bands are, as a fraction of where they sit.

    A width in price units says nothing on its own; against the basis it says
    whether the market is quiet for this instrument.
    """

    bands = bollinger_bands(dataframe, length, multiplier)
    basis = bands["middle"]
    return ((bands["upper"] - bands["lower"]) / basis.where(basis != 0)).rename("bandwidth")


def zscore(dataframe: pd.DataFrame, length: int = 20) -> pd.Series:
    """How many deviations the close sits from its own mean.

    `pgo` asks the same question against average true range. This one asks it
    against the deviation, which is what a redacted_5f7bfad4f8f43baf rule is usually
    written in.
    """

    close = dataframe["close"]
    deviation = close.rolling(window=length).std(ddof=0)
    return ((close - close.rolling(window=length).mean()) / deviation.where(deviation != 0)).rename(
        "zscore"
    )
