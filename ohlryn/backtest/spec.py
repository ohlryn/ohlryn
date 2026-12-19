"""Canonical backtest domain contracts."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from itertools import pairwise
from types import MappingProxyType
from typing import Any, ClassVar, Protocol, cast, runtime_checkable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ohlryn.backtest._validation import (
    MAX_INTEGER_DIGITS,
    MAX_NESTING_DEPTH,
    SpecValidationError,
    _require_bool,
    _require_bounded_integer,
    _require_exact_utf8_string,
    _require_finite_number,
    _require_mapping,
    _require_nesting_depth,
    _require_nonempty_string,
    _require_sequence,
    _validate_mapping_fields,
    require_utc_datetime,
)

_OPAQUE_PROFILE_FIELDS = frozenset({"data", "workspace"})
#: The freqtrade-style bare id grammar a shorthand instrument declaration must
#: match: BASE/QUOTE for spot, BASE/QUOTE:QUOTE for a linear perpetual. This is
#: the same shape already codified for live venue ids -- an id outside it does
#: not carry enough information to derive currency/type from, so it stays on
#: the full object form rather than guessing. BASE is unconstrained beyond the
#: separators themselves: a real exchange lists tickers outside A-Z0-9, such as
#: Binance's CJK-named perpetuals (e.g. 币安人生/USDT:USDT). QUOTE and the
#: settlement suffix stay uppercase alphanumeric because they are currency
#: codes, not tickers.
_CANONICAL_INSTRUMENT_ID = re.compile(
    r"^(?P<base>[^/:\s]+)/(?P<quote>[A-Z0-9]+)(:(?P<settlement>[A-Z0-9]+))?$"
)


class MarginPolicy(StrEnum):
    """Public account margin vocabulary."""

    CASH = "cash"
    CROSS = "cross"
    ISOLATED = "isolated"


@dataclass(frozen=True)
class MarginSpec:
    """Leverage permissions for one backtest account."""

    policy: MarginPolicy
    max_leverage: int | float | None = None
    short_enabled: bool | None = None

    def __post_init__(self) -> None:
        try:
            policy = MarginPolicy(self.policy)
        except ValueError as exc:
            raise SpecValidationError("margin policy must be cash, cross, or isolated") from exc
        object.__setattr__(self, "policy", policy)
        max_leverage = (
            1 if policy is MarginPolicy.CASH and self.max_leverage is None else self.max_leverage
        )
        short_enabled = (
            policy is not MarginPolicy.CASH if self.short_enabled is None else self.short_enabled
        )
        object.__setattr__(self, "max_leverage", max_leverage)
        object.__setattr__(self, "short_enabled", short_enabled)
        if max_leverage is not None:
            _require_finite_number(max_leverage, "margin max_leverage")
            if max_leverage <= 0:
                raise SpecValidationError("margin max_leverage must be greater than zero")
        _require_bool(short_enabled, "margin short_enabled")
        if policy is MarginPolicy.CASH:
            assert max_leverage is not None
            if max_leverage > 1:
                raise SpecValidationError("cash margin rejects max_leverage greater than 1")
            if short_enabled:
                raise SpecValidationError("cash margin rejects short_enabled")


@dataclass(frozen=True)
class FxRateSpec:
    """One explicitly directed settlement-currency conversion series."""

    from_currency: str
    to_currency: str
    series: str
    max_age_seconds: int = 604800

    def __post_init__(self) -> None:
        _require_nonempty_string(self.from_currency, "FX rate from_currency")
        _require_nonempty_string(self.to_currency, "FX rate to_currency")
        _require_nonempty_string(self.series, "FX rate series")
        if type(self.max_age_seconds) is not int or self.max_age_seconds < 1:
            raise SpecValidationError("FX rate max_age_seconds must be a positive integer")
        if self.from_currency == self.to_currency:
            raise SpecValidationError("FX rate currencies must differ")


@dataclass(frozen=True)
class FixedFxRateSpec:
    """A declared constant conversion into the account's settlement currency."""

    from_currency: str
    to_currency: str
    rate: int | float

    def __post_init__(self) -> None:
        _require_nonempty_string(self.from_currency, "fixed FX rate from_currency")
        _require_nonempty_string(self.to_currency, "fixed FX rate to_currency")
        if self.from_currency == self.to_currency:
            raise SpecValidationError("fixed FX rate currencies must differ")
        _require_finite_number(self.rate, "fixed FX rate")
        if self.rate <= 0:
            raise SpecValidationError("fixed FX rate must be greater than zero")


@dataclass(frozen=True)
class FxConversionSpec:
    """Explicit directed conversion routes for one backtest account."""

    model: str
    rates: tuple[FxRateSpec | FixedFxRateSpec, ...]

    def __post_init__(self) -> None:
        if self.model not in {"external_series", "fixed_rate"}:
            raise SpecValidationError("FX conversion model must be external_series or fixed_rate")
        rate_values = _require_sequence(self.rates, "FX conversion rates")
        coerce = _coerce_fx_rate if self.model == "external_series" else _coerce_fixed_fx_rate
        rates = tuple(coerce(rate, "FX conversion rates item") for rate in rate_values)
        routes = [(rate.from_currency, rate.to_currency) for rate in rates]
        if len(routes) != len(set(routes)):
            raise SpecValidationError("FX conversion contains a duplicate currency route")
        object.__setattr__(self, "rates", rates)


@dataclass(frozen=True)
class AccountSpec:
    """Single-currency reporting and settlement account contract."""

    settlement_currency: str
    initial_cash: int | float
    margin: MarginSpec | Mapping[str, Any]
    fx_conversion: FxConversionSpec | Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        _require_nonempty_string(self.settlement_currency, "account settlement_currency")
        _require_finite_number(self.initial_cash, "account initial_cash")
        if self.initial_cash < 0:
            raise SpecValidationError("account initial_cash must not be negative")
        object.__setattr__(self, "margin", _coerce_margin(self.margin, "account margin"))
        if self.fx_conversion is not None:
            object.__setattr__(
                self,
                "fx_conversion",
                _coerce_fx_conversion(self.fx_conversion, "account fx_conversion"),
            )


class InstrumentType(StrEnum):
    """What an instrument is, recorded rather than executed on.

    Nothing in a run branches on this value. Whether funding accrues follows
    the settlement suffix in the instrument id, and where candles are read from
    follows the run's declared `market_type`; both are stated elsewhere and
    would contradict a type read here rather than agree with it. The vocabulary
    is closed so the record stays comparable across runs -- an open string lets
    one document say `perpetual` and the next say `perp` about the same thing.
    """

    SPOT = "spot"
    PERPETUAL = "perpetual"
    SYNTHETIC = "synthetic"


_RULE_FIELDS = ("quantity_step", "min_quantity", "min_notional")


@dataclass(frozen=True)
class InstrumentRuleEntry:
    """One venue lot rule, from when it was in force.

    ``effective_from`` is when the venue started enforcing it and decides
    which entry an order uses. ``observed_at`` is when it was seen; it is
    recorded beside the order and never moves the entry's start. An omitted
    constraint is not enforced while the entry is in force.
    """

    effective_from: datetime
    observed_at: datetime
    quantity_step: int | float | None = None
    min_quantity: int | float | None = None
    min_notional: int | float | None = None

    def __post_init__(self) -> None:
        for name in ("effective_from", "observed_at"):
            value = getattr(self, name)
            if isinstance(value, str):
                try:
                    value = datetime.fromisoformat(value)
                except ValueError as exc:
                    raise SpecValidationError(
                        f"instrument rule_history {name} must be an ISO-8601 UTC time"
                    ) from exc
            object.__setattr__(
                self, name, require_utc_datetime(value, f"instrument rule_history {name}")
            )
        _require_positive_rule_fields(self, "instrument rule_history")


def _require_positive_rule_fields(value: object, label: str) -> None:
    for name in _RULE_FIELDS:
        number = getattr(value, name)
        if number is not None and _require_finite_number(number, f"{label} {name}") <= 0:
            raise SpecValidationError(f"{label} {name} must be greater than zero")


@dataclass(frozen=True)
class InstrumentSpec:
    """Tradable instrument metadata independent of candle storage.

    ``quantity_step``, ``min_quantity`` and ``min_notional`` are the fixed
    lot rule. ``rule_history`` is the venue's rule over time, as operations
    supplied it; where it is given an order uses the entry in force at its
    time, and before its first entry the rule of the time is unknown and the
    fixed rule (or continuous units) stands in.
    """

    id: str
    currency: str
    settlement_currency: str
    instrument_type: InstrumentType
    # Base units one contract stands for, when the instrument has a contract
    # convention at all. Left absent it stays absent: writing `1` in place of an
    # undeclared multiplier would be indistinguishable from a document stating
    # that this instrument's contract is one base unit, which is the same
    # distinction the venue metadata pass keeps for the same reason.
    multiplier: int | float | None = None
    quantity_step: int | float | None = None
    min_quantity: int | float | None = None
    min_notional: int | float | None = None
    rule_history: Sequence[InstrumentRuleEntry | Mapping[str, Any]] = ()

    def __post_init__(self) -> None:
        for field_name in ("id", "currency", "settlement_currency"):
            _require_nonempty_string(getattr(self, field_name), f"instrument {field_name}")
        try:
            instrument_type = InstrumentType(self.instrument_type)
        except ValueError as exc:
            allowed = ", ".join(member.value for member in InstrumentType)
            raise SpecValidationError(f"instrument type must be one of {allowed}") from exc
        object.__setattr__(self, "instrument_type", instrument_type)
        _require_positive_rule_fields(self, "instrument")
        history = tuple(
            _coerce_rule_entry(entry, "instrument rule_history item")
            for entry in _require_sequence(self.rule_history, "instrument rule_history")
        )
        if any(a.effective_from >= b.effective_from for a, b in pairwise(history)):
            raise SpecValidationError(
                "instrument rule_history must be in strictly increasing effective_from order"
            )
        object.__setattr__(self, "rule_history", history)
        if self.multiplier is None:
            return
        multiplier = _require_finite_number(self.multiplier, "instrument multiplier")
        if multiplier <= 0:
            raise SpecValidationError("instrument multiplier must be greater than zero")

    @property
    def contract_size(self) -> int | float:
        """The base units one contract stands for, for arithmetic to multiply by.

        A record can be absent; a notional cannot. An instrument that declares
        no contract convention is counted in its own base asset, which is this
        multiplication by one -- stated here once rather than as a default
        written into the record.
        """

        return 1 if self.multiplier is None else self.multiplier


@dataclass(frozen=True)
class CostComponentSpec:
    """One explicit decimal-fraction cost component."""

    enabled: bool
    model: str
    rate: int | float

    def __post_init__(self) -> None:
        _require_bool(self.enabled, "cost component enabled")
        _require_nonempty_string(self.model, "cost component model")
        _require_finite_number(self.rate, "cost component rate")
        if self.enabled and self.model == "none":
            raise SpecValidationError("enabled cost component model must not be none")
        if not self.enabled and (self.model != "none" or self.rate != 0):
            raise SpecValidationError("disabled cost component requires model none and rate zero")


@dataclass(frozen=True)
class FundingCostSpec:
    """Whether the run settles the observed funding series."""

    enabled: bool

    def __post_init__(self) -> None:
        _require_bool(self.enabled, "funding cost enabled")


@dataclass(frozen=True)
class CostModelSpec:
    """Explicit fill-cost policies and observed-funding settlement state."""

    commission: CostComponentSpec
    slippage: CostComponentSpec
    funding: FundingCostSpec
    maker_commission: CostComponentSpec | None = None

    def __post_init__(self) -> None:
        for field_name in ("commission", "slippage", "maker_commission"):
            component = getattr(self, field_name)
            if field_name == "maker_commission" and component is None:
                continue
            if not isinstance(component, CostComponentSpec):
                raise SpecValidationError(f"cost_model {field_name} must be a cost component")
            if component.enabled and component.model != "proportional":
                raise SpecValidationError(
                    f"enabled cost_model {field_name} model must be proportional"
                )
        if not isinstance(self.funding, FundingCostSpec):
            raise SpecValidationError("cost_model funding must be a funding cost component")
        if self.slippage.rate < 0:
            raise SpecValidationError("cost_model slippage rate must not be negative")

    @property
    def effective_maker_commission(self) -> CostComponentSpec:
        return self.maker_commission or self.commission


class CalendarKind(StrEnum):
    """Supported order-eligibility calendar declarations."""

    ALWAYS_OPEN = "always_open"
    EXCHANGE = "exchange"
    CUSTOM_WEEKLY = "custom_weekly"


@dataclass(frozen=True)
class TradingCalendarSpec:
    """Versioned calendar identity for order-eligibility evaluation."""

    id: str
    kind: CalendarKind
    version: str
    timezone: str

    def __post_init__(self) -> None:
        _require_nonempty_string(self.id, "calendar id")
        _require_nonempty_string(self.version, "calendar version")
        timezone = _require_nonempty_string(self.timezone, "calendar timezone")
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise SpecValidationError(f"calendar timezone is unknown: {timezone}") from exc
        try:
            kind = CalendarKind(self.kind)
        except ValueError as exc:
            raise SpecValidationError(
                "calendar kind must be always_open, exchange, or custom_weekly"
            ) from exc
        object.__setattr__(self, "kind", kind)


class EventOrderPolicy(StrEnum):
    """Supported deterministic event-order policy identifiers."""

    CANDLE_EVENT_ORDER_V1 = "candle_event_order_v1"


@dataclass(frozen=True)
class ExecutionPolicySpec:
    """Required event-order declaration for one backtest run."""

    event_order: EventOrderPolicy
    orders: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        try:
            event_order = EventOrderPolicy(self.event_order)
        except Exception as exc:
            raise SpecValidationError(
                "execution_policy event_order must be candle_event_order_v1"
            ) from exc
        object.__setattr__(self, "event_order", event_order)
        if self.orders is not None:
            orders = _require_mapping(self.orders, "execution_policy orders")
            _validate_mapping_fields(
                orders,
                "execution_policy orders",
                required={"order_type", "timeout_seconds"},
                optional={"time_in_force"},
            )
            order_type = orders.get("order_type")
            if order_type not in {"MARKET", "LIMIT"}:
                raise SpecValidationError(
                    "execution_policy orders order_type must be MARKET or LIMIT"
                )
            if order_type == "LIMIT" and orders.get("time_in_force") is None:
                raise SpecValidationError("execution_policy LIMIT orders require time_in_force")
            if order_type == "MARKET" and "time_in_force" in orders:
                raise SpecValidationError(
                    "execution_policy MARKET orders must not state time_in_force"
                )
            if orders.get("time_in_force") not in {
                None,
                "GTC",
                "IOC",
                "FOK",
                "GTD",
                "POST_ONLY",
                "RPI",
                "DAY",
            }:
                raise SpecValidationError("execution_policy orders has unknown time_in_force")
            timeout = orders.get("timeout_seconds")
            if type(timeout) is not int or timeout < 1:
                raise SpecValidationError(
                    "execution_policy orders timeout_seconds must be a positive integer"
                )
            object.__setattr__(self, "orders", _freeze_mapping(orders))


class MarkPolicy(StrEnum):
    """Supported conservative mark-resolution policies."""

    POSITION_WORST = "position_worst"
    UNDERLYING_NETTING = "underlying_netting"


@dataclass(frozen=True)
class MarkPolicySpec:
    """Required mark-resolution declaration for one backtest run."""

    policy: MarkPolicy

    def __post_init__(self) -> None:
        try:
            policy = MarkPolicy(self.policy)
        except Exception as exc:
            raise SpecValidationError(
                "mark_policy policy must be position_worst or underlying_netting"
            ) from exc
        object.__setattr__(self, "policy", policy)


@dataclass(frozen=True)
class LiquidationPolicySpec:
    """Explicit maintenance-margin assumption for liquidation decisions."""

    maintenance_margin_rate: int | float

    def __post_init__(self) -> None:
        rate = _require_finite_number(
            self.maintenance_margin_rate,
            "liquidation_policy maintenance_margin_rate",
        )
        if rate < 0:
            raise SpecValidationError(
                "liquidation_policy maintenance_margin_rate must not be negative"
            )
        if rate >= 1:
            raise SpecValidationError(
                "liquidation_policy maintenance_margin_rate must be less than one"
            )


def _empty_mapping() -> Mapping[str, Any]:
    return MappingProxyType({})


@dataclass(frozen=True)
class StrategyConfig:
    """Resolved immutable strategy config payload."""

    payload: Mapping[str, Any]

    def __post_init__(self) -> None:
        payload = _require_mapping(self.payload, "strategy payload")
        object.__setattr__(self, "payload", _freeze_mapping(payload))


@dataclass(frozen=True, slots=True)
class SpecProvenance:
    """What a run declares it used, for the manifest to check it covered.

    Two tuples rather than the spec itself, because a run artifact's provenance
    question is the same for every engine -- "is every strategy and every data
    input fingerprinted?" -- while what a strategy or a data input *is* differs.
    A candle run's data ids are its instruments; an allocation run's are its
    universe.
    """

    strategy_ids: tuple[Any, ...]
    """As the spec declared them, before anyone has checked they are usable.

    Not `tuple[str, ...]`, because that would be a claim this type cannot make:
    a payload may carry no id at all. The manifest checks each one and names
    the problem, and coercing here would turn a missing id into the string
    `"None"` -- which passes that check and then fails later as a coverage
    mismatch, pointing at the wrong thing.
    """

    data_ids: tuple[str, ...]


@runtime_checkable
class RunSpec(Protocol):
    """What a run artifact's manifest needs from whatever specified the run.

    Deliberately a handful of answers and not a base class. `BacktestSpec` is a
    large resolved configuration and an allocation run has nothing like it;
    what the manifest does with a spec is fingerprint it, snapshot it into the
    artifact, ask what it owes provenance for, and ask what currency its numbers
    are in.
    """

    def fingerprint(self) -> str: ...

    def snapshot(self) -> Mapping[str, Any]: ...

    def copy(self) -> RunSpec: ...

    @property
    def reporting_currency(self) -> str:
        """The currency this run's numbers are in.

        A read-only property rather than a bare annotation: one spec carries it
        as a field and the other derives it, and a Protocol *variable* is taken
        to be settable, which a derived one is not. Declared this way both
        satisfy it.
        """
        ...

    def provenance(self) -> SpecProvenance: ...


@dataclass(frozen=True, eq=False)
class BacktestSpec:
    """Resolved immutable backtest run specification."""

    __hash__: ClassVar[None] = None  # type: ignore[assignment]

    strategies: tuple[StrategyConfig, ...]
    account: AccountSpec | Mapping[str, Any]
    instruments: Sequence[InstrumentSpec | Mapping[str, Any]]
    cost_model: CostModelSpec | Mapping[str, Any]
    execution_policy: ExecutionPolicySpec | Mapping[str, Any]
    mark_policy: MarkPolicySpec | Mapping[str, Any]
    liquidation_policy: LiquidationPolicySpec | Mapping[str, Any]
    #: Which sessions this run walks, resolved from the calendar each strategy
    #: declares. Derived rather than stated: a document states it per strategy,
    #: and a spec built without one trades around the clock -- the same answer
    #: the document default gives.
    calendar: TradingCalendarSpec | Mapping[str, Any] | str = "always_open"
    data: Mapping[str, Any] = field(default_factory=_empty_mapping)
    workspace: Mapping[str, Any] = field(default_factory=_empty_mapping)
    # Document provenance is separate from the resolved run specification: it
    # must not change the spec fingerprint when the schedule values are equal.
    schedule_sources: Mapping[str, Mapping[str, str | None]] = field(
        default_factory=_empty_mapping, compare=False, repr=False
    )

    # Canonical memberships preserve each file's selector cohort after
    # composition. Discovery receipts additionally record its local inputs.
    universe_sources: Mapping[str, Any] = field(default_factory=_empty_mapping)
    universe_membership: Mapping[str, Sequence[str]] = field(default_factory=_empty_mapping)

    def __post_init__(self) -> None:
        strategy_values = _require_sequence(self.strategies, "strategies")
        object.__setattr__(
            self,
            "strategies",
            tuple(
                _coerce_strategy_config(strategy, "strategies item") for strategy in strategy_values
            ),
        )
        _validate_strategy_ids_are_unique(self.strategies)
        if not self.strategies:
            raise SpecValidationError("strategies must contain at least one strategy")
        object.__setattr__(self, "account", _coerce_account(self.account, "account"))
        instrument_values = _require_sequence(self.instruments, "instruments")
        object.__setattr__(
            self,
            "instruments",
            tuple(
                _coerce_instrument(instrument, "instruments item")
                for instrument in instrument_values
            ),
        )
        if not self.instruments:
            raise SpecValidationError("instruments must contain at least one instrument")
        instruments = cast(tuple[InstrumentSpec, ...], self.instruments)
        ids = [instrument.id for instrument in instruments]
        if len(ids) != len(set(ids)):
            raise SpecValidationError("duplicate instrument id")
        _validate_strategy_instrument_ids(self.strategies, set(ids))
        object.__setattr__(self, "cost_model", _coerce_cost_model(self.cost_model, "cost_model"))
        for strategy in self.strategies:
            strategy_id = strategy.payload.get("id", "?")
            if "cost_model" in strategy.payload:
                _coerce_cost_model(
                    strategy.payload["cost_model"],
                    f"strategy {strategy_id!r} cost_model",
                )
        object.__setattr__(self, "calendar", _coerce_calendar(self.calendar, "calendar"))
        object.__setattr__(
            self,
            "execution_policy",
            _coerce_execution_policy(self.execution_policy, "execution_policy"),
        )
        object.__setattr__(
            self,
            "mark_policy",
            _coerce_mark_policy(self.mark_policy, "mark_policy"),
        )
        object.__setattr__(
            self,
            "liquidation_policy",
            _coerce_liquidation_policy(self.liquidation_policy, "liquidation_policy"),
        )
        _validate_risk_policy_compatibility(
            cast(AccountSpec, self.account),
            cast(MarkPolicySpec, self.mark_policy),
            cast(LiquidationPolicySpec, self.liquidation_policy),
        )
        _validate_settlement_currencies(cast(AccountSpec, self.account), instruments)
        for name in _OPAQUE_PROFILE_FIELDS:
            value = _require_mapping(getattr(self, name), name)
            object.__setattr__(self, name, _freeze_mapping(value))
        object.__setattr__(self, "schedule_sources", _freeze_mapping(self.schedule_sources))
        sources = _require_mapping(self.universe_sources, "universe_sources")
        _validate_universe_sources(sources, self.strategies, set(ids), self.data)
        object.__setattr__(self, "universe_sources", _freeze_mapping(sources))
        memberships = _require_mapping(self.universe_membership, "universe_membership")
        payloads = {strategy.payload.get("id"): strategy.payload for strategy in self.strategies}
        for strategy_id, members in memberships.items():
            label = f"universe_membership.{strategy_id}"
            payload = payloads.get(strategy_id)
            if payload is None or "instrument_universe" not in payload:
                raise SpecValidationError(f"{label} must name a historical selector strategy")
            members = _require_sequence(members, label)
            for member in members:
                _require_nonempty_string(member, f"{label} instrument id")
            if not members or len(members) != len(set(members)) or not set(members) <= set(ids):
                raise SpecValidationError(f"{label} requires unique resolved instrument ids")
            if strategy_id in sources and set(members) != set(sources[strategy_id]["files"]):
                raise SpecValidationError(f"{label} conflicts with universe_sources files")
        object.__setattr__(self, "universe_membership", _freeze_mapping(memberships))
        self._canonical_snapshot()

    def fingerprint(self) -> str:
        """Return a deterministic fingerprint of the resolved spec."""

        return hashlib.sha256(self.canonical_json_bytes()).hexdigest()

    def snapshot(self) -> Mapping[str, Any]:
        """Return a detached immutable canonical snapshot of this resolved spec."""

        return _freeze_mapping(self._canonical_snapshot())

    def canonical_json_bytes(self) -> bytes:
        """Return the exact canonical bytes used by snapshots and fingerprints."""

        return spec_canonical_json_bytes(self._canonical_snapshot())

    def copy(self) -> BacktestSpec:
        """Rehydrate an exact detached copy from this spec's owned snapshot schema."""

        return BacktestSpec(**self.snapshot(), schedule_sources=self.schedule_sources)

    def cost_model_for(self, strategy_id: str) -> CostModelSpec:
        """Return the execution costs owned by one strategy.

        A source document may keep one run-level default because it normally
        describes one strategy.  A deployment-assembled document can override
        that default on each strategy so unlike strategies still backtest with
        the costs they declared before being combined.
        """

        for strategy in self.strategies:
            if strategy.payload.get("id") != strategy_id:
                continue
            value = strategy.payload.get("cost_model")
            if value is None:
                return cast(CostModelSpec, self.cost_model)
            return _coerce_cost_model(value, f"strategy {strategy_id!r} cost_model")
        raise SpecValidationError(f"unknown strategy id for cost model: {strategy_id}")

    @property
    def reporting_currency(self) -> str:
        """The currency this run's numbers are in.

        Asked of the spec rather than read off `account.settlement_currency` by
        a caller. The reader used to reach through the spec's own data model for
        it, which only works while every run is a candle run -- the same reach
        `SpecProvenance` removed from the coverage check.
        """

        return cast(AccountSpec, self.account).settlement_currency

    def provenance(self) -> SpecProvenance:
        """The strategies and instruments this run must carry fingerprints for."""

        return SpecProvenance(
            # Not coerced with `str()` -- see `SpecProvenance.strategy_ids`.
            strategy_ids=tuple(strategy.payload.get("id") for strategy in self.strategies),
            data_ids=tuple(
                instrument.id for instrument in cast(tuple[InstrumentSpec, ...], self.instruments)
            ),
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, BacktestSpec):
            return NotImplemented
        return self.canonical_json_bytes() == other.canonical_json_bytes()

    def _canonical_json_bytes(self) -> bytes:
        return self.canonical_json_bytes()

    def _canonical_snapshot(self) -> dict[str, object]:
        try:
            value = _canonicalize_json_numbers(_to_plain(self))
        except RecursionError as exc:
            raise SpecValidationError(
                f"resolved spec nesting exceeds maximum depth {MAX_NESTING_DEPTH}"
            ) from exc
        if not isinstance(value, dict):  # BacktestSpec always resolves to a root object.
            raise AssertionError("canonical BacktestSpec snapshot must be an object")
        return value


def _validate_container_nesting(value: object, parent_depth: int = 0) -> None:
    if not isinstance(value, (Mapping, list, tuple)):
        return
    container_depth = parent_depth + 1
    _require_nesting_depth(container_depth)
    items = value.values() if isinstance(value, Mapping) else value
    for item in items:
        _validate_container_nesting(item, container_depth)


def _coerce_margin(value: object, label: str) -> MarginSpec:
    if isinstance(value, MarginSpec):
        return value
    mapping = _require_mapping(value, label)
    _validate_mapping_fields(
        mapping,
        label,
        required={"policy"},
        optional={"max_leverage", "short_enabled"},
    )
    if mapping.get("policy") == MarginPolicy.CASH and mapping.get("max_leverage", 1) is None:
        raise SpecValidationError("cash margin max_leverage must be 1 when stated")
    if "short_enabled" in mapping and mapping["short_enabled"] is None:
        raise SpecValidationError("margin short_enabled must be a boolean when stated")
    return MarginSpec(
        policy=mapping["policy"],
        max_leverage=mapping.get("max_leverage"),
        short_enabled=mapping.get("short_enabled"),
    )


def _coerce_fx_rate(value: object, label: str) -> FxRateSpec:
    if isinstance(value, FxRateSpec):
        return value
    mapping = _require_mapping(value, label)
    _validate_mapping_fields(
        mapping,
        label,
        required={"from_currency", "to_currency", "series"},
        optional={"max_age_seconds"},
    )
    return FxRateSpec(
        from_currency=mapping["from_currency"],
        to_currency=mapping["to_currency"],
        series=mapping["series"],
        max_age_seconds=mapping.get("max_age_seconds", 604800),
    )


def _coerce_fixed_fx_rate(value: object, label: str) -> FixedFxRateSpec:
    if isinstance(value, FixedFxRateSpec):
        return value
    mapping = _require_mapping(value, label)
    _validate_mapping_fields(mapping, label, required={"from_currency", "to_currency", "rate"})
    return FixedFxRateSpec(
        from_currency=mapping["from_currency"],
        to_currency=mapping["to_currency"],
        rate=mapping["rate"],
    )


def _coerce_fx_conversion(value: object, label: str) -> FxConversionSpec:
    if isinstance(value, FxConversionSpec):
        return value
    mapping = _require_mapping(value, label)
    _validate_mapping_fields(mapping, label, required={"model", "rates"})
    rates = _require_sequence(mapping["rates"], f"{label} rates")
    return FxConversionSpec(
        model=mapping["model"],
        rates=tuple(rates),
    )


def _coerce_account(value: object, label: str) -> AccountSpec:
    if isinstance(value, AccountSpec):
        return value
    mapping = _require_mapping(value, label)
    _validate_mapping_fields(
        mapping,
        label,
        required={"settlement_currency", "initial_cash", "margin"},
        optional={"fx_conversion"},
    )
    return AccountSpec(
        settlement_currency=mapping["settlement_currency"],
        initial_cash=mapping["initial_cash"],
        margin=mapping["margin"],
        fx_conversion=mapping.get("fx_conversion"),
    )


def _coerce_instrument(value: object, label: str) -> InstrumentSpec:
    if isinstance(value, InstrumentSpec):
        return value
    if isinstance(value, str):
        return _derive_instrument_from_id(value, label)
    mapping = _require_mapping(value, label)
    _validate_mapping_fields(
        mapping,
        label,
        required={"id", "currency", "settlement_currency", "type"},
        optional={"multiplier", "quantity_step", "min_quantity", "min_notional", "rule_history"},
    )
    return InstrumentSpec(
        id=mapping["id"],
        currency=mapping["currency"],
        settlement_currency=mapping["settlement_currency"],
        instrument_type=mapping["type"],
        multiplier=mapping.get("multiplier"),
        quantity_step=mapping.get("quantity_step"),
        min_quantity=mapping.get("min_quantity"),
        min_notional=mapping.get("min_notional"),
        rule_history=mapping.get("rule_history", ()),
    )


def _coerce_rule_entry(value: object, label: str) -> InstrumentRuleEntry:
    if isinstance(value, InstrumentRuleEntry):
        return value
    mapping = _require_mapping(value, label)
    _validate_mapping_fields(
        mapping,
        label,
        required={"effective_from", "observed_at"},
        optional=set(_RULE_FIELDS),
    )
    for name in ("effective_from", "observed_at"):
        _require_nonempty_string(mapping[name], f"{label} {name}")
    return InstrumentRuleEntry(**mapping)


def _derive_instrument_from_id(instrument_id: str, label: str) -> InstrumentSpec:
    """Resolve a bare freqtrade-style id into full instrument metadata.

    Only the id's own grammar is trusted: BASE is the currency, QUOTE (or the
    settlement suffix, which must repeat it) is the settlement currency, and a
    settlement suffix is what makes it a perpetual rather than spot. Anything
    the id cannot state -- a non-unit multiplier, a currency that is not the
    id's base -- has no shorthand and must use the full object form instead.
    """

    match = _CANONICAL_INSTRUMENT_ID.match(instrument_id)
    if match is None:
        raise SpecValidationError(
            f"{label} bare instrument id {instrument_id!r} must be canonical "
            "BASE/QUOTE or BASE/QUOTE:QUOTE, with QUOTE an uppercase alphanumeric "
            "currency code; use the full instrument object to state an id outside "
            "that form or to declare currency, type, or multiplier explicitly"
        )
    quote = match.group("quote")
    settlement = match.group("settlement")
    if settlement is not None and settlement != quote:
        raise SpecValidationError(
            f"{label} bare instrument id {instrument_id!r} settlement suffix must "
            "repeat the quote currency"
        )
    instrument_type = InstrumentType.PERPETUAL if settlement is not None else InstrumentType.SPOT
    return InstrumentSpec(
        id=instrument_id,
        currency=match.group("base"),
        settlement_currency=quote,
        instrument_type=instrument_type,
    )


def _coerce_cost_component(value: object, label: str) -> CostComponentSpec:
    """Accept either the explicit component object or its scalar shorthand.

    The shorthand states only the rate, because the enabled model is not a
    choice: an enabled component is always proportional here, so a bare number
    already says everything the verbose form's ``model``/``enabled`` pair would.
    ``False`` is the disabled component; there is no shorthand for an enabled
    component at rate zero, since that is indistinguishable from disabled.
    """

    if isinstance(value, CostComponentSpec):
        return value
    if isinstance(value, bool):
        if value:
            raise SpecValidationError(
                f"{label} shorthand does not accept true; state a numeric rate to enable, "
                "or the full object to declare a model explicitly"
            )
        return CostComponentSpec(enabled=False, model="none", rate=0)
    if isinstance(value, (int, float)):
        return CostComponentSpec(enabled=True, model="proportional", rate=value)
    mapping = _require_mapping(value, label)
    _validate_mapping_fields(mapping, label, required={"enabled", "model", "rate"})
    return CostComponentSpec(
        enabled=mapping["enabled"],
        model=mapping["model"],
        rate=mapping["rate"],
    )


def _coerce_funding_cost(value: object, label: str) -> FundingCostSpec:
    if isinstance(value, FundingCostSpec):
        return value
    if isinstance(value, bool):
        return FundingCostSpec(enabled=value)
    mapping = _require_mapping(value, label)
    _validate_mapping_fields(mapping, label, required={"enabled"})
    return FundingCostSpec(enabled=mapping["enabled"])


def _coerce_cost_model(value: object, label: str) -> CostModelSpec:
    if isinstance(value, CostModelSpec):
        return value
    mapping = _require_mapping(value, label)
    _validate_mapping_fields(
        mapping,
        label,
        required={"commission", "slippage", "funding"},
        optional={"maker_commission"},
    )
    return CostModelSpec(
        commission=_coerce_cost_component(mapping["commission"], "cost_model commission"),
        maker_commission=_coerce_cost_component(
            mapping["maker_commission"], "cost_model maker_commission"
        )
        if "maker_commission" in mapping
        else None,
        slippage=_coerce_cost_component(mapping["slippage"], "cost_model slippage"),
        funding=_coerce_funding_cost(mapping["funding"], "cost_model funding"),
    )


def _coerce_calendar(value: object, label: str) -> TradingCalendarSpec:
    if isinstance(value, TradingCalendarSpec):
        return value
    if type(value) is str:
        from ohlryn.calendar import get_calendar

        try:
            calendar = get_calendar(value)
        except ValueError as exc:
            raise SpecValidationError(str(exc)) from exc
        return TradingCalendarSpec(
            id=calendar.id.value,
            kind=calendar.kind,
            version=calendar.version,
            timezone=calendar.timezone.key,
        )
    mapping = _require_mapping(value, label)
    _validate_mapping_fields(
        mapping,
        label,
        required={"id", "kind", "version", "timezone"},
    )
    return TradingCalendarSpec(
        id=mapping["id"],
        kind=mapping["kind"],
        version=mapping["version"],
        timezone=mapping["timezone"],
    )


def _coerce_execution_policy(value: object, label: str) -> ExecutionPolicySpec:
    """The event order this run resolves under, which has one legal value.

    Left unstated it is that value. Demanding it made an author type a word
    they could not choose, and the resolved spec still records it -- so a reader
    of the manifest sees the order the run used either way.
    """

    if isinstance(value, ExecutionPolicySpec):
        return value
    mapping = _require_mapping(value, label)
    _validate_mapping_fields(mapping, label, required=set(), optional={"event_order", "orders"})
    return ExecutionPolicySpec(
        event_order=mapping.get("event_order", EventOrderPolicy.CANDLE_EVENT_ORDER_V1),
        orders=mapping.get("orders"),
    )


def _coerce_mark_policy(value: object, label: str) -> MarkPolicySpec:
    if isinstance(value, MarkPolicySpec):
        return value
    if isinstance(value, str):
        return MarkPolicySpec(policy=cast(MarkPolicy, value))
    mapping = _require_mapping(value, label)
    _validate_mapping_fields(mapping, label, required={"policy"})
    return MarkPolicySpec(policy=mapping["policy"])


def _coerce_liquidation_policy(value: object, label: str) -> LiquidationPolicySpec:
    if isinstance(value, LiquidationPolicySpec):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return LiquidationPolicySpec(maintenance_margin_rate=value)
    mapping = _require_mapping(value, label)
    _validate_mapping_fields(mapping, label, required={"maintenance_margin_rate"})
    return LiquidationPolicySpec(maintenance_margin_rate=mapping["maintenance_margin_rate"])


def _validate_risk_policy_compatibility(
    account: AccountSpec,
    mark_policy: MarkPolicySpec,
    liquidation_policy: LiquidationPolicySpec,
) -> None:
    margin_policy = cast(MarginSpec, account.margin).policy
    mark = mark_policy.policy
    rate = liquidation_policy.maintenance_margin_rate
    if margin_policy is MarginPolicy.CASH:
        if mark is not MarkPolicy.POSITION_WORST:
            raise SpecValidationError("cash margin requires mark_policy position_worst")
        if rate != 0:
            raise SpecValidationError(
                "cash margin requires liquidation maintenance_margin_rate zero"
            )
        return
    if rate <= 0:
        raise SpecValidationError(
            f"{margin_policy.value} margin maintenance_margin_rate must be greater than zero"
        )
    if margin_policy is MarginPolicy.ISOLATED and mark is not MarkPolicy.POSITION_WORST:
        raise SpecValidationError("isolated margin requires mark_policy position_worst")


def _validate_settlement_currencies(
    account: AccountSpec,
    instruments: tuple[InstrumentSpec, ...],
) -> None:
    conversion = account.fx_conversion
    routes = (
        {
            (rate.from_currency, rate.to_currency)
            for rate in cast(FxConversionSpec, conversion).rates
        }
        if conversion is not None
        else set()
    )
    for currency in sorted({item.settlement_currency for item in instruments}):
        if currency == account.settlement_currency:
            continue
        route = (currency, account.settlement_currency)
        if route not in routes:
            raise SpecValidationError(
                "mixed settlement currency requires explicit FX route "
                f"{currency} -> {account.settlement_currency}"
            )


def _validate_universe_sources(
    sources: Mapping[str, Any],
    strategies: tuple[StrategyConfig, ...],
    registry_ids: set[str],
    data: Mapping[str, Any],
) -> None:
    payloads = {strategy.payload.get("id"): strategy.payload for strategy in strategies}
    for strategy_id, receipt in sources.items():
        label = f"universe_sources.{strategy_id}"
        payload = payloads.get(strategy_id)
        if payload is None or "instrument_universe" not in payload or "instrument_ids" in payload:
            raise SpecValidationError(f"{label} must name a historical selector strategy")
        receipt = _require_mapping(receipt, label)
        fields = {"basis", "exchange", "quote", "timeframe", "files"}
        basis = receipt.get("basis")
        if basis in {"local-classified-candle-files-v2", "local-asset-class-candle-files-v3"}:
            fields |= {"classification", "excluded"}
            if basis == "local-asset-class-candle-files-v3":
                fields.add("asset_classes")
        elif basis != "local-candle-files-v1":
            raise SpecValidationError(f"{label}.basis is unsupported")
        if set(receipt) != fields:
            raise SpecValidationError(f"{label} requires {sorted(fields)}")
        for name in ("exchange", "quote", "timeframe"):
            _require_nonempty_string(receipt[name], f"{label}.{name}")
        selector = _require_mapping(payload["instrument_universe"], f"{label} selector")
        from ohlryn.instrument_classification import parse_asset_classes

        try:
            requested_classes = parse_asset_classes(selector.get("asset_classes", ("crypto",)))
        except ValueError as exc:
            raise SpecValidationError(f"{label}: {exc}") from exc
        if basis != "local-asset-class-candle-files-v3" and requested_classes != ("crypto",):
            raise SpecValidationError(
                f"{label}: legacy receipt cannot attest asset_classes opt-in; "
                "re-resolve the selector from preserved inputs"
            )
        expected = {
            "exchange": payload.get("data", data).get("exchange"),
            "quote": selector.get("quote"),
            "timeframe": payload.get("timeframe"),
        }
        for name, value in expected.items():
            if receipt[name] != value:
                raise SpecValidationError(f"{label}.{name} conflicts with the strategy")
        files = _require_mapping(receipt["files"], f"{label}.files")
        if not files or not set(files) <= registry_ids:
            raise SpecValidationError(f"{label}.files must name non-empty resolved instruments")
        if basis in {"local-classified-candle-files-v2", "local-asset-class-candle-files-v3"}:
            classification = _require_mapping(receipt["classification"], f"{label}.classification")
            asset_classes: tuple[str, ...] = ("crypto",)
            if basis == "local-asset-class-candle-files-v3":
                try:
                    asset_classes = parse_asset_classes(receipt["asset_classes"])
                except ValueError as exc:
                    raise SpecValidationError(f"{label}: {exc}") from exc
                if asset_classes != requested_classes:
                    raise SpecValidationError(f"{label}.asset_classes conflicts with the strategy")
            expected_basis = (
                "binance-asset-class-v2"
                if basis == "local-asset-class-candle-files-v3"
                else "binance-product-class-v1"
            )
            if classification.get("basis") != expected_basis:
                raise SpecValidationError(f"{label}.classification.basis is unsupported")
            snapshots = _require_sequence(classification.get("snapshots"), f"{label}.snapshots")
            fingerprints: set[str] = set()
            for item in snapshots:
                item = _require_mapping(item, f"{label} snapshot")
                for field in ("path", "fingerprint", "observed_at"):
                    _require_nonempty_string(item.get(field), f"{label} snapshot {field}")
                fingerprints.add(item["fingerprint"])
            observations = _require_mapping(
                classification.get("instruments"), f"{label} classifications"
            )
            excluded = _require_sequence(receipt["excluded"], f"{label}.excluded")
            for pair in (*files, *excluded):
                entry = _require_mapping(observations.get(pair), f"{label} classification {pair}")
                product_class = _require_nonempty_string(
                    entry.get("class"), f"{label} classification {pair} class"
                )
                if basis == "local-asset-class-candle-files-v3":
                    if pair in files:
                        valid_class = product_class in asset_classes
                    else:
                        valid_class = (
                            product_class in {"crypto", "equity", "commodity", "other"}
                            and product_class not in asset_classes
                        )
                else:
                    valid_class = product_class == ("crypto" if pair in files else "other")
                evidence = _require_sequence(entry.get("snapshots"), f"{label} evidence {pair}")
                if not valid_class or not evidence or not set(evidence) <= fingerprints:
                    raise SpecValidationError(
                        f"{label} classification evidence conflicts for {pair}"
                    )
        for instrument_id, paths in files.items():
            paths = _require_sequence(paths, f"{label}.files.{instrument_id}")
            if not paths:
                raise SpecValidationError(f"{label}.files.{instrument_id} requires candle paths")
            for path in paths:
                _require_nonempty_string(path, f"{label}.files.{instrument_id} path")


def _validate_strategy_instrument_ids(
    strategies: tuple[StrategyConfig, ...],
    registry_ids: set[str],
) -> None:
    for strategy in strategies:
        if "instrument_ids" not in strategy.payload:
            continue
        instrument_ids = _require_sequence(
            strategy.payload["instrument_ids"],
            "strategy instrument_ids",
        )
        for instrument_id in instrument_ids:
            _require_nonempty_string(instrument_id, "strategy instrument_ids item")
        if len(instrument_ids) != len(set(instrument_ids)):
            raise SpecValidationError("strategy instrument_ids contains a duplicate")
        unknown = sorted(set(instrument_ids) - registry_ids)
        if unknown:
            raise SpecValidationError(f"strategy references unknown instrument id: {unknown[0]}")


def _validate_strategy_ids_are_unique(strategies: tuple[StrategyConfig, ...]) -> None:
    seen: set[str] = set()
    for strategy in strategies:
        strategy_id = strategy.payload.get("id")
        if type(strategy_id) is not str:
            continue
        if strategy_id in seen:
            raise SpecValidationError(f"duplicate strategy id: {strategy_id}")
        seen.add(strategy_id)


def _coerce_strategy_config(value: object, label: str) -> StrategyConfig:
    if isinstance(value, StrategyConfig):
        return value
    if isinstance(value, Mapping):
        return StrategyConfig(value)
    raise SpecValidationError(f"{label} must be an object")


def _freeze_mapping(
    value: Mapping[str, Any],
    active_containers: set[int] | None = None,
    container_depth: int = 1,
) -> Mapping[str, Any]:
    _require_nesting_depth(container_depth)
    active = active_containers if active_containers is not None else set()
    _enter_container(value, active)
    try:
        frozen: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise SpecValidationError("resolved spec object keys must be strings")
            frozen[key] = _freeze(item, active, container_depth)
        return MappingProxyType(frozen)
    finally:
        active.remove(id(value))


def _freeze(
    value: object,
    active_containers: set[int] | None = None,
    parent_depth: int = 0,
) -> object:
    active = active_containers if active_containers is not None else set()
    if type(value) is float and not math.isfinite(value):
        raise SpecValidationError("resolved spec values must contain only finite numbers")
    if isinstance(value, Mapping):
        return _freeze_mapping(value, active, parent_depth + 1)
    if isinstance(value, (list, tuple)):
        container_depth = parent_depth + 1
        _require_nesting_depth(container_depth)
        _enter_container(value, active)
        try:
            return tuple(_freeze(item, active, container_depth) for item in value)
        finally:
            active.remove(id(value))
    if type(value) is int:
        return _require_bounded_integer(value, "resolved spec integer")
    if value is None or type(value) in (bool, str, float):
        return value
    raise SpecValidationError(
        "resolved spec values must be JSON-compatible null, bool, string, number, object, or array"
    )


def _enter_container(value: object, active_containers: set[int]) -> None:
    identity = id(value)
    if identity in active_containers:
        raise SpecValidationError("resolved spec contains a cyclic container")
    active_containers.add(identity)


def _to_plain(value: object) -> object:
    if isinstance(value, BacktestSpec):
        return {
            "account": _to_plain(value.account),
            "instruments": [_to_plain(instrument) for instrument in value.instruments],
            "cost_model": _to_plain(value.cost_model),
            "calendar": _to_plain(value.calendar),
            "execution_policy": _to_plain(value.execution_policy),
            "mark_policy": _to_plain(value.mark_policy),
            "liquidation_policy": _to_plain(value.liquidation_policy),
            "data": _to_plain(value.data),
            "workspace": _to_plain(value.workspace),
            "strategies": [_to_plain(strategy) for strategy in value.strategies],
            **(
                {"universe_sources": _to_plain(value.universe_sources)}
                if value.universe_sources
                else {}
            ),
            **(
                {"universe_membership": _to_plain(value.universe_membership)}
                if value.universe_membership
                else {}
            ),
        }
    if isinstance(value, StrategyConfig):
        return _to_plain(value.payload)
    if isinstance(value, AccountSpec):
        return {
            "settlement_currency": value.settlement_currency,
            "initial_cash": value.initial_cash,
            "margin": _to_plain(value.margin),
            "fx_conversion": _to_plain(value.fx_conversion),
        }
    if isinstance(value, MarginSpec):
        return {
            "policy": value.policy.value,
            "max_leverage": value.max_leverage,
            "short_enabled": value.short_enabled,
        }
    if isinstance(value, FxConversionSpec):
        return {
            "model": value.model,
            "rates": [_to_plain(rate) for rate in value.rates],
        }
    if isinstance(value, FxRateSpec):
        return {
            "from_currency": value.from_currency,
            "to_currency": value.to_currency,
            "series": value.series,
            **(
                {"max_age_seconds": value.max_age_seconds}
                if value.max_age_seconds != 604800
                else {}
            ),
        }
    if isinstance(value, FixedFxRateSpec):
        return {
            "from_currency": value.from_currency,
            "to_currency": value.to_currency,
            "rate": value.rate,
        }
    if isinstance(value, InstrumentSpec):
        return {
            "id": value.id,
            "currency": value.currency,
            "settlement_currency": value.settlement_currency,
            "type": value.instrument_type.value,
            "multiplier": value.multiplier,
            **{
                name: getattr(value, name)
                for name in _RULE_FIELDS
                if getattr(value, name) is not None
            },
            **(
                {"rule_history": [_to_plain(entry) for entry in value.rule_history]}
                if value.rule_history
                else {}
            ),
        }
    if isinstance(value, InstrumentRuleEntry):
        return {
            "effective_from": value.effective_from.isoformat(),
            "observed_at": value.observed_at.isoformat(),
            **{
                name: getattr(value, name)
                for name in _RULE_FIELDS
                if getattr(value, name) is not None
            },
        }
    if isinstance(value, CostModelSpec):
        return {
            "commission": _to_plain(value.commission),
            **(
                {"maker_commission": _to_plain(value.maker_commission)}
                if value.maker_commission is not None
                else {}
            ),
            "slippage": _to_plain(value.slippage),
            "funding": _to_plain(value.funding),
        }
    if isinstance(value, CostComponentSpec):
        return {"enabled": value.enabled, "model": value.model, "rate": value.rate}
    if isinstance(value, FundingCostSpec):
        return {"enabled": value.enabled}
    if isinstance(value, TradingCalendarSpec):
        return {
            "id": value.id,
            "kind": value.kind.value,
            "version": value.version,
            "timezone": value.timezone,
        }
    if isinstance(value, ExecutionPolicySpec):
        return {
            "event_order": value.event_order.value,
            **({"orders": _to_plain(value.orders)} if value.orders is not None else {}),
        }
    if isinstance(value, MarkPolicySpec):
        return {"policy": value.policy.value}
    if isinstance(value, LiquidationPolicySpec):
        return {"maintenance_margin_rate": value.maintenance_margin_rate}
    if value is None:
        return None
    if isinstance(value, Mapping):
        return {key: _to_plain(item) for key, item in value.items()}
    if isinstance(value, tuple | list):
        return [_to_plain(item) for item in value]
    return value


def _canonicalize_json_numbers(value: object, parent_depth: int = 0) -> object:
    if isinstance(value, Mapping):
        container_depth = parent_depth + 1
        _require_nesting_depth(container_depth)
        return {
            _require_exact_utf8_string(key, "resolved spec object key"): _canonicalize_json_numbers(
                item, container_depth
            )
            for key, item in value.items()
        }
    if isinstance(value, tuple | list):
        container_depth = parent_depth + 1
        _require_nesting_depth(container_depth)
        return [_canonicalize_json_numbers(item, container_depth) for item in value]
    if type(value) is int:
        return _require_bounded_integer(value, "fingerprint integer")
    if type(value) is float:
        if not math.isfinite(value):
            raise SpecValidationError("fingerprint values must contain only finite numbers")
        if value.is_integer():
            return _require_bounded_integer(int(value), "fingerprint integer")
    if type(value) is str:
        return _require_exact_utf8_string(value, "resolved spec string")
    return value


__all__ = [
    "MAX_INTEGER_DIGITS",
    "MAX_NESTING_DEPTH",
    "AccountSpec",
    "BacktestSpec",
    "CalendarKind",
    "CostComponentSpec",
    "CostModelSpec",
    "FundingCostSpec",
    "EventOrderPolicy",
    "ExecutionPolicySpec",
    "FixedFxRateSpec",
    "FxConversionSpec",
    "FxRateSpec",
    "InstrumentSpec",
    "LiquidationPolicySpec",
    "MarkPolicy",
    "RunSpec",
    "SpecProvenance",
    "freeze_spec_mapping",
    "spec_canonical_json_bytes",
    "plain_spec_mapping",
    "MarkPolicySpec",
    "MarginPolicy",
    "MarginSpec",
    "SpecValidationError",
    "StrategyConfig",
    "TradingCalendarSpec",
]


def spec_canonical_json_bytes(value: object) -> bytes:
    """The one byte form a run spec is fingerprinted from.

    One function because a second spelling of "canonical" gives two digests for
    one document, and there was one: `AllocationSpec` reached for
    `reporting.canonical_json_bytes`, which appends a newline and passes
    `ensure_ascii=False`. A spec fingerprinted through that one and verified
    through this one disagrees by a byte.

    The reader depends on this being a function of the payload alone. That is
    what lets it check a stored fingerprint against stored bytes without
    reviving the spec into whichever class wrote it -- and therefore without
    needing to know which class that was.
    """

    try:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    except SpecValidationError:
        raise
    except (TypeError, ValueError) as exc:
        raise SpecValidationError("fingerprint JSON serialization failed") from exc


def freeze_spec_mapping(value: Mapping[str, Any]) -> Mapping[str, Any]:
    """Deep-freeze a mapping a spec will fingerprint, for specs outside this module.

    `AllocationSpec` owes the same promise `BacktestSpec` does -- that the digest
    describes a mapping nobody can move afterwards, at any depth -- and it lives
    in another package, so it gets a name instead of reaching past the
    underscore. Pair it with `plain_spec_mapping`: what this returns is read-only
    all the way down, which is what a stored field wants and what `json` refuses.
    """

    return _freeze_mapping(value)


def plain_spec_mapping(value: Mapping[str, Any]) -> dict[str, Any]:
    """The same mapping as plain JSON types, which is what a snapshot carries.

    `BacktestSpec` keeps the same two forms for the same reason: the frozen one
    is the field, and this one is what gets digested and written into the
    artifact.
    """

    plain = _to_plain(value)
    if not isinstance(plain, dict):  # A mapping always resolves to an object.
        raise AssertionError("a spec mapping must resolve to an object")
    return plain
