"""Pure mark resolution and liquidation risk decisions."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from typing import cast

from ohlryn.backtest._validation import (
    SpecValidationError,
    _require_finite_number,
    _require_nonempty_string,
    _require_sequence,
    require_utc_datetime,
)
from ohlryn.backtest.candles import Candle
from ohlryn.backtest.spec import (
    AccountSpec,
    InstrumentSpec,
    LiquidationPolicySpec,
    MarginPolicy,
    MarginSpec,
    MarkPolicy,
    MarkPolicySpec,
    _validate_risk_policy_compatibility,
)
from ohlryn.models.trade import PositionSide


@dataclass(frozen=True)
class RiskPosition:
    """Minimal open-position state required by the risk kernel."""

    position_id: str
    instrument_id: str
    side: PositionSide
    quantity: int | float
    leverage: int | float
    entry_price: int | float

    def __post_init__(self) -> None:
        _require_nonempty_string(self.position_id, "risk position position_id")
        _require_nonempty_string(self.instrument_id, "risk position instrument_id")
        if not isinstance(self.side, PositionSide):
            raise SpecValidationError("risk position side must be PositionSide")
        _require_positive_number(self.quantity, "risk position quantity")
        _require_positive_number(self.leverage, "risk position leverage")
        _require_finite_number(self.entry_price, "risk position entry_price")


@dataclass(frozen=True)
class InstrumentCandle:
    """One exact candle keyed to an active instrument."""

    instrument_id: str
    candle: Candle

    def __post_init__(self) -> None:
        _require_nonempty_string(self.instrument_id, "instrument candle instrument_id")
        if type(self.candle) is not Candle:
            raise SpecValidationError("instrument candle must contain an exact Candle")
        object.__setattr__(self, "candle", _copy_candle(self.candle))


@dataclass(frozen=True)
class PositionMark:
    """Resolved conservative mark for one position."""

    position_id: str
    instrument_id: str
    price: int | float

    def __post_init__(self) -> None:
        _require_nonempty_string(self.position_id, "position mark position_id")
        _require_nonempty_string(self.instrument_id, "position mark instrument_id")
        _require_finite_number(self.price, "position mark price")


@dataclass(frozen=True)
class LiquidationEvent:
    """Detailed risk decision for one forced position close."""

    timestamp: datetime
    position_id: str
    instrument_id: str
    side: PositionSide
    margin_policy: MarginPolicy
    mark_price: int | float
    liquidation_price: int | float
    quantity: int | float
    multiplier: int | float
    unrealized_pnl: int | float
    maintenance_margin: int | float

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "timestamp",
            require_utc_datetime(self.timestamp, "liquidation event timestamp"),
        )
        _require_nonempty_string(self.position_id, "liquidation event position_id")
        _require_nonempty_string(self.instrument_id, "liquidation event instrument_id")
        if type(self.side) is not PositionSide:
            raise SpecValidationError("liquidation event side must be exact PositionSide")
        try:
            margin_policy = MarginPolicy(self.margin_policy)
        except Exception as exc:
            raise SpecValidationError(
                "liquidation event margin_policy must be cross or isolated"
            ) from exc
        if margin_policy is MarginPolicy.CASH:
            raise SpecValidationError("liquidation event margin_policy must be cross or isolated")
        object.__setattr__(self, "margin_policy", margin_policy)
        for field_name in (
            "mark_price",
            "liquidation_price",
            "unrealized_pnl",
            "maintenance_margin",
        ):
            _require_finite_number(
                getattr(self, field_name),
                f"liquidation event {field_name}",
            )
        _require_positive_number(self.quantity, "liquidation event quantity")
        _require_positive_number(self.multiplier, "liquidation event multiplier")
        if self.maintenance_margin < 0:
            raise SpecValidationError("liquidation event maintenance_margin must not be negative")


@dataclass(frozen=True)
class LiquidationDecision:
    """Immutable risk output; it is not a position or cash execution receipt."""

    marks: tuple[PositionMark, ...]
    events: tuple[LiquidationEvent, ...]
    liquidated_position_ids: tuple[str, ...]
    remaining_position_ids: tuple[str, ...]
    cross_equity: int | float | None
    cross_maintenance_margin: int | float | None
    cross_equity_override: int | float | None
    run_stopped: bool

    def __post_init__(self) -> None:
        marks = _copy_exact_marks(self.marks)
        events = _copy_exact_events(self.events)
        liquidated_ids = _copy_position_ids(
            self.liquidated_position_ids,
            "liquidation decision liquidated_position_ids",
        )
        remaining_ids = _copy_position_ids(
            self.remaining_position_ids,
            "liquidation decision remaining_position_ids",
        )
        _validate_decision_consistency(
            marks=marks,
            events=events,
            liquidated_ids=liquidated_ids,
            remaining_ids=remaining_ids,
            cross_equity=self.cross_equity,
            cross_maintenance_margin=self.cross_maintenance_margin,
            cross_equity_override=self.cross_equity_override,
            run_stopped=self.run_stopped,
        )

        object.__setattr__(self, "marks", marks)
        object.__setattr__(self, "events", events)
        object.__setattr__(self, "liquidated_position_ids", liquidated_ids)
        object.__setattr__(self, "remaining_position_ids", remaining_ids)


def evaluate_liquidation(
    *,
    account: AccountSpec,
    instruments: Sequence[InstrumentSpec],
    positions: Sequence[RiskPosition],
    candles: Sequence[InstrumentCandle],
    mark_policy: MarkPolicySpec,
    liquidation_policy: LiquidationPolicySpec,
    current_cash: int | float,
) -> LiquidationDecision:
    """Resolve worst marks and make one deterministic liquidation decision."""

    if type(account) is not AccountSpec:
        raise SpecValidationError("liquidation account must be an exact AccountSpec")
    if type(mark_policy) is not MarkPolicySpec:
        raise SpecValidationError("liquidation mark_policy must be an exact MarkPolicySpec")
    if type(liquidation_policy) is not LiquidationPolicySpec:
        raise SpecValidationError("liquidation_policy must be an exact LiquidationPolicySpec")
    _validate_risk_policy_compatibility(account, mark_policy, liquidation_policy)
    current_cash = _require_finite_number(current_cash, "liquidation current_cash")
    registry = _build_instrument_registry(instruments)
    position_values = _copy_positions(positions, account, registry)
    _validate_active_settlement_currency(position_values, account, registry)
    candle_registry = _build_candle_registry(candles, position_values)
    marks = _resolve_marks(position_values, registry, candle_registry, mark_policy)

    margin_policy = cast(MarginSpec, account.margin).policy
    if margin_policy is MarginPolicy.CASH:
        return _decision_without_liquidation(position_values, marks)
    if margin_policy is MarginPolicy.CROSS:
        return _evaluate_cross(
            position_values,
            registry,
            candle_registry,
            marks,
            current_cash,
            liquidation_policy.maintenance_margin_rate,
        )
    return _evaluate_isolated(
        position_values,
        registry,
        candle_registry,
        marks,
        liquidation_policy.maintenance_margin_rate,
    )


def _build_instrument_registry(
    instruments: Sequence[InstrumentSpec],
) -> dict[str, InstrumentSpec]:
    values = _require_sequence(instruments, "liquidation instruments")
    registry: dict[str, InstrumentSpec] = {}
    for value in values:
        if type(value) is not InstrumentSpec:
            raise SpecValidationError(
                "liquidation instruments must contain exact InstrumentSpec values"
            )
        instrument = InstrumentSpec(
            id=value.id,
            currency=value.currency,
            settlement_currency=value.settlement_currency,
            instrument_type=value.instrument_type,
            multiplier=value.multiplier,
            tick_size=value.tick_size,
            quantity_step=value.quantity_step,
        )
        if instrument.id in registry:
            raise SpecValidationError(f"duplicate liquidation instrument id: {instrument.id}")
        registry[instrument.id] = instrument
    return registry


def _copy_positions(
    positions: Sequence[RiskPosition],
    account: AccountSpec,
    registry: dict[str, InstrumentSpec],
) -> tuple[RiskPosition, ...]:
    values = _require_sequence(positions, "liquidation positions")
    copied: dict[str, RiskPosition] = {}
    for value in values:
        if type(value) is not RiskPosition:
            raise SpecValidationError(
                "liquidation positions must contain exact RiskPosition values"
            )
        position = RiskPosition(
            position_id=value.position_id,
            instrument_id=value.instrument_id,
            side=value.side,
            quantity=value.quantity,
            leverage=value.leverage,
            entry_price=value.entry_price,
        )
        if position.position_id in copied:
            raise SpecValidationError(f"duplicate liquidation position_id: {position.position_id}")
        if position.instrument_id not in registry:
            raise SpecValidationError(
                f"liquidation position references missing instrument: {position.instrument_id}"
            )
        if position.leverage > cast(MarginSpec, account.margin).leverage:
            raise SpecValidationError(
                f"risk position leverage exceeds account limit: {position.position_id}"
            )
        copied[position.position_id] = position
    return tuple(copied[position_id] for position_id in sorted(copied))


def _validate_active_settlement_currency(
    positions: tuple[RiskPosition, ...],
    account: AccountSpec,
    instruments: dict[str, InstrumentSpec],
) -> None:
    for position in positions:
        instrument = instruments[position.instrument_id]
        if instrument.settlement_currency != account.settlement_currency:
            raise SpecValidationError(
                "active instrument settlement_currency must equal account settlement_currency; "
                "the risk kernel does not receive FX rate values"
            )


def _build_candle_registry(
    candles: Sequence[InstrumentCandle],
    positions: tuple[RiskPosition, ...],
) -> dict[str, Candle]:
    values = _require_sequence(candles, "liquidation candles")
    registry: dict[str, Candle] = {}
    for value in values:
        if type(value) is not InstrumentCandle:
            raise SpecValidationError(
                "liquidation candles must contain exact InstrumentCandle values"
            )
        instrument_candle = InstrumentCandle(value.instrument_id, value.candle)
        if instrument_candle.instrument_id in registry:
            raise SpecValidationError(
                f"duplicate liquidation candle instrument_id: {instrument_candle.instrument_id}"
            )
        registry[instrument_candle.instrument_id] = instrument_candle.candle
    active_ids = {position.instrument_id for position in positions}
    missing = sorted(active_ids - set(registry))
    if missing:
        raise SpecValidationError(f"liquidation candles missing active instrument: {missing[0]}")
    extra = sorted(set(registry) - active_ids)
    if extra:
        raise SpecValidationError(f"liquidation candles contain inactive instrument: {extra[0]}")
    open_times = {candle.open_time for candle in registry.values()}
    if len(open_times) > 1:
        raise SpecValidationError("liquidation candle open_time values must be exactly the same")
    return registry


def _resolve_marks(
    positions: tuple[RiskPosition, ...],
    instruments: dict[str, InstrumentSpec],
    candles: dict[str, Candle],
    mark_policy: MarkPolicySpec,
) -> tuple[PositionMark, ...]:
    if mark_policy.policy is MarkPolicy.POSITION_WORST:
        return tuple(
            PositionMark(
                position_id=position.position_id,
                instrument_id=position.instrument_id,
                price=(
                    candles[position.instrument_id].low
                    if position.side is PositionSide.LONG
                    else candles[position.instrument_id].high
                ),
            )
            for position in positions
        )

    group_close_exposure: dict[str, Fraction] = {}
    group_base_exposure: dict[str, Fraction] = {}
    for position in positions:
        instrument = instruments[position.instrument_id]
        candle = candles[position.instrument_id]
        signed_notional, signed_base = _exact_signed_exposures(candle, position, instrument)
        currency = instrument.currency
        group_close_exposure[currency] = (
            group_close_exposure.get(currency, Fraction(0)) + signed_notional
        )
        group_base_exposure[currency] = group_base_exposure.get(currency, Fraction(0)) + signed_base

    marks = []
    for position in positions:
        instrument = instruments[position.instrument_id]
        candle = candles[position.instrument_id]
        exposure = group_close_exposure[instrument.currency]
        if exposure == 0:
            exposure = group_base_exposure[instrument.currency]
        price = candle.low if exposure > 0 else candle.high if exposure < 0 else candle.close
        marks.append(PositionMark(position.position_id, position.instrument_id, price))
    return tuple(marks)


def _decision_without_liquidation(
    positions: tuple[RiskPosition, ...], marks: tuple[PositionMark, ...]
) -> LiquidationDecision:
    return LiquidationDecision(
        marks=marks,
        events=(),
        liquidated_position_ids=(),
        remaining_position_ids=tuple(position.position_id for position in positions),
        cross_equity=None,
        cross_maintenance_margin=None,
        cross_equity_override=None,
        run_stopped=False,
    )


def _evaluate_cross(
    positions: tuple[RiskPosition, ...],
    instruments: dict[str, InstrumentSpec],
    candles: dict[str, Candle],
    marks: tuple[PositionMark, ...],
    current_cash: int | float,
    maintenance_margin_rate: int | float,
) -> LiquidationDecision:
    if not positions:
        stopped = current_cash < 0
        return LiquidationDecision(
            marks=marks,
            events=(),
            liquidated_position_ids=(),
            remaining_position_ids=(),
            cross_equity=current_cash,
            cross_maintenance_margin=0,
            cross_equity_override=0 if stopped else None,
            run_stopped=stopped,
        )

    marks_by_position = {mark.position_id: mark.price for mark in marks}
    unrealized_by_position: dict[str, int | float] = {}
    maintenance_by_position: dict[str, int | float] = {}
    for position in positions:
        instrument = instruments[position.instrument_id]
        mark = marks_by_position[position.position_id]
        unrealized_by_position[position.position_id] = _unrealized_pnl(position, instrument, mark)
        maintenance_by_position[position.position_id] = _maintenance_margin(
            mark,
            position,
            instrument,
            maintenance_margin_rate,
        )
    equity = _sum_finite(
        (current_cash, *unrealized_by_position.values()),
        "cross liquidation equity",
    )
    maintenance = _sum_finite(
        tuple(maintenance_by_position.values()),
        "cross liquidation maintenance margin",
    )
    if equity > maintenance:
        return LiquidationDecision(
            marks=marks,
            events=(),
            liquidated_position_ids=(),
            remaining_position_ids=tuple(position.position_id for position in positions),
            cross_equity=equity,
            cross_maintenance_margin=maintenance,
            cross_equity_override=None,
            run_stopped=False,
        )

    events = tuple(
        _liquidation_event(
            position=position,
            instrument=instruments[position.instrument_id],
            candle=candles[position.instrument_id],
            margin_policy=MarginPolicy.CROSS,
            mark_price=marks_by_position[position.position_id],
            liquidation_price=marks_by_position[position.position_id],
            unrealized_pnl=unrealized_by_position[position.position_id],
            maintenance_margin=maintenance_by_position[position.position_id],
        )
        for position in positions
    )
    return LiquidationDecision(
        marks=marks,
        events=events,
        liquidated_position_ids=tuple(position.position_id for position in positions),
        remaining_position_ids=(),
        cross_equity=equity,
        cross_maintenance_margin=maintenance,
        cross_equity_override=0,
        run_stopped=True,
    )


def _evaluate_isolated(
    positions: tuple[RiskPosition, ...],
    instruments: dict[str, InstrumentSpec],
    candles: dict[str, Candle],
    marks: tuple[PositionMark, ...],
    maintenance_margin_rate: int | float,
) -> LiquidationDecision:
    marks_by_position = {mark.position_id: mark.price for mark in marks}
    events = []
    liquidated_ids = []
    remaining_ids = []
    for position in positions:
        if position.entry_price <= 0:
            raise SpecValidationError(
                "isolated liquidation requires positive risk position entry_price"
            )
        liquidation_price = _isolated_liquidation_price(
            position,
            maintenance_margin_rate,
        )
        candle = candles[position.instrument_id]
        breached = (
            candle.low <= liquidation_price
            if position.side is PositionSide.LONG
            else candle.high >= liquidation_price
        )
        if not breached:
            remaining_ids.append(position.position_id)
            continue
        instrument = instruments[position.instrument_id]
        maintenance_margin = _maintenance_margin(
            position.entry_price,
            position,
            instrument,
            maintenance_margin_rate,
        )
        events.append(
            _liquidation_event(
                position=position,
                instrument=instrument,
                candle=candle,
                margin_policy=MarginPolicy.ISOLATED,
                mark_price=marks_by_position[position.position_id],
                liquidation_price=liquidation_price,
                unrealized_pnl=_unrealized_pnl(
                    position,
                    instrument,
                    liquidation_price,
                ),
                maintenance_margin=maintenance_margin,
            )
        )
        liquidated_ids.append(position.position_id)
    return LiquidationDecision(
        marks=marks,
        events=tuple(events),
        liquidated_position_ids=tuple(liquidated_ids),
        remaining_position_ids=tuple(remaining_ids),
        cross_equity=None,
        cross_maintenance_margin=None,
        cross_equity_override=None,
        run_stopped=False,
    )


def resolve_isolated_liquidation_price(
    *,
    side: PositionSide,
    entry_price: int | float,
    leverage: int | float,
    maintenance_margin_rate: int | float,
) -> int | float:
    """Return the canonical isolated liquidation price for one position.

    Long: ``entry × (1 − 1/leverage + mmr)``; short mirrors both signs. This
    is the same formula the isolated risk kernel evaluates; it is public so
    adapters can consume the price without assembling full kernel inputs.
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
        lambda: (
            entry_price * (1 + direction / leverage + rate_direction * maintenance_margin_rate)
        ),
        "isolated liquidation price",
    )


def _isolated_liquidation_price(
    position: RiskPosition,
    maintenance_margin_rate: int | float,
) -> int | float:
    return resolve_isolated_liquidation_price(
        side=position.side,
        entry_price=position.entry_price,
        leverage=position.leverage,
        maintenance_margin_rate=maintenance_margin_rate,
    )


def _unrealized_pnl(
    position: RiskPosition,
    instrument: InstrumentSpec,
    mark_price: int | float,
) -> int | float:
    return _evaluate_finite_arithmetic(
        lambda: (
            (mark_price - position.entry_price)
            * position.quantity
            * instrument.multiplier
            * position.side.value
        ),
        "liquidation unrealized PnL",
    )


def _exact_signed_exposures(
    candle: Candle,
    position: RiskPosition,
    instrument: InstrumentSpec,
) -> tuple[Fraction, Fraction]:
    quantity = Fraction(str(position.quantity))
    multiplier = Fraction(str(instrument.multiplier))
    direction = Fraction(position.side.value)
    signed_base = quantity * multiplier * direction
    signed_close_notional = abs(Fraction(str(candle.close))) * signed_base
    return signed_close_notional, signed_base


def calculate_maintenance_margin(
    *,
    mark_price: int | float,
    quantity: int | float,
    multiplier: int | float,
    rate: int | float,
) -> int | float:
    """Return the maintenance margin one marked position requires.

    The margin is ``abs(mark_price * quantity * multiplier) * rate``. Notional
    is absolute so a negative mark cannot produce a negative requirement, and
    the result is never rounded. The caller owns which price counts as the mark
    and how per-position requirements aggregate; a cross account sums them,
    while an isolated account marks each position at its own entry price.

    Inputs are validated here, at the public boundary. The kernel's own callers
    arrive from already-validated `RiskPosition`, `InstrumentSpec`, and
    `LiquidationPolicySpec` values and reach the shared arithmetic directly, so
    a per-candle, per-position evaluation loop does not re-pay this check.
    """

    mark_price = _require_finite_number(mark_price, "maintenance margin mark_price")
    quantity = _require_positive_number(quantity, "maintenance margin quantity")
    multiplier = _require_positive_number(multiplier, "maintenance margin multiplier")
    rate = _require_finite_number(rate, "maintenance margin rate")
    if not 0 <= rate < 1:
        raise SpecValidationError("maintenance margin rate must be within [0, 1)")
    return _maintenance_margin_amount(mark_price, quantity, multiplier, rate)


def _maintenance_margin_amount(
    mark_price: int | float,
    quantity: int | float,
    multiplier: int | float,
    rate: int | float,
) -> int | float:
    """The one definition of the maintenance margin arithmetic."""

    return _evaluate_finite_arithmetic(
        lambda: abs(mark_price * quantity * multiplier) * rate,
        "liquidation maintenance margin",
    )


def _maintenance_margin(
    price: int | float,
    position: RiskPosition,
    instrument: InstrumentSpec,
    rate: int | float,
) -> int | float:
    return _maintenance_margin_amount(price, position.quantity, instrument.multiplier, rate)


def _liquidation_event(
    *,
    position: RiskPosition,
    instrument: InstrumentSpec,
    candle: Candle,
    margin_policy: MarginPolicy,
    mark_price: int | float,
    liquidation_price: int | float,
    unrealized_pnl: int | float,
    maintenance_margin: int | float,
) -> LiquidationEvent:
    return LiquidationEvent(
        timestamp=candle.open_time,
        position_id=position.position_id,
        instrument_id=position.instrument_id,
        side=position.side,
        margin_policy=margin_policy,
        mark_price=mark_price,
        liquidation_price=liquidation_price,
        quantity=position.quantity,
        multiplier=instrument.multiplier,
        unrealized_pnl=unrealized_pnl,
        maintenance_margin=maintenance_margin,
    )


def _copy_candle(candle: Candle) -> Candle:
    return Candle(
        open_time=candle.open_time,
        open=candle.open,
        high=candle.high,
        low=candle.low,
        close=candle.close,
        volume=candle.volume,
    )


def _copy_exact_marks(values: object) -> tuple[PositionMark, ...]:
    sequence = _require_sequence(values, "liquidation decision marks")
    marks = []
    for value in sequence:
        if type(value) is not PositionMark:
            raise SpecValidationError(
                "liquidation decision marks must contain exact PositionMark values"
            )
        position_id = _require_exact_position_id(
            value.position_id, "liquidation decision mark position_id"
        )
        marks.append(PositionMark(position_id, value.instrument_id, value.price))
    return tuple(marks)


def _copy_exact_events(values: object) -> tuple[LiquidationEvent, ...]:
    sequence = _require_sequence(values, "liquidation decision events")
    events = []
    for value in sequence:
        if type(value) is not LiquidationEvent:
            raise SpecValidationError(
                "liquidation decision events must contain exact LiquidationEvent values"
            )
        position_id = _require_exact_position_id(
            value.position_id, "liquidation decision event position_id"
        )
        events.append(
            LiquidationEvent(
                timestamp=value.timestamp,
                position_id=position_id,
                instrument_id=value.instrument_id,
                side=value.side,
                margin_policy=value.margin_policy,
                mark_price=value.mark_price,
                liquidation_price=value.liquidation_price,
                quantity=value.quantity,
                multiplier=value.multiplier,
                unrealized_pnl=value.unrealized_pnl,
                maintenance_margin=value.maintenance_margin,
            )
        )
    return tuple(events)


def _copy_position_ids(values: object, label: str) -> tuple[str, ...]:
    sequence = _require_sequence(values, label)
    ids = tuple(_require_exact_position_id(value, f"{label} item") for value in sequence)
    if len(ids) != len(set(ids)):
        raise SpecValidationError(f"{label} contains a duplicate")
    return ids


def _validate_decision_consistency(
    *,
    marks: tuple[PositionMark, ...],
    events: tuple[LiquidationEvent, ...],
    liquidated_ids: tuple[str, ...],
    remaining_ids: tuple[str, ...],
    cross_equity: int | float | None,
    cross_maintenance_margin: int | float | None,
    cross_equity_override: int | float | None,
    run_stopped: bool,
) -> None:
    if set(liquidated_ids) & set(remaining_ids):
        raise SpecValidationError(
            "liquidation decision liquidated and remaining IDs must be disjoint"
        )
    marks_by_id = {mark.position_id: mark for mark in marks}
    if len(marks_by_id) != len(marks):
        raise SpecValidationError("liquidation decision marks contain a duplicate position_id")
    if set(liquidated_ids) | set(remaining_ids) != set(marks_by_id):
        raise SpecValidationError(
            "liquidation decision position IDs must cover exactly the mark position IDs"
        )
    event_ids = tuple(event.position_id for event in events)
    if len(event_ids) != len(set(event_ids)):
        raise SpecValidationError("liquidation decision events contain a duplicate position_id")
    if event_ids != liquidated_ids:
        raise SpecValidationError("liquidation decision events must equal liquidated position IDs")
    if type(run_stopped) is not bool:
        raise SpecValidationError("liquidation decision run_stopped must be a boolean")

    numeric_fields = {
        "cross_equity": cross_equity,
        "cross_maintenance_margin": cross_maintenance_margin,
        "cross_equity_override": cross_equity_override,
    }
    for field_name, value in numeric_fields.items():
        if value is not None:
            _require_finite_number(value, f"liquidation decision {field_name}")
    if (cross_equity is None) != (cross_maintenance_margin is None):
        raise SpecValidationError(
            "liquidation decision cross summary fields must be present together"
        )
    if cross_equity_override not in (None, 0):
        raise SpecValidationError("liquidation decision cross_equity_override must be zero or None")
    if cross_maintenance_margin is not None and cross_maintenance_margin < 0:
        raise SpecValidationError(
            "liquidation decision cross_maintenance_margin must be non-negative"
        )
    if run_stopped and cross_equity_override != 0:
        raise SpecValidationError(
            "liquidation decision stopped result requires zero equity override"
        )
    if run_stopped and remaining_ids:
        raise SpecValidationError(
            "liquidation decision stopped result must not contain remaining positions"
        )
    if not run_stopped and cross_equity_override is not None:
        raise SpecValidationError("liquidation decision equity override requires a stopped result")

    _validate_decision_events(events, marks_by_id)
    if cross_equity is None:
        _validate_non_cross_decision(events, cross_equity_override, run_stopped)
        return
    _validate_cross_decision(
        marks=marks,
        events=events,
        liquidated_ids=liquidated_ids,
        cross_equity=cross_equity,
        cross_maintenance_margin=cross_maintenance_margin,
        run_stopped=run_stopped,
    )


def _validate_decision_events(
    events: tuple[LiquidationEvent, ...],
    marks_by_id: dict[str, PositionMark],
) -> None:
    timestamps = {event.timestamp for event in events}
    if len(timestamps) > 1:
        raise SpecValidationError("liquidation decision event timestamps must be exactly the same")
    for event in events:
        mark = marks_by_id[event.position_id]
        if event.instrument_id != mark.instrument_id:
            raise SpecValidationError(
                "liquidation decision event instrument_id must equal its mark instrument_id"
            )
        if event.mark_price != mark.price:
            raise SpecValidationError(
                "liquidation decision event mark_price must equal its resolved mark price"
            )


def _validate_non_cross_decision(
    events: tuple[LiquidationEvent, ...],
    cross_equity_override: int | float | None,
    run_stopped: bool,
) -> None:
    if cross_equity_override is not None or run_stopped:
        raise SpecValidationError(
            "liquidation decision non-cross result cannot override equity or stop the run"
        )
    if any(event.margin_policy is not MarginPolicy.ISOLATED for event in events):
        raise SpecValidationError(
            "liquidation decision events without cross summary must be ISOLATED"
        )


def _validate_cross_decision(
    *,
    marks: tuple[PositionMark, ...],
    events: tuple[LiquidationEvent, ...],
    liquidated_ids: tuple[str, ...],
    cross_equity: int | float,
    cross_maintenance_margin: int | float | None,
    run_stopped: bool,
) -> None:
    if cross_maintenance_margin is None:  # guarded by the summary-pair invariant
        raise AssertionError("cross maintenance summary missing")
    if not marks and cross_maintenance_margin != 0:
        raise SpecValidationError(
            "liquidation decision empty cross maintenance margin must be zero"
        )
    if any(event.margin_policy is not MarginPolicy.CROSS for event in events):
        raise SpecValidationError("liquidation decision cross events must use CROSS margin policy")
    if any(event.liquidation_price != event.mark_price for event in events):
        raise SpecValidationError(
            "liquidation decision cross event liquidation_price must equal mark_price"
        )
    if run_stopped:
        event_maintenance = _sum_finite(
            tuple(event.maintenance_margin for event in events),
            "liquidation decision cross event maintenance margin",
        )
        if cross_maintenance_margin != event_maintenance:
            raise SpecValidationError(
                "liquidation decision cross_maintenance_margin must equal ordered "
                "event maintenance sum"
            )
        if cross_equity > cross_maintenance_margin:
            raise SpecValidationError(
                "liquidation decision stopped cross requires equity at or below maintenance"
            )
        if not marks and cross_equity >= 0:
            raise SpecValidationError(
                "liquidation decision stopped empty cross requires negative equity"
            )
        return

    if events or liquidated_ids:
        raise SpecValidationError(
            "liquidation decision continuing cross cannot contain liquidation events"
        )
    empty_zero_exception = not marks and cross_equity == 0 and cross_maintenance_margin == 0
    if cross_equity <= cross_maintenance_margin and not empty_zero_exception:
        raise SpecValidationError(
            "liquidation decision continuing cross requires equity above maintenance"
        )


def _require_exact_position_id(value: object, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise SpecValidationError(f"{label} must be a non-empty exact string")
    return value


def _require_positive_number(value: object, label: str) -> int | float:
    number = _require_finite_number(value, label)
    if number <= 0:
        raise SpecValidationError(f"{label} must be greater than zero")
    return number


def _evaluate_finite_arithmetic(operation: Callable[[], int | float], label: str) -> int | float:
    try:
        value = operation()
    except ArithmeticError as exc:
        raise SpecValidationError(f"{label} must be a finite number") from exc
    return _require_finite_number(value, label)


def _sum_finite(values: tuple[int | float, ...], label: str) -> int | float:
    return _evaluate_finite_arithmetic(lambda: sum(values), label)


__all__ = [
    "resolve_isolated_liquidation_price",
    "InstrumentCandle",
    "LiquidationDecision",
    "LiquidationEvent",
    "PositionMark",
    "RiskPosition",
    "evaluate_liquidation",
]
