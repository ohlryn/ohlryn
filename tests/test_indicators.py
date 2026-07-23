import inspect
import tomllib
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import ohlryn.indicators as indicators

PUBLIC_SIGNATURES = {
    "atr": "(dataframe: pandas.DataFrame, window: int = 14) -> pandas.Series",
    "sma": "(dataframe: pandas.DataFrame, window: int = 10) -> pandas.Series",
    "ema": "(dataframe: pandas.DataFrame, window: int = 10) -> pandas.Series",
    "wma": "(dataframe: pandas.DataFrame, window: int = 10) -> pandas.Series",
    "hma": "(dataframe: pandas.DataFrame, window: int = 10) -> pandas.Series",
    "t3": (
        "(dataframe: pandas.DataFrame, period: int = 10, vfactor: float = 0.7) -> pandas.Series"
    ),
    "vwma": "(dataframe: pandas.DataFrame, window: int = 10) -> pandas.Series",
    "smma": "(dataframe: pandas.DataFrame, window: int = 10) -> pandas.Series",
    "tema": "(dataframe: pandas.DataFrame, window: int = 10) -> pandas.Series",
    "dema": "(dataframe: pandas.DataFrame, window: int = 10) -> pandas.Series",
    "zlema": "(dataframe: pandas.DataFrame, window: int = 10) -> pandas.Series",
    "kama": (
        "(dataframe: pandas.DataFrame, period: int = 10, fast_sc: int = 2, "
        "slow_sc: int = 30) -> pandas.Series"
    ),
    "natr": "(dataframe: pandas.DataFrame, period: int = 14) -> pandas.Series",
    "alma": (
        "(dataframe: pandas.DataFrame, window: int = 10, offset: float = 0.85, "
        "sigma: float = 6) -> pandas.Series"
    ),
    "trima": "(dataframe: pandas.DataFrame, window: int = 10) -> pandas.Series",
    "swma": "(dataframe: pandas.DataFrame, window: int = 10) -> pandas.Series",
    "sinma": "(dataframe: pandas.DataFrame, window: int = 10) -> pandas.Series",
    "rma": "(dataframe: pandas.DataFrame, window: int = 10) -> pandas.Series",
    "pwma": "(dataframe: pandas.DataFrame, window: int = 10) -> pandas.Series",
    "linreg": "(dataframe: pandas.DataFrame, window: int = 10) -> pandas.Series",
    "fwma": "(dataframe: pandas.DataFrame, window: int = 10) -> pandas.Series",
    "chop": ("(dataframe: pandas.DataFrame, period=14, atr_period=1, ln=False, scalar=100)"),
    "macd": (
        "(dataframe: pandas.DataFrame, fast_period: int = 12, slow_period: int = 26, "
        "signal_period: int = 9) -> pandas.DataFrame"
    ),
    "rsi": "(dataframe: pandas.DataFrame, window_size: int = 14) -> pandas.Series",
    "bollinger_bands": (
        "(dataframe: pandas.DataFrame, window: int = 20, std_dev: int = 2) -> pandas.DataFrame"
    ),
    "stochastic": (
        "(dataframe: pandas.DataFrame, k_period: int = 14, d_period: int = 3, "
        "smooth_k: int = 1, stoch_type: str = 'fast') -> pandas.DataFrame"
    ),
    "directional_indicators": (
        "(dataframe: pandas.DataFrame, period: int = 14) -> pandas.DataFrame"
    ),
    "awesome_oscillator": (
        "(dataframe: pandas.DataFrame, fast_period: int = 5, "
        "slow_period: int = 34) -> pandas.Series"
    ),
    "bear_power": "(dataframe: pandas.DataFrame, period: int = 13) -> pandas.Series",
    "ultimate_oscillator": (
        "(dataframe: pandas.DataFrame, period1: int = 7, period2: int = 14, "
        "period3: int = 28, weight1: int = 4, weight2: int = 2, "
        "weight3: int = 1) -> pandas.Series"
    ),
    "mom": "(dataframe: pandas.DataFrame, period: int = 10) -> pandas.Series",
    "supertrend": (
        "(dataframe: pandas.DataFrame, window: int = 10, "
        "multiplier: float = 3.0) -> pandas.DataFrame"
    ),
    "mpi": (
        "(dataframe: pandas.DataFrame, volume_period: int = 14, "
        "price_period: int = 14) -> pandas.Series"
    ),
    "fibonacci_bollinger_bands": ("(dataframe: pandas.DataFrame, length=200, mult=3.0)"),
    "williams_percent_range": "(dataframe: pandas.DataFrame, window=14)",
    "simple_stochastic_oscillator": ("(dataframe: pandas.DataFrame, window=14)"),
    "toss_std_ev_all": ("(dataframe: pandas.DataFrame, window=30, std1=0.5, std2=1.0, std3=1.5)"),
    "efi": "(dataframe: pandas.DataFrame, window=13, mamode='ema', drift=1)",
    "traditional_stochastic_oscillator": (
        "(dataframe: pandas.DataFrame, k_period=14, d_period=3, smooth_k=1)"
    ),
    "svapo": (
        "(dataframe: pandas.DataFrame, window=8, cutoff=1, dev_h=1.5, dev_l=1.3, stdevper=100)"
    ),
    "vhf": "(dataframe: pandas.DataFrame, period=120)",
    "cti": "(dataframe: pandas.DataFrame, length=12) -> pandas.Series",
    "kdj": "(dataframe: pandas.DataFrame, length=9, signal=3) -> pandas.DataFrame",
    "know_sure_thing": (
        "(dataframe: pandas.DataFrame, roc1=10, roc2=15, roc3=20, roc4=30, "
        "sma1=10, sma2=10, sma3=10, sma4=15, signal=9) -> pandas.DataFrame"
    ),
    "pgo": "(dataframe: pandas.DataFrame, length=14) -> pandas.Series",
    "ppo": (
        "(dataframe: pandas.DataFrame, fast_period: int = 12, slow_period: int = 26, "
        "signal_period: int = 9, scalar: float = 100, "
        "mamode: str = 'sma') -> pandas.DataFrame"
    ),
    "psl": (
        "(dataframe: pandas.DataFrame, length: int = 12, scalar: float = 100, "
        "drift: int = 1) -> pandas.Series"
    ),
    "pvo": (
        "(dataframe: pandas.DataFrame, fast_period: int = 12, slow_period: int = 26, "
        "signal_period: int = 9, scalar: float = 100) -> pandas.DataFrame"
    ),
    "qqe": (
        "(dataframe: pandas.DataFrame, length: int = 14, smooth: int = 5, "
        "factor: float = 4.236, mamode: str = 'ema', "
        "drift: int = 1) -> pandas.DataFrame"
    ),
    "roc": (
        "(dataframe: pandas.DataFrame, length: int = 10, scalar: float = 100) -> pandas.Series"
    ),
    "rsx": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "rvgi": (
        "(dataframe: pandas.DataFrame, length: int = 14, swma_length: int = 4) -> pandas.DataFrame"
    ),
    "slope": (
        "(dataframe: pandas.DataFrame, length: int = 1, as_angle: bool = False, "
        "to_degrees: bool = False) -> pandas.Series"
    ),
    "adx": "(dataframe: pandas.DataFrame, period: int = 14) -> pandas.DataFrame",
    "ker": "(dataframe: pandas.DataFrame, period: int = 14) -> pandas.Series",
}


def _ohlcv(size: int = 600) -> pd.DataFrame:
    rng = np.random.default_rng(42)
    returns = rng.normal(0, 0.01, size)
    close = 100 * np.exp(np.cumsum(returns))
    open_ = np.concatenate([[close[0]], close[:-1]])
    return pd.DataFrame(
        {
            "date": pd.date_range("2022-01-01", periods=size, freq="1h"),
            "open": open_,
            "high": np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.004, size))),
            "low": np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.004, size))),
            "close": close,
            "volume": rng.uniform(1e3, 1e5, size),
        }
    )


def _row(result: pd.Series | pd.DataFrame, position: int) -> np.ndarray:
    if isinstance(result, pd.DataFrame):
        return result.iloc[position].to_numpy(dtype=float, na_value=np.nan)
    return np.asarray([result.iloc[position]], dtype=float)


def test_public_surface_has_exactly_the_approved_55_callables() -> None:
    assert indicators.__all__ == tuple(PUBLIC_SIGNATURES)
    assert {
        name: str(inspect.signature(getattr(indicators, name))) for name in indicators.__all__
    } == PUBLIC_SIGNATURES


@pytest.mark.parametrize("name", PUBLIC_SIGNATURES)
def test_public_indicator_default_call_is_index_stable_after_warmup(name: str) -> None:
    dataframe = _ohlcv()
    function = getattr(indicators, name)

    full = function(dataframe.copy(deep=True))

    assert isinstance(full, (pd.Series, pd.DataFrame))
    assert full.index.equals(dataframe.index)
    for position in (400, 550):
        prefix = function(dataframe.iloc[: position + 1].copy(deep=True))
        np.testing.assert_allclose(
            _row(full, position),
            _row(prefix, position),
            equal_nan=True,
            rtol=1e-6,
            atol=1e-8,
            err_msg=f"{name} changed a completed bar after future rows were appended",
        )


def test_replacement_indicators_preserve_reference_values() -> None:
    dataframe = pd.DataFrame(
        {
            "high": np.array([10, 11, 9, 12, 13, 12, 14, 15, 13, 16], dtype=float) + 1,
            "low": np.array([10, 11, 9, 12, 13, 12, 14, 15, 13, 16], dtype=float) - 1,
            "close": np.array([10, 11, 9, 12, 13, 12, 14, 15, 13, 16], dtype=float),
            "volume": np.arange(1, 11, dtype=float),
        }
    )

    np.testing.assert_allclose(
        indicators.wma(dataframe, 5).to_numpy()[:8],
        [np.nan, np.nan, np.nan, np.nan, 11.466666666667, 11.8, 12.666666666667, 13.666666666667],
        equal_nan=True,
        rtol=1e-12,
        atol=1e-12,
    )
    assert indicators.kama(dataframe, 5).iloc[:5].isna().all()
    assert indicators.natr(dataframe, 5).iloc[:5].isna().all()


def test_cti_matches_pearson_r_without_scipy() -> None:
    dataframe = pd.DataFrame({"close": [3.0, 1.0, 4.0, 1.5, 5.0, 9.0]})
    length = 4
    x = np.arange(length, dtype=float)
    expected = (
        dataframe["close"]
        .rolling(length)
        .apply(
            lambda values: np.corrcoef(x, values)[0, 1],
            raw=True,
        )
    )

    pd.testing.assert_series_equal(indicators.cti(dataframe, length), expected)


def test_cti_returns_nan_for_constant_windows() -> None:
    dataframe = pd.DataFrame({"close": np.ones(8)})

    assert indicators.cti(dataframe, 4).isna().all()


def test_mpi_uses_price_period_to_smooth_volume_weighted_pressure() -> None:
    dataframe = pd.DataFrame(
        {
            "close": [100.0, 102.0, 101.0, 104.0, 103.0, 107.0],
            "volume": [10.0, 20.0, 30.0, 20.0, 40.0, 30.0],
        }
    )
    volume_period = 3
    price_period = 2
    price_change = dataframe["close"].pct_change() * 100
    relative_volume = dataframe["volume"] / dataframe["volume"].rolling(volume_period).mean()
    expected = (price_change * relative_volume).rolling(price_period).mean()

    pd.testing.assert_series_equal(
        indicators.mpi(dataframe, volume_period, price_period),
        expected,
    )


def test_supertrend_preserves_reference_warmup_and_input_side_effect_in_pr1() -> None:
    dataframe = _ohlcv(30)
    original = dataframe.copy(deep=True)

    result = indicators.supertrend(dataframe, window=5)

    pd.testing.assert_series_equal(
        dataframe["atr"],
        indicators.atr(original, window=5).bfill().rename("atr"),
    )
    pd.testing.assert_frame_equal(dataframe.drop(columns="atr"), original)
    assert list(result.columns) == ["up_band", "dn_band", "in_uptrend", "supertrend"]
    assert result.notna().all(axis=None)


def test_runtime_dependencies_include_numpy_and_exclude_scipy() -> None:
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    dependencies = project["project"]["dependencies"]

    assert any(dependency.startswith("numpy") for dependency in dependencies)
    assert not any(dependency.startswith("scipy") for dependency in dependencies)
