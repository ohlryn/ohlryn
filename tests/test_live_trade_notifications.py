"""Notification policy with a durable ledger, fake transport and deterministic time."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from ohlryn.application.live.bot_config import TelegramSettings
from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
from ohlryn.application.live.telegram import TelegramNotifier
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import (
    ExecutionEvent,
    ExecutionEventKind,
    ExecutionEventSeverity,
    ExecutionStatus,
    OrderSide,
)
from ohlryn.models.trade import OrderType


class Clock:
    def __init__(self):
        self.time = datetime(2026, 10, 3, 1, 2, 3, tzinfo=UTC)

    def now(self):
        return self.time

    def advance(self, seconds):
        self.time += timedelta(seconds=seconds)


def fill(clock, **changes):
    event = ExecutionEvent(
        event_id="entry:1",
        kind=ExecutionEventKind.FILL_APPLIED,
        severity=ExecutionEventSeverity.INFO,
        client_order_id="entry",
        order_id="venue-entry",
        symbol="BTC/USDT:USDT",
        occurred_at=clock.now(),
        status=ExecutionStatus.FILLED,
        strategy_id="breakout",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        fill_quantity=1,
        fill_quote=100,
        fill_price=100,
        cumulative_filled_quantity=1,
        cumulative_filled_quote=100,
        tag="breakout_high",
    )
    return replace(event, **changes)


def notifier(path, clock, messages):
    adapter = TelegramNotifier(path, TelegramSettings("TOKEN", "CHAT", "SERVER"), clock=clock.now)
    adapter.transport._log_and_notify = messages.append
    return adapter


async def test_unknown_cost_wait_is_bounded_and_does_not_hold_the_fill_sink(tmp_path):
    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    sink = LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 10})
    try:
        await sink.emit(fill(clock))
        await adapter.process_pending()
        assert messages == []
        clock.advance(9)
        await adapter.process_pending()
        assert messages == []
        clock.advance(1)
        await adapter.process_pending()
        assert len(messages) == 1
        text = messages[0]
        assert "⚠️ 진입 체결 · 보호 확인 지연 · BTC/USDT:USDT LONG" in text
        assert "breakout · #1" in text
        assert "[체결]" in text and "[보호]" in text and "[비용]" in text
        assert "수수료 미확인" in text and "슬리피지 미측정" in text
        assert "체결 10-03 10:02:03 KST" in text
        assert "N/A" not in text
        await adapter.emit(
            fill(clock, event_id="entry:1", occurred_at=clock.now() - timedelta(seconds=10))
        )
        await adapter.process_pending()
        assert len(messages) == 1
    finally:
        store.close()


async def confirm_fee(store, clock, amount=0.0):
    from ohlryn.live import ObservedCostEvent

    jobs = await store.claim_due_commission_jobs(
        now=clock.now(), scheduled_before=clock.now(), limit=10, lease=timedelta(seconds=1)
    )
    for job in jobs:
        await store.complete_commission_reconcile(
            job,
            exchange="fixture",
            events=[
                ObservedCostEvent(
                    exchange="fixture",
                    symbol=job.symbol,
                    event_type="commission",
                    event_id=f"fee:{job.venue_order_id}",
                    amount=amount,
                    asset="USDT",
                    event_time=clock.now(),
                    order_id=job.venue_order_id,
                )
            ],
            observed_at=clock.now(),
        )


async def apply_local_protection(store, at, *, stop=90, tp=None):
    from ohlryn.models.trade import TakeProfitRequest

    trade = (await store.get_trades())[0]
    trade.stop_loss = stop
    trade.take_profit_request = TakeProfitRequest(tp) if tp else None
    for kind in ("stop_loss", "take_profit"):
        trade.set_custom_data(
            f"live_notification_{kind}",
            {
                "placement": "local",
                "at": at.isoformat(),
                "fill_count": len(trade.orders),
                "quantity": trade.current_amount,
            },
        )
    trade.set_custom_data("live_notification_name", "Example Adjustment")
    await store.save_trade(trade)


async def test_confirmed_zero_and_local_protection_complete_one_message_before_deadline(tmp_path):
    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    sink = LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 10})
    try:
        await sink.emit(fill(clock))
        await confirm_fee(store, clock)
        await apply_local_protection(store, clock.now())
        await adapter.process_pending()
        assert len(messages) == 1
        assert "Example Adjustment (breakout) · #1" in messages[0]
        assert "SL 90 (−10%) · 봇 ✓" in messages[0]
        assert "수수료 0 USDT" in messages[0]
        assert "TP" not in messages[0]
        clock.advance(20)
        await adapter.process_pending()
        assert len(messages) == 1
    finally:
        store.close()


async def test_restart_keeps_first_deadline_merges_fills_and_confirms_cost_later(tmp_path):
    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    adapter = notifier(tmp_path, clock, messages)
    try:
        sink = LedgerFedSink(ledger, adapter, {"breakout": 10})
        first = fill(clock, status=ExecutionStatus.PARTIALLY_FILLED)
        await sink.emit(first)
        clock.advance(9)
        adapter = notifier(tmp_path, clock, messages)
        sink = LedgerFedSink(ledger, adapter, {"breakout": 10})
        second = fill(
            clock,
            event_id="entry:2",
            fill_quantity=2,
            fill_quote=202,
            fill_price=101,
            cumulative_filled_quantity=3,
            cumulative_filled_quote=302,
        )
        await sink.emit(second)
        await apply_local_protection(store, clock.now())
        await adapter.process_pending()
        assert not messages
        clock.advance(1)
        await adapter.process_pending()
        assert len(messages) == 1
        assert "× 3 BTC" in messages[0]
        assert "10-03 10:02:03 KST ~ 10-03 10:02:12 KST" in messages[0]
        assert "수수료 미확인" in messages[0]
        await confirm_fee(store, clock, 0.12)
        await adapter.process_pending()
        assert len(messages) == 2
        assert "지연 항목 확인" in messages[1] and "수수료 0.12 USDT" in messages[1]
        assert "[체결]" not in messages[1]
        adapter = notifier(tmp_path, clock, messages)
        await adapter.emit(first)
        await adapter.emit(second)
        await adapter.process_pending()
        assert len(messages) == 2
    finally:
        store.close()


async def test_create_ack_does_not_confirm_venue_protection_but_observation_does(tmp_path):
    from ohlryn.application.live.persistence import FileExecutionRepository
    from ohlryn.live import ExecutionCheckpoint, ExecutionOrderRole, ExecutionOrderSnapshot

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    sink = LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 10})
    try:
        await sink.emit(fill(clock))
        await confirm_fee(store, clock)
        await apply_local_protection(store, clock.now())
        trade = (await store.get_trades())[0]
        meta = trade.get_custom_data("live_notification_stop_loss")
        meta["placement"] = "both"
        trade.set_custom_data("live_position_order_id:vsl", "stop")
        await store.save_trade(trade)
        order = ExecutionOrderSnapshot(
            client_order_id="stop",
            order_id="venue-stop",
            symbol=trade.pair,
            side=OrderSide.SELL,
            order_type=OrderType.STOP_MARKET,
            amount=1,
            price=90,
            reduce_only=False,
            role=ExecutionOrderRole.PROTECTIVE,
            strategy_id="breakout",
            status=ExecutionStatus.PENDING,
            cumulative_filled_quantity=0,
            cumulative_filled_quote=0,
            average_fill_price=0,
            created_at=clock.now(),
            updated_at=clock.now(),
            deadline=clock.now() + timedelta(hours=1),
            cancel_requested_at=None,
            last_fill_at=None,
            event_sequence=1,
        )
        repository = FileExecutionRepository(tmp_path / "checkpoint.json")
        checkpoint = ExecutionCheckpoint(1, clock.now(), (order,), (), (), 0)
        await repository.save_checkpoint(checkpoint)
        await adapter.process_pending()
        assert not messages
        clock.advance(10)
        await adapter.process_pending()
        assert "봇 ✓ / 거래소 확인 중" in messages[0]
        await repository.save_checkpoint(
            replace(checkpoint, orders=(replace(order, last_venue_observed_at=clock.now()),))
        )
        await adapter.process_pending()
        assert len(messages) == 2
        assert "봇 ✓ / 거래소 ✓" in messages[1]
        await adapter.process_pending()
        assert len(messages) == 2
    finally:
        store.close()


async def test_protection_failure_is_immediate_and_recovery_does_not_wait_for_cost(tmp_path):
    from ohlryn.live import ExecutionOrderRole

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    sink = LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 10})
    try:
        await sink.emit(fill(clock))
        failure = fill(
            clock,
            event_id="stop:rejected",
            client_order_id="stop",
            order_id="venue-stop",
            kind=ExecutionEventKind.SUBMISSION_REJECTED,
            role=ExecutionOrderRole.PROTECTIVE,
            status=ExecutionStatus.REJECTED,
            order_type=OrderType.STOP_MARKET,
            fill_quantity=0,
        )
        await adapter.emit(failure)
        await adapter.emit(failure)
        assert len(messages) == 1
        assert "🚨 보호 실패" in messages[0] and "[보호]" in messages[0]
        await apply_local_protection(store, clock.now())
        await adapter.process_pending()
        assert len(messages) == 2
        assert "✅ 보호 복구" in messages[1]
        assert "[비용]" not in messages[1]
        clock.advance(10)
        await adapter.process_pending()
        assert len(messages) == 3
        assert "수수료 미확인" in messages[2]
    finally:
        store.close()


async def test_protection_only_changes_first_and_breakeven_immediate_trailing_fixed_bucket(
    tmp_path,
):
    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    try:
        await LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 10}).emit(fill(clock))
        await confirm_fee(store, clock)
        await apply_local_protection(store, clock.now(), stop=90)
        await adapter.process_pending()
        assert len(messages) == 1
        clock.advance(5)
        await apply_local_protection(store, clock.now(), stop=100)
        await adapter.process_pending()
        assert len(messages) == 2
        assert "손절 변경" in messages[-1] and "SL 90 → 100" in messages[-1]
        assert "본전 이동" in messages[-1]
        clock.advance(1)
        await apply_local_protection(store, clock.now(), stop=101)
        await adapter.process_pending()
        assert len(messages) == 2
        clock.advance(59)
        adapter = notifier(tmp_path, clock, messages)
        await apply_local_protection(store, clock.now(), stop=102)
        await adapter.process_pending()
        assert len(messages) == 2
        clock.advance(1)
        await adapter.process_pending()
        assert len(messages) == 3
        assert "SL 100 → 102" in messages[-1]
        assert "적용 10-03 10:03:08 KST" in messages[-1]
        await adapter.process_pending()
        assert len(messages) == 3
    finally:
        store.close()


async def test_reference_price_measures_slippage_and_close_keeps_pnl_icon_contract(tmp_path):
    from ohlryn.application.live.persistence import FileExecutionRepository
    from ohlryn.live import ExecutionCheckpoint, ExecutionOrderRole, ExecutionOrderSnapshot

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    ledger = LivePositionLedger(store)
    sink = LedgerFedSink(ledger, adapter, {"breakout": 1})
    repository = FileExecutionRepository(tmp_path / "checkpoint.json")
    try:
        order = ExecutionOrderSnapshot(
            client_order_id="entry",
            order_id="venue-entry",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=1,
            price=99,
            reduce_only=False,
            role=ExecutionOrderRole.PRIMARY,
            strategy_id="breakout",
            status=ExecutionStatus.FILLED,
            cumulative_filled_quantity=1,
            cumulative_filled_quote=100,
            average_fill_price=100,
            created_at=clock.now(),
            updated_at=clock.now(),
            deadline=clock.now() + timedelta(hours=1),
            cancel_requested_at=None,
            last_fill_at=clock.now(),
            event_sequence=1,
        )
        await repository.save_checkpoint(ExecutionCheckpoint(1, clock.now(), (order,), (), (), 0))
        await sink.emit(fill(clock, order_type=OrderType.LIMIT))
        await confirm_fee(store, clock, 0.2)
        await apply_local_protection(store, clock.now())
        await adapter.process_pending()
        assert "슬리피지 +1.0101%" in messages[-1]
        clock.advance(1)
        await sink.emit(
            fill(
                clock,
                event_id="exit:1",
                client_order_id="exit",
                order_id="venue-exit",
                side=OrderSide.SELL,
                fill_price=100,
                fill_quote=100,
                tag="stop_loss",
            )
        )
        await confirm_fee(store, clock, 0.3)
        await adapter.process_pending()
        assert len(messages) == 2
        assert messages[-1].startswith("💰 청산 완료")
        assert "총 수수료 0.5 USDT" in messages[-1]
        assert "펀딩 미확인" in messages[-1]
        assert "[사유]\n손절" in messages[-1]
        assert "손절 변경" not in messages[-1]
    finally:
        store.close()


async def test_new_fill_add_and_partial_take_profit_share_trade_id_and_update_protection(tmp_path):
    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    adapter = notifier(tmp_path, clock, messages)
    sink = LedgerFedSink(ledger, adapter, {"breakout": 10})
    try:
        await sink.emit(fill(clock))
        await apply_local_protection(store, clock.now())
        await confirm_fee(store, clock)
        await adapter.process_pending()
        clock.advance(2)
        await sink.emit(fill(clock, event_id="add:1", client_order_id="add", order_id="venue-add"))
        await apply_local_protection(store, clock.now(), stop=92)
        await confirm_fee(store, clock)
        await adapter.process_pending()
        assert len(messages) == 2
        assert "➕ 추가 진입" in messages[-1] and "보유 1 → 2 BTC" in messages[-1]
        clock.advance(2)
        await sink.emit(
            fill(
                clock,
                event_id="tp:1",
                client_order_id="tp",
                order_id="venue-tp",
                side=OrderSide.SELL,
                fill_price=110,
                fill_quote=110,
                tag="vtp",
            )
        )
        await apply_local_protection(store, clock.now(), stop=95)
        await confirm_fee(store, clock)
        await adapter.process_pending()
        assert len(messages) == 3
        assert "부분 청산" in messages[-1] and "이번 실현 손익 10 USDT" in messages[-1]
        assert "SL 95" in messages[-1] and "[사유]\n익절" in messages[-1]
        assert all("· #1" in message for message in messages)
        clock.advance(61)
        await adapter.process_pending()
        assert len(messages) == 3
    finally:
        store.close()


async def test_protection_repository_cannot_hold_later_fill_delivery(tmp_path):
    import asyncio

    class SlowRepository:
        async def load_checkpoint(self):
            await asyncio.Event().wait()

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    from ohlryn.application.live.persistence import JsonlEventSink

    adapter.connect_events(SlowRepository(), JsonlEventSink(tmp_path / "custom-events.jsonl"))
    sink = LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 10})
    try:
        await asyncio.wait_for(sink.emit(fill(clock)), timeout=0.1)
        await asyncio.wait_for(
            sink.emit(
                fill(
                    clock,
                    event_id="second:1",
                    client_order_id="second",
                    order_id="venue-second",
                    strategy_id="second",
                )
            ),
            timeout=0.1,
        )
        clock.advance(10)
        await adapter.process_pending()
        assert len(messages) == 2
        assert all("수수료 미확인" in message for message in messages)
    finally:
        store.close()


async def test_failed_protection_recovers_once_after_timeout(tmp_path):
    from ohlryn.live import ExecutionOrderRole

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    try:
        await LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 10}).emit(fill(clock))
        clock.advance(10)
        await adapter.process_pending()
        await adapter.emit(
            fill(
                clock,
                event_id="stop:reject",
                client_order_id="stop",
                order_id=None,
                kind=ExecutionEventKind.SUBMISSION_REJECTED,
                role=ExecutionOrderRole.PROTECTIVE,
                order_type=OrderType.STOP_MARKET,
                status=ExecutionStatus.REJECTED,
                fill_quantity=0,
            )
        )
        await apply_local_protection(store, clock.now())
        await adapter.process_pending()
        assert len(messages) == 3
        assert messages[-1].startswith("✅ 보호 복구")
        await confirm_fee(store, clock)
        await adapter.process_pending()
        assert len(messages) == 4 and "[비용]" in messages[-1] and "[보호]" not in messages[-1]
    finally:
        store.close()


async def test_partial_tp_percent_and_configured_name_are_preserved(tmp_path):
    from ohlryn.models.trade import TakeProfitRequest

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = TelegramNotifier(
        tmp_path,
        TelegramSettings("TOKEN", "CHAT", "SERVER"),
        clock=clock.now,
        strategy_names={"breakout": "Configured Breakout"},
    )
    adapter.transport._log_and_notify = messages.append
    try:
        await LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 10}).emit(fill(clock))
        clock.advance(10)
        await adapter.process_pending()
        assert "Configured Breakout (breakout)" in messages[0]
        await apply_local_protection(store, clock.now(), tp=120)
        trade = (await store.get_trades())[0]
        trade.take_profit_request = TakeProfitRequest(price=120, percent=0.5, tag="tp-stage-1")
        await store.save_trade(trade)
        await adapter.process_pending()
        assert "활성 단계 50%" in messages[-1]
        clock.advance(1)
        trade.take_profit_request = TakeProfitRequest(price=125, percent=0.25, tag="tp-stage-2")
        trade.custom_data["live_notification_take_profit"]["at"] = clock.now().isoformat()
        await store.save_trade(trade)
        await adapter.process_pending()
        clock.advance(60)
        await adapter.process_pending()
        assert "활성 단계 25%" in messages[-1]
    finally:
        store.close()


async def test_venue_minimum_shortfall_is_immediate_and_not_success(tmp_path):
    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    try:
        await LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 10}).emit(fill(clock))
        await apply_local_protection(store, clock.now())
        trade = (await store.get_trades())[0]
        trade.custom_data["live_notification_stop_loss"]["placement"] = "both"
        trade.set_custom_data("live_venue_protection_shortfall:vsl", "90:0")
        trade.set_custom_data("live_notification_failure_at:vsl", clock.now().isoformat())
        await store.save_trade(trade)
        await adapter.process_pending()
        assert len(messages) == 1
        assert "🚨 보호 실패" in messages[0] and "최소 주문 수량" in messages[0]
        assert "거래소 ✓" not in messages[0]
        await adapter.process_pending()
        assert len(messages) == 1
    finally:
        store.close()


async def test_close_cleanup_without_checkpoint_is_unconfirmed(tmp_path):
    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    sink = LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 1})
    try:
        await sink.emit(fill(clock))
        await sink.emit(
            fill(
                clock,
                event_id="close:1",
                client_order_id="close",
                order_id="venue-close",
                side=OrderSide.SELL,
                fill_price=99,
                fill_quote=99,
                tag="stop_loss",
            )
        )
        clock.advance(10)
        await adapter.process_pending()
        closed = [message for message in messages if "청산 완료" in message]
        assert len(closed) == 1 and closed[0].startswith("❌")
        assert "정리 확인 중" in closed[0] and "정리 ✓" not in closed[0]
        assert "[사유]\n손절" in closed[0]
    finally:
        store.close()
