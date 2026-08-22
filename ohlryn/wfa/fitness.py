"""What makes one parameter combination better than another, in one window.

A walk-forward search runs every candidate over a window's training interval and
has to end with one winner. A fitness function is that comparison: it reads one
finished run and returns a number, and the search keeps the largest.

**Larger is better.** Stating the direction once, here, is deliberate. An
objective expressed as a loss has to be negated by every implementation, and an
implementation that forgets the sign does not fail -- it silently selects the
worst candidate in every window, and the schedule that comes out looks ordinary.

The four functions below are the public vocabulary. A caller that wants a
different comparison passes its own; nothing here is privileged except that
these four ship with the package and are named in a document.

Two of them measure different things and are not comparable with each other:

- ``sqn`` and ``sortino`` are **trade-unit**. They ask how repeatable a trade's
  edge was, and never look at a calendar -- a run that took its returns over a
  week and one that took them over a year score the same. See
  ``net_trade_returns`` for what a trade is scored against, which matters for a
  strategy that holds several positions at once.
- ``cagr`` and ``calmar`` are **time-based**. They ask what the account did per
  unit of time, and read the equity path and its span.

``calmar`` divides by the deepest drawdown, which is set by a single event in
the window. Over a training interval of a few months that denominator has wide
variance, so selecting on it tends to pick whichever candidate happened not to
meet a bad stretch. It is offered because it is a standard comparison; the
caveat is here because the number does not carry it.

Nothing in this module excludes a candidate. A score that comes back with no
value is not a verdict -- it means the arithmetic has no answer for that run,
because a standard deviation needs two observations or a ratio needs a non-zero
denominator. Which candidates deserve to win is the fitness function's whole
job, and which deserve not to run at all is the caller's.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, cast

from ohlryn._validation import SpecValidationError
from ohlryn.backtest.report_definitions import (
    GENERIC_SUMMARY_DEFINITION_ID,
    GROWTH_PROFILE_DEFINITION_ID,
    REPORT_DEFINITIONS,
    entry_order_capital_returns,
)
from ohlryn.backtest.reporting import CanonicalReportModel, DatasetState

# Beyond this many trades a larger sample stops being read as more confidence.
# Without the cap a candidate that trades four times as often scores twice as
# well at the same edge per trade, so the search would drift toward frequency
# rather than toward edge.
CONFIDENCE_SAMPLE_CAP = 100

_TOO_FEW_TRADES = "fewer than two scored trades leave a standard deviation undefined"
_NO_DISPERSION = "every scored trade returned the same share, so there is no dispersion"
_NO_DOWNSIDE = "no scored trade lost, so there is no downside to divide by"
_NO_DRAWDOWN = "the run never declined, so there is no drawdown to divide by"
_NO_CAPITAL = "realized capital reached zero, so later trades faced nothing to return a share of"


@dataclass(frozen=True, slots=True)
class FitnessScore:
    """One candidate's score, or the reason the arithmetic had none."""

    value: float | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if (self.value is None) == (self.reason is None):
            raise SpecValidationError("a fitness score states either a value or a reason")

    @property
    def scored(self) -> bool:
        return self.value is not None


def scored(value: float) -> FitnessScore:
    """A score with a value. Larger is better."""

    if not math.isfinite(value):
        raise SpecValidationError("a fitness value must be finite")
    return FitnessScore(value=value)


def unscorable(reason: str) -> FitnessScore:
    """No value, and why. Not a judgement about the candidate."""

    return FitnessScore(reason=reason)


@dataclass(frozen=True, slots=True)
class FitnessObservation:
    """One finished run over one window's interval, as a fitness function sees it.

    The whole canonical report model is handed over rather than a digest of it,
    so a caller's own fitness reads the same inputs the built-in ones do and can
    reach anything the published metric sets can.
    """

    report: CanonicalReportModel


class FitnessFunction(Protocol):
    """What a search calls once per candidate per window."""

    def __call__(self, observation: FitnessObservation) -> FitnessScore: ...


def net_trade_returns(model: CanonicalReportModel) -> list[float] | None:
    """Each trade's result after costs, over the capital standing when it opened.

    This is the canonical opening-order capital walk, priced on ``net_pnl``. The
    capital it walks accumulates each trade's result at the moment that trade
    *opened*, which is the basis `gross-running-capital-quality` already reports
    on and is deliberate there. Where positions overlap it is not the same as
    the capital realized at that instant: a trade opening while an earlier one
    is still running is scored against a denominator that already contains the
    earlier trade's eventual result.
    Selecting parameters on the pre-cost result would leave commission and
    slippage out of the comparison entirely, and the candidates that pay the
    most of both are exactly the ones that trade most often -- so the search
    would lean toward frequency for a reason that is not about the market.

    ``None`` means the walk ran out of capital; an empty list means no trade
    carried a result to score.
    """

    if not model.equity:
        return []
    priced = [
        trade for trade in model.trades if trade.net_pnl is not None and trade.opened_at is not None
    ]
    walked = entry_order_capital_returns(
        priced,
        float(model.equity[0].equity),
        result_of=lambda trade: cast("int | float", trade.net_pnl),
    )
    if walked is None:
        return None
    return [value for _position, value in walked]


def _confidence(count: int) -> float:
    return math.sqrt(min(count, CONFIDENCE_SAMPLE_CAP))


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values)


def _sample_deviation(values: Sequence[float]) -> float:
    average = _mean(values)
    return math.sqrt(sum((value - average) ** 2 for value in values) / (len(values) - 1))


def sqn(observation: FitnessObservation) -> FitnessScore:
    """Mean net trade return over its dispersion, scaled by the sample.

    Named for what it is rather than for Sharpe, which the same arithmetic is
    often called: a real Sharpe ratio is a time series annualized against a
    risk-free rate, and printing this next to one under that name would invite
    a comparison the two do not support.
    """

    returns = net_trade_returns(observation.report)
    if returns is None:
        return unscorable(_NO_CAPITAL)
    if len(returns) < 2:
        return unscorable(_TOO_FEW_TRADES)
    deviation = _sample_deviation(returns)
    if deviation == 0:
        return unscorable(_NO_DISPERSION)
    return scored(_mean(returns) / deviation * _confidence(len(returns)))


def sortino(observation: FitnessObservation) -> FitnessScore:
    """The same comparison, counting only the dispersion that hurt.

    The downside deviation is taken over every trade rather than over the losing
    ones alone: a candidate with two bad trades out of two hundred has a small
    downside, and measuring that spread within the losers only would report it
    as a large one.
    """

    returns = net_trade_returns(observation.report)
    if returns is None:
        return unscorable(_NO_CAPITAL)
    if len(returns) < 2:
        return unscorable(_TOO_FEW_TRADES)
    downside = math.sqrt(sum(min(value, 0.0) ** 2 for value in returns) / len(returns))
    if downside == 0:
        return unscorable(_NO_DOWNSIDE)
    return scored(_mean(returns) / downside * _confidence(len(returns)))


def cagr(observation: FitnessObservation) -> FitnessScore:
    """Compound annual growth of the equity path, as the engine already defines it."""

    return _canonical_metric(observation.report, GROWTH_PROFILE_DEFINITION_ID, "cagr")


def calmar(observation: FitnessObservation) -> FitnessScore:
    """Compound annual growth over the deepest decline that produced it."""

    growth = _canonical_metric(observation.report, GROWTH_PROFILE_DEFINITION_ID, "cagr")
    if not growth.scored:
        return growth
    drawdown = _canonical_metric(observation.report, GENERIC_SUMMARY_DEFINITION_ID, "mtm_mdd")
    if not drawdown.scored:
        return drawdown
    depth = abs(cast(float, drawdown.value))
    if depth == 0:
        return unscorable(_NO_DRAWDOWN)
    # Both terms are percentages of the same account, so the ratio is unitless.
    return scored(cast(float, growth.value) / depth)


def _canonical_metric(model: CanonicalReportModel, definition_id: str, name: str) -> FitnessScore:
    """Read one published metric rather than recomputing what it states.

    A second implementation of compound growth or of a drawdown would be a
    second answer to a question this engine has already answered, and the two
    would be free to disagree on the same run.
    """

    metric = REPORT_DEFINITIONS.build(definition_id, model).metrics[name]
    if metric.state is not DatasetState.PRESENT:
        return unscorable(metric.reason or f"{name} is unavailable for this run")
    return scored(float(cast("int | float", metric.value)))


STANDARD_FITNESS: Mapping[str, FitnessFunction] = {
    "cagr": cagr,
    "calmar": calmar,
    "sortino": sortino,
    "sqn": sqn,
}


def resolve_standard_fitness(name: object) -> FitnessFunction:
    """Look up one of the shipped functions by the name a document may state.

    Only these names are resolvable from a document. A caller with its own
    comparison passes the function itself, so no document can name code that
    was not already imported by the process reading it.
    """

    if type(name) is not str or name not in STANDARD_FITNESS:
        choices = ", ".join(sorted(STANDARD_FITNESS))
        raise SpecValidationError(f"walk-forward fitness must be one of: {choices}")
    return STANDARD_FITNESS[name]


__all__ = [
    "CONFIDENCE_SAMPLE_CAP",
    "STANDARD_FITNESS",
    "FitnessFunction",
    "FitnessObservation",
    "FitnessScore",
    "cagr",
    "calmar",
    "net_trade_returns",
    "resolve_standard_fitness",
    "scored",
    "sortino",
    "sqn",
    "unscorable",
]
