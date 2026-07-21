from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone

import pytest

from ohlryn.backtest import CostComponentSpec, CostModelSpec
from ohlryn.models.trade import PositionEffect, PositionSide


def _cost_model(
    *,
    commission_rate: int | float = 0.001,
    slippage_rate: int | float = 0.01,
    funding_rate: int | float = 0.002,
    funding_enabled: bool = True,
) -> CostModelSpec:
    return CostModelSpec(
        commission=CostComponentSpec(
            enabled=True,
            model="proportional",
            rate=commission_rate,
        ),
        slippage=CostComponentSpec(
            enabled=True,
            model="proportional",
            rate=slippage_rate,
        ),
        funding=CostComponentSpec(
            enabled=funding_enabled,
            model="fixed_rate" if funding_enabled else "none",
            rate=funding_rate if funding_enabled else 0,
        ),
    )


def _zero_cost_model() -> CostModelSpec:
    return CostModelSpec(
        commission=CostComponentSpec(enabled=False, model="none", rate=0),
        slippage=CostComponentSpec(enabled=False, model="none", rate=0),
        funding=CostComponentSpec(enabled=False, model="none", rate=0),
    )


@pytest.mark.parametrize(
    ("side", "effect", "execution_price", "execution_notional", "commission"),
    [
        (PositionSide.LONG, PositionEffect.OPEN, 101, 606, 0.606),
        (PositionSide.LONG, PositionEffect.CLOSE, 99, 594, 0.594),
        (PositionSide.SHORT, PositionEffect.OPEN, 99, 594, 0.594),
        (PositionSide.SHORT, PositionEffect.CLOSE, 101, 606, 0.606),
        (PositionSide.LONG, PositionEffect.ADD, 101, 606, 0.606),
        (PositionSide.LONG, PositionEffect.REDUCE, 99, 594, 0.594),
        (PositionSide.SHORT, PositionEffect.ADD, 99, 594, 0.594),
        (PositionSide.SHORT, PositionEffect.REDUCE, 101, 606, 0.606),
    ],
)
def test_fill_cost_golden_buy_sell_direction(
    side: PositionSide,
    effect: PositionEffect,
    execution_price: int | float,
    execution_notional: int | float,
    commission: int | float,
) -> None:
    from ohlryn.backtest import calculate_fill_cost

    result = calculate_fill_cost(
        _cost_model(),
        reference_price=100,
        quantity=2,
        multiplier=3,
        side=side,
        effect=effect,
    )

    assert result.reference_price == 100
    assert result.execution_price == pytest.approx(execution_price)
    assert result.execution_notional == pytest.approx(execution_notional)
    assert result.commission == pytest.approx(commission)
    assert result.slippage == pytest.approx(6)
    assert result.total_cost == pytest.approx(commission + 6)


def test_fill_cost_uses_absolute_price_magnitude_for_negative_prices() -> None:
    from ohlryn.backtest import calculate_fill_cost

    buy = calculate_fill_cost(
        _cost_model(),
        reference_price=-100,
        quantity=2,
        multiplier=3,
        side=PositionSide.LONG,
        effect=PositionEffect.OPEN,
    )
    sell = calculate_fill_cost(
        _cost_model(),
        reference_price=-100,
        quantity=2,
        multiplier=3,
        side=PositionSide.LONG,
        effect=PositionEffect.CLOSE,
    )

    assert buy.execution_price == pytest.approx(-99)
    assert sell.execution_price == pytest.approx(-101)
    assert buy.execution_notional == pytest.approx(594)
    assert sell.execution_notional == pytest.approx(606)
    assert buy.slippage == pytest.approx(6)
    assert sell.slippage == pytest.approx(6)


def test_fill_cost_preserves_signed_commission_rebate() -> None:
    from ohlryn.backtest import calculate_fill_cost

    result = calculate_fill_cost(
        _cost_model(commission_rate=-0.001),
        reference_price=100,
        quantity=1,
        multiplier=1,
        side=PositionSide.LONG,
        effect=PositionEffect.OPEN,
    )

    assert result.commission == pytest.approx(-0.101)
    assert result.slippage == pytest.approx(1)


def test_disabled_fill_cost_components_preserve_reference_price() -> None:
    from ohlryn.backtest import calculate_fill_cost

    result = calculate_fill_cost(
        _zero_cost_model(),
        reference_price=100,
        quantity=2,
        multiplier=3,
        side=PositionSide.LONG,
        effect=PositionEffect.OPEN,
    )

    assert result.execution_price == 100
    assert result.execution_notional == 600
    assert result.commission == 0
    assert result.slippage == 0
    assert result.total_cost == 0


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("reference_price", True),
        ("reference_price", float("inf")),
        ("quantity", True),
        ("quantity", 0),
        ("quantity", -1),
        ("multiplier", 0),
        ("multiplier", float("nan")),
    ],
)
def test_fill_cost_normalizes_invalid_numeric_inputs(field: str, value: object) -> None:
    from ohlryn.backtest import SpecValidationError, calculate_fill_cost

    arguments: dict[str, object] = {
        "reference_price": 100,
        "quantity": 1,
        "multiplier": 1,
        "side": PositionSide.LONG,
        "effect": PositionEffect.OPEN,
    }
    arguments[field] = value

    with pytest.raises(SpecValidationError, match=field):
        calculate_fill_cost(_cost_model(), **arguments)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("field", "value"),
    [("cost_model", None), ("side", "long"), ("effect", "open")],
)
def test_fill_cost_requires_canonical_contract_types(field: str, value: object) -> None:
    from ohlryn.backtest import SpecValidationError, calculate_fill_cost

    arguments: dict[str, object] = {
        "cost_model": _cost_model(),
        "reference_price": 100,
        "quantity": 1,
        "multiplier": 1,
        "side": PositionSide.LONG,
        "effect": PositionEffect.OPEN,
    }
    arguments[field] = value

    with pytest.raises(SpecValidationError, match=field):
        calculate_fill_cost(**arguments)  # type: ignore[arg-type]


def test_fill_cost_rejects_nonfinite_derived_amounts() -> None:
    from ohlryn.backtest import SpecValidationError, calculate_fill_cost

    with pytest.raises(SpecValidationError, match="execution_notional.*finite"):
        calculate_fill_cost(
            _zero_cost_model(),
            reference_price=1e308,
            quantity=1e308,
            multiplier=1,
            side=PositionSide.LONG,
            effect=PositionEffect.OPEN,
        )


@pytest.mark.parametrize(
    ("funding_rate", "side", "expected"),
    [
        (0.002, PositionSide.LONG, 2),
        (0.002, PositionSide.SHORT, -2),
        (-0.002, PositionSide.LONG, -2),
        (-0.002, PositionSide.SHORT, 2),
    ],
)
def test_funding_cost_golden_signs(
    funding_rate: int | float,
    side: PositionSide,
    expected: int | float,
) -> None:
    from ohlryn.backtest import calculate_funding_cost

    amount = calculate_funding_cost(
        _cost_model(funding_rate=funding_rate),
        notional=1_000,
        side=side,
    )

    assert amount == pytest.approx(expected)


@pytest.mark.parametrize("side", [PositionSide.LONG, PositionSide.SHORT])
def test_disabled_funding_cost_is_zero(side: PositionSide) -> None:
    from ohlryn.backtest import calculate_funding_cost

    amount = calculate_funding_cost(
        _cost_model(funding_enabled=False),
        notional=1_000,
        side=side,
    )

    assert amount == 0


@pytest.mark.parametrize("notional", [True, 0, -1, float("inf")])
def test_funding_cost_requires_positive_finite_notional(notional: object) -> None:
    from ohlryn.backtest import SpecValidationError, calculate_funding_cost

    with pytest.raises(SpecValidationError, match="funding notional"):
        calculate_funding_cost(
            _cost_model(),
            notional=notional,
            side=PositionSide.LONG,
        )


def test_funding_cost_requires_canonical_contract_types() -> None:
    from ohlryn.backtest import SpecValidationError, calculate_funding_cost

    with pytest.raises(SpecValidationError, match="cost_model"):
        calculate_funding_cost(None, notional=1, side=PositionSide.LONG)  # type: ignore[arg-type]
    with pytest.raises(SpecValidationError, match="side"):
        calculate_funding_cost(_cost_model(), notional=1, side="long")  # type: ignore[arg-type]


def test_cost_event_is_immutable_normalized_utc_and_signed() -> None:
    from ohlryn.backtest import CostComponent, CostEvent

    event = CostEvent(
        timestamp=datetime(2026, 1, 1, tzinfo=timezone(timedelta(0))),
        application_id="fill-1:commission",
        component="commission",
        amount=-0.25,
    )

    assert {component.value for component in CostComponent} == {
        "commission",
        "slippage",
        "funding",
    }
    assert type(event.timestamp) is datetime
    assert event.timestamp.tzinfo is UTC
    assert event.component is CostComponent.COMMISSION
    assert event.amount == -0.25
    with pytest.raises(FrozenInstanceError):
        event.amount = 0  # type: ignore[misc]


@pytest.mark.parametrize("application_id", [None, "", "   ", 1])
def test_cost_event_rejects_invalid_application_id(application_id: object) -> None:
    from ohlryn.backtest import CostEvent, SpecValidationError

    with pytest.raises(SpecValidationError, match="application_id"):
        CostEvent(
            timestamp=datetime(2026, 1, 1, tzinfo=UTC),
            application_id=application_id,
            component="commission",
            amount=1,
        )


@pytest.mark.parametrize("component", [None, "", "fee", True])
def test_cost_event_rejects_unknown_components(component: object) -> None:
    from ohlryn.backtest import CostEvent, SpecValidationError

    with pytest.raises(SpecValidationError, match="component"):
        CostEvent(
            timestamp=datetime(2026, 1, 1, tzinfo=UTC),
            application_id="cost-1",
            component=component,
            amount=1,
        )


@pytest.mark.parametrize("amount", [True, float("nan"), float("inf"), "1"])
def test_cost_event_rejects_nonfinite_bool_and_non_numeric_amounts(amount: object) -> None:
    from ohlryn.backtest import CostEvent, SpecValidationError

    with pytest.raises(SpecValidationError, match="amount.*finite"):
        CostEvent(
            timestamp=datetime(2026, 1, 1, tzinfo=UTC),
            application_id="cost-1",
            component="funding",
            amount=amount,
        )


def test_cost_event_rejects_negative_slippage_but_preserves_other_signed_amounts() -> None:
    from ohlryn.backtest import CostEvent, SpecValidationError

    with pytest.raises(SpecValidationError, match="slippage.*non-negative"):
        CostEvent(
            timestamp=datetime(2026, 1, 1, tzinfo=UTC),
            application_id="fill-1:slippage",
            component="slippage",
            amount=-0.01,
        )

    for component in ("commission", "funding"):
        event = CostEvent(
            timestamp=datetime(2026, 1, 1, tzinfo=UTC),
            application_id=f"signed:{component}",
            component=component,
            amount=-0.01,
        )
        assert event.amount == -0.01


@pytest.mark.parametrize(
    "timestamp",
    [
        datetime(2026, 1, 1),
        datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=9))),
        "2026-01-01T00:00:00Z",
    ],
)
def test_cost_event_rejects_non_utc_timestamps(timestamp: object) -> None:
    from ohlryn.backtest import CostEvent, SpecValidationError

    with pytest.raises(SpecValidationError, match="timestamp.*UTC"):
        CostEvent(
            timestamp=timestamp,
            application_id="cost-1",
            component="slippage",
            amount=1,
        )


def test_cost_ledger_separates_report_totals_and_cash_delta() -> None:
    from ohlryn.backtest import CostEvent, CostLedger

    ledger = CostLedger()
    for application_id, component, amount in (
        ("fill-2:commission", "commission", -0.1),
        ("fill-1:slippage", "slippage", 2),
        ("funding-1", "funding", -1),
        ("fill-1:commission", "commission", 0.5),
    ):
        ledger.record(
            CostEvent(
                timestamp=datetime(2026, 1, 1, tzinfo=UTC),
                application_id=application_id,
                component=component,
                amount=amount,
            )
        )

    snapshot = ledger.snapshot()

    assert snapshot.commission_total == pytest.approx(0.4)
    assert snapshot.slippage_total == 2
    assert snapshot.funding_total == -1
    assert snapshot.total_cost == pytest.approx(1.4)
    assert snapshot.cash_delta == pytest.approx(0.6)
    assert not hasattr(snapshot, "account_delta")
    assert [event.application_id for event in snapshot.events] == [
        "fill-1:commission",
        "fill-1:slippage",
        "fill-2:commission",
        "funding-1",
    ]
    with pytest.raises(FrozenInstanceError):
        snapshot.total_cost = 0  # type: ignore[misc]


def test_round_trip_realizes_slippage_once_through_execution_prices() -> None:
    from ohlryn.backtest import CostEvent, CostLedger, calculate_fill_cost

    model = _cost_model(funding_enabled=False)
    entry = calculate_fill_cost(
        model,
        reference_price=100,
        quantity=1,
        multiplier=1,
        side=PositionSide.LONG,
        effect=PositionEffect.OPEN,
    )
    exit_fill = calculate_fill_cost(
        model,
        reference_price=110,
        quantity=1,
        multiplier=1,
        side=PositionSide.LONG,
        effect=PositionEffect.CLOSE,
    )
    ledger = CostLedger()
    for application_id, component, amount in (
        ("entry:commission", "commission", entry.commission),
        ("entry:slippage", "slippage", entry.slippage),
        ("exit:commission", "commission", exit_fill.commission),
        ("exit:slippage", "slippage", exit_fill.slippage),
    ):
        ledger.record(
            CostEvent(
                timestamp=datetime(2026, 1, 1, tzinfo=UTC),
                application_id=application_id,
                component=component,
                amount=amount,
            )
        )

    snapshot = ledger.snapshot()
    realized_from_execution_prices = exit_fill.execution_price - entry.execution_price
    reference_profit = 110 - 100

    assert realized_from_execution_prices == pytest.approx(7.9)
    assert snapshot.slippage_total == pytest.approx(2.1)
    assert snapshot.cash_delta == pytest.approx(-(entry.commission + exit_fill.commission))
    assert realized_from_execution_prices + snapshot.cash_delta == pytest.approx(
        reference_profit - snapshot.total_cost
    )


def test_cost_ledger_snapshot_is_deterministic_across_record_order() -> None:
    from ohlryn.backtest import CostEvent, CostLedger

    events = [
        CostEvent(
            timestamp=datetime(2026, 1, 1, 0, index, tzinfo=UTC),
            application_id=f"event-{index}",
            component=component,
            amount=amount,
        )
        for index, (component, amount) in enumerate(
            (("slippage", 1), ("commission", 0.2), ("funding", -0.5))
        )
    ]
    forward = CostLedger()
    reverse = CostLedger()
    for event in events:
        forward.record(event)
    for event in reversed(events):
        reverse.record(event)

    assert forward.snapshot() == reverse.snapshot()


def test_cost_ledger_rejects_duplicate_application_before_mutation() -> None:
    from ohlryn.backtest import CostEvent, CostLedger, SpecValidationError

    ledger = CostLedger()
    original = CostEvent(
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        application_id="same-id",
        component="commission",
        amount=1,
    )
    ledger.record(original)
    before = ledger.snapshot()

    with pytest.raises(SpecValidationError, match="duplicate.*application_id"):
        ledger.record(
            CostEvent(
                timestamp=datetime(2026, 1, 2, tzinfo=UTC),
                application_id="same-id",
                component="funding",
                amount=-999,
            )
        )

    assert ledger.snapshot() == before


def test_cost_ledger_record_is_constant_time_and_does_not_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ohlryn.backtest import CostEvent, CostLedger, accounting

    ledger = CostLedger()
    event = CostEvent(
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        application_id="constant-time",
        component="commission",
        amount=1,
    )

    def unexpected_snapshot(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("record must not sort or build a snapshot")

    def unexpected_sorted(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("record must not sort")

    monkeypatch.setattr(accounting, "_build_ledger_snapshot", unexpected_snapshot)
    monkeypatch.setattr("builtins.sorted", unexpected_sorted)
    ledger.record(event)


def test_cost_ledger_rejects_cost_event_subclasses_before_mutation() -> None:
    from ohlryn.backtest import CostEvent, CostLedger, SpecValidationError

    class MutableCostEventAlias(CostEvent):
        pass

    ledger = CostLedger()
    alias = MutableCostEventAlias(
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        application_id="alias",
        component="commission",
        amount=1,
    )

    with pytest.raises(SpecValidationError, match="exact CostEvent"):
        ledger.record(alias)
    assert ledger.snapshot().events == ()


def test_cost_ledger_detaches_recorded_events_from_caller_aliases() -> None:
    from ohlryn.backtest import CostEvent, CostLedger

    ledger = CostLedger()
    event = CostEvent(
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        application_id="detached",
        component="commission",
        amount=1,
    )
    ledger.record(event)

    object.__setattr__(event, "amount", 999)
    snapshot_event = ledger.snapshot().events[0]
    assert snapshot_event.amount == 1
    assert snapshot_event is not event


def test_cost_ledger_snapshots_detach_events_from_internal_state_and_each_other() -> None:
    from ohlryn.backtest import CostComponent, CostEvent, CostLedger

    ledger = CostLedger()
    ledger.record(
        CostEvent(
            timestamp=datetime(2026, 1, 1, tzinfo=UTC),
            application_id="snapshot-detached",
            component="commission",
            amount=1,
        )
    )

    first = ledger.snapshot()
    first_event = first.events[0]
    internal_event = ledger._events_by_application_id["snapshot-detached"]
    assert first_event is not internal_event

    object.__setattr__(first_event, "application_id", "corrupted")
    object.__setattr__(first_event, "component", CostComponent.FUNDING)
    object.__setattr__(first_event, "amount", 999)
    second = ledger.snapshot()

    assert first.events[0].application_id == "corrupted"
    assert second.events[0].application_id == "snapshot-detached"
    assert second.events[0].component is CostComponent.COMMISSION
    assert second.events[0].amount == 1
    assert second.commission_total == 1
    assert second.events[0] is not first_event
    assert second.events[0] is not internal_event


def test_cost_ledger_revalidates_component_before_mutation() -> None:
    from ohlryn.backtest import CostEvent, CostLedger, SpecValidationError

    ledger = CostLedger()
    event = CostEvent(
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        application_id="tampered",
        component="commission",
        amount=1,
    )
    object.__setattr__(event, "component", "fee")

    with pytest.raises(SpecValidationError, match="component"):
        ledger.record(event)
    assert ledger.snapshot().events == ()


def test_cost_ledger_snapshot_failure_is_normalized_and_non_mutating() -> None:
    from ohlryn.backtest import CostEvent, CostLedger, SpecValidationError

    ledger = CostLedger()
    for application_id, amount in (("a-large", 10**511), ("b-float", 0.5)):
        ledger.record(
            CostEvent(
                timestamp=datetime(2026, 1, 1, tzinfo=UTC),
                application_id=application_id,
                component="commission",
                amount=amount,
            )
        )

    with pytest.raises(SpecValidationError, match="commission_total.*finite"):
        ledger.snapshot()
    with pytest.raises(SpecValidationError, match="commission_total.*finite"):
        ledger.snapshot()


def test_cost_ledger_snapshot_type_is_result_only_not_public_api() -> None:
    import ohlryn.backtest as backtest
    from ohlryn.backtest import accounting

    assert not hasattr(backtest, "CostLedgerSnapshot")
    assert "CostLedgerSnapshot" not in accounting.__all__


@pytest.mark.parametrize("event", [None, {}, "commission"])
def test_cost_ledger_rejects_non_event_inputs(event: object) -> None:
    from ohlryn.backtest import CostLedger, SpecValidationError

    ledger = CostLedger()

    with pytest.raises(SpecValidationError, match="CostEvent"):
        ledger.record(event)
    assert ledger.snapshot().events == ()


def test_public_accounting_arithmetic_failures_are_normalized() -> None:
    from ohlryn.backtest import (
        FillCost,
        SpecValidationError,
        calculate_fill_cost,
        calculate_funding_cost,
    )

    huge = 10**511
    with pytest.raises(SpecValidationError, match="price impact.*finite"):
        calculate_fill_cost(
            _cost_model(),
            reference_price=huge,
            quantity=1,
            multiplier=1,
            side=PositionSide.LONG,
            effect=PositionEffect.OPEN,
        )
    with pytest.raises(SpecValidationError, match="funding cost.*finite"):
        calculate_funding_cost(
            _cost_model(),
            notional=huge,
            side=PositionSide.LONG,
        )
    with pytest.raises(SpecValidationError, match="total_cost.*finite"):
        FillCost(
            reference_price=1,
            execution_price=1,
            execution_notional=1,
            commission=huge,
            slippage=0.5,
        )
