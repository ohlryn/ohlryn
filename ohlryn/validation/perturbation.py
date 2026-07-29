"""Candle perturbation for path and fill sensitivity testing.

A strategy that parasitizes exact wick touches or take-profit fill points looks
excellent on the one historical path and collapses when the candles are jittered
slightly. Re-running the same configuration over perturbed copies of the series
and locating the original result inside the simulated distribution separates a
signal from an artifact of the realized path.

The perturbation model:

- Each OHLC point is displaced by a fraction of the bar's ATR, so the noise
  follows local volatility instead of flattening volatility clustering.
- The displacements are block bootstrapped from the series' own standardized
  log returns. Contiguous blocks preserve short-range autocorrelation, which
  independent draws would destroy — and which a strategy would average away.
- Noise is centered on the original path, so the close-to-close trend survives.
  This tests fill and path sensitivity, not regime dependence.
- OHLC validity is re-established afterwards, since displacing each point
  independently can push a high below its own body.

Given the same generator the output is exact, and the generator is drawn from
each OHLC column in ``open, high, low, close`` order — part of the
reproducibility contract.

Whether a given result is robust is not decided here. This module produces the
distribution; the cutoffs that read it belong to the caller.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import pandas as pd

__all__ = [
    "OHLC_COLUMNS",
    "PerturbationSpec",
    "original_percentile",
    "perturb_ohlcv",
    "require_valid_ohlc",
]

OHLC_COLUMNS = ("open", "high", "low", "close")

# Keeps ATR usable as a divisor-free scale on flat bars.
_ATR_FLOOR = 1e-12
# Prices stay strictly positive after displacement.
_PRICE_FLOOR = 1e-9
# Absorbs float error when re-checking the bounds we just enforced.
_OHLC_TOLERANCE = 1e-12


@dataclass(frozen=True, slots=True)
class PerturbationSpec:
    """How hard to jitter, over what block length, at what volatility scale.

    ``noise_frac`` scales the displacement of each OHLC point against the bar's
    ATR: 0 leaves the path untouched and 1 displaces by roughly one ATR.
    ``block_size`` is the length of the contiguous return blocks the
    displacements are drawn from, and ``atr_period`` the window the scale is
    averaged over.

    None of them have defaults. Which noise level makes a result meaningful is
    an empirical question about a particular set of strategies, and any cutoff
    read off the output is only valid at the level it was calibrated against —
    so both the level and the cutoff belong to the caller.
    """

    noise_frac: float
    block_size: int
    atr_period: int

    def __post_init__(self) -> None:
        if not np.isfinite(self.noise_frac) or self.noise_frac < 0:
            raise ValueError("noise_frac must be a finite fraction of ATR at or above 0")
        if type(self.block_size) is not int or self.block_size < 1:
            raise ValueError("block_size must be an integer greater than 0")
        if type(self.atr_period) is not int or self.atr_period < 1:
            raise ValueError("atr_period must be an integer greater than 0")


def perturb_ohlcv(
    frame: pd.DataFrame,
    spec: PerturbationSpec,
    generator: np.random.Generator,
) -> pd.DataFrame:
    """Return a jittered copy of an OHLCV frame, leaving index and volume alone."""

    _require_ohlc_columns(frame)
    atr = _atr(frame, spec.atr_period)
    close = frame["close"].to_numpy(dtype=float)
    log_returns = np.diff(np.log(close), prepend=np.log(close[0]))

    perturbed = frame.copy()
    for column in OHLC_COLUMNS:
        innovations = _block_bootstrap_z(log_returns[1:], len(frame), spec.block_size, generator)
        displacement = spec.noise_frac * atr * innovations
        perturbed[column] = frame[column].to_numpy(dtype=float) + displacement

    _restore_ohlc_bounds(perturbed)
    return perturbed


def require_valid_ohlc(frame: pd.DataFrame) -> None:
    """Raise unless every bar brackets its own body and stays positive."""

    _require_ohlc_columns(frame)
    open_ = frame["open"].to_numpy(dtype=float)
    high = frame["high"].to_numpy(dtype=float)
    low = frame["low"].to_numpy(dtype=float)
    close = frame["close"].to_numpy(dtype=float)

    if not (high >= np.maximum(open_, close) - _OHLC_TOLERANCE).all():
        raise ValueError("invalid OHLC: high below max(open, close)")
    if not (low <= np.minimum(open_, close) + _OHLC_TOLERANCE).all():
        raise ValueError("invalid OHLC: low above min(open, close)")
    if not (low > 0).all():
        raise ValueError("invalid OHLC: non-positive price")


def original_percentile(original: float, simulated: Sequence[float]) -> float:
    """Where the original metric sits inside the simulated distribution, in percent.

    Ties count as not-exceeded, so an original matching every simulation reads
    as 0 rather than as an outlier. An empty distribution has no position to
    report and returns NaN.
    """

    values = np.asarray(simulated, dtype=float)
    if len(values) == 0:
        return float("nan")
    return float((values < original).mean() * 100.0)


def _atr(frame: pd.DataFrame, period: int) -> np.ndarray:
    """Average true range that reports from the first bar.

    ``ohlryn.indicators.atr`` is the canonical indicator and leaves the warm-up
    window undefined, which is correct for a strategy reading it as a signal.
    Here ATR is only a noise scale and every bar has to be perturbable, so the
    mean runs over whatever history exists.
    """

    high = frame["high"].to_numpy(dtype=float)
    low = frame["low"].to_numpy(dtype=float)
    close = frame["close"].to_numpy(dtype=float)
    previous_close = np.concatenate(([close[0]], close[:-1]))

    true_range = np.maximum(
        high - low,
        np.maximum(np.abs(high - previous_close), np.abs(low - previous_close)),
    )
    average = pd.Series(true_range).rolling(period, min_periods=1).mean().to_numpy()
    return np.asarray(np.maximum(average, _ATR_FLOOR), dtype=float)


def _block_bootstrap_z(
    returns: np.ndarray,
    count: int,
    block_size: int,
    generator: np.random.Generator,
) -> np.ndarray:
    """Draw standardized innovations in contiguous blocks of the observed returns."""

    deviation = returns.std()
    pool = returns / deviation if deviation > 0 else np.zeros_like(returns)
    # Too little history to cut blocks from — fall back to independent draws.
    if len(pool) < block_size + 1:
        return generator.standard_normal(count)

    innovations = np.empty(count)
    filled = 0
    while filled < count:
        start = int(generator.integers(0, len(pool) - block_size))
        take = min(block_size, count - filled)
        innovations[filled : filled + take] = pool[start : start + take]
        filled += take
    return innovations


def _restore_ohlc_bounds(frame: pd.DataFrame) -> None:
    """Re-widen high and low around the displaced body, then floor every price."""

    open_ = frame["open"].to_numpy(dtype=float)
    close = frame["close"].to_numpy(dtype=float)

    frame["high"] = np.maximum(frame["high"].to_numpy(dtype=float), np.maximum(open_, close))
    frame["low"] = np.minimum(frame["low"].to_numpy(dtype=float), np.minimum(open_, close))
    for column in OHLC_COLUMNS:
        frame[column] = np.maximum(frame[column].to_numpy(dtype=float), _PRICE_FLOOR)


def _require_ohlc_columns(frame: pd.DataFrame) -> None:
    missing = [column for column in OHLC_COLUMNS if column not in frame.columns]
    if missing:
        raise ValueError(f"frame requires the {missing[0]} column")
    if frame.empty:
        raise ValueError("frame must contain at least one candle")
