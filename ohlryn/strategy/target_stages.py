"""Ranking, allocation and risk scaling as separate steps of ``compute_target``.

A portfolio strategy decides its target in three steps:

1. ranking -- which instruments it holds and on which side (:func:`rank`);
2. allocation -- the relative weights of those slots (:func:`equal_weights`,
   :func:`inverse_volatility_weights`);
3. risk scaling -- how much of the capital is exposed; the rest is cash
   (:func:`volatility_scale`).

:func:`staged_target` joins the three into a ``TargetDecision`` and records
each step's output in its diagnostics, so replacing one step shows which slots
or weights it changed. The steps only compute; scores, volatility estimates,
counts and targets are the strategy's own parameters and inputs. A strategy may
replace any step with its own function as long as it returns the same shape.
``crates/ohlryn-engine/src/target_stages.rs`` is the native mirror and
``tests/fixtures/portfolio-target-stages.json`` holds cases both languages
must reproduce.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from ohlryn.models.trade import PositionSide
from ohlryn.strategy.portfolio import PortfolioTargetError, PortfolioWeight
from ohlryn.strategy.target import TargetDecision

Selection = tuple[tuple[str, PositionSide], ...]


def rank(
    scores: Sequence[tuple[str, float]], *, long_count: int = 0, short_count: int = 0
) -> Selection:
    """Long the ``long_count`` highest scores, short the ``short_count`` lowest.

    Longs run from the highest score down and shorts from the lowest up. Equal
    scores keep their input order on either side. Shorts are picked from the
    instruments not taken long, so one instrument is never on both sides.
    """
    if any(not math.isfinite(score) for _, score in scores):
        raise PortfolioTargetError("ranking scores must be finite")
    if long_count < 0 or short_count < 0 or long_count + short_count > len(scores):
        raise PortfolioTargetError("ranking counts exceed the scored instruments")
    # sorted is stable: equal scores stay in input order in both directions.
    longs = [pair for pair, _ in sorted(scores, key=lambda item: -item[1])[:long_count]]
    rest = [item for item in scores if item[0] not in longs]
    shorts = [pair for pair, _ in sorted(rest, key=lambda item: item[1])[:short_count]]
    return (
        *((pair, PositionSide.LONG) for pair in longs),
        *((pair, PositionSide.SHORT) for pair in shorts),
    )


def equal_weights(selection: Selection) -> tuple[float, ...]:
    return tuple(1 / len(selection) for _ in selection)


def inverse_volatility_weights(
    selection: Selection, volatility: Mapping[str, float]
) -> tuple[float, ...]:
    """Weights proportional to ``1 / volatility``; every slot needs a positive one."""
    inverse = []
    for pair, _ in selection:
        value = volatility.get(pair)
        if value is None or not math.isfinite(value) or value <= 0:
            raise PortfolioTargetError(f"no positive volatility for {pair}")
        inverse.append(1 / value)
    # Added left to right like Rust's `sum`; Python's builtin compensates.
    total = 0.0
    for value in inverse:
        total += value
    return tuple(value / total for value in inverse)


def volatility_scale(realized: float, target: float) -> float:
    """The exposure that brings ``realized`` volatility down to ``target``, at most 1."""
    if not math.isfinite(realized) or not math.isfinite(target) or target <= 0:
        raise PortfolioTargetError("volatility scaling needs finite values and a positive target")
    return 1.0 if realized <= target else target / realized


def staged_target(
    selection: Selection, weights: Sequence[float], scale: float = 1.0
) -> TargetDecision:
    """Expose ``scale`` of the capital over ``weights`` and hold the rest in cash."""
    if len(weights) != len(selection) or not selection:
        raise PortfolioTargetError("allocation needs one weight per selected slot")
    if not math.isclose(sum(weights), 1.0, abs_tol=1e-9):
        raise PortfolioTargetError("allocation weights must sum to one")
    if not math.isfinite(scale) or not 0 < scale <= 1:
        raise PortfolioTargetError("risk scale must be in (0, 1]")
    return TargetDecision.allocate(
        tuple(
            PortfolioWeight(pair, side, weight * scale)
            for (pair, side), weight in zip(selection, weights, strict=True)
        ),
        cash_weight=1.0 - scale,
        diagnostics={
            "stages": {
                "ranking": [[pair, side.value] for pair, side in selection],
                "allocation": list(weights),
                "risk_scale": scale,
            }
        },
    )
