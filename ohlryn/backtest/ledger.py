"""Canonical single-settlement-currency cash account ledger.

The ledger owns cash movement, position lifecycle, realized/unrealized PnL,
and deterministic fill/trade/equity raw events for the public cash-margin
vertical slice. Unsupported margin policies, funding application, shorting,
and mixed settlement currencies fail fast before any state mutation.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from ohlryn.backtest._validation import (
    SpecValidationError,
    _require_finite_number,
    _require_nonempty_string,
    _require_sequence,
    require_utc_datetime,
)
from ohlryn.backtest.accounting import (
    CostComponent,
    CostEvent,
    CostLedger,
    _CostLedgerSnapshot,
    calculate_fill_cost,
)
from ohlryn.backtest.spec import (
    AccountSpec,
    CostModelSpec,
    InstrumentSpec,
    MarginPolicy,
)
from ohlryn.models.trade import PositionEffect, PositionSide


@dataclass(frozen=True)
class FillEvent:
    """One immutable market fill with its exact cash effect."""

    timestamp: datetime
    signal_time: datetime
    position_id: str
    instrument_id: str
    side: PositionSide
    effect: PositionEffect
    quantity: int | float
    reference_price: int | float
    execution_price: int | float
    execution_notional: int | float
    commission: int | float
    slippage: int | float
    cash_delta: int | float

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "timestamp", require_utc_datetime(self.timestamp, "fill event timestamp")
        )
        object.__setattr__(
            self, "signal_time", require_utc_datetime(self.signal_time, "fill event signal_time")
        )
        _require_nonempty_string(self.position_id, "fill event position_id")
        _require_nonempty_string(self.instrument_id, "fill event instrument_id")
        if type(self.side) is not PositionSide:
            raise SpecValidationError("fill event side must be exact PositionSide")
        if type(self.effect) is not PositionEffect:
            raise SpecValidationError("fill event effect must be exact PositionEffect")
        for field_name in (
            "quantity",
            "reference_price",
            "execution_price",
            "execution_notional",
            "commission",
            "slippage",
            "cash_delta",
        ):
            _require_finite_number(getattr(self, field_name), f"fill event {field_name}")
        if self.signal_time > self.timestamp:
            raise SpecValidationError("fill event must not precede its signal_time")


@dataclass(frozen=True)
class PositionState:
    """Immutable view of one open ledger position."""

    position_id: str
    instrument_id: str
    side: PositionSide
    quantity: int | float
    entry_signal_time: datetime
    entry_time: datetime
    entry_reference_price: int | float
    entry_execution_price: int | float
    entry_commission: int | float
    entry_slippage: int | float


@dataclass(frozen=True)
class TradeEvent:
    """One immutable completed round trip with realized PnL."""

    position_id: str
    instrument_id: str
    side: PositionSide
    quantity: int | float
    entry_signal_time: datetime
    entry_time: datetime
    entry_reference_price: int | float
    entry_execution_price: int | float
    entry_commission: int | float
    entry_slippage: int | float
    exit_signal_time: datetime
    exit_time: datetime
    exit_reference_price: int | float
    exit_execution_price: int | float
    exit_commission: int | float
    exit_slippage: int | float
    gross_pnl: int | float
    net_pnl: int | float


@dataclass(frozen=True)
class EquityEvent:
    """One deterministic mark-to-market equity observation."""

    timestamp: datetime
    equity: int | float
    cash: int | float
    position_value: int | float
    unrealized_pnl: int | float


@dataclass(frozen=True)
class LedgerSnapshot:
    """Detached immutable view of complete ledger state."""

    cash: int | float
    open_positions: tuple[PositionState, ...]
    fills: tuple[FillEvent, ...]
    trades: tuple[TradeEvent, ...]
    equity: tuple[EquityEvent, ...]
    costs: _CostLedgerSnapshot


class AccountLedger:
    """Deterministic cash-margin account ledger over resolved public specs."""

    def __init__(
        self,
        account: AccountSpec,
        instruments: Sequence[InstrumentSpec],
        cost_model: CostModelSpec,
    ) -> None:
        if type(account) is not AccountSpec:
            raise SpecValidationError("account ledger account must be an exact AccountSpec")
        if type(cost_model) is not CostModelSpec:
            raise SpecValidationError("account ledger cost_model must be an exact CostModelSpec")
        if account.margin.policy is not MarginPolicy.CASH:
            raise SpecValidationError(
                "account ledger supports only cash margin; "
                f"{account.margin.policy.value} margin must fail fast"
            )
        if account.margin.leverage != 1:
            raise SpecValidationError("cash account ledger requires leverage exactly 1")
        if account.fx_conversion is not None:
            raise SpecValidationError(
                "external FX conversion application is unsupported by the account ledger"
            )
        if cost_model.funding.enabled:
            raise SpecValidationError(
                "funding application is unsupported by the cash account ledger"
            )
        registry: dict[str, InstrumentSpec] = {}
        for value in _require_sequence(instruments, "account ledger instruments"):
            if type(value) is not InstrumentSpec:
                raise SpecValidationError(
                    "account ledger instruments must contain exact InstrumentSpec values"
                )
            if value.id in registry:
                raise SpecValidationError(f"duplicate account ledger instrument id: {value.id}")
            if value.settlement_currency != account.settlement_currency:
                raise SpecValidationError(
                    "account ledger requires a single settlement currency; instrument "
                    f"{value.id} settles in {value.settlement_currency}, account in "
                    f"{account.settlement_currency}"
                )
            registry[value.id] = value
        if not registry:
            raise SpecValidationError("account ledger requires at least one instrument")

        self._account = account
        self._instruments = registry
        self._cost_model = cost_model
        self._cash: int | float = account.initial_cash
        self._open: dict[str, PositionState] = {}
        self._fills: list[FillEvent] = []
        self._trades: list[TradeEvent] = []
        self._equity: list[EquityEvent] = []
        self._cost_ledger = CostLedger()

    @property
    def cash(self) -> int | float:
        return self._cash

    def open_position(
        self,
        *,
        position_id: str,
        instrument_id: str,
        side: PositionSide,
        quantity: int | float,
        reference_price: int | float,
        timestamp: datetime,
        signal_time: datetime,
    ) -> FillEvent:
        """Fill one market entry, debit cash, and record its cost events."""

        _require_nonempty_string(position_id, "ledger position_id")
        if position_id in self._open:
            raise SpecValidationError(f"duplicate open ledger position_id: {position_id}")
        instrument = self._require_instrument(instrument_id)
        if type(side) is not PositionSide:
            raise SpecValidationError("ledger side must be exact PositionSide")
        if side is PositionSide.SHORT:
            raise SpecValidationError("cash margin without naked_short_enabled rejects short entry")
        fill_cost = calculate_fill_cost(
            self._cost_model,
            reference_price=reference_price,
            quantity=quantity,
            multiplier=instrument.multiplier,
            side=side,
            effect=PositionEffect.OPEN,
        )
        debit = fill_cost.execution_notional + fill_cost.commission
        if debit > self._cash:
            raise SpecValidationError(
                "insufficient cash: execution notional plus commission exceeds available cash"
            )
        fill = FillEvent(
            timestamp=timestamp,
            signal_time=signal_time,
            position_id=position_id,
            instrument_id=instrument.id,
            side=side,
            effect=PositionEffect.OPEN,
            quantity=quantity,
            reference_price=fill_cost.reference_price,
            execution_price=fill_cost.execution_price,
            execution_notional=fill_cost.execution_notional,
            commission=fill_cost.commission,
            slippage=fill_cost.slippage,
            cash_delta=-debit,
        )
        self._record_fill_costs(fill, stage="entry")
        self._cash = self._cash + fill.cash_delta
        self._open[position_id] = PositionState(
            position_id=position_id,
            instrument_id=instrument.id,
            side=side,
            quantity=quantity,
            entry_signal_time=fill.signal_time,
            entry_time=fill.timestamp,
            entry_reference_price=fill.reference_price,
            entry_execution_price=fill.execution_price,
            entry_commission=fill.commission,
            entry_slippage=fill.slippage,
        )
        self._fills.append(fill)
        return fill

    def close_position(
        self,
        *,
        position_id: str,
        reference_price: int | float,
        timestamp: datetime,
        signal_time: datetime,
    ) -> tuple[FillEvent, TradeEvent]:
        """Fill one market exit, credit cash, and realize the round-trip PnL."""

        _require_nonempty_string(position_id, "ledger position_id")
        position = self._open.get(position_id)
        if position is None:
            raise SpecValidationError(f"unknown open ledger position_id: {position_id}")
        instrument = self._instruments[position.instrument_id]
        fill_cost = calculate_fill_cost(
            self._cost_model,
            reference_price=reference_price,
            quantity=position.quantity,
            multiplier=instrument.multiplier,
            side=position.side,
            effect=PositionEffect.CLOSE,
        )
        fill = FillEvent(
            timestamp=timestamp,
            signal_time=signal_time,
            position_id=position_id,
            instrument_id=instrument.id,
            side=position.side,
            effect=PositionEffect.CLOSE,
            quantity=position.quantity,
            reference_price=fill_cost.reference_price,
            execution_price=fill_cost.execution_price,
            execution_notional=fill_cost.execution_notional,
            commission=fill_cost.commission,
            slippage=fill_cost.slippage,
            cash_delta=fill_cost.execution_notional - fill_cost.commission,
        )
        gross_pnl = (
            (fill.execution_price - position.entry_execution_price)
            * position.quantity
            * instrument.multiplier
            * position.side.value
        )
        _require_finite_number(gross_pnl, "ledger trade gross_pnl")
        net_pnl = gross_pnl - position.entry_commission - fill.commission
        _require_finite_number(net_pnl, "ledger trade net_pnl")
        trade = TradeEvent(
            position_id=position_id,
            instrument_id=instrument.id,
            side=position.side,
            quantity=position.quantity,
            entry_signal_time=position.entry_signal_time,
            entry_time=position.entry_time,
            entry_reference_price=position.entry_reference_price,
            entry_execution_price=position.entry_execution_price,
            entry_commission=position.entry_commission,
            entry_slippage=position.entry_slippage,
            exit_signal_time=fill.signal_time,
            exit_time=fill.timestamp,
            exit_reference_price=fill.reference_price,
            exit_execution_price=fill.execution_price,
            exit_commission=fill.commission,
            exit_slippage=fill.slippage,
            gross_pnl=gross_pnl,
            net_pnl=net_pnl,
        )
        self._record_fill_costs(fill, stage="exit")
        self._cash = self._cash + fill.cash_delta
        del self._open[position_id]
        self._fills.append(fill)
        self._trades.append(trade)
        return fill, trade

    def record_equity(
        self,
        *,
        timestamp: datetime,
        marks: Mapping[str, int | float],
    ) -> EquityEvent:
        """Record one deterministic mark-to-market equity observation."""

        timestamp = require_utc_datetime(timestamp, "ledger equity timestamp")
        if self._equity and timestamp <= self._equity[-1].timestamp:
            raise SpecValidationError("ledger equity timestamps must strictly increase")
        if not isinstance(marks, Mapping):
            raise SpecValidationError("ledger equity marks must be a mapping")
        open_instrument_ids = {position.instrument_id for position in self._open.values()}
        if set(marks) != open_instrument_ids:
            raise SpecValidationError(
                "ledger equity marks must cover exactly the open position instruments"
            )
        position_value: int | float = 0
        unrealized_pnl: int | float = 0
        for position in self._open.values():
            instrument = self._instruments[position.instrument_id]
            mark = _require_finite_number(
                marks[position.instrument_id],
                f"ledger equity mark for {position.instrument_id}",
            )
            position_value = position_value + (position.quantity * mark * instrument.multiplier)
            unrealized_pnl = unrealized_pnl + (
                (mark - position.entry_execution_price)
                * position.quantity
                * instrument.multiplier
                * position.side.value
            )
        equity = self._cash + position_value
        _require_finite_number(equity, "ledger equity")
        _require_finite_number(unrealized_pnl, "ledger unrealized_pnl")
        event = EquityEvent(
            timestamp=timestamp,
            equity=equity,
            cash=self._cash,
            position_value=position_value,
            unrealized_pnl=unrealized_pnl,
        )
        self._equity.append(event)
        return event

    def snapshot(self) -> LedgerSnapshot:
        """Return a detached immutable snapshot of the complete ledger state."""

        return LedgerSnapshot(
            cash=self._cash,
            open_positions=tuple(self._open[position_id] for position_id in sorted(self._open)),
            fills=tuple(self._fills),
            trades=tuple(self._trades),
            equity=tuple(self._equity),
            costs=self._cost_ledger.snapshot(),
        )

    def _require_instrument(self, instrument_id: str) -> InstrumentSpec:
        _require_nonempty_string(instrument_id, "ledger instrument_id")
        instrument = self._instruments.get(instrument_id)
        if instrument is None:
            raise SpecValidationError(f"unknown account ledger instrument id: {instrument_id}")
        return instrument

    def _record_fill_costs(self, fill: FillEvent, *, stage: str) -> None:
        for component, amount in (
            (CostComponent.COMMISSION, fill.commission),
            (CostComponent.SLIPPAGE, fill.slippage),
        ):
            self._cost_ledger.record(
                CostEvent(
                    timestamp=fill.timestamp,
                    application_id=f"{fill.position_id}:{stage}:{component.value}",
                    component=component,
                    amount=amount,
                )
            )


__all__ = [
    "AccountLedger",
    "EquityEvent",
    "FillEvent",
    "LedgerSnapshot",
    "PositionState",
    "TradeEvent",
]
