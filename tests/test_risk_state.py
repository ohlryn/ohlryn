"""Canonical drawdown-driven risk-state behavior."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta

import pytest
from _engine_backtest import _build, _EnterThenExitStrategy, _frame

from ohlryn.backtest import (
    CircuitBreakerAction,
    CircuitBreakerRiskManager,
    DisabledCircuitBreakerSpec,
    DisabledDefensiveSpec,
    DrawdownBasis,
    EnabledCircuitBreakerSpec,
    EnabledDefensiveSpec,
    RiskManagerSpec,
    RiskReferencePoint,
    RiskState,
    SpecValidationError,
)
from ohlryn.models.trade import PositionSide, Trade


def test_risk_policy_choices_have_no_implicit_values():
    circuit_breaker = EnabledCircuitBreakerSpec(
        trigger_pct=0.20,
        resume_pct=0.10,
        resume_win_rate=0.35,
        resume_min_trades=5,
        on_trigger=CircuitBreakerAction.HOLD,
    )
    defensive = EnabledDefensiveSpec(trigger_pct=0.10, scale=0.5)
    spec = RiskManagerSpec(
        circuit_breaker=circuit_breaker,
        defensive=defensive,
        drawdown_basis=DrawdownBasis.REALIZED,
    )

    assert circuit_breaker.enable is True
    assert defensive.enable is True
    assert spec.is_enabled is True
    assert DisabledCircuitBreakerSpec().enable is False
    assert DisabledDefensiveSpec().enable is False

    enabled_cb_signature = inspect.signature(EnabledCircuitBreakerSpec)
    assert all(
        parameter.default is inspect.Parameter.empty
        for parameter in enabled_cb_signature.parameters.values()
    )
    enabled_defensive_signature = inspect.signature(EnabledDefensiveSpec)
    assert all(
        parameter.default is inspect.Parameter.empty
        for parameter in enabled_defensive_signature.parameters.values()
    )
    manager_signature = inspect.signature(CircuitBreakerRiskManager)
    assert manager_signature.parameters["initial_capital"].default is inspect.Parameter.empty


def _circuit_breaker_spec(basis: DrawdownBasis) -> RiskManagerSpec:
    return RiskManagerSpec(
        circuit_breaker=EnabledCircuitBreakerSpec(
            trigger_pct=0.20,
            resume_pct=0.10,
            resume_win_rate=0.35,
            resume_min_trades=5,
            on_trigger=CircuitBreakerAction.HOLD,
        ),
        defensive=DisabledDefensiveSpec(),
        drawdown_basis=basis,
    )


def test_realized_peak_ignores_an_unrealized_peak_while_mtm_does_not():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    reference = [
        RiskReferencePoint(
            timestamp=start,
            equity=1000.0,
            capital=1000.0,
            min_equity=1000.0,
        ),
        RiskReferencePoint(
            timestamp=start + timedelta(days=1),
            equity=1500.0,
            capital=1000.0,
            min_equity=1400.0,
        ),
        RiskReferencePoint(
            timestamp=start + timedelta(days=2),
            equity=1050.0,
            capital=1000.0,
            min_equity=1040.0,
        ),
    ]
    query_time = start + timedelta(days=2, seconds=1)

    states = {}
    for basis in DrawdownBasis:
        manager = CircuitBreakerRiskManager(
            _circuit_breaker_spec(basis),
            initial_capital=1000.0,
        )
        manager.set_reference("strategy", trades=[], points=reference)
        states[basis] = manager.state_at("strategy", query_time).state

    assert states[DrawdownBasis.MTM] is RiskState.BLOCKED
    assert states[DrawdownBasis.MTM_LOW] is RiskState.BLOCKED
    assert states[DrawdownBasis.REALIZED] is RiskState.NORMAL
    assert states[DrawdownBasis.HYBRID] is RiskState.NORMAL


def test_each_drawdown_basis_uses_its_own_current_and_peak_source():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    reference = [
        RiskReferencePoint(start, equity=1200.0, capital=1100.0, min_equity=1050.0),
        RiskReferencePoint(
            start + timedelta(days=1),
            equity=1000.0,
            capital=1050.0,
            min_equity=800.0,
        ),
    ]
    query_time = start + timedelta(days=1, seconds=1)

    drawdowns = {}
    for basis in DrawdownBasis:
        manager = CircuitBreakerRiskManager(
            _circuit_breaker_spec(basis),
            initial_capital=1000.0,
        )
        manager.set_reference("strategy", trades=[], points=reference)
        drawdowns[basis] = manager.state_at("strategy", query_time).drawdown_pct

    assert drawdowns[DrawdownBasis.MTM] == pytest.approx((1000.0 - 1200.0) / 1200.0)
    assert drawdowns[DrawdownBasis.MTM_LOW] == pytest.approx((800.0 - 1200.0) / 1200.0)
    assert drawdowns[DrawdownBasis.REALIZED] == pytest.approx((1050.0 - 1100.0) / 1100.0)
    assert drawdowns[DrawdownBasis.HYBRID] == pytest.approx((1000.0 - 1100.0) / 1100.0)


def test_protocol_answers_preserve_lag_and_the_discrete_close_event():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    trigger_time = start + timedelta(days=2)
    spec = RiskManagerSpec(
        circuit_breaker=EnabledCircuitBreakerSpec(
            trigger_pct=0.20,
            resume_pct=0.10,
            resume_win_rate=0.35,
            resume_min_trades=5,
            on_trigger=CircuitBreakerAction.CLOSE,
        ),
        defensive=EnabledDefensiveSpec(trigger_pct=0.10, scale=0.5),
        drawdown_basis=DrawdownBasis.REALIZED,
    )
    manager = CircuitBreakerRiskManager(spec, initial_capital=1000.0)
    manager.set_reference(
        "strategy",
        trades=[],
        points=[
            RiskReferencePoint(start, 1000.0, 1000.0, 1000.0),
            RiskReferencePoint(
                start + timedelta(days=1),
                1500.0,
                1500.0,
                1500.0,
            ),
            RiskReferencePoint(trigger_time, 1050.0, 1050.0, 1050.0),
        ],
    )

    assert manager.get_entry_scale("strategy", trigger_time) == 1.0
    assert manager.should_close_positions("strategy", trigger_time) is True
    assert manager.get_entry_scale("strategy", trigger_time + timedelta(microseconds=1)) == 0.0
    assert manager.is_defensive("strategy", trigger_time + timedelta(microseconds=1)) is False

    missing_time = trigger_time + timedelta(days=1)
    assert manager.get_entry_scale("missing", missing_time) == 1.0
    assert manager.should_close_positions("missing", missing_time) is False
    assert manager.is_defensive("missing", missing_time) is False


def test_same_timestamp_reference_points_preserve_stable_order_and_legacy_boundaries():
    timestamp = datetime(2026, 1, 1, tzinfo=UTC)
    manager = CircuitBreakerRiskManager(
        RiskManagerSpec(
            circuit_breaker=EnabledCircuitBreakerSpec(
                trigger_pct=0.20,
                resume_pct=0.10,
                resume_win_rate=0.35,
                resume_min_trades=5,
                on_trigger=CircuitBreakerAction.CLOSE,
            ),
            defensive=DisabledDefensiveSpec(),
            drawdown_basis=DrawdownBasis.REALIZED,
        ),
        initial_capital=1000.0,
    )
    manager.set_reference(
        "strategy",
        trades=[
            _closed_trade(timestamp, 500.0),
            _closed_trade(timestamp, -400.0),
        ],
        points=[
            RiskReferencePoint(timestamp, 1500.0, 1500.0, 1500.0),
            RiskReferencePoint(timestamp, 1100.0, 1100.0, 1100.0),
        ],
    )

    assert manager.state_at("strategy", timestamp) is None
    after_timestamp = manager.state_at(
        "strategy",
        timestamp + timedelta(microseconds=1),
    )
    assert after_timestamp is not None
    assert after_timestamp.peak_value == 1500.0
    assert after_timestamp.current_value == 1100.0
    assert after_timestamp.drawdown_pct == pytest.approx(-400.0 / 1500.0)
    assert after_timestamp.state is RiskState.BLOCKED
    assert after_timestamp.trigger_close is True
    assert manager.should_close_positions("strategy", timestamp) is False


def _closed_trade(exit_date: datetime, pnl: float) -> Trade:
    return Trade(
        pair="EXAMPLE/USDT",
        entry_date=exit_date - timedelta(hours=1),
        entry_price=100.0,
        side=PositionSide.LONG,
        stake_amount=100.0,
        amount=1.0,
        leverage=1,
        exit_date=exit_date,
        exit_price=100.0 + pnl,
        pnl=pnl,
        is_open=False,
    )


def test_reference_points_still_reject_decreasing_timestamps():
    timestamp = datetime(2026, 1, 1, tzinfo=UTC)
    manager = CircuitBreakerRiskManager(
        _circuit_breaker_spec(DrawdownBasis.REALIZED),
        initial_capital=1000.0,
    )

    with pytest.raises(SpecValidationError, match="non-decreasing"):
        manager.set_reference(
            "strategy",
            trades=[],
            points=[
                RiskReferencePoint(
                    timestamp + timedelta(microseconds=1),
                    1000.0,
                    1000.0,
                    1000.0,
                ),
                RiskReferencePoint(timestamp, 1000.0, 1000.0, 1000.0),
            ],
        )


def test_circuit_breaker_uses_strict_trigger_and_trade_qualified_resume():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    spec = RiskManagerSpec(
        circuit_breaker=EnabledCircuitBreakerSpec(
            trigger_pct=0.20,
            resume_pct=0.10,
            resume_win_rate=0.50,
            resume_min_trades=2,
            on_trigger=CircuitBreakerAction.HOLD,
        ),
        defensive=DisabledDefensiveSpec(),
        drawdown_basis=DrawdownBasis.REALIZED,
    )

    exact_threshold = CircuitBreakerRiskManager(spec, initial_capital=1000.0)
    exact_threshold.set_reference(
        "strategy",
        trades=[],
        points=[
            RiskReferencePoint(start, 1000.0, 1000.0, 1000.0),
            RiskReferencePoint(start + timedelta(days=1), 800.0, 800.0, 800.0),
        ],
    )
    assert (
        exact_threshold.state_at("strategy", start + timedelta(days=1, seconds=1)).state
        is RiskState.NORMAL
    )

    manager = CircuitBreakerRiskManager(spec, initial_capital=1000.0)
    manager.set_reference(
        "strategy",
        trades=[
            _closed_trade(start + timedelta(days=2), 100.0),
            _closed_trade(start + timedelta(days=3), -100.0),
        ],
        points=[
            RiskReferencePoint(start, 1500.0, 1500.0, 1500.0),
            RiskReferencePoint(start + timedelta(days=1), 1050.0, 1050.0, 1050.0),
            RiskReferencePoint(start + timedelta(days=2), 1200.0, 1200.0, 1200.0),
            RiskReferencePoint(start + timedelta(days=3), 1400.0, 1400.0, 1400.0),
        ],
    )

    assert (
        manager.state_at("strategy", start + timedelta(days=2, seconds=1)).state
        is RiskState.BLOCKED
    )
    assert (
        manager.state_at("strategy", start + timedelta(days=3, seconds=1)).state is RiskState.NORMAL
    )


def test_manager_rejects_a_value_that_is_not_an_explicit_spec():
    with pytest.raises(SpecValidationError, match="RiskManagerSpec"):
        CircuitBreakerRiskManager(object(), initial_capital=1000.0)  # type: ignore[arg-type]


def test_concrete_manager_accepts_the_engine_naive_utc_timeline():
    start = datetime(2026, 1, 1)
    closes = [100.0, 100.0, 110.0, 120.0, 120.0]
    manager = CircuitBreakerRiskManager(
        _circuit_breaker_spec(DrawdownBasis.REALIZED),
        initial_capital=1000.0,
    )
    manager.set_reference(
        "example",
        trades=[],
        points=[RiskReferencePoint(start, 700.0, 700.0, 700.0)],
    )

    trades, _ = _build(
        _EnterThenExitStrategy,
        closes,
        start=start,
        pair_frames={
            "EXAMPLE/USDT": _frame(closes, start=start.replace(tzinfo=UTC)),
        },
        risk_manager=manager,
    ).run()

    assert trades == []


def test_defensive_sizing_recovers_without_becoming_sticky():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    manager = CircuitBreakerRiskManager(
        RiskManagerSpec(
            circuit_breaker=DisabledCircuitBreakerSpec(),
            defensive=EnabledDefensiveSpec(trigger_pct=0.10, scale=0.5),
            drawdown_basis=DrawdownBasis.REALIZED,
        ),
        initial_capital=1000.0,
    )
    manager.set_reference(
        "strategy",
        trades=[],
        points=[
            RiskReferencePoint(start, 1000.0, 1000.0, 1000.0),
            RiskReferencePoint(start + timedelta(days=1), 850.0, 850.0, 850.0),
            RiskReferencePoint(start + timedelta(days=2), 950.0, 950.0, 950.0),
        ],
    )

    defensive_time = start + timedelta(days=1, seconds=1)
    recovered_time = start + timedelta(days=2, seconds=1)
    assert manager.get_entry_scale("strategy", defensive_time) == 0.5
    assert manager.is_defensive("strategy", defensive_time) is True
    assert manager.get_entry_scale("strategy", recovered_time) == 1.0
    assert manager.is_defensive("strategy", recovered_time) is False
