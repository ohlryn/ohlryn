"""Portfolio quantity and dust policy shared by live and simulated execution."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from decimal import ROUND_DOWN, Decimal

from ohlryn.models.trade import PositionSide
from ohlryn.strategy.portfolio import PortfolioTargetError


def executable_sides(target, skipped):
    """Frozen sides after minimum checks. None leaves a slot in cash.

    A retained holding can be outside the new selection or opposite a flip.
    Keep the original target and its identity intact across retries.
    """
    sides = {w.instrument_id: w.side for w in target.weights}
    for pair, side in skipped.items():
        if side is None:
            if pair not in sides:
                raise PortfolioTargetError("unknown skipped slot")
            del sides[pair]
        else:
            sides[pair] = PositionSide(side)
    return sides


def quantity_delta(left: float, right: float) -> float:
    return float(Decimal(str(left)) - Decimal(str(right)))


def admit_quantity(amount, rounded, price, minimum=None, notional=None, *, allow_dust=False):
    if (
        not all(math.isfinite(x) for x in (amount, rounded, price))
        or price <= 0
        or rounded < 0
        or rounded > amount
    ):
        raise PortfolioTargetError("invalid normalized quantity")
    if (
        rounded == 0
        or (minimum is not None and rounded < minimum)
        or (
            notional is not None
            and Decimal(str(rounded)) * Decimal(str(price)) < Decimal(str(notional))
        )
    ):
        if allow_dust:
            return 0.0
        raise PortfolioTargetError("target/order below exchange minimum")
    return rounded


@dataclass(frozen=True)
class PortfolioQuantityRule:
    """Explicit simulation lot constraints; omitted constraints mean continuous units."""

    step: float | None = None
    min_quantity: float | None = None
    min_notional: float | None = None

    def __post_init__(self):
        for value in (self.step, self.min_quantity, self.min_notional):
            if value is not None and (not math.isfinite(value) or value <= 0):
                raise PortfolioTargetError("quantity constraints must be finite and positive")

    def reduce_only(self) -> PortfolioQuantityRule:
        """The rule a reduce-only close is held to: venues waive the minimum notional."""

        return replace(self, min_notional=None)

    def normalize(self, amount: float, price: float, *, allow_dust=False) -> float:
        rounded = amount
        if self.step is not None:
            step = Decimal(str(self.step))
            rounded = float(
                (Decimal(str(amount)) / step).to_integral_value(rounding=ROUND_DOWN) * step
            )
        return admit_quantity(
            amount, rounded, price, self.min_quantity, self.min_notional, allow_dust=allow_dust
        )


def slot_quantity(budget: float, weight: float, leverage: float, price: float) -> float:
    raw = Decimal(str(budget)) * Decimal(str(weight)) * Decimal(str(leverage)) / Decimal(str(price))
    value = float(raw)
    return math.nextafter(value, 0) if Decimal(str(value)) > raw else value


def dust_record(delta: float, price: float, equity: float) -> dict:
    notional = abs(delta) * price
    return {
        "direction": "under" if delta > 0 else "over",
        "quantity": abs(delta),
        "notional": notional,
        "equity_fraction": notional / equity,
        "reason": "below exchange quantity/step or notional minimum",
    }
