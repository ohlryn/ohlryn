"""Canonical single-settlement-currency account ledger.

The ledger owns cash movement, position lifecycle, realized/unrealized PnL,
and deterministic fill/trade/equity raw events for the public cash and
isolated margin policies. Cash margin uses debit-notional accounting (entry
debits execution notional plus commission); isolated margin uses margin-style
accounting (entry reserves notional/leverage as position margin and debits
only commission; close credits realized PnL minus commission; observed funding
settlements accrue per application against cash without touching trade PnL).
Cross margin shares the isolated
margin-style accounting and adds the conservative account stop that wipes cash
to zero after a shared-collateral breach. Add fills grow one open position
at its quantity-weighted average entry under the same per-policy cash
convention. Funding under cash margin, shorting, and mixed settlement
currencies fail fast before any state mutation.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import cast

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
    FillCost,
    FillStyle,
    _CostLedgerSnapshot,
    calculate_fill_cost,
    calculate_funding_cost,
)
from ohlryn.backtest.fx import FxQuote, FxRateBook
from ohlryn.backtest.spec import (
    AccountSpec,
    CostModelSpec,
    FxConversionSpec,
    InstrumentSpec,
    InstrumentType,
    MarginPolicy,
    MarginSpec,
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
    native_execution_notional: int | float | None = None
    native_commission: int | float | None = None
    native_slippage: int | float | None = None
    fx_rate: int | float = 1
    fx_available_at: datetime | None = None
    fx_observed_at: datetime | None = None
    realized_pnl: int | float = 0
    native_realized_pnl: int | float = 0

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


class ExitReason(StrEnum):
    """Why one ledger position was closed."""

    SIGNAL = "signal"
    STOP_LOSS = "stop_loss"
    TAKE_PROFIT = "take_profit"
    LIQUIDATION = "liquidation"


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
    stop_loss: int | float | None = None
    take_profit: int | float | None = None
    leverage: int | float = 1
    margin: int | float = 0
    account_basis: int | float = 0
    adjustment_count: int = 0
    realized_pnl: int | float = 0
    reduce_commission: int | float = 0
    reduce_slippage: int | float = 0
    reduced_quantity: int | float = 0
    reduce_count: int = 0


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
    exit_reason: ExitReason = ExitReason.SIGNAL
    adjustment_count: int = 0
    reduce_count: int = 0
    reduced_quantity: int | float = 0
    reduce_commission: int | float = 0


@dataclass(frozen=True)
class EquityEvent:
    """One deterministic mark-to-market equity observation.

    ``min_equity``/``max_equity`` bound the intrabar equity when worst/best
    marks are supplied to ``record_equity``; without them both default to
    the close-marked ``equity``.

    ``realized_equity`` is the same account with every open mark removed: the
    capital the run has actually banked. It is not ``equity - unrealized_pnl``
    computed by a caller — under cross margin that subtraction reintroduces the
    mark it is trying to remove and leaves a flat realized path wobbling in the
    last bits, which a drawdown reading over that path would report as a real
    loss. The ledger settles it against the margin policy it already used to
    value the account.
    """

    timestamp: datetime
    equity: int | float
    cash: int | float
    position_value: int | float
    unrealized_pnl: int | float
    min_equity: int | float
    max_equity: int | float
    realized_equity: int | float


@dataclass(frozen=True)
class LedgerSnapshot:
    """Detached immutable view of complete ledger state."""

    cash: int | float
    open_positions: tuple[PositionState, ...]
    fills: tuple[FillEvent, ...]
    trades: tuple[TradeEvent, ...]
    equity: tuple[EquityEvent, ...]
    costs: _CostLedgerSnapshot


def _weighted_average(
    prior_value: int | float,
    prior_quantity: int | float,
    added_value: int | float,
    added_quantity: int | float,
    label: str,
) -> int | float:
    """Return the quantity-weighted average of a prior value and an added fill."""

    return _require_finite_number(
        ((prior_value * prior_quantity) + (added_value * added_quantity))
        / (prior_quantity + added_quantity),
        label,
    )


class AccountLedger:
    """Deterministic cash-margin account ledger over resolved public specs."""

    def __init__(
        self,
        account: AccountSpec,
        instruments: Sequence[InstrumentSpec],
        cost_model: CostModelSpec,
        fx_book: FxRateBook | None = None,
    ) -> None:
        if type(account) is not AccountSpec:
            raise SpecValidationError("account ledger account must be an exact AccountSpec")
        if type(cost_model) is not CostModelSpec:
            raise SpecValidationError("account ledger cost_model must be an exact CostModelSpec")
        margin = cast(MarginSpec, account.margin)
        fx_conversion = cast(FxConversionSpec | None, account.fx_conversion)
        if margin.policy is MarginPolicy.CASH and margin.max_leverage != 1:
            raise SpecValidationError("cash account ledger requires max_leverage exactly 1")
        if (
            fx_conversion is not None
            and fx_conversion.model == "external_series"
            and fx_book is None
        ):
            raise SpecValidationError(
                "external FX conversion requires a loaded point-in-time rate book"
            )
        if cost_model.funding.enabled and margin.policy is MarginPolicy.CASH:
            raise SpecValidationError(
                "funding application is unsupported by the cash account ledger; "
                "enabled funding requires isolated margin"
            )
        self._account = account
        self._fx_book = fx_book or (
            FxRateBook(fx_conversion) if fx_conversion is not None else None
        )
        self._declared_fx_routes = {
            (rate.from_currency, rate.to_currency)
            for rate in (fx_conversion.rates if fx_conversion else ())
        }
        self._margin = margin
        self._instruments: dict[str, InstrumentSpec] = {}
        for value in _require_sequence(instruments, "account ledger instruments"):
            self.register_instrument(value)
        self._cost_model = cost_model
        self._position_cost_models: dict[str, CostModelSpec] = {}
        self._cash: int | float = account.initial_cash
        self._open: dict[str, PositionState] = {}
        self._fills: list[FillEvent] = []
        self._trades: list[TradeEvent] = []
        self._equity: list[EquityEvent] = []
        self._cost_ledger = CostLedger()

    @property
    def cash(self) -> int | float:
        return self._cash

    def _open_positions(self) -> tuple[PositionState, ...]:
        """Read current immutable positions without copying historical events."""

        return tuple(self._open[position_id] for position_id in sorted(self._open))

    def _last_equity_timestamp(self) -> datetime | None:
        """Read the last equity instant without copying the equity curve."""

        return self._equity[-1].timestamp if self._equity else None

    def register_instrument(self, instrument: object) -> None:
        """Register one tradable instrument, lazily or at construction.

        The ledger may start with an empty registry — an adapter discovering
        instruments over time registers each before its first fill, and an
        unregistered instrument still fails fast at the fill itself.
        """

        if type(instrument) is not InstrumentSpec:
            raise SpecValidationError(
                "account ledger instruments must contain exact InstrumentSpec values"
            )
        if instrument.id in self._instruments:
            raise SpecValidationError(f"duplicate account ledger instrument id: {instrument.id}")
        if (
            instrument.settlement_currency != self._account.settlement_currency
            and (instrument.settlement_currency, self._account.settlement_currency)
            not in self._declared_fx_routes
        ):
            raise SpecValidationError(
                "account ledger requires a single settlement currency; instrument "
                f"{instrument.id} settles in {instrument.settlement_currency}, account in "
                f"{self._account.settlement_currency}"
            )
        self._instruments[instrument.id] = instrument

    def _fx_quote(self, instrument: InstrumentSpec, timestamp: datetime) -> FxQuote:
        if instrument.settlement_currency == self._account.settlement_currency:
            return FxQuote(1.0, None, None)
        assert self._fx_book is not None
        return self._fx_book.quote(
            instrument.settlement_currency, self._account.settlement_currency, timestamp
        )

    def fx_rate_for(self, instrument_id: str, timestamp: datetime) -> int | float:
        """Return the account-unit multiplier for an instrument's native settlement."""
        return self._fx_quote(self._require_instrument(instrument_id), timestamp).rate

    def values(
        self, marks: Mapping[str, int | float], timestamp: datetime
    ) -> tuple[int | float, int | float]:
        """Value open positions without appending an equity event."""
        equity, _position_value, unrealized_pnl = self._evaluate_marks(marks, "marks", timestamp)
        return equity, unrealized_pnl

    def unrealized_by_position(
        self, marks: Mapping[str, int | float], timestamp: datetime
    ) -> dict[str, int | float]:
        """Value each open position in account units at one available FX instant."""
        self._evaluate_marks(marks, "marks", timestamp)
        result: dict[str, int | float] = {}
        for position in self._open.values():
            instrument = self._instruments[position.instrument_id]
            rate = self._fx_quote(instrument, timestamp).rate
            mark = marks[position.instrument_id]
            if self._cash_spot(instrument):
                result[position.position_id] = (
                    position.quantity * mark * instrument.contract_size * rate
                    - position.account_basis
                )
            else:
                result[position.position_id] = (
                    (mark - position.entry_execution_price)
                    * position.quantity
                    * instrument.contract_size
                    * position.side.value
                    * rate
                )
        return result

    def _cash_spot(self, instrument: InstrumentSpec) -> bool:
        return instrument.instrument_type is InstrumentType.SPOT and (
            self._account.fx_conversion is not None
            or instrument.settlement_currency != self._account.settlement_currency
        )

    def _account_fill(self, native: FillCost, rate: int | float) -> FillCost:
        return FillCost(
            reference_price=native.reference_price,
            execution_price=native.execution_price,
            execution_notional=native.execution_notional * rate,
            commission=native.commission * rate,
            slippage=native.slippage * rate,
        )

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
        stop_loss: int | float | None = None,
        take_profit: int | float | None = None,
        leverage: int | float = 1,
        cost_model: CostModelSpec | None = None,
    ) -> FillEvent:
        """Fill one market entry, apply its cash effect, and record cost events."""

        for label, price in (("stop loss", stop_loss), ("take profit", take_profit)):
            if price is not None:
                number = _require_finite_number(price, f"ledger {label} price")
                if number <= 0:
                    raise SpecValidationError(f"ledger {label} price must be greater than zero")
        leverage = _require_finite_number(leverage, "ledger position leverage")
        if leverage < 1:
            raise SpecValidationError("ledger position leverage must be at least 1")
        if self._margin.max_leverage is not None and leverage > self._margin.max_leverage:
            raise SpecValidationError(
                "ledger position leverage exceeds the account max_leverage limit"
            )

        _require_nonempty_string(position_id, "ledger position_id")
        if position_id in self._open:
            raise SpecValidationError(f"duplicate open ledger position_id: {position_id}")
        instrument = self._require_instrument(instrument_id)
        if type(side) is not PositionSide:
            raise SpecValidationError("ledger side must be exact PositionSide")
        if side is PositionSide.SHORT:
            if self._cash_spot(instrument):
                raise SpecValidationError("converted spot cash accounting rejects short entry")
            # A naked short needs margin-style accounting, which a cash account
            # does not have, so it is rejected before the permission is read.
            if self._margin.policy is MarginPolicy.CASH:
                raise SpecValidationError("cash margin rejects short entry")
            if not self._margin.short_enabled:
                raise SpecValidationError("short entry requires short_enabled margin")
        selected_cost_model = self._cost_model if cost_model is None else cost_model
        if type(selected_cost_model) is not CostModelSpec:
            raise SpecValidationError("ledger fill cost_model must be an exact CostModelSpec")
        if selected_cost_model.funding.enabled and self._margin.policy is MarginPolicy.CASH:
            raise SpecValidationError(
                "funding application is unsupported by the cash account ledger; "
                "enabled funding requires isolated margin"
            )
        native_fill_cost = calculate_fill_cost(
            selected_cost_model,
            reference_price=reference_price,
            quantity=quantity,
            multiplier=instrument.contract_size,
            side=side,
            effect=PositionEffect.OPEN,
        )
        fx_quote = self._fx_quote(instrument, timestamp)
        fx_rate = fx_quote.rate
        fill_cost = self._account_fill(native_fill_cost, fx_rate)
        if self._cash_spot(instrument):
            margin = 0.0
            cash_delta = -(fill_cost.execution_notional + fill_cost.commission)
            if -cash_delta > self._cash - self._used_margin():
                raise SpecValidationError("insufficient free cash for converted spot purchase")
        else:
            margin, cash_delta = self._reserve_for_fill(fill_cost, leverage)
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
            cash_delta=cash_delta,
            native_execution_notional=native_fill_cost.execution_notional,
            native_commission=native_fill_cost.commission,
            native_slippage=native_fill_cost.slippage,
            fx_rate=fx_rate,
            fx_available_at=fx_quote.available_at,
            fx_observed_at=fx_quote.observed_at,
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
            stop_loss=stop_loss,
            take_profit=take_profit,
            leverage=leverage,
            margin=margin,
            account_basis=fill_cost.execution_notional if self._cash_spot(instrument) else 0,
        )
        self._position_cost_models[position_id] = selected_cost_model
        self._fills.append(fill)
        return fill

    def increase_position(
        self,
        *,
        position_id: str,
        quantity: int | float,
        reference_price: int | float,
        timestamp: datetime,
        signal_time: datetime,
    ) -> FillEvent:
        """Fill one market add and grow the open position at its average price.

        The position keeps its first entry times and declared stop-loss and
        take-profit prices; entry reference/execution prices become
        quantity-weighted averages and entry commission/slippage accumulate,
        so the eventual round trip realizes PnL against the average entry.
        Cash margin debits the add notional plus commission; margin-style
        accounting reserves the additional notional/leverage as position
        margin and debits only the commission. Insufficient cash or free
        margin fails fast before any state mutation.
        """

        _require_nonempty_string(position_id, "ledger position_id")
        position = self._open.get(position_id)
        if position is None:
            raise SpecValidationError(f"unknown open ledger position_id: {position_id}")
        instrument = self._instruments[position.instrument_id]
        native_fill_cost = calculate_fill_cost(
            self._position_cost_models[position_id],
            reference_price=reference_price,
            quantity=quantity,
            multiplier=instrument.contract_size,
            side=position.side,
            effect=PositionEffect.ADD,
        )
        fx_quote = self._fx_quote(instrument, timestamp)
        fx_rate = fx_quote.rate
        fill_cost = self._account_fill(native_fill_cost, fx_rate)
        if self._cash_spot(instrument):
            margin = 0.0
            cash_delta = -(fill_cost.execution_notional + fill_cost.commission)
            if -cash_delta > self._cash - self._used_margin():
                raise SpecValidationError("insufficient free cash for converted spot purchase")
        else:
            margin, cash_delta = self._reserve_for_fill(fill_cost, position.leverage)
        fill = FillEvent(
            timestamp=timestamp,
            signal_time=signal_time,
            position_id=position_id,
            instrument_id=instrument.id,
            side=position.side,
            effect=PositionEffect.ADD,
            quantity=quantity,
            reference_price=fill_cost.reference_price,
            execution_price=fill_cost.execution_price,
            execution_notional=fill_cost.execution_notional,
            commission=fill_cost.commission,
            slippage=fill_cost.slippage,
            cash_delta=cash_delta,
            native_execution_notional=native_fill_cost.execution_notional,
            native_commission=native_fill_cost.commission,
            native_slippage=native_fill_cost.slippage,
            fx_rate=fx_rate,
            fx_available_at=fx_quote.available_at,
            fx_observed_at=fx_quote.observed_at,
        )
        total_quantity = _require_finite_number(
            position.quantity + quantity, "ledger position quantity"
        )
        average_execution_price = _weighted_average(
            position.entry_execution_price,
            position.quantity,
            fill.execution_price,
            quantity,
            "ledger average entry execution price",
        )
        average_reference_price = _weighted_average(
            position.entry_reference_price,
            position.quantity,
            fill.reference_price,
            quantity,
            "ledger average entry reference price",
        )
        adjustment_count = position.adjustment_count + 1
        self._record_fill_costs(fill, stage=f"add-{adjustment_count}")
        self._cash = self._cash + fill.cash_delta
        self._open[position_id] = PositionState(
            position_id=position.position_id,
            instrument_id=position.instrument_id,
            side=position.side,
            quantity=total_quantity,
            entry_signal_time=position.entry_signal_time,
            entry_time=position.entry_time,
            entry_reference_price=average_reference_price,
            entry_execution_price=average_execution_price,
            entry_commission=position.entry_commission + fill.commission,
            entry_slippage=position.entry_slippage + fill.slippage,
            stop_loss=position.stop_loss,
            take_profit=position.take_profit,
            leverage=position.leverage,
            margin=position.margin + margin,
            account_basis=position.account_basis
            + (fill_cost.execution_notional if self._cash_spot(instrument) else 0),
            adjustment_count=adjustment_count,
            realized_pnl=position.realized_pnl,
            reduce_commission=position.reduce_commission,
            reduce_slippage=position.reduce_slippage,
            reduced_quantity=position.reduced_quantity,
            reduce_count=position.reduce_count,
        )
        self._fills.append(fill)
        return fill

    def reduce_position(
        self,
        *,
        position_id: str,
        quantity: int | float,
        reference_price: int | float,
        timestamp: datetime,
        signal_time: datetime,
        fill_style: FillStyle = FillStyle.MARKET,
    ) -> FillEvent:
        """Fill one partial exit and realize PnL for the reduced part.

        The reduced quantity realizes against the average entry execution
        price and accumulates on the open position; the average entry itself
        is unchanged. Cash margin credits the reduced execution notional
        minus commission; margin-style accounting credits the realized PnL
        minus commission and releases position margin proportionally. A
        reduction of the full quantity (or more) fails fast: a full close
        is owned by ``close_position``.
        """

        _require_nonempty_string(position_id, "ledger position_id")
        position = self._open.get(position_id)
        if position is None:
            raise SpecValidationError(f"unknown open ledger position_id: {position_id}")
        quantity = _require_finite_number(quantity, "ledger reduce quantity")
        if quantity >= position.quantity:
            raise SpecValidationError(
                "ledger reduce quantity must stay below the open quantity; "
                "a full close is owned by close_position"
            )
        instrument = self._instruments[position.instrument_id]
        native_fill_cost = calculate_fill_cost(
            self._position_cost_models[position_id],
            reference_price=reference_price,
            quantity=quantity,
            multiplier=instrument.contract_size,
            side=position.side,
            fill_style=fill_style,
            effect=PositionEffect.REDUCE,
        )
        fx_quote = self._fx_quote(instrument, timestamp)
        fx_rate = fx_quote.rate
        fill_cost = self._account_fill(native_fill_cost, fx_rate)
        released_basis = position.account_basis * (quantity / position.quantity)
        realized = (
            fill_cost.execution_notional - released_basis
            if self._cash_spot(instrument)
            else (fill_cost.execution_price - position.entry_execution_price)
            * quantity
            * instrument.contract_size
            * position.side.value
            * fx_rate
        )
        _require_finite_number(realized, "ledger reduce realized_pnl")
        if self._margin.policy is MarginPolicy.CASH or self._cash_spot(instrument):
            cash_delta = fill_cost.execution_notional - fill_cost.commission
        else:
            cash_delta = realized - fill_cost.commission
        _require_finite_number(cash_delta, "ledger reduce cash_delta")
        released_margin = position.margin * (quantity / position.quantity)
        _require_finite_number(released_margin, "ledger released margin")
        fill = FillEvent(
            timestamp=timestamp,
            signal_time=signal_time,
            position_id=position_id,
            instrument_id=instrument.id,
            side=position.side,
            effect=PositionEffect.REDUCE,
            quantity=quantity,
            reference_price=fill_cost.reference_price,
            execution_price=fill_cost.execution_price,
            execution_notional=fill_cost.execution_notional,
            commission=fill_cost.commission,
            slippage=fill_cost.slippage,
            cash_delta=cash_delta,
            native_execution_notional=native_fill_cost.execution_notional,
            native_commission=native_fill_cost.commission,
            native_slippage=native_fill_cost.slippage,
            fx_rate=fx_rate,
            fx_available_at=fx_quote.available_at,
            fx_observed_at=fx_quote.observed_at,
            realized_pnl=realized,
            native_realized_pnl=(
                (native_fill_cost.execution_price - position.entry_execution_price)
                * quantity
                * instrument.contract_size
                * position.side.value
            ),
        )
        reduce_count = position.reduce_count + 1
        self._record_fill_costs(fill, stage=f"reduce-{reduce_count}")
        self._cash = self._cash + fill.cash_delta
        self._open[position_id] = PositionState(
            position_id=position.position_id,
            instrument_id=position.instrument_id,
            side=position.side,
            quantity=position.quantity - quantity,
            entry_signal_time=position.entry_signal_time,
            entry_time=position.entry_time,
            entry_reference_price=position.entry_reference_price,
            entry_execution_price=position.entry_execution_price,
            entry_commission=position.entry_commission,
            entry_slippage=position.entry_slippage,
            stop_loss=position.stop_loss,
            take_profit=position.take_profit,
            leverage=position.leverage,
            margin=position.margin - released_margin,
            account_basis=position.account_basis - released_basis,
            adjustment_count=position.adjustment_count,
            realized_pnl=position.realized_pnl + realized,
            reduce_commission=position.reduce_commission + fill.commission,
            reduce_slippage=position.reduce_slippage + fill.slippage,
            reduced_quantity=position.reduced_quantity + quantity,
            reduce_count=reduce_count,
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
        exit_reason: ExitReason = ExitReason.SIGNAL,
        fill_style: FillStyle = FillStyle.MARKET,
    ) -> tuple[FillEvent, TradeEvent]:
        """Fill one exit, credit cash, and realize the round-trip PnL."""

        if type(exit_reason) is not ExitReason:
            raise SpecValidationError("ledger exit_reason must be an exact ExitReason")
        _require_nonempty_string(position_id, "ledger position_id")
        position = self._open.get(position_id)
        if position is None:
            raise SpecValidationError(f"unknown open ledger position_id: {position_id}")
        instrument = self._instruments[position.instrument_id]
        native_fill_cost = calculate_fill_cost(
            self._position_cost_models[position_id],
            reference_price=reference_price,
            quantity=position.quantity,
            multiplier=instrument.contract_size,
            side=position.side,
            fill_style=fill_style,
            effect=PositionEffect.CLOSE,
        )
        fx_quote = self._fx_quote(instrument, timestamp)
        fx_rate = fx_quote.rate
        fill_cost = self._account_fill(native_fill_cost, fx_rate)
        final_leg_pnl = (
            fill_cost.execution_notional - position.account_basis
            if self._cash_spot(instrument)
            else (fill_cost.execution_price - position.entry_execution_price)
            * position.quantity
            * instrument.contract_size
            * position.side.value
            * fx_rate
        )
        _require_finite_number(final_leg_pnl, "ledger trade final leg pnl")
        # Partial reductions already realized part of the round trip; the
        # trade's gross covers the whole position while cash_delta below
        # settles only the final leg.
        gross_pnl = final_leg_pnl + position.realized_pnl
        _require_finite_number(gross_pnl, "ledger trade gross_pnl")
        if self._margin.policy is MarginPolicy.CASH or self._cash_spot(instrument):
            cash_delta = fill_cost.execution_notional - fill_cost.commission
        else:
            cash_delta = final_leg_pnl - fill_cost.commission
        _require_finite_number(cash_delta, "ledger close cash_delta")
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
            cash_delta=cash_delta,
            native_execution_notional=native_fill_cost.execution_notional,
            native_commission=native_fill_cost.commission,
            native_slippage=native_fill_cost.slippage,
            fx_rate=fx_rate,
            fx_available_at=fx_quote.available_at,
            fx_observed_at=fx_quote.observed_at,
            realized_pnl=final_leg_pnl,
            native_realized_pnl=(
                (native_fill_cost.execution_price - position.entry_execution_price)
                * position.quantity
                * instrument.contract_size
                * position.side.value
            ),
        )
        net_pnl = (
            gross_pnl - position.entry_commission - position.reduce_commission - fill.commission
        )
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
            exit_reason=exit_reason,
            adjustment_count=position.adjustment_count,
            reduce_count=position.reduce_count,
            reduced_quantity=position.reduced_quantity,
            reduce_commission=position.reduce_commission,
        )
        self._record_fill_costs(fill, stage="exit")
        self._cash = self._cash + fill.cash_delta
        del self._open[position_id]
        del self._position_cost_models[position_id]
        self._fills.append(fill)
        self._trades.append(trade)
        return fill, trade

    def apply_account_stop(self) -> None:
        """Wipe cash to zero after an account-stopping cross liquidation.

        The conservative cross research model overrides remaining equity to
        exactly zero once a shared-collateral breach closes every position.
        """

        if self._margin.policy is not MarginPolicy.CROSS:
            raise SpecValidationError("account stop applies only to cross margin accounts")
        if self._open:
            raise SpecValidationError(
                "account stop requires every open position to be closed first"
            )
        self._cash = 0

    def apply_funding(
        self,
        *,
        position_id: str,
        reference_price: int | float,
        timestamp: datetime,
        rate: int | float,
    ) -> CostEvent:
        """Accrue one observed funding settlement for an open position.

        A positive amount debits cash and a negative amount credits it; funding
        never touches realized PnL, matching the historical simulator where
        funding is tracked separately from trade PnL. The rate belongs to this
        settlement event rather than to the run's cost policy.
        """

        _require_nonempty_string(position_id, "ledger position_id")
        position = self._open.get(position_id)
        if position is None:
            raise SpecValidationError(f"unknown open ledger position_id: {position_id}")
        instrument = self._instruments[position.instrument_id]
        reference_price = _require_finite_number(reference_price, "ledger funding reference_price")
        if reference_price <= 0:
            raise SpecValidationError("ledger funding reference_price must be greater than zero")
        timestamp = require_utc_datetime(timestamp, "ledger funding timestamp")
        notional = reference_price * position.quantity * instrument.contract_size
        _require_finite_number(notional, "ledger funding notional")
        rate = _require_finite_number(rate, "ledger funding rate")
        native_amount = calculate_funding_cost(
            rate,
            notional=notional,
            side=position.side,
        )
        fx_quote = self._fx_quote(instrument, timestamp)
        amount = native_amount * fx_quote.rate
        converted = instrument.settlement_currency != self._account.settlement_currency
        event = CostEvent(
            timestamp=timestamp,
            application_id=(
                f"{position_id}:funding:{timestamp.isoformat(timespec='microseconds')}"
            ),
            component=CostComponent.FUNDING,
            amount=amount,
            native_amount=(native_amount if converted else None),
            native_currency=(instrument.settlement_currency if converted else None),
            reporting_currency=(self._account.settlement_currency if converted else None),
            fx_rate=(fx_quote.rate if converted else None),
            fx_available_at=fx_quote.available_at,
        )
        self._cost_ledger.record(event)
        self._cash = self._cash - amount
        _require_finite_number(self._cash, "ledger cash")
        return event

    def record_equity(
        self,
        *,
        timestamp: datetime,
        marks: Mapping[str, int | float],
        worst_marks: Mapping[str, int | float] | None = None,
        best_marks: Mapping[str, int | float] | None = None,
        replace_last: bool = False,
    ) -> EquityEvent:
        """Record one deterministic mark-to-market equity observation.

        Optional per-instrument worst/best marks bound the intrabar equity
        (``min_equity``/``max_equity``); an omitted side defaults to the
        close-marked equity. The caller owns which candle prices count as
        worst/best per side (or any netting policy) — the ledger only
        evaluates the supplied marks.
        """

        timestamp = require_utc_datetime(timestamp, "ledger equity timestamp")
        replacing = replace_last and bool(self._equity) and timestamp == self._equity[-1].timestamp
        if self._equity and timestamp <= self._equity[-1].timestamp and not replacing:
            raise SpecValidationError("ledger equity timestamps must strictly increase")
        equity, position_value, unrealized_pnl = self._evaluate_marks(marks, "marks", timestamp)
        min_equity = (
            self._evaluate_marks(worst_marks, "worst_marks", timestamp)[0]
            if worst_marks is not None
            else equity
        )
        max_equity = (
            self._evaluate_marks(best_marks, "best_marks", timestamp)[0]
            if best_marks is not None
            else equity
        )
        # Caught where the marks are supplied, not where the observation is later
        # persisted: a caller that handed a long its candle high as the worst
        # mark has a marking bug, and failing at publication time would report it
        # as a bad record index instead.
        if min_equity > equity or max_equity < equity:
            raise SpecValidationError(
                "ledger equity worst and best marks must bound the close-marked equity"
            )
        event = EquityEvent(
            timestamp=timestamp,
            equity=equity,
            cash=self._cash,
            position_value=position_value,
            unrealized_pnl=unrealized_pnl,
            min_equity=min_equity,
            max_equity=max_equity,
            realized_equity=self._realized_equity(position_value, unrealized_pnl),
        )
        if replacing:
            self._equity[-1] = event
        else:
            self._equity.append(event)
        return event

    def _realized_equity(
        self,
        position_value: int | float,
        unrealized_pnl: int | float,
    ) -> int | float:
        """The account with every open mark removed, under the active policy.

        A cash account has already paid for its positions, so its banked
        capital is free cash plus what the open positions cost — the marked
        value less the gain or loss carried in that mark. A margin account
        never moved cash into the position, so its cash *is* the realized
        capital and no arithmetic over the mark is needed.
        """

        converted_spot_basis = sum(position.account_basis for position in self._open.values())
        if self._margin.policy is MarginPolicy.CASH:
            return _require_finite_number(
                self._cash + (position_value - unrealized_pnl),
                "ledger realized_equity",
            )
        return self._cash + converted_spot_basis

    def _evaluate_marks(
        self, marks: Mapping[str, int | float] | None, label: str, timestamp: datetime
    ) -> tuple[int | float, int | float, int | float]:
        if not isinstance(marks, Mapping):
            raise SpecValidationError(f"ledger equity {label} must be a mapping")
        open_instrument_ids = {position.instrument_id for position in self._open.values()}
        if set(marks) != open_instrument_ids:
            raise SpecValidationError(
                f"ledger equity {label} must cover exactly the open position instruments"
            )
        position_value: int | float = 0
        unrealized_pnl: int | float = 0
        converted_spot_value: int | float = 0
        converted_spot_unrealized: int | float = 0
        for position in self._open.values():
            instrument = self._instruments[position.instrument_id]
            mark = _require_finite_number(
                marks[position.instrument_id],
                f"ledger equity {label} for {position.instrument_id}",
            )
            fx_rate = self._fx_quote(instrument, timestamp).rate
            marked_value = position.quantity * mark * instrument.contract_size * fx_rate
            position_value = position_value + marked_value
            if self._cash_spot(instrument):
                converted_spot_value += marked_value
                converted_spot_unrealized += marked_value - position.account_basis
            else:
                unrealized_pnl += (
                    (mark - position.entry_execution_price)
                    * position.quantity
                    * instrument.contract_size
                    * position.side.value
                    * fx_rate
                )
        unrealized_pnl += converted_spot_unrealized
        if self._margin.policy is MarginPolicy.CASH:
            equity = self._cash + position_value
        else:
            equity = (
                self._cash + converted_spot_value + (unrealized_pnl - converted_spot_unrealized)
            )
        _require_finite_number(equity, "ledger equity")
        _require_finite_number(unrealized_pnl, "ledger unrealized_pnl")
        return equity, position_value, unrealized_pnl

    def snapshot(self) -> LedgerSnapshot:
        """Return a detached immutable snapshot of the complete ledger state."""

        return LedgerSnapshot(
            cash=self._cash,
            open_positions=self._open_positions(),
            fills=tuple(self._fills),
            trades=tuple(self._trades),
            equity=tuple(self._equity),
            costs=self._cost_ledger.snapshot(),
        )

    def _reserve_for_fill(
        self, fill_cost: FillCost, leverage: int | float
    ) -> tuple[int | float, int | float]:
        """Return the position margin and cash delta for one opening or adding fill."""

        margin = fill_cost.execution_notional / leverage
        _require_finite_number(margin, "ledger position margin")
        if self._margin.policy is MarginPolicy.CASH:
            debit = fill_cost.execution_notional + fill_cost.commission
            if debit > self._cash:
                raise SpecValidationError(
                    "insufficient cash: execution notional plus commission exceeds available cash"
                )
            return margin, -debit
        # Isolated margin is reserved off free cash, not debited: only the
        # commission moves cash, and the reservation lives in
        # PositionState.margin via _used_margin().
        free_margin = self._cash - self._used_margin()
        if margin > free_margin:
            raise SpecValidationError(
                "insufficient free margin: position margin exceeds available cash "
                "net of reserved margin"
            )
        return margin, -fill_cost.commission

    def _used_margin(self) -> int | float:
        total: int | float = 0
        for position in self._open.values():
            total = total + position.margin
        _require_finite_number(total, "ledger used margin")
        return total

    def _require_instrument(self, instrument_id: str) -> InstrumentSpec:
        _require_nonempty_string(instrument_id, "ledger instrument_id")
        instrument = self._instruments.get(instrument_id)
        if instrument is None:
            raise SpecValidationError(f"unknown account ledger instrument id: {instrument_id}")
        return instrument

    def _record_fill_costs(self, fill: FillEvent, *, stage: str) -> None:
        instrument = self._instruments[fill.instrument_id]
        converted = instrument.settlement_currency != self._account.settlement_currency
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
                    native_amount=(
                        fill.native_commission
                        if component is CostComponent.COMMISSION
                        else fill.native_slippage
                    )
                    if converted
                    else None,
                    native_currency=(instrument.settlement_currency if converted else None),
                    reporting_currency=(self._account.settlement_currency if converted else None),
                    fx_rate=(fill.fx_rate if converted else None),
                    fx_available_at=(fill.fx_available_at if converted else None),
                )
            )


__all__ = [
    "AccountLedger",
    "EquityEvent",
    "ExitReason",
    "FillEvent",
    "LedgerSnapshot",
    "PositionState",
    "TradeEvent",
]
