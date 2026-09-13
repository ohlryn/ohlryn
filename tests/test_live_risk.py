from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from test_live_execution import MutableClock, RecordingEventSink, RecordingExchange, exchange_order

from ohlryn.application.live.persistence import FileExecutionRepository
from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import LiveExecutionCoordinator, OrderIntent, OrderSide, OrderStatus
from ohlryn.models.trade import OrderType

NOW = datetime(2026, 8, 28, tzinfo=UTC)


async def test_per_order_sizing_survives_checkpoint_and_late_fill_with_changed_defaults(tmp_path):
    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    repository = FileExecutionRepository(tmp_path / "checkpoint.json")
    events = RecordingEventSink()
    venue = RecordingExchange()
    coordinator = LiveExecutionCoordinator(
        venue, repository, LedgerFedSink(ledger, events, {"alpha": 1}), clock=MutableClock(NOW)
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            amount=1,
            strategy_id="alpha",
            sizing_leverage=4,
            risk_scale=0.5,
        )
    )
    recovered = LiveExecutionCoordinator(
        venue, repository, LedgerFedSink(ledger, events, {"alpha": 10}), clock=MutableClock(NOW)
    )
    await recovered.recover([])
    await recovered.on_exchange_update(
        exchange_order(status=OrderStatus.FILLED, executed_quantity=1, updated_at=NOW)
    )
    trade = ledger.position("BTC/USDT:USDT", "alpha")
    assert trade.leverage == 4
    assert trade.stake_amount == 25
    assert trade.custom_data["risk_scale"] == 0.5
    assert trade.custom_data["order_risk_scales"]["client-1"] == 0.5
    assert (await repository.load_checkpoint()).orders[0].sizing_leverage == 4
    store.close()


async def _risk_app(tmp_path, decision):
    from unittest.mock import AsyncMock

    from test_live_operator_control import setup_control

    from ohlryn.application.live.runner import LiveApplication

    setup = await setup_control(tmp_path)
    store, _, _, _, admission, context, _, control = setup
    service = SimpleNamespace(observe=AsyncMock(return_value=[decision]))
    composition = SimpleNamespace(
        strategies=control.strategies,
        config=SimpleNamespace(strategies=(), runtime=SimpleNamespace(directory=tmp_path)),
        gate=SimpleNamespace(orders_enabled=True),
    )
    app = LiveApplication(composition, clock=MutableClock(NOW), risk_service=service)
    app._decrease_admission = admission
    control.route = app._route
    await app._refresh_risk(context)
    return app, service, setup


async def test_risk_service_preserves_legacy_manual_add_without_scaling(tmp_path):
    from ohlryn.application.live.control import parse_command
    from ohlryn.application.live.risk import LiveRiskDecision

    app, service, setup = await _risk_app(
        tmp_path, LiveRiskDecision("strategy-a", True, "defensive", 0.25, False, NOW)
    )
    store, _, venue, _, _, context, inbox, control = setup
    inbox.accept(
        parse_command(
            {
                "request_id": "scaled-add",
                "action": "manual_add",
                "instrument_id": "BTC/USDT:USDT",
                "stake_amount": 100,
            }
        )
    )
    await control.consume(context)
    assert inbox.get("scaled-add")["status"] == "completed"
    assert venue.created[-1]["amount"] == 1.0
    assert service.observe.call_args.args[0].strategies[0].trades
    store.close()


@pytest.mark.parametrize("invalid", ["missing", "nonfinite", "exception"])
async def test_missing_or_invalid_risk_fails_closed_for_entries_but_preserves_decreases(
    tmp_path, invalid
):
    from ohlryn.application.live.control import parse_command
    from ohlryn.application.live.risk import LiveRiskDecision

    app, service, setup = await _risk_app(
        tmp_path, LiveRiskDecision("strategy-a", True, "normal", 1, False, NOW)
    )
    store, _, venue, _, _, context, inbox, control = setup
    if invalid == "missing":
        service.observe.return_value = []
    elif invalid == "nonfinite":
        service.observe.return_value = [
            LiveRiskDecision("strategy-a", True, "normal", float("nan"), False, NOW)
        ]
    else:
        service.observe.side_effect = RuntimeError("private credentials")
    await app._refresh_risk(context)
    before = len(venue.created)
    from ohlryn.application.live.tick import SubmitOrder

    command = SubmitOrder(
        OrderIntent(
            "ordinary-entry",
            "BTC/USDT:USDT",
            OrderSide.BUY,
            OrderType.MARKET,
            1,
            strategy_id="strategy-a",
            risk_scale_eligible=True,
        )
    )
    assert not await app._route(setup[3], control.safety, command, NOW)
    assert len(venue.created) == before
    inbox.accept(
        parse_command(
            {
                "request_id": "allowed-close",
                "action": "close_position",
                "instrument_id": "BTC/USDT:USDT",
            }
        )
    )
    await control.consume(context)
    assert inbox.get("allowed-close")["result"]["outcomes"][0]["status"] == "deferred"
    store.close()


async def test_risk_close_survives_policy_edge_and_restart_behind_protection(tmp_path):
    from dataclasses import replace

    from ohlryn.application.live.risk import LiveRiskDecision
    from ohlryn.application.live.runner import LiveApplication

    decision = LiveRiskDecision("strategy-a", True, "defensive", 0.5, True, NOW)
    app, service, setup = await _risk_app(tmp_path, decision)
    store, _, venue, coordinator, admission, context, _, control = setup
    await app._converge_risk(coordinator, control.safety, context)
    deferred = admission.deferred_request_id("BTC/USDT:USDT", "strategy-a")
    assert deferred is not None
    assert venue.cancelled == ["venue-1"]
    service.observe.return_value = [replace(decision, should_close=False)]
    restarted = LiveApplication(app._composition, clock=MutableClock(NOW), risk_service=service)
    restarted._decrease_admission = admission
    await restarted._refresh_risk(context)
    await restarted._converge_risk(coordinator, control.safety, context)
    assert admission.deferred_request_id("BTC/USDT:USDT", "strategy-a") == deferred
    assert len(venue.created) == 1
    assert restarted._risk_closures.blocks_increase("strategy-a")
    store.close()


async def test_only_ordinary_entry_is_scaled_before_venue_precision(tmp_path):
    from ohlryn.application.live.risk import LiveRiskDecision
    from ohlryn.application.live.tick import SubmitOrder

    app, _, setup = await _risk_app(
        tmp_path, LiveRiskDecision("strategy-a", True, "defensive", 0.25, False, NOW)
    )
    store, _, venue, coordinator, _, _, _, control = setup
    ordinary = SubmitOrder(
        OrderIntent(
            "ordinary",
            "BTC/USDT:USDT",
            OrderSide.BUY,
            OrderType.MARKET,
            1.2,
            strategy_id="strategy-a",
            risk_scale_eligible=True,
        )
    )
    assert await app._route(coordinator, control.safety, ordinary, NOW)
    assert venue.created[-1]["amount"] == pytest.approx(0.3)
    assert coordinator.get_order("ordinary").risk_scale == 0.25
    grid = SubmitOrder(
        OrderIntent(
            "grid",
            "BTC/USDT:USDT",
            OrderSide.BUY,
            OrderType.LIMIT,
            1.2,
            price=80,
            rests=True,
            strategy_id="strategy-a",
        )
    )
    assert await app._route(coordinator, control.safety, grid, NOW)
    assert venue.created[-1]["amount"] == 1.2
    store.close()


async def test_risk_close_waits_for_pending_increase_fill_then_closes_latest_owned_quantity(
    tmp_path,
):
    from test_live_decrease_admission import _order

    from ohlryn.application.live.risk import LiveRiskDecision

    app, _, setup = await _risk_app(
        tmp_path, LiveRiskDecision("strategy-a", True, "blocked", 0, True, NOW)
    )
    store, ledger, venue, coordinator, admission, context, _, control = setup
    await coordinator.submit(
        OrderIntent(
            "pending-add",
            "BTC/USDT:USDT",
            OrderSide.BUY,
            OrderType.LIMIT,
            0.5,
            price=100,
            strategy_id="strategy-a",
        )
    )
    await app._converge_risk(coordinator, control.safety, context)
    assert venue.cancelled == ["venue-2"]
    assert admission.deferred_request_id("BTC/USDT:USDT", "strategy-a") is None
    update = _order(
        client_order_id="pending-add",
        order_id="venue-2",
        order_type=OrderType.LIMIT,
        side=OrderSide.BUY,
        status=OrderStatus.CANCELED,
        executed=0.5,
        original=0.5,
    )
    await coordinator.on_exchange_update(update)
    assert ledger.position("BTC/USDT:USDT", "strategy-a").current_amount == 1.5
    await app._converge_risk(coordinator, control.safety, context)
    assert venue.cancelled[-1] == "venue-1"
    await coordinator.on_exchange_update(_order(status=OrderStatus.CANCELED, executed=0))
    await admission.on_projection("BTC/USDT:USDT")
    assert venue.created[-1]["amount"] == 1.5
    close_id = venue.created[-1]["client_order_id"]
    assert coordinator.get_order(close_id).tag == "cb_close"
    await app._converge_risk(coordinator, control.safety, context)
    assert len(venue.created) == 3
    store.close()


async def test_pending_risk_close_restores_even_when_policy_is_unavailable(tmp_path):
    from ohlryn.application.live.risk import LiveRiskDecision
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.tick import SubmitOrder

    app, service, setup = await _risk_app(
        tmp_path, LiveRiskDecision("strategy-a", True, "blocked", 0, True, NOW)
    )
    store, _, venue, coordinator, admission, context, _, control = setup
    service.observe.side_effect = RuntimeError("policy unavailable")
    restarted = LiveApplication(app._composition, clock=MutableClock(NOW), risk_service=service)
    restarted._decrease_admission = admission
    await restarted._refresh_risk(context)
    assert restarted._risk_closures.blocks_increase("strategy-a")
    command = SubmitOrder(
        OrderIntent(
            "manual-add-after-restart",
            "BTC/USDT:USDT",
            OrderSide.BUY,
            OrderType.MARKET,
            1,
            strategy_id="strategy-a",
        )
    )
    assert not await restarted._route(coordinator, control.safety, command, NOW)
    await restarted._converge_risk(coordinator, control.safety, context)
    assert venue.cancelled == ["venue-1"]
    assert admission.deferred_request_id("BTC/USDT:USDT", "strategy-a") is not None
    store.close()


async def test_submitted_risk_close_is_not_retransmitted_after_terminal_checkpoint_retirement(
    tmp_path,
):
    from datetime import timedelta

    from test_live_decrease_admission import _order

    from ohlryn.application.live.risk import LiveRiskDecision

    app, _, setup = await _risk_app(
        tmp_path, LiveRiskDecision("strategy-a", True, "blocked", 0, True, NOW)
    )
    store, _, venue, coordinator, admission, context, _, control = setup
    await coordinator.on_exchange_update(_order(status=OrderStatus.CANCELED, executed=0))
    await app._converge_risk(coordinator, control.safety, context)
    close_id = venue.created[-1]["client_order_id"]
    await coordinator.on_exchange_update(
        _order(
            client_order_id=close_id,
            order_id="venue-2",
            order_type=OrderType.MARKET,
            status=OrderStatus.CANCELED,
            executed=0,
        )
    )
    await coordinator.tick(datetime.now(UTC) + timedelta(days=1))
    assert coordinator.get_order(close_id) is None
    count = len(venue.created)
    original = admission.deferred_request_id
    admission.deferred_request_id = lambda *args: "other-manual-decrease"
    await app._converge_risk(coordinator, control.safety, context)
    admission.deferred_request_id = original
    await app._converge_risk(coordinator, control.safety, context)
    assert len(venue.created) == count
    event = next(iter(app._risk_closures.events.values()))
    assert event["targets"][0]["status"] == "uncertain"
    store.close()


async def test_actual_driver_marks_ordinary_entry_but_not_grid_for_risk_sizing():
    from test_live_strategy_driver import _level, _tick_ladder, _tick_ranking

    ordinary = await _tick_ranking(instruments=("AAA/USDT:USDT",))
    grid, _ = await _tick_ladder([_level(1, 90.0)])
    assert ordinary and grid
    assert all(command.intent.risk_scale_eligible for command in ordinary)
    assert all(not command.intent.risk_scale_eligible for command in grid)
