"""Canonical drawdown-driven risk-state service."""

from __future__ import annotations

import bisect
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from ohlryn.backtest._validation import (
    SpecValidationError,
    _require_finite_number,
    _require_nonempty_string,
)
from ohlryn.models.trade import Trade


class DrawdownBasis(StrEnum):
    """Supported current-value and peak-source combinations."""

    MTM = "mtm"
    MTM_LOW = "mtm_low"
    REALIZED = "realized"
    HYBRID = "hybrid"


class CircuitBreakerAction(StrEnum):
    """Position action taken when the circuit breaker first blocks entries."""

    HOLD = "hold"
    CLOSE = "close"


class RiskState(StrEnum):
    """Entry-permission state derived from a reference performance series."""

    NORMAL = "normal"
    DEFENSIVE = "defensive"
    BLOCKED = "blocked"


def _as_utc(value: object, label: str) -> datetime:
    if not isinstance(value, datetime):
        raise SpecValidationError(f"{label} must be a datetime")
    try:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    except Exception as exc:
        raise SpecValidationError(f"{label} must identify a valid instant") from exc


def _require_positive_fraction(value: object, label: str) -> int | float:
    number = _require_finite_number(value, label)
    if number <= 0:
        raise SpecValidationError(f"{label} must be greater than zero")
    return number


def _require_unit_interval(value: object, label: str) -> int | float:
    number = _require_finite_number(value, label)
    if number < 0 or number > 1:
        raise SpecValidationError(f"{label} must be between zero and one")
    return number


@dataclass(frozen=True, slots=True)
class DisabledCircuitBreakerSpec:
    """An explicitly disabled circuit-breaker subsystem."""

    enable: Literal[False] = field(default=False, init=False)


@dataclass(frozen=True, slots=True)
class EnabledCircuitBreakerSpec:
    """Every policy choice required to enable circuit breaking."""

    trigger_pct: int | float
    resume_pct: int | float
    resume_win_rate: int | float
    resume_min_trades: int
    on_trigger: CircuitBreakerAction
    enable: Literal[True] = field(default=True, init=False)

    def __post_init__(self) -> None:
        _require_positive_fraction(self.trigger_pct, "circuit breaker trigger_pct")
        _require_unit_interval(self.resume_pct, "circuit breaker resume_pct")
        _require_unit_interval(self.resume_win_rate, "circuit breaker resume_win_rate")
        if type(self.resume_min_trades) is not int or self.resume_min_trades < 1:
            raise SpecValidationError(
                "circuit breaker resume_min_trades must be a positive integer"
            )
        try:
            action = CircuitBreakerAction(self.on_trigger)
        except (TypeError, ValueError) as exc:
            raise SpecValidationError("circuit breaker on_trigger must be hold or close") from exc
        object.__setattr__(self, "on_trigger", action)


type CircuitBreakerSpec = DisabledCircuitBreakerSpec | EnabledCircuitBreakerSpec


@dataclass(frozen=True, slots=True)
class DisabledDefensiveSpec:
    """An explicitly disabled defensive-sizing subsystem."""

    enable: Literal[False] = field(default=False, init=False)


@dataclass(frozen=True, slots=True)
class EnabledDefensiveSpec:
    """Every policy choice required to enable defensive sizing."""

    trigger_pct: int | float
    scale: int | float
    enable: Literal[True] = field(default=True, init=False)

    def __post_init__(self) -> None:
        _require_positive_fraction(self.trigger_pct, "defensive trigger_pct")
        _require_unit_interval(self.scale, "defensive scale")


type DefensiveSpec = DisabledDefensiveSpec | EnabledDefensiveSpec


@dataclass(frozen=True, slots=True)
class RiskManagerSpec:
    """Explicit policy declaration for one canonical risk-state service."""

    circuit_breaker: CircuitBreakerSpec
    defensive: DefensiveSpec
    drawdown_basis: DrawdownBasis

    def __post_init__(self) -> None:
        if not isinstance(
            self.circuit_breaker,
            (DisabledCircuitBreakerSpec, EnabledCircuitBreakerSpec),
        ):
            raise SpecValidationError("risk manager circuit_breaker must be a circuit-breaker spec")
        if not isinstance(self.defensive, (DisabledDefensiveSpec, EnabledDefensiveSpec)):
            raise SpecValidationError("risk manager defensive must be a defensive spec")
        try:
            basis = DrawdownBasis(self.drawdown_basis)
        except (TypeError, ValueError) as exc:
            raise SpecValidationError(
                "risk manager drawdown_basis must be mtm, mtm_low, realized, or hybrid"
            ) from exc
        object.__setattr__(self, "drawdown_basis", basis)

    @property
    def is_enabled(self) -> bool:
        """Whether either independently declared subsystem is enabled."""

        return self.circuit_breaker.enable or self.defensive.enable


@dataclass(frozen=True, slots=True)
class RiskReferencePoint:
    """One explicit observation used to calculate reference drawdown."""

    timestamp: datetime
    equity: int | float
    capital: int | float
    min_equity: int | float

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "timestamp",
            _as_utc(self.timestamp, "risk reference point timestamp"),
        )
        _require_finite_number(self.equity, "risk reference point equity")
        _require_finite_number(self.capital, "risk reference point capital")
        _require_finite_number(self.min_equity, "risk reference point min_equity")


@dataclass(frozen=True, slots=True)
class RiskStatePoint:
    """One calculated state transition on a reference timeline."""

    timestamp: datetime
    current_value: int | float
    peak_value: int | float
    drawdown_pct: float
    state: RiskState
    scale: int | float
    trigger_close: bool


@dataclass(frozen=True, slots=True)
class _ClosedTradeResult:
    exit_time: datetime
    pnl: int | float


_BASIS_FIELDS: dict[DrawdownBasis, tuple[str, str]] = {
    DrawdownBasis.MTM: ("equity", "equity"),
    DrawdownBasis.MTM_LOW: ("min_equity", "equity"),
    DrawdownBasis.REALIZED: ("capital", "capital"),
    DrawdownBasis.HYBRID: ("equity", "capital"),
}


class CircuitBreakerRiskManager:
    """Canonical risk service backed by an explicitly declared policy."""

    def __init__(self, spec: RiskManagerSpec, *, initial_capital: int | float):
        if type(spec) is not RiskManagerSpec:
            raise SpecValidationError("risk manager spec must be an exact RiskManagerSpec")
        capital = _require_finite_number(initial_capital, "risk manager initial_capital")
        if capital <= 0:
            raise SpecValidationError("risk manager initial_capital must be greater than zero")
        self.spec = spec
        self.initial_capital = capital
        self._timelines: dict[str, tuple[RiskStatePoint, ...]] = {}
        self._timestamps: dict[str, tuple[datetime, ...]] = {}

    def set_reference(
        self,
        strategy_id: str,
        *,
        trades: Sequence[Trade],
        points: Sequence[RiskReferencePoint],
    ) -> None:
        """Calculate and retain one strategy's immutable reference timeline."""

        _require_nonempty_string(strategy_id, "risk reference strategy_id")
        reference_points = tuple(points)
        if any(type(point) is not RiskReferencePoint for point in reference_points):
            raise SpecValidationError("risk reference points must be RiskReferencePoint values")
        timestamps = tuple(point.timestamp for point in reference_points)
        if any(right <= left for left, right in zip(timestamps, timestamps[1:], strict=False)):
            raise SpecValidationError("risk reference point timestamps must be strictly increasing")

        closed_trades: list[_ClosedTradeResult] = []
        for trade in trades:
            if not isinstance(trade, Trade):
                raise SpecValidationError("risk reference trades must be Trade values")
            if trade.exit_date is None:
                continue
            _require_finite_number(trade.pnl, "risk reference trade pnl")
            closed_trades.append(
                _ClosedTradeResult(
                    exit_time=_as_utc(trade.exit_date, "risk reference trade exit_date"),
                    pnl=trade.pnl,
                )
            )
        closed_trades.sort(key=lambda trade: trade.exit_time)

        timeline = self._build_timeline(reference_points, closed_trades)
        self._timelines[strategy_id] = timeline
        self._timestamps[strategy_id] = tuple(point.timestamp for point in timeline)

    def _build_timeline(
        self,
        points: tuple[RiskReferencePoint, ...],
        trades: list[_ClosedTradeResult],
    ) -> tuple[RiskStatePoint, ...]:
        current_field, peak_field = _BASIS_FIELDS[self.spec.drawdown_basis]
        circuit_breaker = self.spec.circuit_breaker
        defensive = self.spec.defensive
        peak = self.initial_capital
        triggered = False
        timeline: list[RiskStatePoint] = []
        trade_exit_times = [trade.exit_time for trade in trades]
        trade_index = 0
        trades_since_trigger = 0
        wins_since_trigger = 0

        for point in points:
            current = getattr(point, current_field)
            peak_source = getattr(point, peak_field)
            if peak_source > peak:
                peak = peak_source
                triggered = False
                trades_since_trigger = 0
                wins_since_trigger = 0

            drawdown_pct = min(0.0, (current - peak) / peak) if peak > 0 else 0.0

            if triggered and isinstance(circuit_breaker, EnabledCircuitBreakerSpec):
                while (
                    trade_index < len(trades) and trades[trade_index].exit_time <= point.timestamp
                ):
                    trades_since_trigger += 1
                    if trades[trade_index].pnl > 0:
                        wins_since_trigger += 1
                    trade_index += 1
                if (
                    drawdown_pct >= -circuit_breaker.resume_pct
                    and trades_since_trigger >= circuit_breaker.resume_min_trades
                    and wins_since_trigger / trades_since_trigger >= circuit_breaker.resume_win_rate
                ):
                    triggered = False
                    trades_since_trigger = 0
                    wins_since_trigger = 0

            just_triggered = False
            if (
                not triggered
                and isinstance(circuit_breaker, EnabledCircuitBreakerSpec)
                and drawdown_pct < -circuit_breaker.trigger_pct
            ):
                triggered = True
                just_triggered = True
                trade_index = bisect.bisect_right(trade_exit_times, point.timestamp)
                trades_since_trigger = 0
                wins_since_trigger = 0

            if triggered and isinstance(circuit_breaker, EnabledCircuitBreakerSpec):
                state = RiskState.BLOCKED
                scale: int | float = 0.0
            elif (
                isinstance(defensive, EnabledDefensiveSpec)
                and drawdown_pct < -defensive.trigger_pct
            ):
                state = RiskState.DEFENSIVE
                scale = defensive.scale
            else:
                state = RiskState.NORMAL
                scale = 1.0

            timeline.append(
                RiskStatePoint(
                    timestamp=point.timestamp,
                    current_value=current,
                    peak_value=peak,
                    drawdown_pct=drawdown_pct,
                    state=state,
                    scale=scale,
                    trigger_close=(
                        just_triggered
                        and isinstance(circuit_breaker, EnabledCircuitBreakerSpec)
                        and circuit_breaker.on_trigger is CircuitBreakerAction.CLOSE
                    ),
                )
            )

        return tuple(timeline)

    def state_at(
        self,
        strategy_id: str | None,
        current_time: datetime,
    ) -> RiskStatePoint | None:
        """Return the last point strictly before ``current_time``."""

        if strategy_id is None:
            return None
        timestamps = self._timestamps.get(strategy_id)
        if not timestamps:
            return None
        query_time = _as_utc(current_time, "risk state query time")
        index = bisect.bisect_left(timestamps, query_time) - 1
        if index < 0:
            return None
        return self._timelines[strategy_id][index]

    def latest_state(self, strategy_id: str) -> RiskStatePoint | None:
        """Return the latest calculated point without display-specific shaping."""

        timeline = self._timelines.get(strategy_id)
        return timeline[-1] if timeline else None

    def is_defensive(self, strategy_id: str | None, current_time: datetime) -> bool:
        """Answer the strategy-visible defensive-state question."""

        point = self.state_at(strategy_id, current_time)
        return point is not None and point.state is RiskState.DEFENSIVE

    def should_close_positions(self, strategy_id: str, current_time: datetime) -> bool:
        """Return the discrete close action at the exact trigger timestamp."""

        timestamps = self._timestamps.get(strategy_id)
        if not timestamps:
            return False
        query_time = _as_utc(current_time, "risk close query time")
        index = bisect.bisect_left(timestamps, query_time)
        if index < len(timestamps) and timestamps[index] == query_time:
            return self._timelines[strategy_id][index].trigger_close
        return False

    def get_entry_scale(self, strategy_id: str, current_time: datetime) -> float:
        """Answer the engine-visible entry-size question."""

        if not self.spec.is_enabled:
            return 1.0
        point = self.state_at(strategy_id, current_time)
        return float(point.scale) if point is not None else 1.0
