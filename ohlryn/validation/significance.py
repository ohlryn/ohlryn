"""Exact significance tests over counted outcomes.

A run that won more often than it lost either has an edge or was lucky, and the
number of trades is what separates the two. This module answers with a
probability and stops there. What counts as a win, and how small a probability
has to be before a caller acts on it, are both policy and stay with the caller.
"""

from __future__ import annotations

import math

__all__ = ["binomial_test_p_value"]

# An outcome joins the tail sum when its probability is within this relative
# tolerance of the observed one. Two outcomes that are equally likely in exact
# arithmetic can land a few ulps apart once computed in floating point, and
# admitting only one of a symmetric pair would report half the probability it
# should.
_TIE_TOLERANCE = 1e-7


def binomial_test_p_value(successes: int, trials: int, null_rate: float) -> float:
    """Probability of an outcome no more likely than the one observed.

    This is the exact two-sided binomial test: it sums the probability of every
    outcome whose own probability does not exceed the observed outcome's, under
    independent trials each succeeding at ``null_rate``. Exact rather than a
    normal approximation, which drifts precisely where this question is usually
    asked — few trials, or a rate far from even.

    ``null_rate`` is required. The rate a caller is testing against is the whole
    claim being made, and a default would let two runs be compared as though
    they had answered the same question when they had not.

    A run of no trials returns 1.0: nothing was observed, so nothing about it is
    surprising.
    """

    if trials < 0:
        raise ValueError("a binomial test needs a non-negative number of trials")
    if not 0 < null_rate < 1:
        raise ValueError("a binomial test needs a null rate strictly between 0 and 1")
    if not 0 <= successes <= trials:
        raise ValueError("a binomial test needs successes within the trials")
    if trials == 0:
        return 1.0

    log_success = math.log(null_rate)
    log_failure = math.log1p(-null_rate)
    log_trials = math.lgamma(trials + 1)

    def probability(count: int) -> float:
        log_choose = log_trials - math.lgamma(count + 1) - math.lgamma(trials - count + 1)
        return math.exp(log_choose + count * log_success + (trials - count) * log_failure)

    admitted = probability(successes) * (1 + _TIE_TOLERANCE)
    # Summed exactly and rounded once. Accumulating term by term would let the
    # far tail's rounding error reach the reported probability.
    total = math.fsum(
        value for value in map(probability, range(trials + 1)) if value <= admitted
    )
    # When every outcome is admitted the terms should sum to one, and they do so
    # only up to the error in each. Reporting a probability above one would be
    # false on its face.
    return min(total, 1.0)
