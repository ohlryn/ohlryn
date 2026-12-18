"""Deterministic, engine-agnostic backtest cost accounting."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from ohlryn.backtest._validation import (
    SpecValidationError,
    _require_finite_number,
    require_utc_datetime,
)
from ohlryn.backtest.spec import CostModelSpec
from ohlryn.models.trade import OrderType, PositionEffect, PositionSide


class FillStyle(StrEnum):
    """How a simulated order reached its execution price."""

    MARKET = "market"
    RESTING_LIMIT = "resting_limit"
    CROSSING_LIMIT = "crossing_limit"

    @property
    def order_type(self) -> OrderType:
        return OrderType.MARKET if self is FillStyle.MARKET else OrderType.LIMIT

    def commission_rate(self, model: CostModelSpec) -> int | float:
        component = (
            model.effective_maker_commission
            if self is FillStyle.RESTING_LIMIT
            else model.commission
        )
        return component.rate if component.enabled else 0


class CostComponent(StrEnum):
    """Exact public cost component vocabulary."""

    COMMISSION = "commission"
    SLIPPAGE = "slippage"
    FUNDING = "funding"


@dataclass(frozen=True)
class CostEvent:
    """One immutable, exactly identifiable cost application."""

    timestamp: datetime
    application_id: str
    component: CostComponent
    amount: int | float
    native_amount: int | float | None = None
    native_currency: str | None = None
    reporting_currency: str | None = None
    fx_rate: int | float | None = None
    fx_available_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "timestamp",
            require_utc_datetime(self.timestamp, "cost event timestamp"),
        )
        if type(self.application_id) is not str or not self.application_id.strip():
            raise SpecValidationError("cost event application_id must be a non-empty string")
        try:
            component = CostComponent(self.component)
        except Exception as exc:
            raise SpecValidationError(
                "cost event component must be commission, slippage, or funding"
            ) from exc
        object.__setattr__(self, "component", component)
        _require_finite_number(self.amount, "cost event amount")
        if self.native_amount is not None:
            _require_finite_number(self.native_amount, "cost event native_amount")
        if self.fx_rate is not None:
            _require_finite_number(self.fx_rate, "cost event fx_rate")
            if self.fx_rate <= 0:
                raise SpecValidationError("cost event fx_rate must be positive")
        if self.fx_available_at is not None:
            object.__setattr__(
                self,
                "fx_available_at",
                require_utc_datetime(self.fx_available_at, "cost event fx_available_at"),
            )
        if component is CostComponent.SLIPPAGE and self.amount < 0:
            raise SpecValidationError("cost event slippage amount must be non-negative")


@dataclass(frozen=True)
class _CostLedgerSnapshot:
    """Result-only immutable view of recorded cost applications."""

    events: tuple[CostEvent, ...]
    commission_total: int | float
    slippage_total: int | float
    funding_total: int | float
    total_cost: int | float
    cash_delta: int | float


class CostLedger:
    """Record each cost application exactly once and expose separated totals."""

    def __init__(self) -> None:
        self._events_by_application_id: dict[str, CostEvent] = {}

    def record(self, event: CostEvent) -> None:
        """Validate and detach one exact event before an O(1) ID-map mutation."""

        if type(event) is not CostEvent:
            raise SpecValidationError("cost ledger record must be an exact CostEvent")
        detached_event = _copy_cost_event(event)
        if detached_event.application_id in self._events_by_application_id:
            raise SpecValidationError(
                f"cost ledger duplicate application_id: {detached_event.application_id!r}"
            )

        self._events_by_application_id[detached_event.application_id] = detached_event

    def snapshot(self) -> _CostLedgerSnapshot:
        """Recompute an immutable ordered snapshot without mutating the ledger."""

        return _build_ledger_snapshot(self._events_by_application_id)


@dataclass(frozen=True)
class FillCost:
    """Resolved fill price, absolute notional, and separated cost amounts."""

    reference_price: int | float
    execution_price: int | float
    execution_notional: int | float
    commission: int | float
    slippage: int | float

    def __post_init__(self) -> None:
        for field_name in (
            "reference_price",
            "execution_price",
            "execution_notional",
            "commission",
            "slippage",
        ):
            _require_finite_number(getattr(self, field_name), f"fill cost {field_name}")
        if self.execution_notional < 0:
            raise SpecValidationError("fill cost execution_notional must not be negative")
        if self.slippage < 0:
            raise SpecValidationError("fill cost slippage must not be negative")
        _ = self.total_cost

    @property
    def total_cost(self) -> int | float:
        """Return commission plus separately recorded slippage."""

        return _evaluate_finite_arithmetic(
            lambda: self.commission + self.slippage,
            "fill cost total_cost",
        )


def calculate_fill_cost(
    cost_model: CostModelSpec,
    *,
    reference_price: int | float,
    quantity: int | float,
    multiplier: int | float,
    side: PositionSide,
    effect: PositionEffect,
    fill_style: FillStyle = FillStyle.MARKET,
) -> FillCost:
    """Calculate a deterministic proportional fill-cost receipt without rounding."""

    _require_cost_model(cost_model)
    reference_price = _require_finite_number(reference_price, "reference_price")
    quantity = _require_positive_number(quantity, "quantity")
    multiplier = _require_positive_number(multiplier, "multiplier")
    _require_position_side(side)
    _require_position_effect(effect)

    # A limit has already been priced by the candle resolver. Applying
    # proportional impact here could fill it through its own price.
    slippage_rate = (
        cost_model.slippage.rate
        if cost_model.slippage.enabled and fill_style is FillStyle.MARKET
        else 0
    )
    price_impact = _evaluate_finite_arithmetic(
        lambda: abs(reference_price) * slippage_rate,
        "fill cost price impact",
    )
    execution_price = _evaluate_finite_arithmetic(
        lambda: (
            reference_price + price_impact
            if _is_buy(side, effect)
            else reference_price - price_impact
        ),
        "fill cost execution_price",
    )
    execution_notional = _evaluate_finite_arithmetic(
        lambda: abs(execution_price) * quantity * multiplier,
        "fill cost execution_notional",
    )
    slippage = _evaluate_finite_arithmetic(
        lambda: abs(execution_price - reference_price) * quantity * multiplier,
        "fill cost slippage",
    )
    commission_rate = fill_style.commission_rate(cost_model)
    commission = _evaluate_finite_arithmetic(
        lambda: execution_notional * commission_rate,
        "fill cost commission",
    )
    return FillCost(
        reference_price=reference_price,
        execution_price=execution_price,
        execution_notional=execution_notional,
        commission=commission,
        slippage=slippage,
    )


def calculate_funding_cost(
    funding_rate: int | float,
    *,
    notional: int | float,
    side: PositionSide,
) -> int | float:
    """Calculate signed funding cost: positive costs debit the account."""

    funding_rate = _require_finite_number(funding_rate, "funding rate")
    notional = _require_positive_number(notional, "funding notional")
    _require_position_side(side)
    return _evaluate_finite_arithmetic(
        lambda: notional * funding_rate * side.value,
        "funding cost",
    )


def _is_buy(side: PositionSide, effect: PositionEffect) -> bool:
    adds_exposure = effect in {PositionEffect.OPEN, PositionEffect.ADD}
    return (side is PositionSide.LONG and adds_exposure) or (
        side is PositionSide.SHORT and not adds_exposure
    )


def _require_cost_model(value: object) -> CostModelSpec:
    if not isinstance(value, CostModelSpec):
        raise SpecValidationError("cost_model must be CostModelSpec")
    return value


def _require_positive_number(value: object, label: str) -> int | float:
    number = _require_finite_number(value, label)
    if number <= 0:
        raise SpecValidationError(f"{label} must be greater than zero")
    return number


def _require_position_side(value: object) -> PositionSide:
    if not isinstance(value, PositionSide):
        raise SpecValidationError("side must be PositionSide")
    return value


def _require_position_effect(value: object) -> PositionEffect:
    if not isinstance(value, PositionEffect):
        raise SpecValidationError("effect must be PositionEffect")
    return value


def _evaluate_finite_arithmetic(operation: Callable[[], int | float], label: str) -> int | float:
    try:
        value = operation()
    except ArithmeticError as exc:
        raise SpecValidationError(f"{label} must be a finite number") from exc
    return _require_finite_number(value, label)


def _copy_cost_event(event: CostEvent) -> CostEvent:
    return CostEvent(
        timestamp=event.timestamp,
        application_id=event.application_id,
        component=event.component,
        amount=event.amount,
        native_amount=event.native_amount,
        native_currency=event.native_currency,
        reporting_currency=event.reporting_currency,
        fx_rate=event.fx_rate,
        fx_available_at=event.fx_available_at,
    )


def _build_ledger_snapshot(
    events_by_application_id: dict[str, CostEvent],
) -> _CostLedgerSnapshot:
    events = tuple(
        _copy_cost_event(events_by_application_id[application_id])
        for application_id in sorted(events_by_application_id)
    )
    commission_total = _sum_component(events, CostComponent.COMMISSION)
    slippage_total = _sum_component(events, CostComponent.SLIPPAGE)
    funding_total = _sum_component(events, CostComponent.FUNDING)
    total_cost = _evaluate_finite_arithmetic(
        lambda: commission_total + slippage_total + funding_total,
        "cost ledger total_cost",
    )
    cash_delta = _evaluate_finite_arithmetic(
        lambda: -(commission_total + funding_total),
        "cost ledger cash_delta",
    )
    return _CostLedgerSnapshot(
        events=events,
        commission_total=commission_total,
        slippage_total=slippage_total,
        funding_total=funding_total,
        total_cost=total_cost,
        cash_delta=cash_delta,
    )


def _sum_component(events: tuple[CostEvent, ...], component: CostComponent) -> int | float:
    return _evaluate_finite_arithmetic(
        lambda: sum(event.amount for event in events if event.component is component),
        f"cost ledger {component.value}_total",
    )


__all__ = [
    "CostComponent",
    "CostEvent",
    "CostLedger",
    "FillCost",
    "calculate_fill_cost",
    "calculate_funding_cost",
]
