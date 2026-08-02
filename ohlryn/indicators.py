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
    "directional_indicators",
    "awesome_oscillator",
    "bear_power",
    "ultimate_oscillator",
    "mom",
    "supertrend",
    "mpi",
    "fibonacci_bollinger_bands",
    "williams_percent_range",
    "simple_stochastic_oscillator",
    "toss_std_ev_all",
    "efi",
    "traditional_stochastic_oscillator",
    "svapo",
    "vhf",
    "cti",
    "kdj",
    "know_sure_thing",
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
)


def _ema_with_sma_seed(values: np.ndarray, period: int) -> np.ndarray:
    result = np.full(values.shape, np.nan, dtype=float)
    valid = np.flatnonzero(~np.isnan(values))
    if len(valid) == 0:
        return result
    start = int(valid[0])
    seed_end = start + period
    if seed_end > len(values):
        return result
    result[seed_end - 1] = np.mean(values[start:seed_end])
    alpha = 2.0 / (period + 1.0)
    for index in range(seed_end, len(values)):
        result[index] = alpha * values[index] + (1.0 - alpha) * result[index - 1]
    return result


def _true_range(dataframe: pd.DataFrame) -> pd.Series:
    return pd.DataFrame(
        {
            "high_low": dataframe["high"] - dataframe["low"],
            "high_close": (dataframe["high"] - dataframe["close"].shift(1)).abs(),
            "low_close": (dataframe["low"] - dataframe["close"].shift(1)).abs(),
        }
    ).max(axis=1)


def atr(dataframe: pd.DataFrame, window: int = 14) -> pd.Series:
    return _true_range(dataframe).rolling(window=window).mean()


def sma(dataframe: pd.DataFrame, window: int = 10) -> pd.Series:
    return dataframe["close"].rolling(window=window).mean()


def ema(dataframe: pd.DataFrame, window: int = 10) -> pd.Series:
    return dataframe["close"].ewm(span=window, adjust=False).mean()


def wma(dataframe: pd.DataFrame, window: int = 10) -> pd.Series:
    weights = np.arange(1, window + 1, dtype=float)
    close = dataframe["close"].to_numpy(dtype=float)
    result = np.full(len(close), np.nan, dtype=float)
    for index in range(window - 1, len(close)):
        values = close[index - window + 1 : index + 1]
        if np.isnan(values).any():
            continue
        result[index] = np.dot(values, weights) / weights.sum()
    if np.isnan(close).any():
        first_nan = int(np.flatnonzero(np.isnan(close))[0])
        result[first_nan:] = np.nan
    return pd.Series(result, index=dataframe.index)


def hma(dataframe: pd.DataFrame, window: int = 10) -> pd.Series:
    wma1 = wma(dataframe, window // 2) * 2
    wma2 = wma(dataframe, window)
    smoothing_window = int(np.sqrt(window))
    weights = np.arange(1, smoothing_window + 1, dtype=float)
    return (
        (wma1 - wma2)
        .rolling(smoothing_window)
        .apply(
            lambda values: np.dot(values, weights) / weights.sum(),
            raw=True,
        )
    )


def t3(dataframe: pd.DataFrame, period: int = 10, vfactor: float = 0.7) -> pd.Series:
    close = dataframe["close"].to_numpy(dtype=float)
    ema_values = [close]
    for _ in range(6):
        ema_values.append(_ema_with_sma_seed(ema_values[-1], period))
    c1 = -(vfactor**3)
    c2 = 3 * vfactor**2 + 3 * vfactor**3
    c3 = -6 * vfactor**2 - 3 * vfactor - 3 * vfactor**3
    c4 = 1 + 3 * vfactor + 3 * vfactor**2 + vfactor**3
    result = c1 * ema_values[6] + c2 * ema_values[5] + c3 * ema_values[4] + c4 * ema_values[3]
    return pd.Series(result, index=dataframe.index)


def vwma(dataframe: pd.DataFrame, window: int = 10) -> pd.Series:
    volume_weighted_price = dataframe["close"] * dataframe["volume"]
    return (
        volume_weighted_price.rolling(window=window).sum()
        / dataframe["volume"].rolling(window=window).sum()
    )


def smma(dataframe: pd.DataFrame, window: int = 10) -> pd.Series:
    return dataframe["close"].ewm(alpha=1 / window, adjust=False).mean()


def tema(dataframe: pd.DataFrame, window: int = 10) -> pd.Series:
    ema1 = dataframe["close"].ewm(span=window, adjust=False).mean()
    ema2 = ema1.ewm(span=window, adjust=False).mean()
    ema3 = ema2.ewm(span=window, adjust=False).mean()
    return 3 * ema1 - 3 * ema2 + ema3


def dema(dataframe: pd.DataFrame, window: int = 10) -> pd.Series:
    ema1 = dataframe["close"].ewm(span=window, adjust=False).mean()
    ema2 = ema1.ewm(span=window, adjust=False).mean()
    return 2 * ema1 - ema2


def zlema(dataframe: pd.DataFrame, window: int = 10) -> pd.Series:
    lag = (window - 1) // 2
    price = 2 * dataframe["close"] - dataframe["close"].shift(lag)
    return price.ewm(span=window, adjust=False).mean()


def kama(
    dataframe: pd.DataFrame, period: int = 10, fast_sc: int = 2, slow_sc: int = 30
) -> pd.Series:
    change = abs(dataframe["close"] - dataframe["close"].shift(period))
    volatility = abs(dataframe["close"] - dataframe["close"].shift(1)).rolling(window=period).sum()
    er = change.div(volatility).where(volatility.ne(0), 0.0)
    fast_alpha = 2 / (fast_sc + 1)
    slow_alpha = 2 / (slow_sc + 1)
    sc = (er * (fast_alpha - slow_alpha) + slow_alpha) ** 2
    kama = pd.Series(index=dataframe.index, dtype=float)
    if len(dataframe) <= period:
        return kama
    previous = dataframe["close"].iat[period - 1]
    for i in range(period, len(dataframe)):
        previous = previous + sc.iat[i] * (dataframe["close"].iat[i] - previous)
        kama.iat[i] = previous
    return kama


def natr(dataframe: pd.DataFrame, period: int = 14) -> pd.Series:
    close = dataframe["close"]
    true_range = _true_range(dataframe)
    atr = np.full(len(dataframe), np.nan, dtype=float)
    seed_end = period + 1
    if len(dataframe) < seed_end:
        return pd.Series(atr, index=dataframe.index)
    tr_values = true_range.to_numpy(dtype=float)
    atr[period] = np.mean(tr_values[1:seed_end])
    alpha = 1.0 / period
    for index in range(seed_end, len(dataframe)):
        atr[index] = (1.0 - alpha) * atr[index - 1] + alpha * tr_values[index]
    close_values = close.to_numpy(dtype=float)
    result = np.full(len(dataframe), np.nan, dtype=float)
    valid_close = ~np.isnan(close_values) & (close_values != 0)
    np.divide(100.0 * atr, close_values, out=result, where=valid_close)
    result[(close_values == 0) & ~np.isnan(close_values) & ~np.isnan(atr)] = 0.0
    return pd.Series(result, index=dataframe.index)


def alma(
    dataframe: pd.DataFrame, window: int = 10, offset: float = 0.85, sigma: float = 6
) -> pd.Series:
    m = int(offset * (window - 1))
    s = window / sigma
    weights = np.array([np.exp(-((i - m) ** 2) / (2 * s * s)) for i in range(window)])
    weights = weights / weights.sum()
    alma = dataframe["close"].rolling(window=window).apply(lambda x: np.sum(weights * x), raw=True)
    return alma


def trima(dataframe: pd.DataFrame, window: int = 10) -> pd.Series:
    if window % 2 == 0:
        half_window = window // 2
        sma1 = dataframe["close"].rolling(window=half_window + 1).mean()
        return sma1.rolling(window=half_window + 1).mean()
    else:
        half_window = (window + 1) // 2
        sma1 = dataframe["close"].rolling(window=half_window).mean()
        return sma1.rolling(window=half_window).mean()


def swma(dataframe: pd.DataFrame, window: int = 10) -> pd.Series:
    weights = np.sin(np.linspace(0, np.pi, window))
    weights = weights / weights.sum()
    swma = dataframe["close"].rolling(window=window).apply(lambda x: np.sum(weights * x), raw=True)
    return swma


def sinma(dataframe: pd.DataFrame, window: int = 10) -> pd.Series:
    weights = np.sin(np.linspace(0, np.pi / 2, window))
    weights = weights / weights.sum()
    sinma = dataframe["close"].rolling(window=window).apply(lambda x: np.sum(weights * x), raw=True)
    return sinma


def rma(dataframe: pd.DataFrame, window: int = 10) -> pd.Series:
    alpha = 1.0 / window
    rma = dataframe["close"].ewm(alpha=alpha, adjust=False).mean()
    return rma


def pwma(dataframe: pd.DataFrame, window: int = 10) -> pd.Series:
    weights = np.arange(1, window + 1, dtype=float) ** 2
    weights = weights / weights.sum()
    pwma = dataframe["close"].rolling(window=window).apply(lambda x: np.sum(weights * x), raw=True)
    return pwma


def linreg(dataframe: pd.DataFrame, window: int = 10) -> pd.Series:

    def linear_regression_end_point(x):
        if len(x) < 2:
            return x[-1] if len(x) > 0 else np.nan
        y = np.array(range(len(x)))
        slope, intercept = np.polyfit(y, x, 1)
        return slope * (len(x) - 1) + intercept

    linreg = dataframe["close"].rolling(window=window).apply(linear_regression_end_point, raw=True)
    return linreg


def fwma(dataframe: pd.DataFrame, window: int = 10) -> pd.Series:

    def fibonacci_weights(n):
        fib = [1, 1]
        for i in range(2, n):
            fib.append(fib[i - 1] + fib[i - 2])
        return np.array(fib[-n:])

    weights = fibonacci_weights(window)
    weights = weights / weights.sum()
    fwma = dataframe["close"].rolling(window=window).apply(lambda x: np.sum(weights * x), raw=True)
    return fwma


def chop(dataframe: pd.DataFrame, period=14, atr_period=1, ln=False, scalar=100):
    high, low, close = (dataframe["high"], dataframe["low"], dataframe["close"])

    def atr(high, low, close, length):
        tr = pd.DataFrame(
            data={
                "H-L": high - low,
                "H-PC": abs(high - close.shift(1)),
                "L-PC": abs(low - close.shift(1)),
            }
        )
        tr = tr.max(axis=1)
        return tr.rolling(window=length).mean()

    diff = high.rolling(period).max() - low.rolling(period).min()
    atr_sum = atr(high, low, close, atr_period).rolling(period).sum()
    if ln:
        chop = scalar * (np.log(atr_sum) - np.log(diff)) / np.log(period)
    else:
        chop = scalar * (np.log10(atr_sum) - np.log10(diff)) / np.log10(period)
    return chop


def macd(
    dataframe: pd.DataFrame, fast_period: int = 12, slow_period: int = 26, signal_period: int = 9
) -> pd.DataFrame:
    fast_ema = dataframe["close"].ewm(span=fast_period, adjust=False).mean()
    slow_ema = dataframe["close"].ewm(span=slow_period, adjust=False).mean()
    macd_line = fast_ema - slow_ema
    signal_line = macd_line.ewm(span=signal_period, adjust=False).mean()
    histogram = macd_line - signal_line
    return pd.DataFrame(
        {"macd": macd_line, "signal": signal_line, "histogram": histogram}, index=dataframe.index
    )


def rsi(dataframe: pd.DataFrame, window_size: int = 14) -> pd.Series:
    delta = dataframe["close"].diff()
    gain = delta.where(delta > 0, 0).rolling(window_size).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window_size).mean()
    rs = gain / loss.replace(0, 1e-10)
    return 100 - 100 / (1 + rs)


def bollinger_bands(dataframe: pd.DataFrame, window: int = 20, std_dev: int = 2) -> pd.DataFrame:
    sma_df = sma(dataframe, window)
    std = dataframe["close"].rolling(window).std()
    upper_band = sma_df + std * std_dev
    lower_band = sma_df - std * std_dev
    return pd.DataFrame({"upper_band": upper_band, "lower_band": lower_band})


def stochastic(
    dataframe: pd.DataFrame,
    k_period: int = 14,
    d_period: int = 3,
    smooth_k: int = 1,
    stoch_type: str = "fast",
) -> pd.DataFrame:
    high_max = dataframe["high"].rolling(window=k_period).max()
    low_min = dataframe["low"].rolling(window=k_period).min()
    fast_k_raw = 100 * (dataframe["close"] - low_min) / (high_max - low_min)
    fast_k = fast_k_raw.rolling(window=smooth_k).mean()
    fast_d = fast_k.rolling(window=d_period).mean()
    if stoch_type.lower() == "fast":
        return pd.DataFrame({"fast_%K": fast_k, "fast_%D": fast_d}, index=dataframe.index)
    slow_k = fast_d
    slow_d = slow_k.rolling(window=d_period).mean()
    if stoch_type.lower() == "slow":
        return pd.DataFrame({"slow_%K": slow_k, "slow_%D": slow_d}, index=dataframe.index)
    full_k = slow_k
    full_d = full_k.rolling(window=d_period).mean()
    if stoch_type.lower() == "full":
        return pd.DataFrame({"full_%K": full_k, "full_%D": full_d}, index=dataframe.index)
    return pd.DataFrame(
        {
            "fast_%K": fast_k,
            "fast_%D": fast_d,
            "slow_%K": slow_k,
            "slow_%D": slow_d,
            "full_%K": full_k,
            "full_%D": full_d,
        },
        index=dataframe.index,
    )


def directional_indicators(dataframe: pd.DataFrame, period: int = 14) -> pd.DataFrame:
    high, low, close = (dataframe["high"], dataframe["low"], dataframe["close"])
    high_low = high - low
    high_close = abs(high - close.shift(1))
    low_close = abs(low - close.shift(1))
    tr = pd.DataFrame({"high_low": high_low, "high_close": high_close, "low_close": low_close}).max(
        axis=1
    )
    up_move = high - high.shift(1)
    down_move = low.shift(1) - low
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0)
    plus_dm = pd.Series(plus_dm, index=dataframe.index)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0)
    minus_dm = pd.Series(minus_dm, index=dataframe.index)
    tr_smooth = tr.rolling(window=period).mean()
    plus_dm_smooth = plus_dm.rolling(window=period).mean()
    minus_dm_smooth = minus_dm.rolling(window=period).mean()
    plus_di = 100 * (plus_dm_smooth / tr_smooth)
    minus_di = 100 * (minus_dm_smooth / tr_smooth)
    return pd.DataFrame({"plus_di": plus_di, "minus_di": minus_di}, index=dataframe.index)


def awesome_oscillator(
    dataframe: pd.DataFrame, fast_period: int = 5, slow_period: int = 34
) -> pd.Series:
    median_price = (dataframe["high"] + dataframe["low"]) / 2
    fast_sma = median_price.rolling(window=fast_period).mean()
    slow_sma = median_price.rolling(window=slow_period).mean()
    ao = fast_sma - slow_sma
    return ao


def bear_power(dataframe: pd.DataFrame, period: int = 13) -> pd.Series:
    ema = dataframe["close"].ewm(span=period, adjust=False).mean()
    bear_power = dataframe["low"] - ema
    return bear_power


def ultimate_oscillator(
    dataframe: pd.DataFrame,
    period1: int = 7,
    period2: int = 14,
    period3: int = 28,
    weight1: int = 4,
    weight2: int = 2,
    weight3: int = 1,
) -> pd.Series:
    close = dataframe["close"]
    low = dataframe["low"]
    high = dataframe["high"]
    tr1 = high - low
    tr2 = abs(high - close.shift(1))
    tr3 = abs(low - close.shift(1))
    tr = pd.DataFrame({"tr1": tr1, "tr2": tr2, "tr3": tr3}).max(axis=1)
    bp = close - pd.DataFrame({"low": low, "prev_close": close.shift(1)}).min(axis=1)
    avg1 = bp.rolling(window=period1).sum() / tr.rolling(window=period1).sum()
    avg2 = bp.rolling(window=period2).sum() / tr.rolling(window=period2).sum()
    avg3 = bp.rolling(window=period3).sum() / tr.rolling(window=period3).sum()
    uo = 100 * (weight1 * avg1 + weight2 * avg2 + weight3 * avg3) / (weight1 + weight2 + weight3)
    return uo


def mom(dataframe: pd.DataFrame, period: int = 10) -> pd.Series:
    return dataframe["close"] - dataframe["close"].shift(period)


def supertrend(dataframe: pd.DataFrame, window: int = 10, multiplier: float = 3.0) -> pd.DataFrame:
    high = dataframe["high"].to_numpy(dtype=float)
    low = dataframe["low"].to_numpy(dtype=float)
    close = dataframe["close"].to_numpy(dtype=float)
    atr_values = atr(dataframe=dataframe, window=window).to_numpy(dtype=float)
    hl2 = (high + low) / 2
    basic_up = hl2 + atr_values * multiplier
    basic_dn = hl2 - atr_values * multiplier
    up_band = np.full(len(close), np.nan, dtype=float)
    dn_band = np.full(len(close), np.nan, dtype=float)
    in_uptrend = pd.Series(pd.NA, index=dataframe.index, dtype="boolean")
    supertrend_values = np.full(len(close), np.nan, dtype=float)
    valid = np.flatnonzero(~np.isnan(atr_values))
    if len(valid) == 0:
        return pd.DataFrame(
            {
                "up_band": up_band,
                "dn_band": dn_band,
                "in_uptrend": in_uptrend,
                "supertrend": supertrend_values,
            },
            index=dataframe.index,
        )
    start = int(valid[0])
    up_band[start] = basic_up[start]
    dn_band[start] = basic_dn[start]
    in_uptrend.iat[start] = True
    supertrend_values[start] = dn_band[start]
    for i in range(start + 1, len(close)):
        if basic_up[i] < up_band[i - 1] or close[i - 1] > up_band[i - 1]:
            up_band[i] = basic_up[i]
        else:
            up_band[i] = up_band[i - 1]
        if basic_dn[i] > dn_band[i - 1] or close[i - 1] < dn_band[i - 1]:
            dn_band[i] = basic_dn[i]
        else:
            dn_band[i] = dn_band[i - 1]
        if in_uptrend.iat[i - 1]:
            if close[i] < dn_band[i]:
                in_uptrend.iat[i] = False
                supertrend_values[i] = up_band[i]
            else:
                in_uptrend.iat[i] = True
                supertrend_values[i] = dn_band[i]
        elif close[i] > up_band[i]:
            in_uptrend.iat[i] = True
            supertrend_values[i] = dn_band[i]
        else:
            in_uptrend.iat[i] = False
            supertrend_values[i] = up_band[i]
    return pd.DataFrame(
        {
            "up_band": up_band,
            "dn_band": dn_band,
            "in_uptrend": in_uptrend,
            "supertrend": supertrend_values,
        },
        index=dataframe.index,
    )


def mpi(dataframe: pd.DataFrame, volume_period: int = 14, price_period: int = 14) -> pd.Series:
    price_change = dataframe["close"].pct_change() * 100
    avg_volume = dataframe["volume"].rolling(window=volume_period).mean()
    relative_volume = dataframe["volume"] / avg_volume
    pressure = price_change * relative_volume
    return pressure.rolling(window=price_period).mean()


def fibonacci_bollinger_bands(dataframe: pd.DataFrame, length=200, mult=3.0):
    dataframe = dataframe.copy()

    def vwma(price, volume, length):
        return (price * volume).rolling(window=length).sum() / volume.rolling(window=length).sum()

    def rolling_std(price, length):
        return price.rolling(window=length).std()

    hlc3 = (dataframe["high"] + dataframe["low"] + dataframe["close"]) / 3
    basis = vwma(hlc3, dataframe["volume"], length)
    dev = mult * rolling_std(hlc3, length)
    fib_levels = [0.236, 0.382, 0.5, 0.618, 0.764, 1]
    upper_bands = {f"upper_{level}": basis + level * dev for level in fib_levels}
    lower_bands = {f"lower_{level}": basis - level * dev for level in fib_levels}
    bands = {**upper_bands, **lower_bands, "hlc3": hlc3, "basis": basis, "dev": dev}
    return pd.DataFrame(bands)


def williams_percent_range(dataframe: pd.DataFrame, window=14):
    high_max = dataframe["high"].rolling(window=window).max()
    low_min = dataframe["low"].rolling(window=window).min()
    percent_r = -100 * ((high_max - dataframe["close"]) / (high_max - low_min))
    return percent_r


def simple_stochastic_oscillator(dataframe: pd.DataFrame, window=14):
    low_min = dataframe["low"].rolling(window=window).min()
    high_max = dataframe["high"].rolling(window=window).max()
    stochastic = 100 * (dataframe["close"] - low_min) / (high_max - low_min)
    return stochastic


def toss_std_ev_all(dataframe: pd.DataFrame, window=30, std1=0.5, std2=1.0, std3=1.5):
    close = dataframe["close"]

    def linear_regression(y):
        x = np.arange(len(y))
        m, b = np.polyfit(x, y, 1)
        return m * x[-1] + b

    def calculate_std(y):
        x = np.arange(len(y))
        m, b = np.polyfit(x, y, 1)
        lr = m * x + b
        return np.sqrt(np.mean((y - lr) ** 2))

    lr = close.rolling(window=window).apply(linear_regression, raw=True)
    stdev = close.rolling(window=window).apply(calculate_std, raw=True)
    lower1 = lr - std1 * stdev
    upper1 = lr + std1 * stdev
    lower2 = lr - std2 * stdev
    upper2 = lr + std2 * stdev
    lower3 = lr - std3 * stdev
    upper3 = lr + std3 * stdev
    return pd.DataFrame(
        {
            "lower1": lower1,
            "upper1": upper1,
            "lower2": lower2,
            "upper2": upper2,
            "lower3": lower3,
            "upper3": upper3,
        },
        index=dataframe.index,
    )


def efi(dataframe: pd.DataFrame, window=13, mamode="ema", drift=1):
    close, volume = (dataframe["close"], dataframe["volume"])
    pv_diff = close.diff(drift) * volume
    if mamode == "sma":
        efi = pv_diff.rolling(window=window).mean()
    else:
        efi = pv_diff.ewm(span=window, adjust=False).mean()
    return efi


def traditional_stochastic_oscillator(dataframe: pd.DataFrame, k_period=14, d_period=3, smooth_k=1):
    high_max = dataframe["high"].rolling(window=k_period).max()
    low_min = dataframe["low"].rolling(window=k_period).min()
    k = 100 * ((dataframe["close"] - low_min) / (high_max - low_min))
    k_smooth = k.rolling(window=smooth_k).mean()
    d = k_smooth.rolling(window=d_period).mean()
    return pd.DataFrame({"%K": k_smooth, "%D": d}, index=dataframe.index)


def svapo(dataframe: pd.DataFrame, window=8, cutoff=1, dev_h=1.5, dev_l=1.3, stdevper=100):

    def calc_tema(s, length):
        ema1 = s.ewm(span=length, adjust=False).mean()
        ema2 = ema1.ewm(span=length, adjust=False).mean()
        ema3 = ema2.ewm(span=length, adjust=False).mean()
        return 3 * (ema1 - ema2) + ema3

    def calc_linregslope(C, tp):
        x = np.arange(1, tp + 1)
        slopes = [np.polyfit(x, C.iloc[i : i + tp], 1)[0] for i in range(len(C) - tp + 1)]
        return pd.Series(slopes, index=C.index[tp - 1 :])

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
    ha_c = calc_tema(ha_cl, round(window / 1.6))
    vma = dataframe["volume"].rolling(window=window * 5).mean()
    vave = vma.shift(1)
    vmax = 2 * vave
    vc = dataframe["volume"].where(dataframe["volume"] < vmax, vmax)
    vtr = calc_tema(calc_linregslope(dataframe["volume"], window), window)
    condition1 = (ha_c > ha_c.shift(1) * (1 + cutoff / 1000)) & calc_OR2(vtr >= vtr.shift(1))
    condition2 = (ha_c < ha_c.shift(1) * (1 - cutoff / 1000)) & calc_OR2(vtr > vtr.shift(1))
    svapo_sum = vc.where(condition1, -vc.where(condition2, 0)).rolling(window=window).sum()
    svapo = calc_tema(svapo_sum / (vave + 1), window)
    upper_band = svapo.rolling(window=stdevper).std() * dev_h
    lower_band = -svapo.rolling(window=stdevper).std() * dev_l
    return pd.DataFrame(
        {"svapo": svapo, "svapo_upper": upper_band, "svapo_lower": lower_band},
        index=dataframe.index,
    )


def vhf(dataframe: pd.DataFrame, period=120):
    price_change = abs(dataframe["close"] - dataframe["close"].shift(1))
    highest_price = dataframe["high"].rolling(window=period).max()
    lowest_price = dataframe["low"].rolling(window=period).min()
    numerator = highest_price - lowest_price
    denominator = price_change.rolling(window=period).sum()
    vhf = numerator / denominator
    return vhf


def cti(dataframe: pd.DataFrame, length=12) -> pd.Series:

    def pearson_r(values):
        x = np.arange(len(values), dtype=float)
        x_centered = x - x.mean()
        y_centered = values - values.mean()
        denominator = np.sqrt(np.dot(x_centered, x_centered) * np.dot(y_centered, y_centered))
        if denominator == 0:
            return np.nan
        return np.dot(x_centered, y_centered) / denominator

    return dataframe["close"].rolling(window=length).apply(pearson_r, raw=True)


def kdj(dataframe: pd.DataFrame, length=9, signal=3) -> pd.DataFrame:
    high = dataframe["high"]
    low = dataframe["low"]
    close = dataframe["close"]
    highest_high = high.rolling(length).max()
    lowest_low = low.rolling(length).min()
    rsv = 100 * (close - lowest_low) / (highest_high - lowest_low).replace(0, 1)
    k = rsv.ewm(span=signal, adjust=False).mean()
    d = k.ewm(span=signal, adjust=False).mean()
    j = 3 * k - 2 * d
    return pd.DataFrame({"k": k, "d": d, "j": j}, index=dataframe.index)


def know_sure_thing(
    dataframe: pd.DataFrame,
    roc1=10,
    roc2=15,
    roc3=20,
    roc4=30,
    sma1=10,
    sma2=10,
    sma3=10,
    sma4=15,
    signal=9,
) -> pd.DataFrame:
    close = dataframe["close"]

    def roc(series, period):
        return (series / series.shift(period) - 1) * 100

    rocma1 = roc(close, roc1).rolling(sma1).mean()
    rocma2 = roc(close, roc2).rolling(sma2).mean()
    rocma3 = roc(close, roc3).rolling(sma3).mean()
    rocma4 = roc(close, roc4).rolling(sma4).mean()
    kst = 100 * (rocma1 + 2 * rocma2 + 3 * rocma3 + 4 * rocma4)
    kst_signal = kst.rolling(signal).mean()
    return pd.DataFrame({"kst": kst, "kst_signal": kst_signal}, index=dataframe.index)


def pgo(dataframe: pd.DataFrame, length=14) -> pd.Series:
    high = dataframe["high"]
    low = dataframe["low"]
    close = dataframe["close"]
    sma = close.rolling(window=length).mean()
    tr = pd.concat([high - low, abs(high - close.shift()), abs(low - close.shift())], axis=1).max(
        axis=1
    )
    atr = tr.ewm(span=length, adjust=False).mean()
    pgo = (close - sma) / atr
    return pgo


def ppo(
    dataframe: pd.DataFrame,
    fast_period: int = 12,
    slow_period: int = 26,
    signal_period: int = 9,
    scalar: float = 100,
    mamode: str = "sma",
) -> pd.DataFrame:
    close = dataframe["close"]
    if mamode.lower() == "sma":
        fast_ma = close.rolling(window=fast_period).mean()
        slow_ma = close.rolling(window=slow_period).mean()
    elif mamode.lower() == "ema":
        fast_ma = close.ewm(span=fast_period, adjust=False).mean()
        slow_ma = close.ewm(span=slow_period, adjust=False).mean()
    else:
        raise ValueError("mamode must be either 'sma' or 'ema'")
    ppo_line = scalar * (fast_ma - slow_ma) / slow_ma
    signal_line = ppo_line.ewm(span=signal_period, adjust=False).mean()
    histogram = ppo_line - signal_line
    return pd.DataFrame({"ppo": ppo_line, "signal": signal_line, "histogram": histogram})


def psl(
    dataframe: pd.DataFrame, length: int = 12, scalar: float = 100, drift: int = 1
) -> pd.Series:
    close = dataframe["close"]
    open_ = dataframe.get("open", None)
    if open_ is not None:
        diff = np.sign(close - open_)
    else:
        diff = np.sign(close.diff(drift))
    diff = diff.fillna(0)
    diff[diff > 0] = 1
    diff[diff <= 0] = 0
    psl = scalar * diff.rolling(length).sum() / length
    return psl


def pvo(
    dataframe: pd.DataFrame,
    fast_period: int = 12,
    slow_period: int = 26,
    signal_period: int = 9,
    scalar: float = 100,
) -> pd.DataFrame:
    volume = dataframe["volume"]
    fastma = volume.ewm(span=fast_period, adjust=False).mean()
    slowma = volume.ewm(span=slow_period, adjust=False).mean()
    pvo_line = scalar * (fastma - slowma) / slowma
    signal_line = pvo_line.ewm(span=signal_period, adjust=False).mean()
    histogram = pvo_line - signal_line
    return pd.DataFrame({"pvo": pvo_line, "signal": signal_line, "histogram": histogram})


def qqe(
    dataframe: pd.DataFrame,
    length: int = 14,
    smooth: int = 5,
    factor: float = 4.236,
    mamode: str = "ema",
    drift: int = 1,
) -> pd.DataFrame:
    close = dataframe["close"]
    rsi_ = rsi(dataframe, length)
    if mamode.lower() == "ema":
        rsi_ma = rsi_.ewm(span=smooth, adjust=False).mean()
    else:
        rsi_ma = rsi_.rolling(window=smooth).mean()
    rsi_ma_tr = rsi_ma.diff(drift).abs()
    wilders_length = 2 * length - 1
    smoothed_rsi_tr_ma = rsi_ma_tr.ewm(span=wilders_length, adjust=False).mean()
    dar = factor * smoothed_rsi_tr_ma.ewm(span=wilders_length, adjust=False).mean()
    upperband = rsi_ma + dar
    lowerband = rsi_ma - dar
    qqe_line = pd.Series(index=close.index)
    trend = pd.Series(1, index=close.index)
    for i in range(1, len(close)):
        if (
            rsi_ma.iloc[i] > upperband.iloc[i - 1]
            and rsi_ma.iloc[i - 1] <= upperband.iloc[i - 1]
            or (
                rsi_ma.iloc[i] <= upperband.iloc[i - 1]
                and rsi_ma.iloc[i - 1] > upperband.iloc[i - 1]
            )
        ):
            trend.iloc[i] = 1
        elif (
            rsi_ma.iloc[i] < lowerband.iloc[i - 1]
            and rsi_ma.iloc[i - 1] >= lowerband.iloc[i - 1]
            or (
                rsi_ma.iloc[i] >= lowerband.iloc[i - 1]
                and rsi_ma.iloc[i - 1] < lowerband.iloc[i - 1]
            )
        ):
            trend.iloc[i] = -1
        else:
            trend.iloc[i] = trend.iloc[i - 1]
        if trend.iloc[i] == 1:
            qqe_line.iloc[i] = lowerband.iloc[i]
        else:
            qqe_line.iloc[i] = upperband.iloc[i]
    return pd.DataFrame(
        {
            "qqe": qqe_line,
            "rsi": rsi_,
            "rsi_ma": rsi_ma,
            "upperband": upperband,
            "lowerband": lowerband,
            "trend": trend,
        }
    )


def roc(dataframe: pd.DataFrame, length: int = 10, scalar: float = 100) -> pd.Series:
    close = dataframe["close"]
    roc_line = scalar * (close - close.shift(length)) / close.shift(length)
    return roc_line


def rsx(dataframe: pd.DataFrame, length: int = 14) -> pd.Series:
    close = dataframe["close"]
    f0, f8, f10, f18, f20, f28, f30, f38 = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    f40, f48, f50, f58, f60, f68, f70, f78 = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    f80, f88, f90 = (0.0, 0.0, 0.0)
    rsx_line = pd.Series(index=close.index)
    for i in range(length - 1, len(close)):
        if f90 == 0:
            f90 = 1.0
            f0 = 0.0
            f88 = max(length - 1.0, 5.0)
            f8 = 100.0 * close.iloc[i]
            f18 = 3.0 / (length + 2.0)
            f20 = 1.0 - f18
        else:
            if f88 <= f90:
                f90 = f88 + 1
            else:
                f90 += 1
            f10 = f8
            f8 = 100 * close.iloc[i]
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
            v4 = max(0.0, min(100.0, v4))
        else:
            v4 = 50.0
        rsx_line.iloc[i] = v4
    return rsx_line


def rvgi(dataframe: pd.DataFrame, length: int = 14, swma_length: int = 4) -> pd.DataFrame:
    open_ = dataframe["open"]
    high = dataframe["high"]
    low = dataframe["low"]
    close = dataframe["close"]

    def swma(series, length):
        weights = np.arange(1, length + 1)
        return series.rolling(window=length).apply(lambda x: np.dot(x, weights) / weights.sum())

    close_open_range = close - open_
    high_low_range = high - low
    numerator = swma(close_open_range, swma_length).rolling(length).sum()
    denominator = swma(high_low_range, swma_length).rolling(length).sum()
    rvgi_line = numerator / denominator
    signal_line = swma(rvgi_line, swma_length)
    return pd.DataFrame({"rvgi": rvgi_line, "signal": signal_line})


def slope(
    dataframe: pd.DataFrame, length: int = 1, as_angle: bool = False, to_degrees: bool = False
) -> pd.Series:
    close = dataframe["close"]
    slope_line = close.diff(length) / length
    if as_angle:
        slope_line = np.arctan(slope_line)
        if to_degrees:
            slope_line = np.degrees(slope_line)
    return slope_line


def adx(dataframe: pd.DataFrame, period: int = 14) -> pd.DataFrame:
    high = dataframe["high"].to_numpy(dtype=float)
    low = dataframe["low"].to_numpy(dtype=float)
    close = dataframe["close"].to_numpy(dtype=float)
    size = len(dataframe)
    plus_di = np.full(size, np.nan, dtype=float)
    minus_di = np.full(size, np.nan, dtype=float)
    adx_values = np.full(size, np.nan, dtype=float)
    if size <= period:
        return pd.DataFrame(
            {"adx": adx_values, "+di": plus_di, "-di": minus_di},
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

    smoothed_tr = np.sum(true_range[1:period])
    smoothed_plus_dm = np.sum(plus_dm[1:period])
    smoothed_minus_dm = np.sum(minus_dm[1:period])
    dx = np.full(size, np.nan, dtype=float)
    for index in range(period, size):
        smoothed_tr = smoothed_tr - smoothed_tr / period + true_range[index]
        smoothed_plus_dm = smoothed_plus_dm - smoothed_plus_dm / period + plus_dm[index]
        smoothed_minus_dm = smoothed_minus_dm - smoothed_minus_dm / period + minus_dm[index]
        if smoothed_tr == 0:
            plus_di[index] = 0
            minus_di[index] = 0
            dx[index] = 0
            continue
        plus_di[index] = 100 * smoothed_plus_dm / smoothed_tr
        minus_di[index] = 100 * smoothed_minus_dm / smoothed_tr
        sum_di = plus_di[index] + minus_di[index]
        dx[index] = 0 if sum_di == 0 else 100 * abs(plus_di[index] - minus_di[index]) / sum_di

    first_adx = 2 * period - 1
    if size > first_adx:
        adx_values[first_adx] = np.nanmean(dx[period : first_adx + 1])
        for index in range(first_adx + 1, size):
            if np.isnan(dx[index]):
                adx_values[index] = adx_values[index - 1]
            else:
                adx_values[index] = (adx_values[index - 1] * (period - 1) + dx[index]) / period

    return pd.DataFrame(
        {"adx": adx_values, "+di": plus_di, "-di": minus_di},
        index=dataframe.index,
    )


def ker(dataframe: pd.DataFrame, period: int = 14) -> pd.Series:
    close = dataframe["close"]
    direction = abs(close - close.shift(period))
    daily_change = abs(close - close.shift(1))
    volatility = daily_change.rolling(window=period).sum()
    ker = direction / volatility.replace(0, 1e-10)
    ker = ker.clip(0, 1)
    return ker
