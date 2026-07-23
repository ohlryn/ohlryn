import hashlib
import inspect
import json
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

BEHAVIOR_FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "indicators-golden.json").read_text()
)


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
        },
        index=pd.date_range("2032-01-01", periods=size, freq="1h", name="timestamp"),
    )


def _row(result: pd.Series | pd.DataFrame, position: int) -> np.ndarray:
    if isinstance(result, pd.DataFrame):
        return result.iloc[position].to_numpy(dtype=float, na_value=np.nan)
    return np.asarray([result.iloc[position]], dtype=float)


def _output_contract(result: pd.Series | pd.DataFrame) -> dict[str, object]:
    frame = result.to_frame() if isinstance(result, pd.Series) else result
    values = frame.to_numpy(dtype=float, na_value=np.nan)
    normalized = [
        [
            None
            if np.isnan(value)
            else (
                "Infinity"
                if np.isposinf(value)
                else "-Infinity"
                if np.isneginf(value)
                else float(value)
            )
            for value in row
        ]
        for row in np.round(values, 8)
    ]
    payload = {
        "kind": "series" if isinstance(result, pd.Series) else "dataframe",
        "columns": [str(column) for column in frame.columns],
        "values": normalized,
    }
    first_valid_positions = []
    for column in frame.columns:
        first_valid_index = frame[column].first_valid_index()
        first_valid_positions.append(
            None if first_valid_index is None else int(frame.index.get_loc(first_valid_index))
        )
    return {
        "kind": payload["kind"],
        "columns": payload["columns"],
        "dtypes": [str(dtype) for dtype in frame.dtypes],
        "first_valid_positions": first_valid_positions,
        "digest": hashlib.sha256(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        ).hexdigest(),
    }


def _wma_reference(series: pd.Series, window: int) -> pd.Series:
    weights = np.arange(1, window + 1, dtype=float)
    return series.rolling(window).apply(
        lambda values: np.dot(values, weights) / weights.sum(),
        raw=True,
    )


def test_public_surface_has_exactly_the_approved_55_callables() -> None:
    assert indicators.__all__ == tuple(PUBLIC_SIGNATURES)
    assert {
        name: str(inspect.signature(getattr(indicators, name))) for name in indicators.__all__
    } == PUBLIC_SIGNATURES


def test_behavior_fixture_uses_a_nontrivial_named_index() -> None:
    dataframe = _ohlcv()

    assert not isinstance(dataframe.index, pd.RangeIndex)
    assert dataframe.index.name == "timestamp"


@pytest.mark.parametrize("name", PUBLIC_SIGNATURES)
def test_public_indicator_matches_behavior_contract(name: str) -> None:
    dataframe = _ohlcv()
    original = dataframe.copy(deep=True)
    function = getattr(indicators, name)

    result = function(dataframe)

    pd.testing.assert_frame_equal(dataframe, original)
    assert isinstance(result, (pd.Series, pd.DataFrame))
    pd.testing.assert_index_equal(result.index, dataframe.index)
    assert _output_contract(result) == BEHAVIOR_FIXTURE["contracts"][name]


@pytest.mark.parametrize("name", PUBLIC_SIGNATURES)
def test_public_indicator_is_prefix_stable_across_warmup(name: str) -> None:
    dataframe = _ohlcv()
    function = getattr(indicators, name)
    full = function(dataframe.copy(deep=True))
    first_valid_positions = BEHAVIOR_FIXTURE["contracts"][name]["first_valid_positions"]
    positions = {0, 1, 400, 550}
    for start in first_valid_positions:
        if start is not None:
            positions.update({start - 1, start, start + 1})

    for position in sorted(candidate for candidate in positions if candidate >= 0):
        prefix_input = dataframe.iloc[: position + 1].copy(deep=True)
        original = prefix_input.copy(deep=True)
        prefix = function(prefix_input)

        pd.testing.assert_frame_equal(prefix_input, original)
        pd.testing.assert_index_equal(prefix.index, original.index)
        np.testing.assert_allclose(
            _row(full, position),
            _row(prefix, position),
            equal_nan=True,
            rtol=1e-6,
            atol=1e-8,
            err_msg=f"{name} changed a completed bar after future rows were appended",
        )


def test_behavior_fixture_covers_the_approved_scope() -> None:
    behavior_deltas = {"adx", "hma", "mpi", "supertrend"}
    assert BEHAVIOR_FIXTURE["schema_version"] == 2
    assert BEHAVIOR_FIXTURE["reference"] == {
        "implementation": "vector-backtester",
        "sha": "d3bdbdd024a0c0b7cfd4be95082815f93d76f0d6",
    }
    assert set(BEHAVIOR_FIXTURE["scope"]["behavior_deltas"]) == behavior_deltas
    assert set(BEHAVIOR_FIXTURE["scope"]["implementation_changes"]) == {"cti"}
    assert set(BEHAVIOR_FIXTURE["scope"]["numerical_parity"]) == (
        set(indicators.__all__) - behavior_deltas
    )
    assert set(BEHAVIOR_FIXTURE["contracts"]) == set(indicators.__all__)


def test_indicator_reference_covers_every_public_callable() -> None:
    reference = (Path(__file__).parents[1] / "docs" / "indicators.md").read_text()

    for name in indicators.__all__:
        assert f"`{name}(" in reference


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


def test_hma_matches_the_three_stage_weighted_moving_average_formula() -> None:
    dataframe = pd.DataFrame({"close": np.arange(1.0, 31.0)})
    window = 10
    half = _wma_reference(dataframe["close"], window // 2)
    full = _wma_reference(dataframe["close"], window)
    expected = _wma_reference(2 * half - full, int(np.sqrt(window))).rename(None)

    result = indicators.hma(dataframe, window)

    pd.testing.assert_series_equal(result, expected)
    assert result.first_valid_index() == 11


def test_adx_matches_wilder_warmup_and_reference_values() -> None:
    dataframe = _ohlcv(40)

    result = indicators.adx(dataframe, period=5)

    assert result["adx"].first_valid_index() == dataframe.index[9]
    assert result["+di"].first_valid_index() == dataframe.index[5]
    assert result["-di"].first_valid_index() == dataframe.index[5]
    np.testing.assert_allclose(
        result.iloc[[9, 10, 20, 39]].to_numpy(),
        [
            [68.85966540615665, 5.378274293714445, 46.42906598921911],
            [68.98647788939931, 6.3063559625692145, 35.03829556252672],
            [44.78661656471748, 17.191074375188688, 4.8036084939816455],
            [28.852812454111433, 18.13863435325713, 37.90623904570125],
        ],
        rtol=1e-12,
        atol=1e-12,
    )


def test_adx_prefix_before_full_lookback_preserves_di_and_adx_warmup() -> None:
    dataframe = _ohlcv(8)

    result = indicators.adx(dataframe, period=5)

    assert result.index.equals(dataframe.index)
    assert list(result.columns) == ["adx", "+di", "-di"]
    assert result["adx"].isna().all()
    assert result.iloc[:5][["+di", "-di"]].isna().all(axis=None)


def test_adx_flat_market_matches_wilder_zero_directional_movement() -> None:
    dataframe = pd.DataFrame(
        {
            "high": np.full(40, 101.0),
            "low": np.full(40, 99.0),
            "close": np.full(40, 100.0),
        }
    )

    result = indicators.adx(dataframe, period=5)

    assert result["adx"].iloc[:9].isna().all()
    assert result["adx"].iloc[9:].eq(0).all()
    assert result[["+di", "-di"]].iloc[:5].isna().all(axis=None)
    assert result[["+di", "-di"]].iloc[5:].eq(0).all(axis=None)


def test_supertrend_is_non_mutating_and_has_causal_nan_warmup() -> None:
    dataframe = _ohlcv(30)
    original = dataframe.copy(deep=True)

    result = indicators.supertrend(dataframe, window=5)

    pd.testing.assert_frame_equal(dataframe, original)
    assert list(result.columns) == ["up_band", "dn_band", "in_uptrend", "supertrend"]
    assert result.iloc[:4].isna().all(axis=None)
    assert result.iloc[4:].notna().all(axis=None)


def test_runtime_dependencies_include_numpy_and_exclude_scipy() -> None:
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    dependencies = project["project"]["dependencies"]

    assert any(dependency.startswith("numpy") for dependency in dependencies)
    assert not any(dependency.startswith("scipy") for dependency in dependencies)
