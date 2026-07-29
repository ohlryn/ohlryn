"""Generic post-run validation tools: trade resampling and candle perturbation.

These are analysis mechanisms, not risk policy. Every cutoff a caller might use
to call a result acceptable — ruin level, confidence level, iteration budget,
noise size — is a required argument here and stays owned by the caller.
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

__all__ = [
    "OHLC_COLUMNS",
    "BootstrapResult",
    "MonteCarloResult",
    "OriginalMetrics",
    "PerturbationSpec",
    "ShuffleResult",
    "original_percentile",
    "perturb_ohlcv",
    "require_valid_ohlc",
    "run_monte_carlo",
]
