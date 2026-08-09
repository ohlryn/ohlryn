"""Generic post-run validation tools: resampling, perturbation, significance.

These are analysis mechanisms, not risk policy. Every cutoff a caller might use
to call a result acceptable — ruin level, confidence level, iteration budget,
noise size, null rate, what counts as a win — is a required argument here and
stays owned by the caller.
"""

from ohlryn.validation.monte_carlo import (
    BootstrapResult,
    MonteCarloResult,
    OriginalMetrics,
    ShuffleResult,
    run_monte_carlo,
)
from ohlryn.validation.perturbation import (
    OHLC_COLUMNS,
    PerturbationSpec,
    original_percentile,
    perturb_ohlcv,
    require_valid_ohlc,
)
from ohlryn.validation.significance import binomial_test_p_value

__all__ = [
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
