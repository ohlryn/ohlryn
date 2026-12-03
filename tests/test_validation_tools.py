"""Generic validation tools keep legacy backtester's numbers and drop its policy."""

import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from ohlryn.validation import monte_carlo, perturbation, significance
from ohlryn.validation.monte_carlo import MonteCarloResult, run_monte_carlo
from ohlryn.validation.perturbation import (
    PerturbationSpec,
    original_percentile,
    perturb_ohlcv,
    require_valid_ohlc,
)
from ohlryn.validation.significance import binomial_test_p_value

GOLDEN = json.loads((Path(__file__).parent / "fixtures" / "validation-golden.json").read_text())


def _normalize(values: np.ndarray) -> list:
    """Encode numbers at the precision of the committed golden digests."""

    rounded = np.round(np.asarray(values, dtype=float), 8)
    return [
        None
        if np.isnan(value)
        else (
            "Infinity"
            if np.isposinf(value)
            else "-Infinity"
            if np.isneginf(value)
            else float(value)
        )
        for value in np.ravel(rounded)
    ]


def _digest(values: np.ndarray) -> str:
    payload = {"shape": list(np.shape(values)), "values": _normalize(values)}
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


def _scalar(value: float) -> float | str | None:
    return _normalize(np.asarray([value]))[0]


def _pnl_sequence(size: int, seed: int) -> list[float]:
    generator = np.random.default_rng(seed)
    wins = generator.random(size) < 0.55
    magnitude = generator.gamma(shape=2.0, scale=120.0, size=size)
    return [float(m if win else -m * 0.8) for win, m in zip(wins, magnitude, strict=True)]


def _ohlcv(size: int = 600) -> pd.DataFrame:
    generator = np.random.default_rng(42)
    returns = generator.normal(0, 0.01, size)
    close = 100 * np.exp(np.cumsum(returns))
    open_ = np.concatenate([[close[0]], close[:-1]])
    return pd.DataFrame(
        {
            "date": pd.date_range("2022-01-01", periods=size, freq="1h"),
            "open": open_,
            "high": np.maximum(open_, close) * (1 + np.abs(generator.normal(0, 0.004, size))),
            "low": np.minimum(open_, close) * (1 - np.abs(generator.normal(0, 0.004, size))),
            "close": close,
            "volume": generator.uniform(1e3, 1e5, size),
        },
        index=pd.date_range("2032-01-01", periods=size, freq="1h", name="timestamp"),
    )


def _run_golden_monte_carlo(case: dict) -> MonteCarloResult:
    given = case["input"]
    pnl_sequence = given.get("pnl_sequence")
    if pnl_sequence is None:
        pnl_sequence = _pnl_sequence(given["trade_count"], given["pnl_seed"])
    return run_monte_carlo(
        pnl_sequence,
        given["initial_capital"],
        n_iterations=given["n_iterations"],
        confidence=given["confidence"],
        ruin_threshold=given["ruin_threshold"],
        cone_percentiles=given["cone_percentiles"],
        seed=given["seed"],
    )


def _perturb_golden(case: dict) -> pd.DataFrame:
    given = case["input"]
    spec = PerturbationSpec(
        noise_frac=given["noise_frac"],
        block_size=given["block_size"],
        atr_period=given["atr_period"],
    )
    frame = _ohlcv(given["candle_count"])
    return perturb_ohlcv(frame, spec, np.random.default_rng(given["rng_seed"]))


def test_golden_fixture_names_the_legacy_implementation_it_captured() -> None:
    assert GOLDEN["reference"]["implementation"] == "legacy backtester"
    assert len(GOLDEN["reference"]["sha"]) == 40


@pytest.mark.parametrize("case", GOLDEN["monte_carlo"], ids=lambda case: case["label"])
def test_monte_carlo_reproduces_the_legacy_numbers_for_the_same_seed(case: dict) -> None:
    result = _run_golden_monte_carlo(case)

    assert {
        "equity_returns_digest": _digest(result.original.equity_returns),
        "equity_curve_digest": _digest(result.original.equity_curve),
        "total_return": _scalar(result.original.total_return),
        "total_return_pct": _scalar(result.original.total_return_pct),
        "max_drawdown": _scalar(result.original.max_drawdown),
        "profit_factor": _scalar(result.original.profit_factor),
        "trade_count": result.original.trade_count,
    } == case["original"]
    curves = result.shuffle.equity_curves
    if case["label"] == "baseline":
        # A rounding boundary in the historical digest makes last-bit differences visible.
        with np.load(Path(__file__).parent / "fixtures" / "numeric-golden-arrays.npz") as golden:
            reference = golden["monte_carlo_baseline"]
        np.testing.assert_allclose(curves, reference, rtol=1e-12, atol=1e-8)
        curves = reference
    assert {
        "equity_curves_digest": _digest(curves),
        "mdd_distribution_digest": _digest(result.shuffle.mdd_distribution),
        "final_equity_digest": _digest(result.shuffle.final_equity),
    } == case["shuffle"]
    assert {
        "total_returns_digest": _digest(result.bootstrap.total_returns),
        "profit_factors_digest": _digest(result.bootstrap.profit_factors),
        "mdd_distribution_digest": _digest(result.bootstrap.mdd_distribution),
    } == case["bootstrap"]
    assert {
        "mdd_ci": [_scalar(value) for value in result.mdd_ci],
        "profit_ci": [_scalar(value) for value in result.profit_ci],
        "profit_factor_ci": [_scalar(value) for value in result.profit_factor_ci],
        "ruin_probability": _scalar(result.ruin_probability),
        "original_mdd_percentile": _scalar(result.original_mdd_percentile),
        "original_profit_percentile": _scalar(result.original_profit_percentile),
        "original_pf_percentile": _scalar(result.original_pf_percentile),
    } == case["statistics"]
    assert {
        str(percentile): _digest(curve)
        for percentile, curve in result.equity_cone_percentiles.items()
    } == case["equity_cone_percentiles"]


@pytest.mark.parametrize("case", GOLDEN["perturbation"], ids=lambda case: case["label"])
def test_perturbation_reproduces_the_legacy_candles_for_the_same_generator(case: dict) -> None:
    perturbed = _perturb_golden(case)

    assert {
        column: _digest(perturbed[column].to_numpy(dtype=float))
        for column in ("open", "high", "low", "close", "volume")
    } == case["columns"]


@pytest.mark.parametrize("case", GOLDEN["perturbation"], ids=lambda case: case["label"])
def test_perturbation_atr_scale_reproduces_the_legacy_warmup(case: dict) -> None:
    given = case["input"]
    frame = _ohlcv(given["candle_count"])

    scale = perturbation._atr(frame, given["atr_period"])

    assert _digest(scale) == case["atr_digest"]
    assert np.isfinite(scale).all()


@pytest.mark.parametrize(
    "case", GOLDEN["original_percentile"], ids=lambda case: str(case["original"])
)
def test_original_percentile_reproduces_the_legacy_tie_and_empty_handling(case: dict) -> None:
    assert _scalar(original_percentile(case["original"], case["simulated"])) == case["expected"]


def test_the_noise_scale_is_not_the_canonical_indicator_warmup() -> None:
    """The perturbation scale and the published indicator are the same measure
    of range, smoothed differently on purpose.

    Both average the same true range, and at the bar where Wilder's smoothing is
    seeded they are the same number. After that the indicator keeps smoothing
    and the scale does not, because a scale has one job: every bar has to be
    perturbable, so it reports from the first bar and never goes undefined.
    """

    from ohlryn import indicators

    frame = _ohlcv(60)

    scale = perturbation._atr(frame, 14)
    canonical = indicators.atr(frame, 14).to_numpy(dtype=float)

    assert np.isfinite(scale).all()
    assert np.isnan(canonical[:14]).all()
    # Wilder seeds on the mean of the first fourteen true ranges, which is
    # exactly what the scale's rolling window holds at that bar.
    assert scale[14] == pytest.approx(canonical[14])
    assert not np.allclose(scale[15:], canonical[15:])


# --- policy boundary -------------------------------------------------------


def test_no_risk_cutoff_survives_as_a_default() -> None:
    import inspect

    monte_carlo_defaults = {
        name: parameter.default
        for name, parameter in inspect.signature(run_monte_carlo).parameters.items()
        if parameter.default is not inspect.Parameter.empty
    }
    spec_defaults = {
        name: parameter.default
        for name, parameter in inspect.signature(PerturbationSpec).parameters.items()
        if parameter.default is not inspect.Parameter.empty
    }

    assert monte_carlo_defaults == {"seed": None}
    assert spec_defaults == {}


def test_the_package_exposes_mechanism_without_a_verdict() -> None:
    import ohlryn.validation as package

    assert package.__all__ == [
        "OHLC_COLUMNS",
        "BootstrapResult",
        "MonteCarloResult",
        "OriginalMetrics",
        "PerturbationSpec",
        "ShuffleResult",
        "binomial_test_p_value",
        "original_percentile",
        "perturb_ohlcv",
        "require_valid_ohlc",
        "run_monte_carlo",
    ]
    assert significance.__all__ == ["binomial_test_p_value"]
    assert monte_carlo.__all__ == [
        "BootstrapResult",
        "MonteCarloResult",
        "OriginalMetrics",
        "ShuffleResult",
        "run_monte_carlo",
    ]
    assert perturbation.__all__ == [
        "OHLC_COLUMNS",
        "PerturbationSpec",
        "original_percentile",
        "perturb_ohlcv",
        "require_valid_ohlc",
    ]


def test_public_docs_state_the_mechanism_policy_boundary() -> None:
    repository = Path(__file__).parents[1]
    index = " ".join((repository / "docs" / "index.md").read_text(encoding="utf-8").split())
    doc = " ".join(
        (repository / "docs" / "validation-tools.md").read_text(encoding="utf-8").split()
    )

    assert "validation-tools.md" in index
    for statement in (
        "outside the execution path",
        "Deciding what counts as too risky is policy and stays with the caller",
        "required argument with no default",
        "Retention gates, pass/flag verdicts and their calibration are not part of this package",
        "shuffle first and bootstrap second",
        "records it as `MonteCarloResult.seed`",
        "classified `legacy-divergence`",
    ):
        assert statement in doc


# --- seed contract ---------------------------------------------------------


def test_an_omitted_seed_is_resolved_and_recorded_for_replay() -> None:
    pnl = _pnl_sequence(30, 3)
    arguments = {
        "n_iterations": 50,
        "confidence": 95.0,
        "ruin_threshold": 0.5,
        "cone_percentiles": (5, 50, 95),
    }

    exploratory = run_monte_carlo(pnl, 10_000.0, **arguments)
    replay = run_monte_carlo(pnl, 10_000.0, **arguments, seed=exploratory.seed)

    assert 0 <= exploratory.seed <= 2**64 - 1
    assert _digest(replay.shuffle.equity_curves) == _digest(exploratory.shuffle.equity_curves)
    assert _digest(replay.bootstrap.total_returns) == _digest(exploratory.bootstrap.total_returns)


def test_shuffle_and_bootstrap_share_one_ordered_stream() -> None:
    pnl = _pnl_sequence(30, 3)
    arguments = {
        "n_iterations": 50,
        "confidence": 95.0,
        "ruin_threshold": 0.5,
        "cone_percentiles": (5, 50, 95),
        "seed": 11,
    }

    result = run_monte_carlo(pnl, 10_000.0, **arguments)

    # The bootstrap draws land only if the shuffle consumed the stream first.
    generator = np.random.default_rng(11)
    generator.random((50, 30))
    bootstrap_draws = generator.integers(0, 30, size=(50, 30))

    returns = np.asarray(result.original.equity_returns)[bootstrap_draws]
    expected_total = (np.cumprod(1 + returns / 100, axis=1)[:, -1] - 1) * 100
    np.testing.assert_allclose(result.bootstrap.total_returns, expected_total)


# --- results are inspectable, not editable ---------------------------------


def test_a_result_cannot_be_edited_after_the_fact() -> None:
    result = run_monte_carlo(
        _pnl_sequence(20, 5),
        10_000.0,
        n_iterations=40,
        confidence=95.0,
        ruin_threshold=0.5,
        cone_percentiles=(50,),
        seed=1,
    )

    with pytest.raises(AttributeError):
        result.ruin_probability = 0.0
    with pytest.raises(ValueError):
        result.shuffle.mdd_distribution[0] = 0.0
    with pytest.raises(TypeError):
        result.equity_cone_percentiles[50] = np.zeros(1)


def test_the_cone_is_keyed_by_the_levels_the_caller_asked_for() -> None:
    result = run_monte_carlo(
        _pnl_sequence(20, 5),
        10_000.0,
        n_iterations=40,
        confidence=95.0,
        ruin_threshold=0.5,
        cone_percentiles=(10, 90),
        seed=1,
    )

    assert list(result.equity_cone_percentiles) == [10, 90]
    assert (result.equity_cone_percentiles[10] <= result.equity_cone_percentiles[90]).all()


# --- fail-closed inputs ----------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"n_iterations": 0}, "n_iterations must be an integer greater than 0"),
        ({"confidence": 100.0}, "confidence must be a percentage between 0 and 100 exclusive"),
        (
            {"ruin_threshold": 0.0},
            "ruin_threshold must be a fraction of initial capital above 0 and at most 1",
        ),
        (
            {"ruin_threshold": 1.1},
            "ruin_threshold must be a fraction of initial capital above 0 and at most 1",
        ),
        ({"cone_percentiles": ()}, "cone_percentiles must not be empty"),
        ({"cone_percentiles": (101,)}, "cone_percentiles must be percentages from 0 through 100"),
    ],
)
def test_monte_carlo_rejects_an_unusable_argument(overrides: dict, message: str) -> None:
    arguments = {
        "n_iterations": 40,
        "confidence": 95.0,
        "ruin_threshold": 0.5,
        "cone_percentiles": (50,),
        "seed": 1,
    } | overrides

    with pytest.raises(ValueError, match=message):
        run_monte_carlo(_pnl_sequence(20, 5), 10_000.0, **arguments)


def test_monte_carlo_requires_more_than_one_trade() -> None:
    with pytest.raises(ValueError, match="pnl_sequence requires at least 2 trades, got 1"):
        run_monte_carlo(
            [10.0],
            10_000.0,
            n_iterations=40,
            confidence=95.0,
            ruin_threshold=0.5,
            cone_percentiles=(50,),
            seed=1,
        )


@pytest.mark.parametrize(
    "pnl_sequence",
    [
        pytest.param([-600.0, -600.0, 50.0], id="wiped-out-mid-sequence"),
        pytest.param([10.0, -1500.0], id="wiped-out-on-the-last-trade"),
    ],
)
def test_monte_carlo_refuses_a_sequence_that_exhausts_the_capital(pnl_sequence: list) -> None:
    """Documented divergence from legacy backtester, classified legacy-divergence.

    the legacy implementation divides by the spent balance instead: ``[-600, -600, 50]`` on 1,000
    capital reports the closing win as a 25% loss, a -120% max drawdown, and a
    profit factor of 0 even though a winning trade exists.
    """

    with pytest.raises(ValueError, match="exhausts initial_capital"):
        run_monte_carlo(
            pnl_sequence,
            1_000.0,
            n_iterations=40,
            confidence=95.0,
            ruin_threshold=0.5,
            cone_percentiles=(50,),
            seed=1,
        )


def test_every_resampled_path_stays_solvent() -> None:
    result = run_monte_carlo(
        _pnl_sequence(40, 21),
        10_000.0,
        n_iterations=200,
        confidence=95.0,
        ruin_threshold=0.5,
        cone_percentiles=(5, 95),
        seed=4,
    )

    assert (result.shuffle.equity_curves > 0).all()
    assert (result.original.equity_returns > -100).all()


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"noise_frac": -0.1}, "noise_frac must be a finite fraction of ATR at or above 0"),
        ({"block_size": 0}, "block_size must be an integer greater than 0"),
        ({"atr_period": 0}, "atr_period must be an integer greater than 0"),
    ],
)
def test_a_perturbation_spec_rejects_an_unusable_argument(overrides: dict, message: str) -> None:
    arguments = {"noise_frac": 0.15, "block_size": 6, "atr_period": 14} | overrides

    with pytest.raises(ValueError, match=message):
        PerturbationSpec(**arguments)


def test_perturbation_requires_the_ohlc_columns() -> None:
    frame = _ohlcv(30).drop(columns=["high"])

    with pytest.raises(ValueError, match="frame requires the high column"):
        perturb_ohlcv(frame, PerturbationSpec(0.15, 6, 14), np.random.default_rng(0))


# --- perturbation invariants -----------------------------------------------


def test_perturbed_candles_stay_valid_and_keep_index_and_volume() -> None:
    frame = _ohlcv(300)

    perturbed = perturb_ohlcv(frame, PerturbationSpec(0.3, 6, 14), np.random.default_rng([42, 0]))

    require_valid_ohlc(perturbed)
    pd.testing.assert_index_equal(perturbed.index, frame.index)
    np.testing.assert_array_equal(perturbed["volume"], frame["volume"])
    pd.testing.assert_series_equal(perturbed["date"], frame["date"])
    assert not perturbed["close"].equals(frame["close"])


def test_perturbation_leaves_the_source_frame_untouched() -> None:
    frame = _ohlcv(120)
    original = frame.copy(deep=True)

    perturb_ohlcv(frame, PerturbationSpec(0.2, 6, 14), np.random.default_rng(3))

    pd.testing.assert_frame_equal(frame, original)


def test_zero_noise_reproduces_the_original_path() -> None:
    frame = _ohlcv(120)

    perturbed = perturb_ohlcv(frame, PerturbationSpec(0.0, 6, 14), np.random.default_rng(3))

    for column in ("open", "high", "low", "close"):
        np.testing.assert_allclose(perturbed[column], frame[column])


def test_wider_noise_displaces_the_path_further() -> None:
    frame = _ohlcv(300)

    mild = perturb_ohlcv(frame, PerturbationSpec(0.1, 6, 14), np.random.default_rng(9))
    wide = perturb_ohlcv(frame, PerturbationSpec(0.4, 6, 14), np.random.default_rng(9))

    reference = frame["close"].to_numpy(dtype=float)
    mild_shift = np.abs(mild["close"].to_numpy(dtype=float) - reference).mean()
    wide_shift = np.abs(wide["close"].to_numpy(dtype=float) - reference).mean()

    assert wide_shift > mild_shift


@pytest.mark.parametrize("bad_column", ["high", "low"])
def test_invalid_ohlc_is_reported_rather_than_silently_accepted(bad_column: str) -> None:
    frame = _ohlcv(30)
    frame.loc[frame.index[5], bad_column] = 1.0 if bad_column == "high" else 1e9

    with pytest.raises(ValueError, match="invalid OHLC"):
        require_valid_ohlc(frame)


def test_non_positive_prices_are_reported() -> None:
    frame = _ohlcv(30)
    frame.loc[frame.index[5], ["open", "high", "low", "close"]] = 0.0

    with pytest.raises(ValueError, match="invalid OHLC: non-positive price"):
        require_valid_ohlc(frame)


# --- significance ----------------------------------------------------------


def test_the_binomial_test_is_exact_for_even_odds() -> None:
    # Eight wins in ten fair flips. Two-sided, the tail is every outcome at
    # least as lopsided: 2 * (C(10,8) + C(10,9) + C(10,10)) / 2**10 = 7/64.
    # Pinned as a dyadic literal because a normal approximation would land near
    # 0.109 without ever being exactly it.
    assert binomial_test_p_value(8, 10, 0.5) == pytest.approx(7 / 64, rel=1e-12)
    assert binomial_test_p_value(2, 10, 0.5) == pytest.approx(7 / 64, rel=1e-12)


def test_the_binomial_test_admits_both_halves_of_a_symmetric_tail() -> None:
    # Under even odds the distribution is symmetric, so an outcome and its
    # mirror are equally likely. Computed in floating point the two can differ
    # by an ulp, and a strict comparison would drop one of them and halve the
    # answer.
    assert binomial_test_p_value(0, 21, 0.5) == pytest.approx(2 / 2**21, rel=1e-12)
    assert binomial_test_p_value(10, 20, 0.5) == 1.0


def test_the_binomial_test_is_lopsided_under_a_lopsided_null() -> None:
    # Away from even odds the two tails are not mirror images, so the answer
    # cannot be a doubled one-sided tail.
    low = binomial_test_p_value(1, 10, 0.9)
    high = binomial_test_p_value(9, 10, 0.9)

    assert low < 1e-6
    assert high == pytest.approx(1.0, rel=1e-9)
    assert low != high


def test_the_binomial_test_says_nothing_about_no_trials() -> None:
    assert binomial_test_p_value(0, 0, 0.5) == 1.0


@pytest.mark.parametrize(
    ("successes", "trials", "null_rate", "message"),
    [
        (0, -1, 0.5, "non-negative number of trials"),
        (0, 10, 0.0, "null rate strictly between 0 and 1"),
        (0, 10, 1.0, "null rate strictly between 0 and 1"),
        (11, 10, 0.5, "successes within the trials"),
        (-1, 10, 0.5, "successes within the trials"),
    ],
)
def test_the_binomial_test_rejects_an_unusable_argument(
    successes: int,
    trials: int,
    null_rate: float,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        binomial_test_p_value(successes, trials, null_rate)


def test_the_null_rate_has_no_default() -> None:
    import inspect

    defaults = {
        name: parameter.default
        for name, parameter in inspect.signature(binomial_test_p_value).parameters.items()
        if parameter.default is not inspect.Parameter.empty
    }

    # The rate being tested against is the claim itself. A default would let two
    # runs be compared as though they had asked the same question.
    assert defaults == {}
