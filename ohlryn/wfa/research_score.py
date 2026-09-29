"""Metrics the CLI records for every candidate, independent of selection policy."""

from __future__ import annotations

from typing import Any

import numpy as np

from ohlryn._validation import SpecValidationError
from ohlryn.backtest.backends import CandidateRun


def summarize_candidate(run: CandidateRun) -> dict[str, Any]:
    """Project stable account/trade facts without assigning a fitness or death rule."""

    equity = np.asarray(run.equity, dtype=float)
    if equity.size == 0 or not bool(np.isfinite(equity).all()) or equity[0] <= 0:
        raise SpecValidationError("WFA candidate has no finite positive starting equity")
    peaks = np.maximum.accumulate(equity)
    return {
        "total_roi": float((equity[-1] / equity[0] - 1.0) * 100.0),
        "mdd": float(abs(((equity - peaks) / peaks).min()) * 100.0),
        "trade_count": len(run.trades),
    }


__all__ = ["summarize_candidate"]
