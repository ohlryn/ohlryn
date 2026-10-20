"""Operator commands use the same owned order and decrease admission boundaries."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _control_fixtures import NOW, PAIR, execute_accepted, setup_control, venue_order
from _live_rounds import audit as _audit
from _live_rounds import tick as _tick

from ohlryn.application.live.control import ControlStore, parse_command
from ohlryn.application.live.runner import LiveApplication


async def test_close_is_deferred_behind_owned_protector_and_idempotent(tmp_path):
    store, ledger, venue, coordinator, admission, context, inbox, control = await setup_control(
        tmp_path
    )
    try:
        request = parse_command(
            {"request_id": "close-1", "action": "close_position", "instrument_id": PAIR}
        )
        inbox.accept(request)
        await execute_accepted(control, context)
        receipt = inbox.get("close-1")
        assert receipt["status"] == "completed"
        assert receipt["result"]["outcomes"][0]["status"] == "deferred"
        assert venue.cancelled == ["venue-1"]
        inbox.accept(request)
        await execute_accepted(control, context)
        assert len(venue.created) == 1
    finally:
        store.close()


async def test_controls_refuse_wrong_ownership_and_read_only_gate(tmp_path):
    store, _, venue, _, _, context, inbox, control = await setup_control(tmp_path)
    try:
        for request_id, extra in [
            ("external", {"client_order_id": "external"}),
            ("mismatch", {"client_order_id": "protector", "venue_order_id": "other"}),
        ]:
            inbox.accept(
                parse_command({"request_id": request_id, "action": "cancel_order", **extra})
            )
        await execute_accepted(control, context)
        assert inbox.get("external")["status"] == "rejected"
        assert inbox.get("mismatch")["status"] == "rejected"
        assert venue.cancelled == []
    finally:
        store.close()


async def test_stop_keeps_control_available_and_start_restores_pause_flag(tmp_path):
    store, _, venue, _, _, context, inbox, control = await setup_control(tmp_path)
    try:
        inbox.accept(parse_command({"request_id": "stop-1", "action": "stop"}))
        await execute_accepted(control, context)
        assert inbox.status()["paused"] is True
        inbox.accept(
            parse_command(
                {
                    "request_id": "cancel-1",
                    "action": "cancel_order",
                    "client_order_id": "protector",
                    "venue_order_id": "venue-1",
                }
            )
        )
        await execute_accepted(control, context)
        assert venue.cancelled == ["venue-1"]
        inbox.accept(parse_command({"request_id": "start-1", "action": "start"}))
        await execute_accepted(control, context)
        assert inbox.status()["paused"] is False
    finally:
        store.close()


async def test_runner_pause_skips_decisions_but_keeps_reconciliation_and_manual_controls(tmp_path):
    store, _, _, coordinator, admission, context, inbox, control = await setup_control(tmp_path)
    try:
        strategy = control.strategies[0]
        strategy.on_candle_close = AsyncMock(return_value=())
        composition = SimpleNamespace(
            strategies=(strategy,),
            config=SimpleNamespace(
                strategies=(),
                runtime=SimpleNamespace(
                    directory=tmp_path / "runtime", account_audit_interval_seconds=0.0
                ),
            ),
            gate=SimpleNamespace(orders_enabled=True),
        )
        app = LiveApplication(composition, clock=SimpleNamespace(now=lambda: NOW))
        app._operator_control = control
        app._observe_account = AsyncMock()
        app._converge_safety = AsyncMock()
        coordinator.tick = AsyncMock(return_value=())
        # Applied by the request that accepted it; the tick only reads it.
        inbox.accept(parse_command({"request_id": "pause", "action": "stop"}))
        inbox.drain_lifecycle()
        await _tick(app, coordinator, control.safety, context, NOW)
        strategy.on_candle_close.assert_not_called()
        coordinator.tick.assert_awaited_once()
        inbox.accept(parse_command({"request_id": "resume", "action": "start"}))
        inbox.drain_lifecycle()
        await _tick(app, coordinator, control.safety, context, NOW)
        strategy.on_candle_close.assert_awaited_once()
        assert coordinator.tick.await_count == 2
    finally:
        store.close()


async def test_a_pause_that_lands_mid_tick_stops_what_adds_exposure_not_what_takes_it_off(
    tmp_path,
):
    """The request carries a pause out at once, so it can land while a tick is deciding.

    That tick has already asked its strategies, and what they answered is still
    to be sent. An entry is held back -- the operator said stop -- while a stop
    loss or an exit goes out, since holding one back is what a pause must not do.
    """

    from ohlryn.application.live.handler import SubmitOrder
    from ohlryn.live import OrderIntent, OrderSide, StrategyRisk
    from ohlryn.models.trade import OrderType

    store, _, _, coordinator, _, context, inbox, control = await setup_control(tmp_path)
    try:
        strategy = control.strategies[0]

        def intent(client_order_id, side, risk):
            return SubmitOrder(
                OrderIntent(
                    client_order_id,
                    PAIR,
                    side,
                    OrderType.MARKET,
                    0.1,
                    strategy_id=strategy.strategy_id,
                    logical_risk=risk,
                )
            )

        async def decide_then_paused(_context):
            # The operator's pause, accepted while this strategy was deciding.
            inbox.set_paused(True)
            return (
                intent("entry", OrderSide.BUY, StrategyRisk.INCREASE),
                intent("exit", OrderSide.SELL, StrategyRisk.DECREASE),
            )

        strategy.on_candle_close = decide_then_paused
        composition = SimpleNamespace(
            strategies=(strategy,),
            config=SimpleNamespace(
                strategies=(),
                runtime=SimpleNamespace(
                    directory=tmp_path / "runtime", account_audit_interval_seconds=0.0
                ),
            ),
            gate=SimpleNamespace(orders_enabled=True),
        )
        app = LiveApplication(composition, clock=SimpleNamespace(now=lambda: NOW))
        app._operator_control = control
        app._observe_account = AsyncMock()
        app._converge_safety = AsyncMock()
        app._breaches_limits = AsyncMock(return_value=None)
        routed = AsyncMock(return_value=True)
        app._route = routed
        coordinator.tick = AsyncMock(return_value=())

        await _tick(app, coordinator, control.safety, context, NOW)

        sent = [call.args[2].intent.client_order_id for call in routed.await_args_list]
        assert sent == ["exit"]
    finally:
        store.close()


async def test_a_pause_that_lands_mid_tick_asks_no_further_strategy(tmp_path):
    """Pausing stops strategy callbacks; one that has not been asked yet is not asked."""

    store, _, _, coordinator, _, context, inbox, control = await setup_control(tmp_path)
    try:
        first = control.strategies[0]
        second = SimpleNamespace(
            strategy_id="strategy-b", on_candle_close=AsyncMock(return_value=())
        )

        async def decide_then_paused(_context):
            inbox.set_paused(True)
            return ()

        first.on_candle_close = decide_then_paused
        composition = SimpleNamespace(
            strategies=(first, second),
            config=SimpleNamespace(
                strategies=(),
                runtime=SimpleNamespace(
                    directory=tmp_path / "runtime", account_audit_interval_seconds=0.0
                ),
            ),
            gate=SimpleNamespace(orders_enabled=True),
        )
        app = LiveApplication(composition, clock=SimpleNamespace(now=lambda: NOW))
        app._operator_control = control
        app._observe_account = AsyncMock()
        app._converge_safety = AsyncMock()
        coordinator.tick = AsyncMock(return_value=())

        await _tick(app, coordinator, control.safety, context, NOW)

        second.on_candle_close.assert_not_called()
    finally:
        store.close()


async def test_an_unreadable_pause_holds_back_an_entry_and_still_sends_the_exit(
    tmp_path, monkeypatch
):
    """Not knowing whether the run is paused is treated as paused -- for entries only."""

    import sqlite3

    from ohlryn.application.live.handler import SubmitOrder
    from ohlryn.live import OrderIntent, OrderSide, StrategyRisk
    from ohlryn.models.trade import OrderType

    store, _, _, coordinator, _, context, inbox, control = await setup_control(tmp_path)
    try:
        strategy = control.strategies[0]

        def intent(client_order_id, side, risk):
            return SubmitOrder(
                OrderIntent(
                    client_order_id,
                    PAIR,
                    side,
                    OrderType.MARKET,
                    0.1,
                    strategy_id=strategy.strategy_id,
                    logical_risk=risk,
                )
            )

        app = control.route.__self__
        app._operator_control = control
        app._breaches_limits = AsyncMock(return_value=None)
        routed = AsyncMock(return_value=True)
        app._route = routed

        def unreadable():
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(inbox, "status", unreadable)
        await app._apply_commands(
            coordinator,
            control.safety,
            strategy,
            (
                intent("entry", OrderSide.BUY, StrategyRisk.INCREASE),
                intent("exit", OrderSide.SELL, StrategyRisk.DECREASE),
            ),
            NOW,
            context,
            allow_increase=True,
        )

        assert [call.args[2].intent.client_order_id for call in routed.await_args_list] == ["exit"]
    finally:
        store.close()


@pytest.mark.parametrize(
    "close_fields",
    [
        {"action": "close_position"},
        # All of it: a reduce of everything is a close, sized at the latest holding.
        {"action": "manual_reduce", "amount": 1.0},
    ],
)
async def test_close_waits_for_increase_cancellation_before_sizing_latest_position(
    tmp_path, close_fields
):
    from ohlryn.live import OrderIntent, OrderSide, OrderStatus
    from ohlryn.models.trade import OrderType

    store, ledger, venue, coordinator, admission, context, inbox, control = await setup_control(
        tmp_path
    )
    try:
        await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0))
        await coordinator.submit(
            OrderIntent(
                "pending-add",
                PAIR,
                OrderSide.BUY,
                OrderType.LIMIT,
                0.5,
                price=100,
                strategy_id="strategy-a",
            )
        )
        inbox.accept(
            parse_command({"request_id": "close-after-add", "instrument_id": PAIR, **close_fields})
        )
        await execute_accepted(control, context)
        receipt = inbox.get("close-after-add")
        assert receipt["status"] == "executing"
        assert receipt["result"]["outcomes"][-1]["status"] == "waiting_for_cancellation"
        assert control.blocks_increase("strategy-a", PAIR)
        assert len(venue.created) == 2
        await coordinator.on_exchange_update(
            venue_order(
                client_order_id="pending-add",
                order_id="venue-2",
                order_type=OrderType.LIMIT,
                side=OrderSide.BUY,
                status=OrderStatus.FILLED,
                executed=0.5,
                original=0.5,
            )
        )
        await execute_accepted(control, context)
        assert len(venue.created) == 3
        assert venue.created[-1]["amount"] == 1.5
        assert inbox.get("close-after-add")["status"] == "completed"
        assert control.blocks_increase("strategy-a", PAIR)
    finally:
        store.close()


async def test_manual_entry_uses_default_stake_and_owned_add_reduce_are_sized(tmp_path):
    from ohlryn.live import OrderSide, OrderStatus
    from ohlryn.models.trade import PositionSide

    store, ledger, venue, coordinator, admission, context, inbox, control = await setup_control(
        tmp_path
    )
    try:
        strategy = control.strategies[0]
        await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0))
        add = await control._plan(
            parse_command(
                {
                    "request_id": "add",
                    "action": "manual_add",
                    "instrument_id": PAIR,
                    "stake_amount": 25,
                }
            ),
            context,
        )
        assert add[0][1].intent.amount == 0.25
        reduce = await control._plan(
            parse_command(
                {
                    "request_id": "reduce",
                    "action": "manual_reduce",
                    "instrument_id": PAIR,
                    "amount": 0.999,
                }
            ),
            context,
        )
        # No ratio turns this into a close any more; whether 0.001 left behind
        # is dust is decided against the venue's minimums when it is sized.
        assert reduce[0][1].intent.amount == 0.999
        assert reduce[0][1].intent.tag == "operator_manual_reduce"
        assert reduce[0][1].intent.side is OrderSide.SELL
        await ledger.apply_fill(
            pair=PAIR,
            strategy_id="strategy-a",
            side=OrderSide.SELL,
            quantity=1,
            price=100,
            at=NOW,
            order_id="flatten",
            client_order_id="flatten",
        )
        strategy.manual_entry_stake = AsyncMock(return_value=42)
        entry = await control._plan(
            parse_command(
                {
                    "request_id": "entry",
                    "action": "manual_entry",
                    "instrument_id": PAIR,
                    "side": "short",
                }
            ),
            context,
        )
        assert entry[0][1].intent.amount == 0.42
        assert entry[0][1].intent.side is OrderSide.SELL
        strategy.manual_entry_stake.assert_awaited_once_with(context, PAIR, PositionSide.SHORT, 100)
    finally:
        store.close()


async def test_manual_entry_takes_a_default_stake_as_the_strategys_own_entries_do(tmp_path):
    import numpy as np

    from ohlryn.application.live.control_runner import ControlRejection
    from ohlryn.live import OrderSide, OrderStatus

    store, ledger, venue, coordinator, admission, context, inbox, control = await setup_control(
        tmp_path
    )
    try:
        strategy = control.strategies[0]
        await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0))
        await ledger.apply_fill(
            pair=PAIR,
            strategy_id="strategy-a",
            side=OrderSide.SELL,
            quantity=1,
            price=100,
            at=NOW,
            order_id="flatten",
            client_order_id="flatten",
        )
        entry = {"action": "manual_entry", "instrument_id": PAIR, "side": "long"}
        # A stake read off an indicator frame is a numpy scalar.
        for stake in (np.float64(42.0), np.int64(42)):
            strategy.manual_entry_stake = AsyncMock(return_value=stake)
            planned = await control._plan(
                parse_command({"request_id": f"numpy-{stake.dtype}", **entry}), context
            )
            assert planned[0][1].intent.amount == 0.42
            assert type(planned[0][1].intent.amount) is float
        # A strategy that sizes nothing declines the entry, as it declines its own.
        strategy.manual_entry_stake = AsyncMock(return_value=None)
        with pytest.raises(ControlRejection, match="^strategy_default_stake_unavailable$"):
            await control._plan(parse_command({"request_id": "declined", **entry}), context)
    finally:
        store.close()


async def test_managed_grid_and_all_cancellation_exclude_external_orders(tmp_path):
    from ohlryn.live import OrderIntent, OrderSide, is_compact_grid_order_id
    from ohlryn.live._order_identity import compact_grid_order_id
    from ohlryn.models.trade import OrderType

    store, _, venue, coordinator, _, context, inbox, control = await setup_control(tmp_path)
    try:
        grid_id = compact_grid_order_id("strategy-a", PAIR, "cycle", "level")
        assert is_compact_grid_order_id(grid_id)
        await coordinator.submit(
            OrderIntent(
                grid_id,
                PAIR,
                OrderSide.BUY,
                OrderType.LIMIT,
                0.1,
                price=100,
                rests=True,
                strategy_id="strategy-a",
            )
        )
        await coordinator.submit(
            OrderIntent(
                "external-owned-by-no-strategy",
                PAIR,
                OrderSide.BUY,
                OrderType.LIMIT,
                0.1,
                price=100,
            )
        )
        inbox.accept(parse_command({"request_id": "grid", "action": "cancel_grid_orders"}))
        await execute_accepted(control, context)
        assert venue.cancelled == ["venue-2"]
        inbox.accept(parse_command({"request_id": "all", "action": "cancel_all_orders"}))
        await execute_accepted(control, context)
        assert "venue-1" in venue.cancelled
        assert "venue-3" not in venue.cancelled
    finally:
        store.close()


async def test_trade_controls_do_not_bypass_orders_gate_or_safety_halt(tmp_path):
    from dataclasses import replace

    store, _, venue, _, _, context, inbox, control = await setup_control(tmp_path)
    try:
        inbox.accept(
            parse_command(
                {"request_id": "readonly", "action": "cancel_order", "client_order_id": "protector"}
            )
        )
        await execute_accepted(control, replace(context, orders_enabled=False))
        assert inbox.get("readonly")["error"]["code"] == "orders_disabled"
        assert venue.cancelled == []
    finally:
        store.close()


@pytest.mark.usefixtures("demo_credentials")
def test_a_queued_pause_is_consumed_without_stopping_the_process(tmp_path, monkeypatch):
    from test_live_runner import _example

    from ohlryn.cli import main

    inbox = ControlStore(tmp_path / "runtime")
    inbox.accept(parse_command({"request_id": "initial-pause", "action": "stop"}))
    assert main(["live", "run", *_example(tmp_path)]) == 0
    assert inbox.get("initial-pause")["status"] == "completed"
    assert inbox.status()["paused"] is True


async def test_native_driver_manual_default_stake_uses_selected_strategy(tmp_path):
    from _live_driver_fixtures import CrossoverStrategy

    from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements
    from ohlryn.models.trade import PositionSide

    store, _, _, _, _, context, _, _ = await setup_control(tmp_path)
    try:
        driver = LiveStrategyDriver(
            strategy_id="strategy-a",
            strategy_type=CrossoverStrategy,
            params={},
            instrument_ids=(PAIR,),
            requirements=StrategyDataRequirements(
                primary_timeframe="1h", required_history_bars=10, event_timing="closed-candle-only"
            ),
            capital_weight=1000,
        )
        assert await driver.manual_entry_stake(context, PAIR, PositionSide.LONG, 100) == 100
    finally:
        store.close()


async def test_claimed_crash_does_not_reexecute_cancellation_after_reopen(tmp_path):
    store, _, venue, _, _, context, inbox, control = await setup_control(tmp_path)
    try:
        inbox.accept(
            parse_command(
                {
                    "request_id": "interrupted",
                    "action": "cancel_order",
                    "client_order_id": "protector",
                }
            )
        )
        assert inbox.claim() is not None
        inbox.recover_interrupted()
        await execute_accepted(control, context)
        assert venue.cancelled == []
        assert inbox.get("interrupted")["status"] == "uncertain"
    finally:
        store.close()


async def test_safety_halt_refuses_manual_add_but_preserves_cancellation(tmp_path):
    store, _, venue, _, _, context, inbox, control = await setup_control(tmp_path)
    try:
        await control.safety.halt(trigger="test", source="test", reason="fixture")
        inbox.accept(
            parse_command(
                {
                    "request_id": "halted-add",
                    "action": "manual_add",
                    "instrument_id": PAIR,
                    "stake_amount": 10,
                }
            )
        )
        await execute_accepted(control, context)
        assert inbox.get("halted-add")["status"] == "rejected"
        assert len(venue.created) == 1
        inbox.accept(
            parse_command(
                {
                    "request_id": "halted-cancel",
                    "action": "cancel_order",
                    "client_order_id": "protector",
                }
            )
        )
        await execute_accepted(control, context)
        assert venue.cancelled == ["venue-1"]
    finally:
        store.close()


async def test_venue_failure_is_durable_and_not_silently_reported_as_submitted(tmp_path):
    from ohlryn.live import DefinitiveOrderRejection

    store, _, venue, _, _, context, inbox, control = await setup_control(tmp_path)
    try:
        venue.create_order = AsyncMock(
            side_effect=DefinitiveOrderRejection("fixture", "rejected", "private venue text")
        )
        request = parse_command(
            {
                "request_id": "rejected-add",
                "action": "manual_add",
                "instrument_id": PAIR,
                "stake_amount": 10,
            }
        )
        inbox.accept(request)
        await execute_accepted(control, context)
        receipt = inbox.get("rejected-add")
        assert receipt["status"] == "rejected"
        assert "private venue text" not in str(receipt)
        inbox.accept(request)
        await execute_accepted(control, context)
        venue.create_order.assert_awaited_once()
    finally:
        store.close()


async def test_deferred_close_fences_strategy_increases_until_primary_close_is_terminal(tmp_path):
    from ohlryn.application.live.handler import SubmitOrder
    from ohlryn.live import OrderIntent, OrderSide, OrderStatus
    from ohlryn.models.trade import OrderType

    store, _, venue, coordinator, admission, context, inbox, control = await setup_control(tmp_path)
    try:
        inbox.accept(
            parse_command(
                {"request_id": "fenced-close", "action": "close_position", "instrument_id": PAIR}
            )
        )
        await execute_accepted(control, context)
        assert control.blocks_increase("strategy-a", PAIR)
        application = control.route.__self__
        application._operator_control = control
        await application._apply(
            coordinator,
            control.safety,
            control.strategies[0],
            [
                SubmitOrder(
                    OrderIntent(
                        "new-strategy-entry",
                        PAIR,
                        OrderSide.BUY,
                        OrderType.MARKET,
                        0.5,
                        strategy_id="strategy-a",
                    )
                )
            ],
            NOW,
            context,
            allow_increase=True,
        )
        assert len(venue.created) == 1
        await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0))
        assert await admission.on_projection(PAIR) == 1
        assert control.blocks_increase("strategy-a", PAIR)
        client_id = inbox.get("fenced-close")["result"]["outcomes"][0]["client_order_id"]
        await coordinator.on_exchange_update(
            venue_order(
                client_order_id=client_id,
                order_id="venue-2",
                order_type=OrderType.MARKET,
                status=OrderStatus.FILLED,
                executed=1,
            )
        )
        assert not control.blocks_increase("strategy-a", PAIR)
    finally:
        store.close()


async def test_an_unreconciled_account_refuses_an_add_and_still_takes_risk_off(tmp_path):
    """What cannot be carried out now is refused now; what takes risk off goes.

    The bot's own interface answers the request that accepted the command. An
    add is refused while the account has not been reconciled, rather than held
    for a tick that might send it long after it was asked for; a cancellation
    is carried out, and a pause applies, account or no account.
    """

    store, _, venue, coordinator, _, context, inbox, control = await setup_control(tmp_path)
    try:
        app = _bot(control, inbox, context)
        app._composition.config.runtime = SimpleNamespace(
            account_observation_failure_threshold=10, account_audit_interval_seconds=0.0
        )
        app._observe_account = AsyncMock(side_effect=RuntimeError("fixture account failure"))
        app._converge_safety = AsyncMock()
        coordinator.tick = AsyncMock(return_value=())
        control.strategies[0].on_candle_close = AsyncMock(return_value=())
        await _tick(app, coordinator, control.safety, context, NOW)
        await _audit(app, coordinator, control.safety, context)
        assert app._audit_ok is False
        created = len(venue.created)

        inbox.accept(
            parse_command(
                {
                    "request_id": "add",
                    "action": "manual_add",
                    "instrument_id": PAIR,
                    "stake_amount": 25,
                }
            )
        )
        await app.operator_command("add")
        inbox.accept(
            parse_command(
                {
                    "request_id": "cancel",
                    "action": "cancel_order",
                    "client_order_id": "protector",
                    "venue_order_id": "venue-1",
                }
            )
        )
        await app.operator_command("cancel")
        inbox.accept(parse_command({"request_id": "pause", "action": "stop"}))
        inbox.drain_lifecycle()

        assert inbox.get("add")["status"] == "rejected"
        assert inbox.get("add")["error"]["code"] == "account_not_reconciled"
        assert len(venue.created) == created
        assert inbox.get("cancel")["status"] == "completed"
        assert venue.cancelled == ["venue-1"]
        assert inbox.status()["paused"] is True
    finally:
        store.close()


async def test_a_short_on_a_venue_that_holds_none_is_rejected_by_name(tmp_path):
    """거절이지 불확실이 아니다 — 그리고 이름이 있어야 한다.

    `ShortSellingUnsupported` 는 주문이 장부에 등록되기 전, 거래소를 부르기
    전에 난다. 아무것도 보내지 않았고 아무것도 존재하지 않는다. 그런데도
    포괄 `except` 에 걸리면 `uncertain` 이 되는데, 그 상태는 이 시스템에서
    끈끈하다 — resolution flow 와 재제출 가드가 둘 다 그 값을 본다. 운영자는
    만들어진 적 없는 주문의 canonical state 를 확인하라는 말을 듣는다.
    """

    from ohlryn.live import OrderSide

    store, ledger, venue, _, _, context, inbox, control = await setup_control(tmp_path)
    try:
        # The fixture holds a long, and `manual_entry` on a held instrument is
        # refused earlier as `position_already_owned`. Flatten it, so the
        # command reaches the refusal this test is about.
        await ledger.apply_fill(
            pair=PAIR,
            strategy_id="strategy-a",
            side=OrderSide.SELL,
            quantity=1.0,
            price=100.0,
            at=NOW,
            order_id="flatten",
            client_order_id="flatten",
        )
        type(venue).SHORT_SELLING_SUPPORTED = False
        control.coordinator._venue_can_short = False
        request = parse_command(
            {
                "request_id": "short-on-cash",
                "action": "manual_entry",
                "instrument_id": PAIR,
                "side": "short",
                "stake_amount": 10,
            }
        )
        inbox.accept(request)
        await execute_accepted(control, context)

        receipt = inbox.get("short-on-cash")
        assert receipt["status"] == "rejected", receipt
        # 거절 사유는 요청 단위가 아니라 명령 단위다 -- 한 요청이 여러 주문을
        # 낼 수 있고, 거절된 것이 어느 것인지가 운영자에게 필요한 정보다.
        outcome = receipt["result"]["outcomes"][0]
        assert outcome["status"] == "rejected", outcome
        assert outcome["error"]["code"] == "short_selling_unsupported", outcome
    finally:
        type(venue).SHORT_SELLING_SUPPORTED = True
        store.close()


@pytest.mark.parametrize("refusal", ["not_sent", "unsupported"])
async def test_an_order_the_connector_refuses_before_sending_is_rejected_by_name(tmp_path, refusal):
    """거래소가 본 적 없는 주문은 거절이다 — `uncertain` 이 아니다.

    한 라이브 계정의 마지막 BTC 한 lot 처럼 수량이 거래소 단위에서 0 으로
    내림되면 커넥터는 요청을 보내기 전에 거절한다. 아무것도 존재하지 않으니
    운영자가 확인할 canonical state 도 없다. `venue_rejected` 도 아니다 —
    거래소는 이 주문을 받은 적이 없다. 지정가만 받는 거래소(KIS)에 시장가를
    내는 경우처럼 커넥터가 할 수 없는 주문도 같다 — coordinator 가 이미
    거절로 닫는다.
    """

    from ohlryn.live import ExecutionStatus, OrderNotSent, OrderSide, UnsupportedOperation

    store, ledger, venue, coordinator, _, context, inbox, control = await setup_control(tmp_path)

    async def refuse(*_args, **_kwargs):
        if refusal == "unsupported":
            raise UnsupportedOperation("kis takes limit orders only")
        raise OrderNotSent("binance", "not-sent", "order amount 1e-19 rounds to zero")

    try:
        # Flat, so the entry is not refused earlier as `position_already_owned`.
        await ledger.apply_fill(
            pair=PAIR,
            strategy_id="strategy-a",
            side=OrderSide.SELL,
            quantity=1.0,
            price=100.0,
            at=NOW,
            order_id="flatten",
            client_order_id="flatten",
        )
        venue.create_order = refuse
        inbox.accept(
            parse_command(
                {
                    "request_id": "never-sent",
                    "action": "manual_entry",
                    "instrument_id": PAIR,
                    "side": "long",
                    "stake_amount": 10,
                }
            )
        )
        await execute_accepted(control, context)

        receipt = inbox.get("never-sent")
        assert receipt["status"] == "rejected", receipt
        outcome = receipt["result"]["outcomes"][0]
        assert outcome["status"] == "rejected", outcome
        assert outcome["error"]["code"] == "order_not_sent", outcome
        submitted = coordinator.get_order(outcome["client_order_id"])
        assert submitted is not None
        assert submitted.status is ExecutionStatus.REJECTED
    finally:
        store.close()


async def test_a_close_below_the_venue_minimum_is_rejected_by_name(tmp_path):
    """주문이 안 되는 dust 는 `admission_refused` 가 아니라 이유를 붙여 거절한다."""

    from _control_fixtures import VenueWithMinimums, venue_order

    from ohlryn.live import OrderSide, OrderStatus

    store, ledger, venue, coordinator, admission, context, inbox, control = await setup_control(
        tmp_path
    )
    try:
        # The fixture's protector is gone and all but 0.0004 has been sold.
        await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0.0))
        await ledger.apply_fill(
            pair=PAIR,
            strategy_id="strategy-a",
            side=OrderSide.SELL,
            quantity=0.9996,
            price=100.0,
            at=NOW,
            order_id="most",
            client_order_id="most",
        )
        admission._venue = VenueWithMinimums(price=100.0, account=("LONG", 0.0004))
        inbox.accept(
            parse_command({"request_id": "dust", "action": "close_position", "instrument_id": PAIR})
        )
        await execute_accepted(control, context)

        receipt = inbox.get("dust")
        assert receipt["status"] == "rejected", receipt
        outcome = receipt["result"]["outcomes"][0]
        assert outcome["error"]["code"] == "below_venue_minimum", outcome
        assert len(venue.created) == 1  # the fixture's protector, nothing since
    finally:
        store.close()


@pytest.mark.parametrize(
    ("requested", "sent"),
    [
        # 0.001 BTC left at 85k is $85: a position the venue will close later.
        (0.999, 0.999),
        # 0.0005 left is under the 0.001 minimum quantity: take it too.
        (0.9995, 1.0),
    ],
    ids=["remainder-kept", "remainder-swept"],
)
async def test_an_operator_reduce_leaves_no_remainder_the_venue_cannot_close(
    tmp_path, requested, sent
):
    from _control_fixtures import VenueWithMinimums, venue_order

    from ohlryn.live import OrderStatus

    store, _, venue, coordinator, admission, context, inbox, control = await setup_control(tmp_path)
    try:
        await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0.0))
        minimums = VenueWithMinimums(price=85_000.0)
        minimums.created = venue.created
        admission._venue = minimums
        inbox.accept(
            parse_command(
                {
                    "request_id": "reduce",
                    "action": "manual_reduce",
                    "instrument_id": PAIR,
                    "amount": requested,
                }
            )
        )
        await execute_accepted(control, context)

        assert inbox.get("reduce")["status"] == "completed"
        assert venue.created[-1]["amount"] == sent
    finally:
        store.close()


async def _hold_undeclared(ledger, amount=137.0):
    """What a renamed-away Grid ID left behind: one filled rung of its old ladder."""

    from ohlryn.live import OrderSide
    from ohlryn.models.trade import OrderType

    await ledger.apply_fill(
        pair=PAIR,
        strategy_id="redacted_880b8ec63dda8675",
        side=OrderSide.BUY,
        quantity=amount,
        price=0.09,
        at=NOW,
        order_id="orphan-entry",
        client_order_id="orphan-entry",
        order_type=OrderType.LIMIT,
    )


async def test_close_of_an_undeclared_owner_decreases_in_its_name_and_closes_its_trade(tmp_path):
    """설정에서 사라진 전략 ID 의 포지션은 그 이름으로만 줄이고, 체결이 그 trade 를 닫는다."""

    from ohlryn.live import OrderSide, OrderStatus, StrategyRisk
    from ohlryn.models.trade import OrderType

    store, ledger, venue, coordinator, _, context, inbox, control = await setup_control(tmp_path)
    try:
        await _hold_undeclared(ledger)
        inbox.accept(
            parse_command(
                {
                    "request_id": "close-orphan",
                    "action": "close_position",
                    "instrument_id": PAIR,
                    "strategy_id": "redacted_880b8ec63dda8675",
                }
            )
        )
        await execute_accepted(control, context)
        receipt = inbox.get("close-orphan")
        assert receipt["status"] == "completed", receipt
        outcome = receipt["result"]["outcomes"][0]
        assert outcome["status"] == "submitted"
        assert outcome["strategy_id"] == "redacted_880b8ec63dda8675"
        submitted = coordinator.get_order(outcome["client_order_id"])
        assert submitted.strategy_id == "redacted_880b8ec63dda8675"
        assert submitted.logical_risk is StrategyRisk.DECREASE
        assert venue.created[-1]["side"] == OrderSide.SELL.value
        assert venue.created[-1]["amount"] == 137.0
        # The declared strategy's position and protector are untouched.
        assert venue.cancelled == []
        assert ledger.position(PAIR, "strategy-a").current_amount == 1.0

        await coordinator.on_exchange_update(
            venue_order(
                client_order_id=outcome["client_order_id"],
                order_id="venue-2",
                order_type=OrderType.MARKET,
                status=OrderStatus.FILLED,
                executed=137.0,
                original=137.0,
            )
        )
        assert ledger.position(PAIR, "redacted_880b8ec63dda8675") is None
        (trade,) = await store.get_trades(pair=PAIR, strategy_id="redacted_880b8ec63dda8675")
        assert not trade.is_open
        assert ledger.position(PAIR, "strategy-a").current_amount == 1.0
    finally:
        store.close()


async def test_undeclared_owner_is_cleanup_only_and_still_needs_ownership(tmp_path):
    from ohlryn.live import OrderSide

    store, ledger, venue, _, _, context, inbox, control = await setup_control(tmp_path)
    try:
        await _hold_undeclared(ledger)
        requests = {
            "entry": {"action": "manual_entry", "side": "long", "stake_amount": 10},
            "add": {"action": "manual_add", "stake_amount": 10},
            # The orphan holds BTC, not ETH, and the declared strategy's ETH
            # position is not its to close.
            "not-owned": {"action": "close_position", "instrument_id": "ETH/USDT:USDT"},
            # An ID that owns nothing is refused as it always was -- a typo
            # must not complete as a command that did nothing.
            "unknown-close": {"action": "close_position", "strategy_id": "redacted_447d5ef37f48768d"},
            "unknown-cancel": {"action": "cancel_all_orders", "strategy_id": "redacted_447d5ef37f48768d"},
            "unknown-close-all": {"action": "close_all_positions", "strategy_id": "redacted_447d5ef37f48768d"},
        }
        for request_id, fields in requests.items():
            inbox.accept(
                parse_command(
                    {
                        "request_id": request_id,
                        "instrument_id": PAIR,
                        "strategy_id": "redacted_880b8ec63dda8675",
                        **fields,
                    }
                )
            )
        # A declared ID stays bound to its declared instruments; the cleanup
        # path is for IDs this config does not name at all.
        await ledger.apply_fill(
            pair="ETH/USDT:USDT",
            strategy_id="strategy-a",
            side=OrderSide.BUY,
            quantity=1,
            price=100,
            at=NOW,
            order_id="undeclared-instrument",
            client_order_id="undeclared-instrument",
        )
        inbox.accept(
            parse_command(
                {
                    "request_id": "declared-elsewhere",
                    "action": "close_position",
                    "instrument_id": "ETH/USDT:USDT",
                    "strategy_id": "strategy-a",
                }
            )
        )
        await execute_accepted(control, context)
        assert inbox.get("entry")["error"]["code"] == "strategy_missing_or_ambiguous"
        assert inbox.get("declared-elsewhere")["error"]["code"] == "strategy_missing_or_ambiguous"
        assert inbox.get("add")["error"]["code"] == "strategy_missing_or_ambiguous"
        assert inbox.get("not-owned")["error"]["code"] == "position_not_owned"
        for request_id in ("unknown-close", "unknown-cancel", "unknown-close-all"):
            assert inbox.get(request_id)["error"]["code"] == "strategy_missing_or_ambiguous"
        assert len(venue.created) == 1
    finally:
        store.close()


async def test_orders_of_an_undeclared_owner_can_be_cancelled(tmp_path):
    from ohlryn.live import OrderIntent, OrderSide
    from ohlryn.live._order_identity import compact_grid_order_id
    from ohlryn.models.trade import OrderType

    store, _, venue, coordinator, _, context, inbox, control = await setup_control(tmp_path)
    try:
        for client_id in ("orphan-limit", compact_grid_order_id("redacted_880b8ec63dda8675", PAIR, "c", "1")):
            await coordinator.submit(
                OrderIntent(
                    client_id,
                    PAIR,
                    OrderSide.BUY,
                    OrderType.LIMIT,
                    0.1,
                    price=80,
                    rests=True,
                    strategy_id="redacted_880b8ec63dda8675",
                )
            )
        inbox.accept(
            parse_command(
                {
                    "request_id": "cancel-orphan",
                    "action": "cancel_order",
                    "client_order_id": "orphan-limit",
                    "strategy_id": "redacted_880b8ec63dda8675",
                }
            )
        )
        await execute_accepted(control, context)
        assert inbox.get("cancel-orphan")["status"] == "completed"
        assert venue.cancelled == ["venue-2"]
        inbox.accept(
            parse_command(
                {
                    "request_id": "grid-orphan",
                    "action": "cancel_grid_orders",
                    "strategy_id": "redacted_880b8ec63dda8675",
                }
            )
        )
        await execute_accepted(control, context)
        assert inbox.get("grid-orphan")["status"] == "completed"
        assert venue.cancelled == ["venue-2", "venue-3"]
        # The declared strategy's protector was never a target.
        assert coordinator.get_order("protector").status.is_terminal is False
    finally:
        store.close()


async def test_undeclared_owner_state_is_reported_at_startup_and_on_change(tmp_path, caplog):
    import logging

    from ohlryn.live import OrderIntent, OrderSide
    from ohlryn.models.trade import OrderType

    store, ledger, _, coordinator, _, _, _, control = await setup_control(tmp_path)
    try:
        app = control.route.__self__
        app._report_undeclared_owners(coordinator, ledger, startup=True)
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

        await _hold_undeclared(ledger)
        await coordinator.submit(
            OrderIntent(
                "orphan-limit",
                PAIR,
                OrderSide.BUY,
                OrderType.LIMIT,
                0.1,
                price=80,
                rests=True,
                strategy_id="redacted_880b8ec63dda8675",
            )
        )
        with caplog.at_level(logging.INFO, logger="ohlryn.live"):
            app._report_undeclared_owners(coordinator, ledger, startup=True)
            errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
            assert len(errors) == 1
            assert "redacted_880b8ec63dda8675 BTC/USDT:USDT: 1 open order(s)" in errors[0].getMessage()
            assert "redacted_880b8ec63dda8675 BTC/USDT:USDT: LONG 137" in errors[0].getMessage()
            # An audit that sees nothing new stays quiet.
            app._report_undeclared_owners(coordinator, ledger)
            assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1
            # A restart says it again, whatever was said before.
            app._report_undeclared_owners(coordinator, ledger, startup=True)
            assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 2
    finally:
        store.close()


async def test_audit_reports_an_orphan_order_that_fills_into_a_new_orphan_position(
    tmp_path, caplog
):
    """사고 그 자체: 옛 ID 사다리 한 단이 체결돼 새 고아 포지션이 생기면 감사가 다시 알린다."""

    import logging

    from ohlryn.live import OrderIntent, OrderSide, OrderStatus
    from ohlryn.models.trade import OrderType

    store, ledger, venue, coordinator, _, _, _, control = await setup_control(tmp_path)
    try:
        app = control.route.__self__
        await coordinator.submit(
            OrderIntent(
                "orphan-rung",
                PAIR,
                OrderSide.BUY,
                OrderType.LIMIT,
                137,
                price=80,
                rests=True,
                strategy_id="redacted_880b8ec63dda8675",
            )
        )
        app._report_undeclared_owners(coordinator, ledger, startup=True)
        await coordinator.on_exchange_update(
            venue_order(
                client_order_id="orphan-rung",
                order_id="venue-2",
                order_type=OrderType.LIMIT,
                side=OrderSide.BUY,
                status=OrderStatus.FILLED,
                executed=137,
                original=137,
            )
        )
        assert ledger.position(PAIR, "redacted_880b8ec63dda8675") is not None
        app._composition.venue = SimpleNamespace(
            get_positions=AsyncMock(return_value=[]),
            get_open_orders=AsyncMock(return_value=[]),
        )
        app._reconcile_positions = AsyncMock()
        app._remember_external_orders = lambda *args, **kwargs: None
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="ohlryn.live"):
            await app._observe_account(coordinator, ledger)
        (report,) = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert "redacted_880b8ec63dda8675 BTC/USDT:USDT: LONG 137" in report
    finally:
        store.close()


def _bot(control, inbox, context):
    """The run around `control`, as `operator_command` finds it while ticking."""

    app = control.route.__self__
    app._operator_control = control
    app._control_store = inbox
    app._live_context = context
    control.increase_admission = app._increase_admission
    control.refuse_increase = app._increase_refusal
    return app


async def test_a_safety_halt_command_is_queued_ahead_of_decisions(tmp_path):
    """A halt takes risk off: it goes ahead of a decision due at the same moment."""

    from ohlryn.application.live.schedule import Priority

    store, _, venue, coordinator, _, context, inbox, control = await setup_control(tmp_path)
    try:
        app = _bot(control, inbox, context)
        queued: list = []

        async def run_now(key, task, *, priority, label):
            queued.append((key, priority))

        app._scheduler.run_now = run_now
        inbox.accept(
            parse_command(
                {"request_id": "halt", "action": "safety_halt", "reason": "operator drill"}
            )
        )
        await app.operator_command("halt")
        inbox.accept(
            parse_command(
                {
                    "request_id": "add",
                    "action": "manual_add",
                    "instrument_id": PAIR,
                    "stake_amount": 25,
                }
            )
        )
        await app.operator_command("add")

        assert queued == [
            (("operator", "halt"), Priority.PROTECT),
            (("operator", "add"), Priority.EVENT),
        ]
    finally:
        store.close()


async def test_a_bot_that_is_not_running_refuses_an_order_command(tmp_path):
    store, _, venue, _, _, context, inbox, control = await setup_control(tmp_path)
    try:
        app = _bot(control, inbox, context)
        created = len(venue.created)
        app._operator_control = None
        inbox.accept(
            parse_command(
                {"request_id": "early", "action": "close_position", "instrument_id": PAIR}
            )
        )
        await app.operator_command("early")

        app._operator_control = control
        app.stop()
        inbox.accept(
            parse_command({"request_id": "late", "action": "close_position", "instrument_id": PAIR})
        )
        await app.operator_command("late")

        for request_id in ("early", "late"):
            assert inbox.get(request_id)["status"] == "rejected"
            assert inbox.get(request_id)["error"]["code"] == "bot_not_running"
        assert len(venue.created) == created
    finally:
        store.close()


async def test_a_paused_bot_refuses_an_add_and_carries_out_a_close(tmp_path):
    store, ledger, venue, _, _, context, inbox, control = await setup_control(tmp_path)
    try:
        app = _bot(control, inbox, context)
        inbox.set_paused(True)
        inbox.accept(
            parse_command(
                {
                    "request_id": "add",
                    "action": "manual_add",
                    "instrument_id": PAIR,
                    "stake_amount": 25,
                }
            )
        )
        await app.operator_command("add")
        inbox.accept(
            parse_command(
                {"request_id": "close", "action": "close_position", "instrument_id": PAIR}
            )
        )
        await app.operator_command("close")

        assert inbox.get("add")["error"]["code"] == "paused"
        # Behind the strategy's resting protector, the close is retained rather than sent.
        assert inbox.get("close")["result"]["outcomes"][0]["status"] == "deferred"
        assert venue.cancelled == ["venue-1"]
    finally:
        store.close()


async def test_an_operator_add_and_a_strategy_entry_pass_the_limits_one_at_a_time(tmp_path):
    """Checked side by side, both could pass a limit only one of them fits under."""

    import asyncio

    from ohlryn.application.live.handler import SubmitOrder
    from ohlryn.live import OrderIntent, OrderSide, OrderStatus, StrategyRisk
    from ohlryn.models.trade import OrderType

    store, _, _, coordinator, _, context, inbox, control = await setup_control(tmp_path)
    try:
        app = _bot(control, inbox, context)
        await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0))
        inside, most, routed = 0, 0, []

        async def limits(*_args):
            nonlocal inside, most
            inside += 1
            most = max(most, inside)
            await asyncio.sleep(0)
            return None

        async def route(_coordinator, _safety, command, _now):
            nonlocal inside
            await asyncio.sleep(0)
            routed.append(command.intent.client_order_id)
            inside -= 1
            return True

        app._breaches_limits, app._route = limits, route
        control.limits, control.route = limits, route
        strategy = control.strategies[0]
        entry = SubmitOrder(
            OrderIntent(
                "strategy-entry",
                PAIR,
                OrderSide.BUY,
                OrderType.MARKET,
                0.1,
                strategy_id=strategy.strategy_id,
                logical_risk=StrategyRisk.INCREASE,
            )
        )
        inbox.accept(
            parse_command(
                {
                    "request_id": "add",
                    "action": "manual_add",
                    "instrument_id": PAIR,
                    "stake_amount": 25,
                }
            )
        )

        await asyncio.gather(
            app._apply_commands(
                coordinator, control.safety, strategy, (entry,), NOW, context, allow_increase=True
            ),
            app.operator_command("add"),
        )

        assert len(routed) == 2
        assert most == 1
    finally:
        store.close()


async def test_a_close_waiting_on_a_cancellation_is_carried_on_by_the_order_update(tmp_path):
    """No tick reads the inbox, so the order's own update is what carries the close on."""

    from ohlryn.live import OrderIntent, OrderSide, OrderStatus
    from ohlryn.models.trade import OrderType

    store, ledger, venue, coordinator, admission, context, inbox, control = await setup_control(
        tmp_path
    )
    try:
        app = _bot(control, inbox, context)
        app._decrease_admission = admission
        await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0))
        await coordinator.submit(
            OrderIntent(
                "pending-add",
                PAIR,
                OrderSide.BUY,
                OrderType.LIMIT,
                0.5,
                price=100,
                strategy_id="strategy-a",
            )
        )
        inbox.accept(
            parse_command(
                {"request_id": "close", "action": "close_position", "instrument_id": PAIR}
            )
        )
        await app.operator_command("close")
        assert inbox.get("close")["result"]["outcomes"][-1]["status"] == "waiting_for_cancellation"

        await coordinator.on_exchange_update(
            venue_order(
                client_order_id="pending-add",
                order_id="venue-2",
                order_type=OrderType.LIMIT,
                side=OrderSide.BUY,
                status=OrderStatus.CANCELED,
                executed=0,
                original=0.5,
            )
        )
        # What the order stream calls after applying a pushed update.
        await app._after_order_change(PAIR)

        assert inbox.get("close")["status"] == "completed"
        assert venue.created[-1]["amount"] == 1.0
    finally:
        store.close()


async def test_a_tick_reads_no_command_from_the_inbox(tmp_path):
    store, _, venue, coordinator, _, context, inbox, control = await setup_control(tmp_path)
    try:
        app = _bot(control, inbox, context)
        app._observe_account = AsyncMock()
        app._converge_safety = AsyncMock()
        coordinator.tick = AsyncMock(return_value=())
        control.strategies[0].on_candle_close = AsyncMock(return_value=())
        created = len(venue.created)
        inbox.accept(
            parse_command({"request_id": "left", "action": "close_position", "instrument_id": PAIR})
        )

        await _tick(app, coordinator, control.safety, context, NOW)

        assert inbox.get("left")["status"] == "queued"
        assert len(venue.created) == created
    finally:
        store.close()


async def test_a_strategy_entry_caught_mid_admission_does_not_reopen_a_finished_close(tmp_path):
    """An entry checked before the operator's close, and sent after it, reopens the position.

    The request runs between the tick's own awaits. An entry that had passed
    "is a close in progress" before the close began, and was still on its way
    to the venue when the close finished, used to go out after it.
    """

    import asyncio

    from ohlryn.application.live.handler import SubmitOrder
    from ohlryn.live import OrderIntent, OrderSide, StrategyRisk
    from ohlryn.models.trade import OrderType

    store, _, venue, coordinator, admission, context, inbox, control = await setup_control(tmp_path)
    try:
        app = _bot(control, inbox, context)
        app._decrease_admission = admission
        strategy = control.strategies[0]
        checking, release = asyncio.Event(), asyncio.Event()
        limits = app._breaches_limits

        async def slow_limits(owner, command, ctx):
            if isinstance(command, SubmitOrder) and command.intent.client_order_id == "entry":
                checking.set()
                await release.wait()
            return await limits(owner, command, ctx)

        app._breaches_limits = slow_limits
        app._audit_ok = True
        entry = SubmitOrder(
            OrderIntent(
                "entry",
                PAIR,
                OrderSide.BUY,
                OrderType.MARKET,
                0.1,
                strategy_id=strategy.strategy_id,
                logical_risk=StrategyRisk.INCREASE,
            )
        )
        sending = asyncio.create_task(
            app._apply_commands(
                coordinator, control.safety, strategy, (entry,), NOW, context, allow_increase=True
            )
        )
        await checking.wait()
        inbox.accept(
            parse_command(
                {"request_id": "close", "action": "close_position", "instrument_id": PAIR}
            )
        )
        closing = asyncio.create_task(app.operator_command("close"))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(sending, closing)

        sent = [order["client_order_id"] for order in venue.created]
        # Either the entry went first and the close cancels it or closes it with
        # the rest -- or the close went first and the entry is held back. Never
        # an entry sent into a close that has already been reported finished.
        if "entry" in sent:
            assert inbox.get("close")["result"]["outcomes"][0]["client_order_id"] == "entry"
        else:
            assert app._suppressed >= 1
    finally:
        store.close()


async def test_a_pause_that_lands_while_an_operator_add_waits_its_turn_refuses_it(tmp_path):
    """The pause is read again where the add is admitted, not only when it arrived."""

    import asyncio

    from ohlryn.live import OrderStatus

    store, _, venue, coordinator, _, context, inbox, control = await setup_control(tmp_path)
    try:
        app = _bot(control, inbox, context)
        await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0))
        created = len(venue.created)
        inbox.accept(
            parse_command(
                {
                    "request_id": "add",
                    "action": "manual_add",
                    "instrument_id": PAIR,
                    "stake_amount": 25,
                }
            )
        )
        await app._increase_admission.acquire()
        adding = asyncio.create_task(app.operator_command("add"))
        for _ in range(10):
            await asyncio.sleep(0)
        inbox.accept(parse_command({"request_id": "pause", "action": "stop"}))
        inbox.drain_lifecycle()
        app._increase_admission.release()
        await adding

        receipt = inbox.get("add")
        assert receipt["result"]["outcomes"][0]["error"]["code"] == "paused"
        assert len(venue.created) == created
    finally:
        store.close()


async def test_a_strategy_entry_admitted_while_a_close_is_on_its_way_is_held_back(tmp_path):
    """Planned but not yet at the venue, a close is still a close in progress."""

    import asyncio

    from ohlryn.application.live.handler import SubmitOrder
    from ohlryn.live import OrderIntent, OrderSide, StrategyRisk
    from ohlryn.models.trade import OrderType

    store, _, venue, coordinator, admission, context, inbox, control = await setup_control(tmp_path)
    try:
        app = _bot(control, inbox, context)
        app._decrease_admission = admission
        planned, release = asyncio.Event(), asyncio.Event()
        limits = control.limits

        async def slow_limits(owner, command, ctx):
            planned.set()
            await release.wait()
            return await limits(owner, command, ctx)

        control.limits = slow_limits
        strategy = control.strategies[0]
        inbox.accept(
            parse_command(
                {"request_id": "close", "action": "close_position", "instrument_id": PAIR}
            )
        )
        closing = asyncio.create_task(app.operator_command("close"))
        await planned.wait()
        entry = SubmitOrder(
            OrderIntent(
                "entry",
                PAIR,
                OrderSide.BUY,
                OrderType.MARKET,
                0.1,
                strategy_id=strategy.strategy_id,
                logical_risk=StrategyRisk.INCREASE,
            )
        )
        await app._apply_commands(
            coordinator, control.safety, strategy, (entry,), NOW, context, allow_increase=True
        )
        release.set()
        await closing

        assert "entry" not in [order["client_order_id"] for order in venue.created]
    finally:
        store.close()


async def test_a_tick_carries_on_a_close_whose_cancellation_settled_unannounced(tmp_path):
    from ohlryn.live import OrderIntent, OrderSide, OrderStatus
    from ohlryn.models.trade import OrderType

    store, ledger, venue, coordinator, admission, context, inbox, control = await setup_control(
        tmp_path
    )
    try:
        app = _bot(control, inbox, context)
        app._decrease_admission = admission
        app._observe_account = AsyncMock()
        app._converge_safety = AsyncMock()
        control.strategies[0].on_candle_close = AsyncMock(return_value=())
        await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0))
        await coordinator.submit(
            OrderIntent(
                "pending-add",
                PAIR,
                OrderSide.BUY,
                OrderType.LIMIT,
                0.5,
                price=100,
                strategy_id="strategy-a",
            )
        )
        inbox.accept(
            parse_command(
                {"request_id": "close", "action": "close_position", "instrument_id": PAIR}
            )
        )
        await app.operator_command("close")
        # Settled by a path that announces nothing to the run.
        await coordinator.on_exchange_update(
            venue_order(
                client_order_id="pending-add",
                order_id="venue-2",
                order_type=OrderType.LIMIT,
                side=OrderSide.BUY,
                status=OrderStatus.CANCELED,
                executed=0,
                original=0.5,
            )
        )
        assert inbox.get("close")["status"] == "executing"
        coordinator.tick = AsyncMock(return_value=())

        await _tick(app, coordinator, control.safety, context, NOW)

        assert inbox.get("close")["status"] == "completed"
    finally:
        store.close()


async def test_a_close_that_fails_part_way_does_not_hold_back_the_strategy_for_good(
    tmp_path, monkeypatch
):
    """The close-in-progress mark goes with the close, however the close ends."""

    import sqlite3

    store, _, venue, coordinator, admission, context, inbox, control = await setup_control(tmp_path)
    try:
        app = _bot(control, inbox, context)
        app._decrease_admission = admission
        finish = inbox.finish

        def busy_once(*args, **kwargs):
            monkeypatch.setattr(inbox, "finish", finish)
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(inbox, "finish", busy_once)
        inbox.accept(
            parse_command(
                {"request_id": "close", "action": "close_position", "instrument_id": PAIR}
            )
        )
        with pytest.raises(sqlite3.OperationalError):
            await app.operator_command("close")

        strategy = control.strategies[0]
        assert not control.blocks_increase(strategy.strategy_id, PAIR)
    finally:
        store.close()


def _resume(request_id: str, strategy_id: str) -> dict:
    return parse_command(
        {"request_id": request_id, "action": "resume_portfolio", "strategy_id": strategy_id}
    )


def test_a_resume_names_the_portfolio_strategy():
    with pytest.raises(ValueError, match="strategy_id is required"):
        parse_command({"request_id": "r", "action": "resume_portfolio"})
    with pytest.raises(ValueError, match="fields not supported"):
        parse_command(
            {
                "request_id": "r",
                "action": "resume_portfolio",
                "strategy_id": "p",
                "instrument_id": PAIR,
            }
        )


async def test_a_resume_wakes_the_stopped_portfolio_and_refuses_one_that_is_not(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ohlryn.application.live.portfolio import PortfolioResumeRefused

    store, _, _, _, _, context, inbox, control = await setup_control(tmp_path)
    try:
        app = _bot(control, inbox, context)
        stopped = SimpleNamespace(
            strategy_id="portfolio",
            resume_stopped_portfolio=AsyncMock(
                return_value={"target_id": "t", "phase": "OPEN", "unfinished": ["P0"]}
            ),
        )
        running = SimpleNamespace(
            strategy_id="running",
            resume_stopped_portfolio=AsyncMock(
                side_effect=PortfolioResumeRefused("portfolio_not_stopped")
            ),
        )
        app._composition.strategies = (*app._composition.strategies, stopped, running)
        control.handlers["resume_portfolio"] = app._resume_portfolio_command
        informed: list[str] = []
        app._inform = AsyncMock(side_effect=informed.append)
        for request_id, strategy_id in (
            ("stopped", "portfolio"),
            ("running", "running"),
            ("not-a-portfolio", "strategy-a"),
            ("unknown", "nobody"),
        ):
            inbox.accept(_resume(request_id, strategy_id))
            await app.operator_command(request_id)

        assert inbox.get("stopped")["status"] == "completed"
        assert inbox.get("stopped")["result"]["portfolio"]["unfinished"] == ["P0"]
        # Its orders go through the run's portfolio resume, not from the command.
        assert app._portfolio_resume_ids == {"portfolio"}
        assert informed == [
            "▶️ portfolio: portfolio rebalance resumed by the operator "
            "(unfinished: P0); quoted again from the first step"
        ]
        assert inbox.get("running")["error"]["code"] == "portfolio_not_stopped"
        assert inbox.get("not-a-portfolio")["error"]["code"] == "portfolio_not_configured"
        assert inbox.get("unknown")["error"]["code"] == "strategy_missing_or_ambiguous"
        running.resume_stopped_portfolio.assert_awaited_once()

        # Resuming adds exposure: a paused bot refuses it.
        inbox.set_paused(True)
        inbox.accept(_resume("paused", "portfolio"))
        await app.operator_command("paused")
        assert inbox.get("paused")["error"]["code"] == "paused"
        stopped.resume_stopped_portfolio.assert_awaited_once()
    finally:
        store.close()
