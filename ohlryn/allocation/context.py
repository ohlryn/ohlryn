"""Point-in-time context for arbitrary Python allocation strategies."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Protocol, runtime_checkable

import pandas as pd

from ._validation import is_valid_symbol
from .models import AllocationSignal

type WeightValue = Decimal | int | float


class AllocationValidationError(ValueError):
    """Raised when strategy data or target weights violate the public contract."""


@dataclass(frozen=True)
class AllocationContext:
    """Completed-period data visible to one allocation decision."""

    as_of: datetime
    price_data: Mapping[str, pd.DataFrame]
    params: Mapping[str, object]


@runtime_checkable
class IAllocationStrategy(Protocol):
    """Minimal structural contract implemented by ordinary Python strategies.

    Runtime-checkable so the strategy loader can collect one out of a
    workspace the same way it collects a candle strategy. The same class an
    allocation backtest walks is the one a live dry-run plans with — only the
    engine around it changes.
    """

    def compute_weights(self, context: AllocationContext) -> Mapping[str, WeightValue]: ...


def _as_utc(value: datetime | pd.Timestamp) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    if timestamp.tzinfo is None:
        return timestamp.tz_localize("UTC")
    return timestamp.tz_convert("UTC")


def _is_business_month_end(value: pd.Timestamp) -> bool:
    month_end = pd.Timestamp(pd.offsets.BMonthEnd().rollforward(value))
    return bool(value.normalize() == month_end.normalize())


def _expected_completed_month_end(as_of: datetime) -> pd.Timestamp:
    return pd.Timestamp(pd.offsets.BMonthEnd().rollback(_as_utc(as_of).normalize()))


def _as_decimal(value: WeightValue) -> Decimal:
    if isinstance(value, bool):
        raise AllocationValidationError("target weights must be numeric, not bool")
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise AllocationValidationError(f"invalid target weight value: {value!r}") from error


def validate_target_weights(weights: Mapping[str, WeightValue]) -> dict[str, Decimal]:
    """Canonicalize a full-investment target or reject it."""
    canonical: dict[str, Decimal] = {}
    for symbol, raw_weight in weights.items():
        if not is_valid_symbol(symbol):
            raise AllocationValidationError(f"invalid target symbol: {symbol!r}")
        weight = _as_decimal(raw_weight)
        if not weight.is_finite() or weight < 0:
            raise AllocationValidationError(f"invalid target weight for {symbol}: {weight}")
        canonical[symbol] = weight
    total = sum(canonical.values(), start=Decimal("0"))
    if abs(total - Decimal("1")) > Decimal("0.000001"):
        raise AllocationValidationError(f"invalid target weight total: {total}")
    return dict(sorted(canonical.items()))


def compute_allocation_signal(
    *,
    strategy: IAllocationStrategy,
    price_data: Mapping[str, pd.DataFrame],
    as_of: datetime,
    params: Mapping[str, object] | None = None,
) -> AllocationSignal:
    """Compute validated targets from the latest completed business month."""
    cutoff_limit = _as_utc(as_of)
    if not price_data:
        raise AllocationValidationError("allocation signal has no price data")

    visible_dates: list[pd.Timestamp] = []
    normalized_frames: dict[str, pd.DataFrame] = {}
    for symbol, frame in price_data.items():
        if not is_valid_symbol(symbol):
            raise AllocationValidationError(f"invalid price-data symbol: {symbol!r}")
        if "date" not in frame.columns:
            raise AllocationValidationError(f"price data for {symbol} has no date column")
        normalized = frame.copy(deep=True)
        try:
            normalized["date"] = pd.to_datetime(normalized["date"], utc=True)
        except (TypeError, ValueError) as error:
            raise AllocationValidationError(f"price data for {symbol} has invalid dates") from error
        normalized = normalized.loc[normalized["date"] <= cutoff_limit].sort_values("date")
        normalized_frames[symbol] = normalized
        visible_dates.extend(pd.Timestamp(value) for value in normalized["date"])

    if not visible_dates:
        raise AllocationValidationError("allocation signal has no price data at or before as_of")
    data_cutoff = max(visible_dates)
    monthly_last_dates: dict[tuple[int, int], pd.Timestamp] = {}
    for value in visible_dates:
        year_month = (value.year, value.month)
        monthly_last_dates[year_month] = max(monthly_last_dates.get(year_month, value), value)
    completed = [value for value in monthly_last_dates.values() if _is_business_month_end(value)]
    if not completed:
        raise AllocationValidationError("allocation signal has no completed month-end data")

    expected = _expected_completed_month_end(as_of)
    stale_symbols = [
        symbol
        for symbol, frame in sorted(normalized_frames.items())
        if not any(value.normalize() == expected.normalize() for value in frame["date"])
    ]
    if stale_symbols:
        raise AllocationValidationError(
            "stale price data for " + ", ".join(stale_symbols) + f"; expected {expected.date()}"
        )

    signal_date = max(completed)
    if signal_date.normalize() != expected.normalize():
        raise AllocationValidationError(
            "allocation signal has stale completed month-end "
            f"{signal_date.date()}; expected {expected.date()}"
        )

    point_in_time_frames = {
        symbol: frame.loc[frame["date"] <= signal_date].copy(deep=True).reset_index(drop=True)
        for symbol, frame in normalized_frames.items()
    }
    context = AllocationContext(
        as_of=signal_date.to_pydatetime().astimezone(UTC),
        price_data=MappingProxyType(point_in_time_frames),
        params=MappingProxyType(dict(params or {})),
    )
    target_weights = validate_target_weights(strategy.compute_weights(context))
    return AllocationSignal(
        signal_date=context.as_of,
        data_cutoff=data_cutoff.to_pydatetime().astimezone(UTC),
        target_weights=MappingProxyType(target_weights),
    )
