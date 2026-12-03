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
    "atr": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "sma": "(dataframe: pandas.DataFrame, length: int = 10) -> pandas.Series",
    "ema": "(dataframe: pandas.DataFrame, length: int = 10) -> pandas.Series",
    "wma": "(dataframe: pandas.DataFrame, length: int = 10) -> pandas.Series",
    "hma": "(dataframe: pandas.DataFrame, length: int = 10) -> pandas.Series",
    "t3": "(dataframe: pandas.DataFrame, length: int = 10, vfactor: float = 0.7) -> pandas.Series",
    "vwma": "(dataframe: pandas.DataFrame, length: int = 10) -> pandas.Series",
    "smma": "(dataframe: pandas.DataFrame, length: int = 10) -> pandas.Series",
    "tema": "(dataframe: pandas.DataFrame, length: int = 10) -> pandas.Series",
    "dema": "(dataframe: pandas.DataFrame, length: int = 10) -> pandas.Series",
    "zlema": "(dataframe: pandas.DataFrame, length: int = 10) -> pandas.Series",
    "kama": (
        "(dataframe: pandas.DataFrame, length: int = 10, fast_length: int = 2, "
        "slow_length: int = 30) -> pandas.Series"
    ),
    "natr": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "alma": (
        "(dataframe: pandas.DataFrame, length: int = 10, offset: float = 0.85, "
        "sigma: float = 6) -> pandas.Series"
    ),
    "trima": "(dataframe: pandas.DataFrame, length: int = 10) -> pandas.Series",
    "swma": "(dataframe: pandas.DataFrame, length: int = 10) -> pandas.Series",
    "sinma": "(dataframe: pandas.DataFrame, length: int = 10) -> pandas.Series",
    "rma": "(dataframe: pandas.DataFrame, length: int = 10) -> pandas.Series",
    "pwma": "(dataframe: pandas.DataFrame, length: int = 10) -> pandas.Series",
    "linreg": "(dataframe: pandas.DataFrame, length: int = 10) -> pandas.Series",
    "fwma": "(dataframe: pandas.DataFrame, length: int = 10) -> pandas.Series",
    "chop": (
        "(dataframe: pandas.DataFrame, length: int = 14, atr_length: int = 1, "
        "ln: bool = False, scalar: float = 100) -> pandas.Series"
    ),
    "macd": (
        "(dataframe: pandas.DataFrame, fast_length: int = 12, slow_length: int = 26, "
        "signal_length: int = 9) -> pandas.DataFrame"
    ),
    "rsi": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "bollinger_bands": (
        "(dataframe: pandas.DataFrame, length: int = 20, multiplier: float = 2) -> pandas.DataFrame"
    ),
    "stochastic": (
        "(dataframe: pandas.DataFrame, k_length: int = 14, d_length: int = 3, "
        "smooth_k: int = 1, stoch_type: str = 'fast') -> pandas.DataFrame"
    ),
    "dmi": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.DataFrame",
    "awesome_oscillator": (
        "(dataframe: pandas.DataFrame, fast_length: int = 5, "
        "slow_length: int = 34) -> pandas.Series"
    ),
    "bear_power": "(dataframe: pandas.DataFrame, length: int = 13) -> pandas.Series",
    "ultimate_oscillator": (
        "(dataframe: pandas.DataFrame, length_1: int = 7, length_2: int = 14, "
        "length_3: int = 28, weight_1: int = 4, weight_2: int = 2, "
        "weight_3: int = 1) -> pandas.Series"
    ),
    "momentum": "(dataframe: pandas.DataFrame, length: int = 10) -> pandas.Series",
    "supertrend": (
        "(dataframe: pandas.DataFrame, length: int = 10, "
        "multiplier: float = 3.0) -> pandas.DataFrame"
    ),
    "mpi": (
        "(dataframe: pandas.DataFrame, volume_length: int = 14, "
        "price_length: int = 14) -> pandas.Series"
    ),
    "fibonacci_bollinger_bands": (
        "(dataframe: pandas.DataFrame, length: int = 200, "
        "multiplier: float = 3.0) -> pandas.DataFrame"
    ),
    "williams_percent_range": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "stochastic_k": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "linreg_channel": (
        "(dataframe: pandas.DataFrame, length: int = 30, multiplier_1: float = 0.5, "
        "multiplier_2: float = 1.0, multiplier_3: float = 1.5) -> pandas.DataFrame"
    ),
    "efi": (
        "(dataframe: pandas.DataFrame, length: int = 13, mamode: str = 'ema', "
        "drift: int = 1) -> pandas.Series"
    ),
    "stochastic_kd": (
        "(dataframe: pandas.DataFrame, k_length: int = 14, d_length: int = 3, "
        "smooth_k: int = 1) -> pandas.DataFrame"
    ),
    "svapo": (
        "(dataframe: pandas.DataFrame, length: int = 8, cutoff: float = 1, "
        "upper_multiplier: float = 1.5, lower_multiplier: float = 1.3, "
        "stdev_length: int = 100) -> pandas.DataFrame"
    ),
    "vhf": "(dataframe: pandas.DataFrame, length: int = 28) -> pandas.Series",
    "cti": "(dataframe: pandas.DataFrame, length: int = 12) -> pandas.Series",
    "kdj": (
        "(dataframe: pandas.DataFrame, length: int = 9, signal_length: int = 3) -> pandas.DataFrame"
    ),
    "kst": (
        "(dataframe: pandas.DataFrame, roc_length_1: int = 10, roc_length_2: int = 15, "
        "roc_length_3: int = 20, roc_length_4: int = 30, sma_length_1: int = 10, "
        "sma_length_2: int = 10, sma_length_3: int = 10, sma_length_4: int = 15, "
        "signal_length: int = 9) -> pandas.DataFrame"
    ),
    "pgo": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "ppo": (
        "(dataframe: pandas.DataFrame, fast_length: int = 12, slow_length: int = 26, "
        "signal_length: int = 9, scalar: float = 100, "
        "mamode: str = 'ema') -> pandas.DataFrame"
    ),
    "psl": (
        "(dataframe: pandas.DataFrame, length: int = 12, scalar: float = 100, "
        "drift: int = 1) -> pandas.Series"
    ),
    "pvo": (
        "(dataframe: pandas.DataFrame, fast_length: int = 12, slow_length: int = 26, "
        "signal_length: int = 9, scalar: float = 100) -> pandas.DataFrame"
    ),
    "qqe": (
        "(dataframe: pandas.DataFrame, length: int = 14, smooth_length: int = 5, "
        "factor: float = 4.236, mamode: str = 'ema', "
        "drift: int = 1) -> pandas.DataFrame"
    ),
    "roc": "(dataframe: pandas.DataFrame, length: int = 10, scalar: float = 100) -> pandas.Series",
    "rsx": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "rvgi": (
        "(dataframe: pandas.DataFrame, length: int = 14, swma_length: int = 4) -> pandas.DataFrame"
    ),
    "slope": (
        "(dataframe: pandas.DataFrame, length: int = 1, as_angle: bool = False, "
        "to_degrees: bool = False) -> pandas.Series"
    ),
    "adx": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.DataFrame",
    "ker": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "hl2": "(dataframe: pandas.DataFrame) -> pandas.Series",
    "hlc3": "(dataframe: pandas.DataFrame) -> pandas.Series",
    "hlcc4": "(dataframe: pandas.DataFrame) -> pandas.Series",
    "ohlc4": "(dataframe: pandas.DataFrame) -> pandas.Series",
    "avgdev": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "heikin_ashi": "(dataframe: pandas.DataFrame) -> pandas.DataFrame",
    "obv": "(dataframe: pandas.DataFrame) -> pandas.Series",
    "ad": "(dataframe: pandas.DataFrame) -> pandas.Series",
    "chaikin_oscillator": (
        "(dataframe: pandas.DataFrame, fast_length: int = 3, "
        "slow_length: int = 10) -> pandas.Series"
    ),
    "cmf": "(dataframe: pandas.DataFrame, length: int = 20) -> pandas.Series",
    "mfi": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "vwap": "(dataframe: pandas.DataFrame) -> pandas.Series",
    "pvt": "(dataframe: pandas.DataFrame) -> pandas.Series",
    "nvi": "(dataframe: pandas.DataFrame) -> pandas.Series",
    "pvi": "(dataframe: pandas.DataFrame) -> pandas.Series",
    "rvol": "(dataframe: pandas.DataFrame, length: int = 20) -> pandas.Series",
    "stdev": (
        "(dataframe: pandas.DataFrame, length: int = 5, multiplier: float = 1.0) -> pandas.Series"
    ),
    "variance": (
        "(dataframe: pandas.DataFrame, length: int = 5, multiplier: float = 1.0) -> pandas.Series"
    ),
    "correlation": "(dataframe: pandas.DataFrame, length: int = 30) -> pandas.Series",
    "beta": "(dataframe: pandas.DataFrame, length: int = 5) -> pandas.Series",
    "linreg_slope": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "linreg_intercept": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "linreg_angle": (
        "(dataframe: pandas.DataFrame, length: int = 14, to_degrees: bool = True) -> pandas.Series"
    ),
    "tsf": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "percentile": (
        "(dataframe: pandas.DataFrame, length: int = 30, percent: float = 50.0) -> pandas.Series"
    ),
    "percent_rank": "(dataframe: pandas.DataFrame, length: int = 100) -> pandas.Series",
    "adr": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "cvi": "(dataframe: pandas.DataFrame, length: int = 10, roc_length: int = 10) -> pandas.Series",
    "mass_index": (
        "(dataframe: pandas.DataFrame, fast_length: int = 9, "
        "slow_length: int = 25) -> pandas.Series"
    ),
    "rvi": (
        "(dataframe: pandas.DataFrame, length: int = 14, stdev_length: int = 10) -> pandas.Series"
    ),
    "cci": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "aroon": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.DataFrame",
    "trix": "(dataframe: pandas.DataFrame, length: int = 30) -> pandas.Series",
    "tsi": (
        "(dataframe: pandas.DataFrame, long_length: int = 25, "
        "short_length: int = 13) -> pandas.Series"
    ),
    "stochastic_rsi": (
        "(dataframe: pandas.DataFrame, length: int = 14, k_length: int = 5, "
        "d_length: int = 3) -> pandas.DataFrame"
    ),
    "vortex": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.DataFrame",
    "cmo": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "bop": "(dataframe: pandas.DataFrame) -> pandas.Series",
    "dpo": "(dataframe: pandas.DataFrame, length: int = 20) -> pandas.Series",
    "adxr": "(dataframe: pandas.DataFrame, length: int = 14) -> pandas.Series",
    "donchian": "(dataframe: pandas.DataFrame, length: int = 20) -> pandas.DataFrame",
    "keltner": (
        "(dataframe: pandas.DataFrame, length: int = 20, atr_length: int = 10, "
        "multiplier: float = 2.0) -> pandas.DataFrame"
    ),
    "squeeze": (
        "(dataframe: pandas.DataFrame, length: int = 20, "
        "bollinger_multiplier: float = 2.0, keltner_multiplier: float = 1.5, "
        "atr_length: int = 10) -> pandas.DataFrame"
    ),
    "bull_power": "(dataframe: pandas.DataFrame, length: int = 13) -> pandas.Series",
    "percent_b": (
        "(dataframe: pandas.DataFrame, length: int = 20, multiplier: float = 2.0) -> pandas.Series"
    ),
    "bandwidth": (
        "(dataframe: pandas.DataFrame, length: int = 20, multiplier: float = 2.0) -> pandas.Series"
    ),
    "zscore": "(dataframe: pandas.DataFrame, length: int = 20) -> pandas.Series",
}

BEHAVIOR_FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "indicators-golden.json").read_text()
)
# These four arrays match the recorded digests, but their last bits vary by
# platform. Compare all elements before checking the snapshot's original digest.
with np.load(Path(__file__).parent / "fixtures" / "numeric-golden-arrays.npz") as golden:
    INDICATOR_VALUES = {
        name: golden[name] for name in ("ad", "chaikin_oscillator", "pvt", "linreg_angle")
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
        },
        index=pd.date_range("2032-01-01", periods=size, freq="1h", name="timestamp"),
    )


def _row(result: pd.Series | pd.DataFrame, position: int) -> np.ndarray:
    if isinstance(result, pd.DataFrame):
        return result.iloc[position].to_numpy(dtype=float, na_value=np.nan)
    return np.asarray([result.iloc[position]], dtype=float)


def _output_contract(
    result: pd.Series | pd.DataFrame, *, reference: np.ndarray | None = None
) -> dict[str, object]:
    frame = result.to_frame() if isinstance(result, pd.Series) else result
    values = frame.to_numpy(dtype=float, na_value=np.nan)
    if reference is not None:
        np.testing.assert_allclose(values, reference, rtol=1e-12, atol=1e-8)
        values = reference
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


def _wma_reference(series: pd.Series, length: int) -> pd.Series:
    weights = np.arange(1, length + 1, dtype=float)
    return series.rolling(length).apply(
        lambda values: np.dot(values, weights) / weights.sum(),
        raw=True,
    )


def test_public_surface_has_exactly_the_approved_callables() -> None:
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
    assert (
        _output_contract(result, reference=INDICATOR_VALUES.get(name))
        == BEHAVIOR_FIXTURE["contracts"][name]
    )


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
    """The baseline records three groups, and every callable is in exactly one.

    Thirty still reproduce the migration source exactly. Twenty-five were moved
    onto the definition their name carries and deliberately no longer do. Forty
    came later, from the TA-Lib surface, and are checked against TA-Lib's own
    recorded answers in `tests/test_indicator_references.py`.
    """

    scope = BEHAVIOR_FIXTURE["scope"]
    corrected = set(scope["conventional_corrections"])
    added = set(scope["added_from_talib"])
    parity = set(scope["numerical_parity"])

    assert BEHAVIOR_FIXTURE["schema_version"] == 5
    assert BEHAVIOR_FIXTURE["reference"] == {
        "implementation": "legacy backtester",
        "sha": "d3bdbdd024a0c0b7cfd4be95082815f93d76f0d6",
    }
    assert corrected | added | parity == set(indicators.__all__)
    assert not (corrected & added) and not (corrected & parity) and not (added & parity)
    assert scope["renames"] == {
        "directional_indicators": "dmi",
        "know_sure_thing": "kst",
        "mom": "momentum",
        "simple_stochastic_oscillator": "stochastic_k",
        "toss_std_ev_all": "linreg_channel",
        "traditional_stochastic_oscillator": "stochastic_kd",
    }
    assert set(scope["renames"].values()) <= set(indicators.__all__)
    assert not set(scope["renames"]) & set(indicators.__all__)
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

    pd.testing.assert_series_equal(indicators.cti(dataframe, length), expected.rename("cti"))


def test_cti_returns_nan_for_constant_windows() -> None:
    dataframe = pd.DataFrame({"close": np.ones(8)})

    assert indicators.cti(dataframe, 4).isna().all()


def test_mpi_uses_price_length_to_smooth_volume_weighted_pressure() -> None:
    dataframe = pd.DataFrame(
        {
            "close": [100.0, 102.0, 101.0, 104.0, 103.0, 107.0],
            "volume": [10.0, 20.0, 30.0, 20.0, 40.0, 30.0],
        }
    )
    volume_length = 3
    price_length = 2
    price_change = dataframe["close"].pct_change() * 100
    relative_volume = dataframe["volume"] / dataframe["volume"].rolling(volume_length).mean()
    expected = (price_change * relative_volume).rolling(price_length).mean()

    pd.testing.assert_series_equal(
        indicators.mpi(dataframe, volume_length, price_length),
        expected.rename("mpi"),
    )


def test_hma_matches_the_three_stage_weighted_moving_average_formula() -> None:
    dataframe = pd.DataFrame({"close": np.arange(1.0, 31.0)})
    length = 10
    half = _wma_reference(dataframe["close"], length // 2)
    full = _wma_reference(dataframe["close"], length)
    expected = _wma_reference(2 * half - full, int(round(np.sqrt(length)))).rename("hma")

    result = indicators.hma(dataframe, length)

    pd.testing.assert_series_equal(result, expected)
    assert result.first_valid_index() == 11


def test_adx_matches_wilder_warmup_and_reference_values() -> None:
    dataframe = _ohlcv(40)

    result = indicators.adx(dataframe, length=5)

    assert result["adx"].first_valid_index() == dataframe.index[9]
    assert result["plus_di"].first_valid_index() == dataframe.index[5]
    assert result["minus_di"].first_valid_index() == dataframe.index[5]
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

    result = indicators.adx(dataframe, length=5)

    assert result.index.equals(dataframe.index)
    assert list(result.columns) == ["adx", "plus_di", "minus_di"]
    assert result["adx"].isna().all()
    assert result.iloc[:5][["plus_di", "minus_di"]].isna().all(axis=None)


def test_adx_flat_market_matches_wilder_zero_directional_movement() -> None:
    dataframe = pd.DataFrame(
        {
            "high": np.full(40, 101.0),
            "low": np.full(40, 99.0),
            "close": np.full(40, 100.0),
        }
    )

    result = indicators.adx(dataframe, length=5)

    assert result["adx"].iloc[:9].isna().all()
    assert result["adx"].iloc[9:].eq(0).all()
    assert result[["plus_di", "minus_di"]].iloc[:5].isna().all(axis=None)
    assert result[["plus_di", "minus_di"]].iloc[5:].eq(0).all(axis=None)


def test_supertrend_is_non_mutating_and_has_causal_nan_warmup() -> None:
    dataframe = _ohlcv(30)
    original = dataframe.copy(deep=True)

    result = indicators.supertrend(dataframe, length=5)

    pd.testing.assert_frame_equal(dataframe, original)
    assert list(result.columns) == ["upper", "lower", "in_uptrend", "supertrend"]
    assert result.iloc[:5].isna().all(axis=None)
    assert result.iloc[5:].notna().all(axis=None)


def test_runtime_dependencies_include_numpy_and_exclude_scipy() -> None:
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    dependencies = project["project"]["dependencies"]

    assert any(dependency.startswith("numpy") for dependency in dependencies)
    assert not any(dependency.startswith("scipy") for dependency in dependencies)
