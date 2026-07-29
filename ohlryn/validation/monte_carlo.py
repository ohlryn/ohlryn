"""Monte Carlo resampling of a realized trade sequence.

Two independent resamplings answer two different questions about one realized
run. Shuffling reorders the same trades, so it isolates how much of the observed
drawdown came from the *order* luck rather than from the edge. Bootstrapping
draws trades with replacement, so it spreads the *composition* of the sequence
and gives confidence intervals for return and profit factor.

Both consume one generator in that order — shuffle first, then bootstrap — which
is part of the reproducibility contract: the same seed must keep producing the
same numbers, so the streams are not domain-separated per stage.

Returns are expressed against the capital standing before each trade, so the
equity curve compounds. Percentages are used throughout, matching the realized
metrics a caller reports elsewhere.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

import numpy as np

from ohlryn.backtest.randomness import resolve_seed

__all__ = [
    "BootstrapResult",
    "MonteCarloResult",
    "OriginalMetrics",
    "ShuffleResult",
    "run_monte_carlo",
]

MIN_TRADE_COUNT = 2


@dataclass(frozen=True, slots=True)
class OriginalMetrics:
    """The realized run, restated as the resampling inputs and their summary."""

    initial_capital: float
    pnl_sequence: tuple[float, ...]
    equity_returns: np.ndarray
    equity_curve: np.ndarray
    total_return: float
    total_return_pct: float
    max_drawdown: float
    profit_factor: float
    trade_count: int


@dataclass(frozen=True, slots=True)
class ShuffleResult:
    """Order-permutation paths: same trades, resampled sequence."""

    equity_curves: np.ndarray
    mdd_distribution: np.ndarray
    final_equity: np.ndarray


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    """With-replacement paths: same length, resampled trade composition."""

    total_returns: np.ndarray
    profit_factors: np.ndarray
    mdd_distribution: np.ndarray


@dataclass(frozen=True, slots=True)
class MonteCarloResult:
    """Both simulations plus the statistics derived from them."""

    original: OriginalMetrics
    shuffle: ShuffleResult
    bootstrap: BootstrapResult
    n_iterations: int
    confidence_level: float
    ruin_threshold: float
    seed: int
    mdd_ci: tuple[float, float]
    profit_ci: tuple[float, float]
    profit_factor_ci: tuple[float, float]
    ruin_probability: float
    original_mdd_percentile: float
    original_profit_percentile: float
    original_pf_percentile: float
    equity_cone_percentiles: Mapping[float, np.ndarray]


def run_monte_carlo(
    pnl_sequence: Sequence[float],
    initial_capital: float,
    *,
    n_iterations: int,
    confidence: float,
    ruin_threshold: float,
    cone_percentiles: Sequence[float],
    seed: int | None = None,
) -> MonteCarloResult:
    """Resample a realized PnL sequence and locate the original in the result.

    ``ruin_threshold`` is the fraction of initial capital, above 0 and at most
    1, below which a path counts as ruined. ``confidence`` is the two-sided
    interval width in percent, and ``cone_percentiles`` the equity-cone levels
    to project. None of them have defaults: what counts as ruinous or
    conclusive is the caller's policy.

    Omitting ``seed`` draws one from system entropy and records it on the
    result, so an exploratory run stays reproducible after the fact.
    """

    pnl = _require_pnl_sequence(pnl_sequence)
    capital = _require_positive_number(initial_capital, "initial_capital")
    iterations = _require_positive_integer(n_iterations, "n_iterations")
    confidence_level = _require_confidence(confidence)
    ruin_level = _require_capital_fraction(ruin_threshold, "ruin_threshold")
    percentiles = _require_percentiles(cone_percentiles)
    resolved_seed = resolve_seed(seed)

    generator = np.random.default_rng(resolved_seed)
    original = _extract_original_metrics(pnl, capital)
    shuffle = _run_shuffle_simulation(original.equity_returns, capital, iterations, generator)
    bootstrap = _run_bootstrap_simulation(original.equity_returns, capital, iterations, generator)

    return _compute_statistics(
        original=original,
        shuffle=shuffle,
        bootstrap=bootstrap,
        n_iterations=iterations,
        confidence_level=confidence_level,
        ruin_threshold=ruin_level,
        cone_percentiles=percentiles,
        seed=resolved_seed,
    )


def _extract_original_metrics(
    pnl_sequence: tuple[float, ...], initial_capital: float
) -> OriginalMetrics:
    equity_returns = _pnl_to_equity_returns(pnl_sequence, initial_capital)
    cumulative = np.cumprod(1 + equity_returns / 100)
    equity_curve = np.concatenate(([initial_capital], initial_capital * cumulative))

    running_max = np.maximum.accumulate(equity_curve)
    drawdowns = (equity_curve - running_max) / running_max

    return OriginalMetrics(
        initial_capital=initial_capital,
        pnl_sequence=pnl_sequence,
        equity_returns=_readonly(equity_returns),
        equity_curve=_readonly(equity_curve),
        total_return=float(equity_curve[-1] - initial_capital),
        total_return_pct=float((equity_curve[-1] / initial_capital - 1) * 100),
        max_drawdown=float(np.min(drawdowns) * 100),
        profit_factor=_profit_factor(equity_returns),
        trade_count=len(pnl_sequence),
    )


def _run_shuffle_simulation(
    equity_returns: np.ndarray,
    initial_capital: float,
    n_iterations: int,
    generator: np.random.Generator,
) -> ShuffleResult:
    # Ranking uniform draws permutes each row independently in one vectorized pass.
    order = np.argsort(generator.random((n_iterations, len(equity_returns))), axis=1)
    equity_curves = _build_equity_curves(equity_returns[order], initial_capital)

    return ShuffleResult(
        equity_curves=_readonly(equity_curves),
        mdd_distribution=_readonly(_compute_mdd(equity_curves)),
        final_equity=_readonly(equity_curves[:, -1]),
    )


def _run_bootstrap_simulation(
    equity_returns: np.ndarray,
    initial_capital: float,
    n_iterations: int,
    generator: np.random.Generator,
) -> BootstrapResult:
    n_trades = len(equity_returns)
    sampled = equity_returns[generator.integers(0, n_trades, size=(n_iterations, n_trades))]
    equity_curves = _build_equity_curves(sampled, initial_capital)

    return BootstrapResult(
        total_returns=_readonly((equity_curves[:, -1] / initial_capital - 1) * 100),
        profit_factors=_readonly(_compute_profit_factors(sampled)),
        mdd_distribution=_readonly(_compute_mdd(equity_curves)),
    )


def _compute_statistics(
    *,
    original: OriginalMetrics,
    shuffle: ShuffleResult,
    bootstrap: BootstrapResult,
    n_iterations: int,
    confidence_level: float,
    ruin_threshold: float,
    cone_percentiles: tuple[float, ...],
    seed: int,
) -> MonteCarloResult:
    tail = (100 - confidence_level) / 2
    lower, upper = tail, 100 - tail

    mdd = shuffle.mdd_distribution
    total_returns = bootstrap.total_returns
    profit_factors = bootstrap.profit_factors
    # A path with no losing trade has an infinite profit factor and no interval.
    finite_profit_factors = profit_factors[np.isfinite(profit_factors)]

    min_equity = np.min(shuffle.equity_curves, axis=1)
    ruin_line = original.initial_capital * ruin_threshold

    return MonteCarloResult(
        original=original,
        shuffle=shuffle,
        bootstrap=bootstrap,
        n_iterations=n_iterations,
        confidence_level=confidence_level,
        ruin_threshold=ruin_threshold,
        seed=seed,
        mdd_ci=_interval(mdd, lower, upper),
        profit_ci=_interval(total_returns, lower, upper),
        profit_factor_ci=(
            _interval(finite_profit_factors, lower, upper)
            if len(finite_profit_factors)
            else (0.0, 0.0)
        ),
        ruin_probability=float(np.sum(min_equity < ruin_line) / n_iterations * 100),
        original_mdd_percentile=_percentile_of(original.max_drawdown, mdd),
        original_profit_percentile=_percentile_of(original.total_return_pct, total_returns),
        original_pf_percentile=(
            # A realized run that never lost cannot be exceeded by any simulation.
            100.0
            if np.isinf(original.profit_factor)
            else _percentile_of(original.profit_factor, profit_factors)
        ),
        equity_cone_percentiles=MappingProxyType(
            {
                percentile: _readonly(np.percentile(shuffle.equity_curves, percentile, axis=0))
                for percentile in cone_percentiles
            }
        ),
    )


def _pnl_to_equity_returns(pnl_sequence: tuple[float, ...], initial_capital: float) -> np.ndarray:
    """Restate absolute PnL as a percentage of the capital standing before each trade.

    A sequence that wipes the account out has no such percentage: dividing by a
    spent or negative balance turns a win into a loss and lets the compounded
    curve cross zero, which every drawdown and profit-factor number downstream
    then reports as nonsense. Refusing it keeps every resampled path positive
    too, since no single trade can then lose more than the capital before it.
    """

    pnl = np.asarray(pnl_sequence, dtype=float)
    equity_after = initial_capital + np.cumsum(pnl)
    if not (equity_after > 0).all():
        raise ValueError("pnl_sequence exhausts initial_capital")

    equity_before = np.concatenate(([initial_capital], equity_after[:-1]))
    return pnl / equity_before * 100


def _build_equity_curves(returns_pct: np.ndarray, initial_capital: float) -> np.ndarray:
    """Compound rows of per-trade returns into equity paths, capital first."""

    cumulative = np.cumprod(1 + returns_pct / 100, axis=1)
    return np.column_stack(
        [np.full(returns_pct.shape[0], initial_capital), initial_capital * cumulative]
    )


def _compute_mdd(equity_curves: np.ndarray) -> np.ndarray:
    running_max = np.maximum.accumulate(equity_curves, axis=1)
    drawdowns = (equity_curves - running_max) / running_max
    return np.min(drawdowns, axis=1) * 100


def _compute_profit_factors(returns_matrix: np.ndarray) -> np.ndarray:
    gross_profit = np.sum(np.where(returns_matrix > 0, returns_matrix, 0), axis=1)
    gross_loss = np.abs(np.sum(np.where(returns_matrix < 0, returns_matrix, 0), axis=1))
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(
            gross_loss > 0,
            gross_profit / gross_loss,
            np.where(gross_profit > 0, np.inf, 0.0),
        )


def _profit_factor(equity_returns: np.ndarray) -> float:
    gross_profit = float(np.sum(equity_returns[equity_returns > 0]))
    gross_loss = float(np.abs(np.sum(equity_returns[equity_returns < 0])))
    if gross_loss > 0:
        return gross_profit / gross_loss
    return float("inf") if gross_profit > 0 else 0.0


def _interval(values: np.ndarray, lower: float, upper: float) -> tuple[float, float]:
    return float(np.percentile(values, lower)), float(np.percentile(values, upper))


def _percentile_of(original: float, simulated: np.ndarray) -> float:
    return float(np.sum(simulated <= original) / len(simulated) * 100)


def _readonly(array: np.ndarray) -> np.ndarray:
    array.flags.writeable = False
    return array


def _require_pnl_sequence(value: Sequence[float]) -> tuple[float, ...]:
    pnl = tuple(float(entry) for entry in value)
    if len(pnl) < MIN_TRADE_COUNT:
        raise ValueError(f"pnl_sequence requires at least {MIN_TRADE_COUNT} trades, got {len(pnl)}")
    if not all(np.isfinite(pnl)):
        raise ValueError("pnl_sequence must contain finite numbers")
    return pnl


def _require_positive_number(value: float, label: str) -> float:
    number = float(value)
    if not np.isfinite(number) or number <= 0:
        raise ValueError(f"{label} must be a finite number greater than 0")
    return number


def _require_capital_fraction(value: float, label: str) -> float:
    # Above 1 the line sits over the opening balance and every path reads as ruined.
    fraction = float(value)
    if not 0 < fraction <= 1:
        raise ValueError(f"{label} must be a fraction of initial capital above 0 and at most 1")
    return fraction


def _require_positive_integer(value: int, label: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{label} must be an integer greater than 0")
    return value


def _require_confidence(value: float) -> float:
    confidence = float(value)
    if not 0 < confidence < 100:
        raise ValueError("confidence must be a percentage between 0 and 100 exclusive")
    return confidence


def _require_percentiles(value: Sequence[float]) -> tuple[float, ...]:
    # Kept exactly as given so the caller's own levels index the returned cone.
    percentiles = tuple(value)
    if not percentiles:
        raise ValueError("cone_percentiles must not be empty")
    if not all(np.isfinite(percentile) and 0 <= percentile <= 100 for percentile in percentiles):
        raise ValueError("cone_percentiles must be percentages from 0 through 100")
    return percentiles
