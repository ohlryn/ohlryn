"""The isolated liquidation price the backtest engine marks a position against."""

from __future__ import annotations

from collections.abc import Callable

from ohlryn.backtest._validation import SpecValidationError, _require_finite_number
from ohlryn.models.trade import PositionSide


def resolve_isolated_liquidation_price(
    *,
    side: PositionSide,
    entry_price: int | float,
    leverage: int | float,
    maintenance_margin_rate: int | float,
) -> int | float:
    """Return the canonical isolated liquidation price for one position.

    Long: ``entry × (1 − 1/leverage + mmr)``; short mirrors both signs. The
    engine's isolated liquidation check prices every position with this, and it
    is public so a caller holding its own positions gets the same number.
    """

    if type(side) is not PositionSide:
        raise SpecValidationError("liquidation price side must be exact PositionSide")
    entry_price = _require_finite_number(entry_price, "liquidation entry_price")
    if entry_price <= 0:
        raise SpecValidationError("liquidation entry_price must be greater than zero")
    leverage = _require_finite_number(leverage, "liquidation leverage")
    if leverage < 1:
        raise SpecValidationError("liquidation leverage must be at least 1")
    maintenance_margin_rate = _require_finite_number(
        maintenance_margin_rate, "liquidation maintenance_margin_rate"
    )
    direction = -1 if side is PositionSide.LONG else 1
    rate_direction = 1 if side is PositionSide.LONG else -1
    return _evaluate_finite_arithmetic(
        lambda: entry_price * (1 + direction / leverage + rate_direction * maintenance_margin_rate),
        "isolated liquidation price",
    )


def _evaluate_finite_arithmetic(operation: Callable[[], int | float], label: str) -> int | float:
    try:
        value = operation()
    except ArithmeticError as exc:
        raise SpecValidationError(f"{label} must be a finite number") from exc
    return _require_finite_number(value, label)


__all__ = ["resolve_isolated_liquidation_price"]
