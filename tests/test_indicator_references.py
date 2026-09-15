"""What each indicator is supposed to compute, stated independently of how it does.

`test_indicators.py` pins the *contract* -- return kind, columns, warm-up
positions, and a digest of this implementation's own output. That catches
change. It cannot catch wrongness: a digest of a wrong number is a stable
digest. Fifty of the fifty-five callables had no other evidence.

So this file states the definitions again, from the reference literature rather
than from `ohlryn/indicators.py`, and compares. Where a formula has a canonical
closed form it is rewritten here in a deliberately different style. Where it
does not, the checks are analytic properties the definition forces -- the lag a
weighted mean must have on a straight line, the range a bounded oscillator may
occupy, the equivariance a price-scale reading must show under a change of
currency unit.

A property test earns its place by being able to fail. Every group below was
run against a deliberately broken variant before being kept.
"""

from __future__ import annotations

import inspect
import json
from math import comb
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import ohlryn.indicators as indicators

# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


def _frame(close: np.ndarray, volume: np.ndarray | None = None) -> pd.DataFrame:
    close = np.asarray(close, dtype=float)
    open_ = np.concatenate([[close[0]], close[:-1]])
    size = len(close)
    return pd.DataFrame(
        {
            "open": open_,
            "high": np.maximum(open_, close) * 1.004,
            "low": np.minimum(open_, close) * 0.996,
            "close": close,
            "volume": np.full(size, 1e4) if volume is None else volume,
        },
        index=pd.RangeIndex(size),
    )


def _market(size: int = 400, seed: int = 11) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, size)))
    return _frame(close, rng.uniform(1e3, 1e5, size))


def _ramp(size: int = 200, slope: float = 0.5, start: float = 100.0) -> pd.DataFrame:
    return _frame(start + slope * np.arange(size, dtype=float))


def _flat(size: int = 120, level: float = 100.0) -> pd.DataFrame:
    return _frame(np.full(size, level))


def _halted(size: int = 120, level: float = 100.0) -> pd.DataFrame:
    """Not just an unchanged close -- a bar with no range at all."""

    return pd.DataFrame(
        {
            "open": np.full(size, level),
            "high": np.full(size, level),
            "low": np.full(size, level),
            "close": np.full(size, level),
            "volume": np.full(size, 1e4),
        },
        index=pd.RangeIndex(size),
    )


def _values(result: pd.Series | pd.DataFrame) -> pd.DataFrame:
    return result.to_frame() if isinstance(result, pd.Series) else result


# --------------------------------------------------------------------------
# Canonical formulas, written from the definition
# --------------------------------------------------------------------------


def _wilder(values: pd.Series, length: int) -> pd.Series:
    """Wilder's smoothing: mean of the first `length` terms, then y += (x - y) / length."""

    raw = values.to_numpy(dtype=float)
    out = np.full(len(raw), np.nan)
    present = np.flatnonzero(~np.isnan(raw))
    if present.size == 0 or present[0] + length > len(raw):
        return pd.Series(out, index=values.index)
    start = int(present[0])
    out[start + length - 1] = raw[start : start + length].mean()
    for i in range(start + length, len(raw)):
        out[i] = out[i - 1] + (raw[i] - out[i - 1]) / length
    return pd.Series(out, index=values.index)


def _canonical_true_range(frame: pd.DataFrame) -> pd.Series:
    """True range needs a previous close, so the first bar has none."""

    previous = frame["close"].shift(1)
    spans = pd.concat(
        [
            frame["high"] - frame["low"],
            (frame["high"] - previous).abs(),
            (frame["low"] - previous).abs(),
        ],
        axis=1,
    )
    return spans.max(axis=1).where(previous.notna())


def _canonical_rsi(frame: pd.DataFrame, length: int = 14) -> pd.Series:
    change = frame["close"].diff()
    gain = _wilder(change.clip(lower=0), length)
    loss = _wilder((-change).clip(lower=0), length)
    result = 100 - 100 / (1 + gain / loss)
    # No losses at all is an unbounded ratio, which the definition sends to 100 --
    # but only when there were gains. No movement in either direction is undefined.
    result = result.mask((loss == 0) & (gain > 0), 100.0)
    return result.mask((loss == 0) & (gain == 0))


def _canonical_directional(frame: pd.DataFrame, length: int = 14) -> pd.DataFrame:
    up = frame["high"].diff()
    down = -frame["low"].diff()
    plus = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=frame.index).where(up.notna())
    minus = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=frame.index).where(
        down.notna()
    )

    def accumulated(values: pd.Series) -> np.ndarray:
        raw = values.to_numpy(dtype=float)
        out = np.full(len(raw), np.nan)
        running = np.nansum(raw[1:length])
        for i in range(length, len(raw)):
            running = running - running / length + raw[i]
            out[i] = running
        return out

    true_range = accumulated(_canonical_true_range(frame))
    return pd.DataFrame(
        {
            "plus_di": 100 * accumulated(plus) / true_range,
            "minus_di": 100 * accumulated(minus) / true_range,
        },
        index=frame.index,
    )


def _weights_of(name: str, length: int) -> np.ndarray:
    """Oldest-to-newest weights each weighted mean is defined to use."""

    if name == "sma":
        raw = np.ones(length)
    elif name == "wma":
        raw = np.arange(1, length + 1, dtype=float)
    elif name == "pwma":  # Pascal's triangle
        raw = np.array([comb(length - 1, k) for k in range(length)], dtype=float)
    elif name == "swma":  # symmetric sine, no zero at either end
        raw = np.sin(np.arange(1, length + 1) * np.pi / (length + 1))
    elif name == "sinma":  # rising quarter sine, no zero at the oldest bar
        raw = np.sin(np.arange(1, length + 1) * (np.pi / 2) / length)
    elif name == "fwma":
        fib = [1.0, 1.0]
        while len(fib) < length:
            fib.append(fib[-1] + fib[-2])
        raw = np.array(fib[-length:], dtype=float)
    else:  # pragma: no cover - guarded by the coverage test
        raise AssertionError(name)
    return raw / raw.sum()


def _rolling_weighted(frame: pd.DataFrame, weights: np.ndarray) -> pd.Series:
    return (
        frame["close"]
        .rolling(len(weights))
        .apply(lambda window: float(np.dot(window, weights)), raw=True)
    )


# --------------------------------------------------------------------------
# Weighted means: the weights themselves
# --------------------------------------------------------------------------

WEIGHTED_MEANS = ("sma", "wma", "pwma", "swma", "sinma", "fwma")


@pytest.mark.parametrize("name", WEIGHTED_MEANS)
@pytest.mark.parametrize("length", (4, 5, 10))
def test_a_weighted_mean_uses_the_weights_its_definition_names(name: str, length: int) -> None:
    frame = _market(120)
    expected = _rolling_weighted(frame, _weights_of(name, length))

    result = getattr(indicators, name)(frame, length)

    pd.testing.assert_series_equal(result, expected.rename(name))


@pytest.mark.parametrize("name", WEIGHTED_MEANS)
@pytest.mark.parametrize("length", (2, 3, 4, 10))
def test_every_bar_in_a_weighted_mean_window_carries_weight(name: str, length: int) -> None:
    """A zero weight silently shortens the window, and a zero on the newest bar
    turns the mean into a lag: `swma(frame, 3)` was exactly `close.shift(1)`."""

    weights = _weights_of(name, length)

    assert np.isclose(weights.sum(), 1.0)
    assert (weights > 0).all(), f"{name}({length}) drops bars: {weights}"


# --------------------------------------------------------------------------
# Lag on a straight line: forced by the weights, independent of the code
# --------------------------------------------------------------------------

# A normalised weighted mean over close = a + b*t returns a + b*(t - lag), where
# lag = (n-1) - sum(k * w_k). These are the closed forms that follow.
RAMP_LAG = {
    "sma": 4.5,  # (n-1)/2
    "ema": 4.5,  # (n-1)/2 for span n
    "wma": 3.0,  # (n-1)/3
    "trima": 4.5,  # symmetric, so (n-1)/2 like the SMA it is built from
    "swma": 4.5,  # symmetric
    "smma": 9.0,  # alpha = 1/n, so (1-alpha)/alpha = n-1
    "rma": 9.0,
    "dema": 0.0,  # built to cancel first-order lag exactly
    "tema": 0.0,
    "linreg": 0.0,  # a straight line is fitted exactly
    "vwma": 4.5,  # constant volume degenerates to the SMA
}


@pytest.mark.parametrize(("name", "lag"), sorted(RAMP_LAG.items()))
def test_a_moving_average_lags_a_straight_line_by_its_defined_amount(name: str, lag: float) -> None:
    slope = 0.5
    frame = _ramp(200, slope=slope)

    result = getattr(indicators, name)(frame)

    actual = (frame["close"].iloc[-1] - result.iloc[-1]) / slope
    assert actual == pytest.approx(lag, abs=1e-6), f"{name} lags {actual}, not {lag}"


@pytest.mark.parametrize("name", ("hma", "zlema"))
def test_a_lag_reducing_average_tracks_a_straight_line_closely(name: str) -> None:
    """Hull and zero-lag averages do not claim exactly zero lag, but a lag of
    more than one bar would mean the lag-reduction stage is not working."""

    slope = 0.5
    frame = _ramp(200, slope=slope)

    result = getattr(indicators, name)(frame)

    lag = (frame["close"].iloc[-1] - result.iloc[-1]) / slope
    assert 0.0 <= lag <= 1.0, f"{name} lags {lag}"


MOVING_AVERAGES = (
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
    "alma",
    "trima",
    "swma",
    "sinma",
    "rma",
    "pwma",
    "linreg",
    "fwma",
    "tsf",
    "hl2",
    "hlc3",
    "hlcc4",
    "ohlc4",
    "percentile",
)


@pytest.mark.parametrize("name", MOVING_AVERAGES)
def test_a_moving_average_returns_the_level_of_a_constant_series(name: str) -> None:
    """Weights that do not sum to one show up here and nowhere else."""

    frame = _flat(220, level=100.0)

    result = getattr(indicators, name)(frame)

    assert np.allclose(result.dropna(), 100.0)


# --------------------------------------------------------------------------
# Named indicators against their canonical formula
# --------------------------------------------------------------------------


def test_atr_is_wilder_smoothed_true_range() -> None:
    frame = _market()
    expected = _wilder(_canonical_true_range(frame), 14)

    pd.testing.assert_series_equal(indicators.atr(frame), expected.rename("atr"))


def test_natr_is_atr_as_a_percentage_of_close() -> None:
    frame = _market()
    expected = 100 * indicators.atr(frame, 14) / frame["close"]

    pd.testing.assert_series_equal(indicators.natr(frame), expected.rename("natr"))


def test_rsi_uses_wilder_smoothing() -> None:
    frame = _market()

    pd.testing.assert_series_equal(indicators.rsi(frame), _canonical_rsi(frame).rename("rsi"))


def test_rsi_is_undefined_rather_than_zero_when_nothing_moves() -> None:
    """Zero reads as maximum oversold. A halted instrument has no reading at all."""

    assert indicators.rsi(_flat()).isna().all()


def test_kdj_is_undefined_rather_than_zero_when_nothing_moves() -> None:
    assert indicators.kdj(_halted()).isna().all(axis=None)


def test_dmi_agrees_with_adx_on_the_directional_pair() -> None:
    """Two directional answers in one module is one too many."""

    frame = _market()
    full = indicators.adx(frame)

    result = indicators.dmi(frame)

    pd.testing.assert_series_equal(result["plus_di"], full["plus_di"])
    pd.testing.assert_series_equal(result["minus_di"], full["minus_di"])


def test_dmi_matches_wilders_directional_movement() -> None:
    frame = _market()
    expected = _canonical_directional(frame)

    result = indicators.dmi(frame)

    np.testing.assert_allclose(
        result.to_numpy(dtype=float), expected.to_numpy(dtype=float), equal_nan=True, rtol=1e-9
    )


def test_bollinger_bands_use_the_population_deviation_and_report_the_basis() -> None:
    frame = _market()
    middle = frame["close"].rolling(20).mean()
    deviation = frame["close"].rolling(20).std(ddof=0)

    result = indicators.bollinger_bands(frame)

    assert list(result.columns) == ["upper", "middle", "lower"]
    pd.testing.assert_series_equal(result["middle"], middle.rename("middle"))
    pd.testing.assert_series_equal(result["upper"], (middle + 2 * deviation).rename("upper"))
    pd.testing.assert_series_equal(result["lower"], (middle - 2 * deviation).rename("lower"))


def test_trima_is_the_two_stage_average_talib_defines() -> None:
    frame = _market()
    close = frame["close"]

    np.testing.assert_allclose(
        indicators.trima(frame, 10).to_numpy(dtype=float),
        close.rolling(5).mean().rolling(6).mean().to_numpy(dtype=float),
        equal_nan=True,
    )
    np.testing.assert_allclose(
        indicators.trima(frame, 11).to_numpy(dtype=float),
        close.rolling(6).mean().rolling(6).mean().to_numpy(dtype=float),
        equal_nan=True,
    )


@pytest.mark.parametrize(("length", "smoothing"), ((8, 3), (10, 3), (14, 4), (20, 4), (30, 5)))
def test_hma_rounds_its_smoothing_window(length: int, smoothing: int) -> None:
    """int(sqrt(14)) is 3 where the definition asks for 4."""

    frame = _market()
    half = indicators.wma(frame, length // 2)
    full = indicators.wma(frame, length)
    weights = np.arange(1, smoothing + 1, dtype=float)
    expected = (
        (2 * half - full)
        .rolling(smoothing)
        .apply(lambda window: float(np.dot(window, weights) / weights.sum()), raw=True)
    )

    pd.testing.assert_series_equal(indicators.hma(frame, length), expected.rename("hma"))


def test_kdj_smooths_with_the_one_third_constant() -> None:
    frame = _market()
    high, low, close = frame["high"], frame["low"], frame["close"]
    span = high.rolling(9).max() - low.rolling(9).min()
    rsv = (100 * (close - low.rolling(9).min()) / span).where(span != 0)
    k = rsv.ewm(alpha=1 / 3, adjust=False).mean()
    d = k.ewm(alpha=1 / 3, adjust=False).mean()

    result = indicators.kdj(frame)

    np.testing.assert_allclose(result["k"].to_numpy(float), k.to_numpy(float), equal_nan=True)
    np.testing.assert_allclose(result["d"].to_numpy(float), d.to_numpy(float), equal_nan=True)
    np.testing.assert_allclose(
        result["j"].to_numpy(float), (3 * k - 2 * d).to_numpy(float), equal_nan=True
    )


def test_kst_is_the_weighted_sum_of_smoothed_rates_of_change() -> None:
    """The rates are already percentages; multiplying by a hundred again is a
    hundredfold reading no published threshold applies to."""

    frame = _market()
    close = frame["close"]
    roc = lambda length: (close / close.shift(length) - 1) * 100  # noqa: E731
    expected = (
        roc(10).rolling(10).mean()
        + 2 * roc(15).rolling(10).mean()
        + 3 * roc(20).rolling(10).mean()
        + 4 * roc(30).rolling(15).mean()
    )

    result = indicators.kst(frame)

    np.testing.assert_allclose(
        result["kst"].to_numpy(float), expected.to_numpy(float), equal_nan=True
    )
    np.testing.assert_allclose(
        result["signal"].to_numpy(float),
        expected.rolling(9).mean().to_numpy(float),
        equal_nan=True,
    )


def test_rvgi_uses_the_symmetric_weights_the_index_is_defined_with() -> None:
    frame = _market()
    weights = np.array([1.0, 2.0, 2.0, 1.0]) / 6.0
    smooth = lambda s: s.rolling(4).apply(  # noqa: E731
        lambda window: float(np.dot(window, weights)), raw=True
    )
    numerator = smooth(frame["close"] - frame["open"]).rolling(14).sum()
    denominator = smooth(frame["high"] - frame["low"]).rolling(14).sum()
    line = numerator / denominator

    result = indicators.rvgi(frame)

    np.testing.assert_allclose(result["rvgi"].to_numpy(float), line.to_numpy(float), equal_nan=True)
    np.testing.assert_allclose(
        result["signal"].to_numpy(float), smooth(line).to_numpy(float), equal_nan=True
    )


def test_vhf_measures_the_close_range_against_the_distance_travelled() -> None:
    frame = _market()
    close = frame["close"]
    expected = (close.rolling(28).max() - close.rolling(28).min()) / close.diff().abs().rolling(
        28
    ).sum()

    pd.testing.assert_series_equal(indicators.vhf(frame), expected.rename("vhf"))


def test_the_stochastic_variants_differ_by_how_much_they_smooth_k() -> None:
    """`full` returned the same numbers as `slow`, which made the mode useless."""

    frame = _market()
    high, low, close = frame["high"], frame["low"], frame["close"]
    raw = 100 * (close - low.rolling(14).min()) / (high.rolling(14).max() - low.rolling(14).min())

    fast = indicators.stochastic(frame, stoch_type="fast")
    slow = indicators.stochastic(frame, stoch_type="slow")
    full = indicators.stochastic(frame, smooth_k=5, stoch_type="full")

    np.testing.assert_allclose(fast["fast_k"].to_numpy(float), raw.to_numpy(float), equal_nan=True)
    np.testing.assert_allclose(
        slow["slow_k"].to_numpy(float), raw.rolling(3).mean().to_numpy(float), equal_nan=True
    )
    np.testing.assert_allclose(
        full["full_k"].to_numpy(float), raw.rolling(5).mean().to_numpy(float), equal_nan=True
    )
    assert not np.allclose(slow.to_numpy(dtype=float), full.to_numpy(dtype=float), equal_nan=True)


def test_ppo_defaults_to_the_exponential_averages_it_is_defined_with() -> None:
    frame = _market()
    close = frame["close"]
    fast = close.ewm(span=12, adjust=False).mean()
    slow = close.ewm(span=26, adjust=False).mean()
    expected = 100 * (fast - slow) / slow

    result = indicators.ppo(frame)

    np.testing.assert_allclose(
        result["ppo"].to_numpy(float), expected.to_numpy(float), equal_nan=True
    )


def test_rsx_reports_no_value_until_it_has_one() -> None:
    """It emitted a literal 50.0 for its whole warm-up, which the module's
    warm-up contract forbids and a `< 50` rule reads as a live neutral."""

    frame = _market()

    result = indicators.rsx(frame)

    warm_up = result.dropna()
    assert not (warm_up.iloc[:20] == 50.0).all()


def test_svapo_reads_falling_volume_trend_on_its_falling_leg() -> None:
    source = inspect.getsource(indicators.svapo)

    assert "vtr < vtr.shift(1)" in source, "the down leg still asks for a rising volume trend"


def test_qqe_separates_an_upward_crossing_from_a_downward_one() -> None:
    frame = _market(600, seed=5)

    trend = indicators.qqe(frame)["trend"]

    counts = trend.value_counts()
    assert set(counts.index) == {1, -1}
    assert min(counts) / max(counts) > 0.2, f"one direction swallows the other: {counts.to_dict()}"


def test_supertrend_bands_sit_one_atr_multiple_from_the_midpoint() -> None:
    frame = _market()
    midpoint = (frame["high"] + frame["low"]) / 2
    span = indicators.atr(frame, 10) * 3.0

    result = indicators.supertrend(frame)

    # Each final band is the basic band, held until price closes through it, so it
    # can never sit further out than the basic band it was built from.
    assert (result["upper"].dropna() >= (midpoint - span).dropna()).all()
    assert (result["lower"].dropna() <= (midpoint + span).dropna()).all()
    # The line is whichever band the trend is standing on, and nothing else.
    uptrend = result["in_uptrend"].astype("boolean").fillna(False)
    expected = result["lower"].where(uptrend, result["upper"])
    np.testing.assert_allclose(
        result["supertrend"].to_numpy(float), expected.to_numpy(float), equal_nan=True
    )


def test_fibonacci_bollinger_bands_place_each_level_on_its_ratio() -> None:
    frame = _market()
    hlc3 = (frame["high"] + frame["low"] + frame["close"]) / 3
    weighted = (hlc3 * frame["volume"]).rolling(200).sum() / frame["volume"].rolling(200).sum()
    deviation = 3.0 * hlc3.rolling(200).std(ddof=0)

    result = indicators.fibonacci_bollinger_bands(frame)

    np.testing.assert_allclose(
        result["basis"].to_numpy(float), weighted.to_numpy(float), equal_nan=True
    )
    np.testing.assert_allclose(
        result["deviation"].to_numpy(float), deviation.to_numpy(float), equal_nan=True
    )
    for label, ratio in (("236", 0.236), ("500", 0.5), ("1000", 1.0)):
        np.testing.assert_allclose(
            result[f"upper_{label}"].to_numpy(float),
            (weighted + ratio * deviation).to_numpy(float),
            equal_nan=True,
        )
        np.testing.assert_allclose(
            result[f"lower_{label}"].to_numpy(float),
            (weighted - ratio * deviation).to_numpy(float),
            equal_nan=True,
        )


# --------------------------------------------------------------------------
# Properties every indicator of a given kind must have
# --------------------------------------------------------------------------

# How a reading must respond when the instrument is quoted in a different unit.
# "affine" moves with price, "spread" scales but ignores the offset, "pure" is
# dimensionless, "ratio" is scale-free but measured against the price level.
EQUIVARIANCE = {
    "affine": (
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
        "alma",
        "trima",
        "swma",
        "sinma",
        "rma",
        "pwma",
        "linreg",
        "fwma",
        "bollinger_bands",
        "linreg_channel",
    ),
    "spread": ("atr", "macd", "awesome_oscillator", "bear_power", "momentum", "efi", "slope"),
    "pure": (
        "rsi",
        "stochastic",
        "dmi",
        "ultimate_oscillator",
        "williams_percent_range",
        "stochastic_k",
        "stochastic_kd",
        "vhf",
        "cti",
        "kdj",
        "pgo",
        "psl",
        "pvo",
        "qqe",
        "rsx",
        "rvgi",
        "adx",
        "ker",
        "chop",
    ),
    "ratio": ("natr", "mpi", "kst", "ppo", "roc", "svapo"),
}


@pytest.mark.parametrize(
    ("kind", "name"), [(k, n) for k, names in EQUIVARIANCE.items() for n in names]
)
def test_an_indicator_responds_to_a_change_of_unit_as_its_kind_requires(
    kind: str, name: str
) -> None:
    frame = _market()
    function = getattr(indicators, name)

    def quoted(scale: float, offset: float) -> np.ndarray:
        moved = frame.copy()
        for column in ("open", "high", "low", "close"):
            moved[column] = scale * moved[column] + offset
        return _values(function(moved)).iloc[-1].to_numpy(dtype=float, na_value=np.nan)

    plain = _values(function(frame)).iloc[-1].to_numpy(dtype=float, na_value=np.nan)
    scaled, shifted = quoted(3.0, 0.0), quoted(1.0, 50.0)

    if kind == "affine":
        np.testing.assert_allclose(scaled, 3.0 * plain, equal_nan=True, rtol=1e-8)
        np.testing.assert_allclose(shifted, plain + 50.0, equal_nan=True, rtol=1e-8)
    elif kind == "spread":
        np.testing.assert_allclose(scaled, 3.0 * plain, equal_nan=True, rtol=1e-8)
        np.testing.assert_allclose(shifted, plain, equal_nan=True, rtol=1e-8)
    elif kind == "pure":
        np.testing.assert_allclose(scaled, plain, equal_nan=True, rtol=1e-8)
        np.testing.assert_allclose(shifted, plain, equal_nan=True, rtol=1e-8)
    else:  # ratio -- scale-free, but the price level is part of the reading
        np.testing.assert_allclose(scaled, plain, equal_nan=True, rtol=1e-8)


def test_squeeze_marks_the_two_crossings_and_nothing_between_them() -> None:
    """A squeeze and a release are two events, not a flag and its negation.

    While the corridors overlap neither has happened, and a reading that made
    `released` the complement of `squeezed` would report a release on every bar
    that simply was not tight.
    """

    frame = _market(500)
    length, bollinger_width, keltner_width = 20, 2.0, 1.5
    close = frame["close"]
    basis = close.rolling(length).mean()
    deviation = bollinger_width * close.rolling(length).std(ddof=0)
    channel = ((frame["high"] + frame["low"] + close) / 3).ewm(span=length, adjust=False).mean()
    width = keltner_width * indicators.atr(frame, 10)

    result = indicators.squeeze(frame)

    inside = (basis + deviation < channel + width) & (basis - deviation > channel - width)
    outside = (basis + deviation > channel + width) & (basis - deviation < channel - width)
    known = deviation.notna() & width.notna()
    assert result["squeezed"].eq(inside.where(known)).where(known).all()
    assert result["released"].eq(outside.where(known)).where(known).all()
    # Neither state is the other's complement, and they never hold at once.
    assert not (result["squeezed"].fillna(False) & result["released"].fillna(False)).any()
    assert result["squeezed"].fillna(False).any()
    assert result["released"].fillna(False).any()
    assert result.loc[~known, ["squeezed", "released"]].isna().all(axis=None)


def test_squeeze_momentum_is_the_detrended_close_fitted_over_the_window() -> None:
    frame = _market(500)
    length = 20
    midpoint = (frame["high"].rolling(length).max() + frame["low"].rolling(length).min()) / 2
    baseline = (midpoint + frame["close"].rolling(length).mean()) / 2
    detrended = (frame["close"] - baseline).to_numpy(dtype=float)
    positions = np.arange(length, dtype=float)
    expected = np.full(len(detrended), np.nan)
    for end in range(length - 1, len(detrended)):
        window = detrended[end - length + 1 : end + 1]
        if np.isnan(window).any():
            continue
        slope, intercept = np.polyfit(positions, window, 1)
        expected[end] = slope * (length - 1) + intercept

    result = indicators.squeeze(frame)["momentum"].to_numpy(dtype=float)

    shared = ~np.isnan(expected) & ~np.isnan(result)
    np.testing.assert_allclose(result[shared], expected[shared], rtol=1e-8, atol=1e-10)


def test_donchian_only_reports_prices_the_window_actually_traded() -> None:
    frame = _market(300)
    length = 20

    result = indicators.donchian(frame, length)

    settled = result.dropna()
    assert (settled["upper"] <= frame["high"].rolling(length).max().dropna()).all()
    assert (settled["lower"] >= frame["low"].rolling(length).min().dropna()).all()
    assert (settled["upper"] >= settled["lower"]).all()
    np.testing.assert_allclose(settled["middle"], (settled["upper"] + settled["lower"]) / 2)


def test_keltner_width_comes_from_range_rather_than_deviation() -> None:
    """Bollinger and Keltner must respond differently to a gap, or the squeeze
    between them can never open."""

    frame = _market(300)
    channel = indicators.keltner(frame)

    np.testing.assert_allclose(
        (channel["upper"] - channel["middle"]).dropna(),
        (2.0 * indicators.atr(frame, 10)).dropna(),
        rtol=1e-12,
    )
    np.testing.assert_allclose(
        (channel["middle"] - channel["lower"]).dropna(),
        (channel["upper"] - channel["middle"]).dropna(),
        rtol=1e-12,
    )


def test_bull_and_bear_power_measure_the_same_distance_from_opposite_ends() -> None:
    """Elder's pair is one reading split in two; a bull figure alone says how far
    buyers reached but not whether sellers reached further."""

    frame = _market(300)
    consensus = frame["close"].ewm(span=13, adjust=False).mean()

    bull = indicators.bull_power(frame)
    bear = indicators.bear_power(frame)

    pd.testing.assert_series_equal(bull, (frame["high"] - consensus).rename("bull_power"))
    pd.testing.assert_series_equal(bear, (frame["low"] - consensus).rename("bear_power"))
    # Their difference is the bar's own range, whatever the average is doing.
    np.testing.assert_allclose(
        (bull - bear).to_numpy(float), (frame["high"] - frame["low"]).to_numpy(float)
    )


def test_percent_b_places_the_close_on_its_own_bands() -> None:
    frame = _market(300)
    bands = indicators.bollinger_bands(frame)

    result = indicators.percent_b(frame)

    expected = (frame["close"] - bands["lower"]) / (bands["upper"] - bands["lower"])
    np.testing.assert_allclose(
        result.to_numpy(float), expected.to_numpy(float), equal_nan=True, rtol=1e-12
    )
    # Zero and one are the bands themselves, and price may sit outside them.
    settled = result.dropna()
    assert (settled < 0).any() or (settled > 1).any()


def test_bandwidth_is_the_band_span_against_where_the_bands_sit() -> None:
    frame = _market(300)
    bands = indicators.bollinger_bands(frame)

    result = indicators.bandwidth(frame)

    np.testing.assert_allclose(
        result.to_numpy(float),
        ((bands["upper"] - bands["lower"]) / bands["middle"]).to_numpy(float),
        equal_nan=True,
        rtol=1e-12,
    )
    assert (result.dropna() > 0).all()


def test_zscore_counts_deviations_from_the_mean() -> None:
    frame = _market(300)
    close = frame["close"]

    result = indicators.zscore(frame)

    expected = (close - close.rolling(20).mean()) / close.rolling(20).std(ddof=0)
    np.testing.assert_allclose(
        result.to_numpy(float), expected.to_numpy(float), equal_nan=True, rtol=1e-12
    )
    # It is pgo's sibling: same numerator, a different measure of spread.
    assert not np.allclose(
        result.dropna().to_numpy(float)[-50:],
        indicators.pgo(frame, 20).dropna().to_numpy(float)[-50:],
    )


def test_a_gap_in_the_input_ends_wma_and_only_wma() -> None:
    """A missing close stops `wma` for good; its siblings resume without it.

    The guard that does this lives in `wma` alone, and a refactor that folded
    the weighted means onto one helper dropped it silently -- the fixtures the
    change was checked against had no gaps to notice with.
    """

    close = np.arange(1.0, 21.0)
    close[6] = np.nan
    frame = pd.DataFrame({"close": close})

    assert indicators.wma(frame, 3).iloc[6:].isna().all()
    assert indicators.hma(frame, 4).iloc[6:].isna().all()
    for sibling in ("sma", "alma", "swma", "sinma", "pwma", "fwma"):
        resumed = getattr(indicators, sibling)(frame, 3)
        assert resumed.iloc[-1] == resumed.iloc[-1], f"{sibling} did not resume"


def test_natr_is_undefined_rather_than_zero_at_a_zero_close() -> None:
    """A reading measured against price has no value where price is zero, and
    zero is a reading rather than the absence of one."""

    frame = _market(60)
    frame.loc[frame.index[-5:], "close"] = 0.0

    assert indicators.natr(frame).iloc[-5:].isna().all()


def test_variance_scales_with_the_square_of_the_unit() -> None:
    """A second-moment reading is neither a spread nor dimensionless."""

    frame = _market()
    scaled = frame.copy()
    for column in ("open", "high", "low", "close"):
        scaled[column] = 3.0 * scaled[column]

    np.testing.assert_allclose(
        indicators.variance(scaled).dropna().to_numpy(float),
        9.0 * indicators.variance(frame).dropna().to_numpy(float),
        rtol=1e-8,
    )


def test_linreg_angle_is_the_arctangent_of_the_slope() -> None:
    """The angle is a non-linear image of a spread, so it has no equivariance
    class of its own; what it must hold is its relationship to the slope."""

    frame = _market()

    np.testing.assert_allclose(
        indicators.linreg_angle(frame).dropna().to_numpy(float),
        np.degrees(np.arctan(indicators.linreg_slope(frame).dropna().to_numpy(float))),
        rtol=1e-12,
    )


BOUNDS = {
    "rsi": (0, 100),
    "stochastic": (0, 100),
    "stochastic_k": (0, 100),
    "stochastic_kd": (0, 100),
    "williams_percent_range": (-100, 0),
    "ultimate_oscillator": (0, 100),
    "rsx": (0, 100),
    "psl": (0, 100),
    "ker": (0, 1),
    "cti": (-1, 1),
    "chop": (0, 100),
    "adx": (0, 100),
    "dmi": (0, 100),
    "adxr": (0, 100),
    "aroon": (0, 100),
    "mfi": (0, 100),
    "percent_rank": (0, 100),
    "stochastic_rsi": (0, 100),
    "rvi": (0, 100),
    "cmo": (-100, 100),
    "bop": (-1, 1),
    "cmf": (-1, 1),
    "correlation": (-1, 1),
}


@pytest.mark.parametrize(("name", "bounds"), sorted(BOUNDS.items()))
def test_a_bounded_reading_stays_inside_its_range(name: str, bounds: tuple[float, float]) -> None:
    low, high = bounds
    for frame in (_market(), _market(300, seed=77), _ramp(), _flat()):
        values = _values(getattr(indicators, name)(frame)).to_numpy(dtype=float, na_value=np.nan)
        finite = values[~np.isnan(values)]
        assert np.isfinite(finite).all(), f"{name} left the real line"
        assert (finite >= low - 1e-9).all() and (finite <= high + 1e-9).all()


@pytest.mark.parametrize("name", sorted(set(indicators.__all__) - {"pvo"}))
def test_an_indicator_reads_the_bar_it_reports_on(name: str) -> None:
    """A reading that does not move when the latest bar does is reporting on an
    earlier bar. `swma(frame, 3)` was exactly `close.shift(1)`."""

    frame = _market()
    function = getattr(indicators, name)
    before = pd.to_numeric(_values(function(frame)).iloc[-1], errors="coerce").to_numpy(dtype=float)

    def nudged(price_scale: float, volume_scale: float) -> np.ndarray:
        # Move the close *within* its bar. Scaling the whole bar leaves every
        # ratio-shaped reading -- bop -- algebraically untouched, which would
        # make this test pass for the wrong reason.
        moved = frame.copy()
        last = moved.index[-1]
        close = moved.loc[last, "close"] * price_scale
        moved.loc[last, "close"] = close
        moved.loc[last, "high"] = max(moved.loc[last, "high"], close)
        moved.loc[last, "low"] = min(moved.loc[last, "low"], close)
        moved.loc[last, "volume"] = moved["volume"].max() * volume_scale
        return pd.to_numeric(_values(function(moved)).iloc[-1], errors="coerce").to_numpy(
            dtype=float
        )

    # A count-valued reading such as psl only moves once the nudge flips the
    # bar's sign, and pvi and nvi each read the close on only one side of a
    # volume change. So the claim is that *some* nudge reaches the reading --
    # one that reaches none of them is reporting on an earlier bar.
    assert any(
        not np.allclose(before, nudged(price, volume), equal_nan=True, rtol=1e-12, atol=1e-12)
        for price in (1.05, 0.90)
        for volume in (2.0, 0.1)
    )


def test_no_returned_column_collides_with_the_callers_own() -> None:
    """A result is meant to be concatenated onto the frame it was derived from.

    A column called `close` cannot be, which is why a returned series carries
    its callable's name. `heikin_ashi` published `open`/`high`/`low`/`close`
    and reintroduced exactly that collision in frame form.
    """

    frame = _market(120)
    reserved = set(frame.columns)

    offenders = {
        f"{name}.{column}"
        for name in indicators.__all__
        for result in [getattr(indicators, name)(frame)]
        for column in _values(result).columns
        if str(column) in reserved
    }

    assert not offenders, sorted(offenders)


def test_no_indicator_returns_an_infinity_on_a_market_that_stops_moving() -> None:
    """An infinity propagates through a strategy silently; a NaN does not."""

    offenders = []
    for frame in (_flat(), _flat(200, level=50.0)):
        for name in indicators.__all__:
            values = _values(getattr(indicators, name)(frame)).to_numpy(
                dtype=float, na_value=np.nan
            )
            if np.isinf(values).any():
                offenders.append(name)

    assert not offenders, sorted(set(offenders))


# --------------------------------------------------------------------------
# Coverage
# --------------------------------------------------------------------------


def test_every_public_callable_has_reference_evidence() -> None:
    """A callable nobody checked is a callable whose digest means nothing."""

    source = inspect.getsource(inspect.getmodule(test_every_public_callable_has_reference_evidence))
    covered = {
        name
        for name in indicators.__all__
        if name in set().union(*EQUIVARIANCE.values())
        or name in BOUNDS
        or name in RAMP_LAG
        or name in WEIGHTED_MEANS
        or name in TALIB_CASES
        or name in MOVING_AVERAGES
        or f"indicators.{name}(" in source
    }

    assert covered == set(indicators.__all__), sorted(set(indicators.__all__) - covered)


# --------------------------------------------------------------------------
# The forty callables that have a TA-Lib counterpart
# --------------------------------------------------------------------------

_TALIB = json.loads((Path(__file__).parent / "fixtures" / "talib-reference.json").read_text())


def _talib_frame() -> pd.DataFrame:
    """The frame TA-Lib's recorded answers were computed on.

    The inputs are regenerated from the seed rather than stored, because a
    committed copy of six hundred floats is a second thing that can drift from
    the one the expectations belong to. `numpy`'s PCG64 stream is stable across
    versions, so the frame this builds is the frame TA-Lib saw.
    """

    size = _TALIB["input"]["size"]
    rng = np.random.default_rng(_TALIB["input"]["seed"])
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.011, size)))
    open_ = np.concatenate([[close[0]], close[:-1]])
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.005, size)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.005, size)))
    return pd.DataFrame(
        {
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": rng.uniform(1e3, 1e5, size),
        },
        index=pd.RangeIndex(size),
    )


_RECORDED_FROM = _TALIB["input"]["first_recorded_row"]


def _recorded(key: str, column: str | None = None) -> np.ndarray:
    """The reference answers, aligned back onto the full frame.

    Only the rows the comparison reads are stored. The window below starts at
    row 350 and every indicator here is warm long before that, so the earlier
    rows would be six hundred floats nobody looks at.
    """

    stored = _TALIB["expected"][key] if column is None else _TALIB["expected"][key][column]
    values = np.array([np.nan if value is None else value for value in stored], dtype=float)
    return np.concatenate([np.full(_RECORDED_FROM, np.nan), values])


# name -> (call, recorded key, columns in the recorded order)
TALIB_CASES: dict[str, tuple[dict, str, tuple[str, ...] | None]] = {
    "obv": ({}, "obv", None),
    "ad": ({}, "ad", None),
    "chaikin_oscillator": ({}, "chaikin_oscillator", None),
    "cmf": ({}, "cmf", None),
    "mfi": ({}, "mfi", None),
    "vwap": ({}, "vwap", None),
    "pvt": ({}, "pvt", None),
    "nvi": ({}, "nvi", None),
    "pvi": ({}, "pvi", None),
    "rvol": ({}, "rvol", None),
    "ohlc4": ({}, "ohlc4", None),
    "hl2": ({}, "hl2", None),
    "hlc3": ({}, "hlc3", None),
    "hlcc4": ({}, "hlcc4", None),
    "avgdev": ({}, "avgdev", None),
    "heikin_ashi": ({}, "heikin_ashi", ("ha_open", "ha_high", "ha_low", "ha_close")),
    "stdev": ({}, "stdev", None),
    "variance": ({}, "variance", None),
    "correlation": ({}, "correlation", None),
    "beta": ({}, "beta", None),
    "linreg_slope": ({}, "linreg_slope", None),
    "linreg_angle": ({}, "linreg_angle", None),
    "linreg_intercept": ({}, "linreg_intercept", None),
    "tsf": ({}, "tsf", None),
    "percentile": ({}, "percentile", None),
    "percent_rank": ({}, "percent_rank", None),
    "adr": ({}, "adr", None),
    "cvi": ({}, "cvi", None),
    "mass_index": ({}, "mass_index", None),
    "rvi": ({}, "rvi", None),
    "cci": ({}, "cci", None),
    "aroon": ({}, "aroon", ("aroon_down", "aroon_up")),
    "trix": ({}, "trix", None),
    "tsi": ({}, "tsi", None),
    "stochastic_rsi": ({}, "stochastic_rsi", ("k", "d")),
    "vortex": ({}, "vortex", ("plus_vi", "minus_vi")),
    "cmo": ({}, "cmo", None),
    "bop": ({}, "bop", None),
    "dpo": ({}, "dpo", None),
    "adxr": ({}, "adxr", None),
    "donchian": ({}, "donchian", ("upper", "middle", "lower")),
    "keltner": ({}, "keltner", ("upper", "middle", "lower")),
    # Audited by hand first, then moved here so a regression cannot slip past.
    "sma": ({"length": 10}, "sma", None),
    "ema": ({"length": 10}, "ema", None),
    "wma": ({"length": 10}, "wma", None),
    "dema": ({"length": 10}, "dema", None),
    "tema": ({"length": 10}, "tema", None),
    "trima": ({"length": 10}, "trima", None),
    "kama": ({"length": 10}, "kama", None),
    "t3": ({"length": 10}, "t3", None),
    "atr": ({}, "atr", None),
    "natr": ({}, "natr", None),
    "rsi": ({}, "rsi", None),
    "linreg": ({"length": 10}, "linreg", None),
    "momentum": ({"length": 10}, "momentum", None),
    "roc": ({"length": 10}, "roc", None),
    "williams_percent_range": ({}, "williams_percent_range", None),
    "ultimate_oscillator": ({}, "ultimate_oscillator", None),
    "macd": ({}, "macd", ("macd", "signal", "histogram")),
    "bollinger_bands": ({}, "bollinger_bands", ("upper", "middle", "lower")),
    "stochastic": ({}, "stochastic", ("fast_k", "fast_d")),
    "stochastic_k": ({}, "stochastic_k", None),
    "dmi": ({}, "dmi", ("plus_di", "minus_di")),
    "adx": ({}, "adx", ("adx", "plus_di", "minus_di")),
    "ppo": ({}, "ppo", ("ppo",)),
    "awesome_oscillator": ({}, "awesome_oscillator", None),
    "efi": ({}, "efi", None),
    "kst": ({}, "kst", ("kst", "signal")),
    "pvo": ({}, "pvo", ("pvo", "signal", "histogram")),
}

# Exponential averages are seeded the pandas way here and the TA-Lib way there,
# so these carry a transient that decays instead of a difference that stays.
# The bound is what the seed has left by row 350, not a licence to drift.
SEEDED = {"trix": 1e-7, "chaikin_oscillator": 1e-9, "tsi": 1e-9, "cvi": 1e-9, "mass_index": 1e-9}


@pytest.mark.parametrize("name", sorted(TALIB_CASES))
def test_an_indicator_reproduces_what_talib_computed(name: str) -> None:
    """TA-Lib is the reference implementation; its answers are recorded, not imported.

    Building it needs a C library the test environment does not carry, so the
    expectations were captured once from TA-Lib 0.6.4 and committed. That keeps
    the check running everywhere while still comparing against something this
    repository did not write.
    """

    kwargs, key, columns = TALIB_CASES[name]
    frame = _talib_frame()
    tolerance = SEEDED.get(name, 1e-9)

    result = getattr(indicators, name)(frame, **kwargs)

    pairs = (
        [(key, _recorded(key), result)]
        if columns is None
        else [(column, _recorded(key, column), result[column]) for column in columns]
    )
    for label, expected, actual in pairs:
        actual = np.asarray(actual, dtype=float)
        shared = np.flatnonzero(~np.isnan(expected) & ~np.isnan(actual))
        settled = shared[shared >= 350]
        assert _RECORDED_FROM < 350
        assert len(settled) > 100, f"{label} barely overlaps TA-Lib's output"
        scale = float(np.nanstd(expected)) or 1.0
        drift = float(np.max(np.abs(actual[settled] - expected[settled])) / scale)
        assert drift < tolerance, f"{label} drifts {drift:.2e} from TA-Lib"


@pytest.mark.parametrize("percent", (25.0, 90.0))
def test_percentile_reports_a_value_the_window_actually_held(percent: float) -> None:
    """Nearest-rank, not interpolated: `percent` has to change the answer the
    same way TA-Lib's does, or the parameter is decorative."""

    frame = _talib_frame()
    expected = _recorded(f"percentile_{int(percent)}")

    result = np.asarray(indicators.percentile(frame, 30, percent), dtype=float)

    shared = np.flatnonzero(~np.isnan(expected) & ~np.isnan(result))
    assert len(shared) > 100
    np.testing.assert_allclose(result[shared], expected[shared], rtol=1e-9)


def test_the_recorded_reference_names_where_it_came_from() -> None:
    """Four of these have no TA-Lib counterpart and were taken from `ta`, so the
    fixture says which answers came from where."""

    assert _TALIB["source"]["talib"]["c_version"] == "0.6.4"
    assert _TALIB["source"]["ta"]["version"]
    assert set(_TALIB["source"]["from_ta"]) == {"awesome_oscillator", "efi", "kst", "pvo"}
    assert set(_TALIB["source"]["from_ta"]) <= set(TALIB_CASES)
    assert set(TALIB_CASES) <= set(indicators.__all__)
