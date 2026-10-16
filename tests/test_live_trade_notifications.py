"""Notification policy with a durable ledger, fake transport and deterministic time."""

import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from _execution_doubles import MemoryEventSink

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
        assert "체결 100 × 1 BTC · 증거금 10 USDT · 10배" in text
        assert "SL 확인 중" in text
        assert len(text.splitlines()) <= 7 and "\n\n" not in text
        assert "수수료 미확인" in text and "슬리피지 미측정" in text
        assert "사유 breakout_high · 10-03 10:02:03 KST" in text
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
        assert "체결 " not in messages[1]
        adapter = notifier(tmp_path, clock, messages)
        await adapter.emit(first)
        await adapter.emit(second)
        await adapter.process_pending()
        assert len(messages) == 2
    finally:
        store.close()


async def test_replayed_partial_notifications_match_the_original_fill_watermark(tmp_path):
    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    sink = LedgerFedSink(LivePositionLedger(store), MemoryEventSink(), {"breakout": 10})
    first = fill(clock, status=ExecutionStatus.PARTIALLY_FILLED)
    second = fill(
        clock,
        event_id="entry:2",
        fill_quantity=2,
        fill_quote=202,
        fill_price=101,
        cumulative_filled_quantity=3,
        cumulative_filled_quote=302,
    )
    try:
        await sink.emit(first)
        await sink.emit(second)
        # The notifier first sees the original OPEN only after ADD is durable.
        await adapter.emit(first)
        await adapter.emit(second)
        clock.advance(10)
        await adapter.process_pending()
        assert len(messages) == 1
        assert "진입 체결" in messages[0]
        assert "추가 진입" not in messages[0]
        assert "× 3 BTC" in messages[0]
    finally:
        store.close()


async def test_create_ack_does_not_confirm_venue_protection_but_observation_does(tmp_path):
    from ohlryn.live import ExecutionOrderRole, ExecutionOrderSnapshot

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
        book = [order]
        adapter.observe_orders(lambda: tuple(book))
        await adapter.process_pending()
        assert not messages
        clock.advance(10)
        await adapter.process_pending()
        assert "봇 ✓ / 거래소 확인 중" in messages[0]
        book[0] = replace(order, last_venue_observed_at=clock.now())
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
    from ohlryn.live import ExecutionOrderRole, ExecutionOrderSnapshot

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    ledger = LivePositionLedger(store)
    sink = LedgerFedSink(ledger, adapter, {"breakout": 1})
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
        adapter.observe_orders(lambda: (order,))
        await sink.emit(fill(clock, order_type=OrderType.LIMIT, reference_price=99))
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
        assert len(messages[-1].splitlines()) <= 7 and "\n\n" not in messages[-1]
        assert "총 수수료 0.5 USDT" in messages[-1]
        assert "펀딩 미확인" in messages[-1]
        assert "사유 손절 ·" in messages[-1]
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
        assert "SL 95" in messages[-1] and "사유 익절 ·" in messages[-1]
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
        assert "사유 손절 ·" in closed[0]
    finally:
        store.close()


class Discard:
    async def emit(self, event):
        return None


class CountingRepository:
    def __init__(self):
        self.loads = 0

    async def load_checkpoint(self):
        self.loads += 1
        return None


def held_ledger_read(monkeypatch, name="get_trades", *, after=False):
    """Hold one worker ledger read, before or after it answers, until released."""
    import asyncio

    entered, release = asyncio.Event(), asyncio.Event()
    read = getattr(SqliteTradeStore, name)

    async def hold():
        if not release.is_set():
            entered.set()
            await release.wait()

    async def held(self, *args, **kwargs):
        # A fill's own trade lookup names its pair; the worker's never does.
        worker = name != "get_trades" or ("pair" not in kwargs and not args)
        if worker and not after:
            await hold()
        result = await read(self, *args, **kwargs)
        if worker and after:
            await hold()
        return result

    monkeypatch.setattr(SqliteTradeStore, name, held)
    return entered, release


async def test_one_pass_reads_neither_closed_trades_nor_the_checkpoint(tmp_path, monkeypatch):
    from ohlryn.application.live.persistence import JsonlEventSink

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    adapter = notifier(tmp_path, clock, messages)
    repository = CountingRepository()
    adapter.connect_events(repository, JsonlEventSink(tmp_path / "events.jsonl"))
    loaded: list[int] = []

    def spy(read):
        async def recorded(self, *args, **kwargs):
            trades = await read(self, *args, **kwargs)
            loaded.extend(trade.id for trade in trades)
            return trades

        return recorded

    try:
        # A finished trade the ledger keeps forever, with nothing left to announce.
        quiet = LedgerFedSink(ledger, Discard(), {"breakout": 1})
        await quiet.emit(fill(clock, event_id="old:1", client_order_id="old", order_id="v-old"))
        await quiet.emit(
            fill(
                clock,
                event_id="old:2",
                client_order_id="old-exit",
                order_id="v-old-exit",
                side=OrderSide.SELL,
            )
        )
        closed = await store.get_trades(is_open=False)
        assert len(closed) == 1
        await LedgerFedSink(ledger, adapter, {"breakout": 1}).emit(fill(clock))
        for name in ("get_trades", "get_trades_by_id"):
            monkeypatch.setattr(SqliteTradeStore, name, spy(getattr(SqliteTradeStore, name)))
        clock.advance(10)
        await adapter.process_pending()
        assert len(messages) == 1 and "진입" in messages[0]
        assert loaded and closed[0].id not in loaded
        assert repository.loads == 0
    finally:
        store.close()


async def test_fill_delivery_does_not_wait_for_the_worker_ledger_read(tmp_path, monkeypatch):
    import asyncio

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    sink = LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 10})
    entered, release = held_ledger_read(monkeypatch)
    worker = asyncio.create_task(adapter.process_pending())
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        # The coordinator awaits this inside its checkpoint lock.
        await asyncio.wait_for(sink.emit(fill(clock)), timeout=1)
        release.set()
        await worker
        clock.advance(10)
        await adapter.process_pending()
        assert len(messages) == 1 and "진입" in messages[0]
    finally:
        release.set()
        await asyncio.gather(worker, return_exceptions=True)
        store.close()


async def test_fill_landing_after_a_pass_read_costs_waits_for_the_next_pass(tmp_path, monkeypatch):
    """Why the lock may be released while the ledger is read.

    A fill on the same order resets its commission to unconfirmed and joins
    the waiting batch. Costs read before that fill must not be sent as
    covering it; the batch waits a pass, and every fill is announced once.
    """
    import asyncio
    import re

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    sink = LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 10})
    try:
        await sink.emit(fill(clock))
        await confirm_fee(store, clock, 0.1)
        clock.advance(10)
        entered, release = held_ledger_read(monkeypatch, "notification_order_fee", after=True)
        worker = asyncio.create_task(adapter.process_pending())
        await asyncio.wait_for(entered.wait(), timeout=1)
        emitted = asyncio.create_task(
            sink.emit(
                fill(
                    clock,
                    event_id="entry:2",
                    cumulative_filled_quantity=2,
                    cumulative_filled_quote=200,
                )
            )
        )
        await asyncio.sleep(0.05)
        release.set()
        await asyncio.gather(worker, emitted)
        for _ in range(3):
            clock.advance(10)
            await adapter.process_pending()
        fills = [
            (float(quantity), message)
            for message in messages
            for quantity in re.findall(r"체결 [\d,.]+ × ([\d.]+) BTC", message)
        ]
        assert sum(quantity for quantity, _ in fills) == 2, messages
        assert all("수수료 미확인" in message for quantity, message in fills if quantity == 2), (
            messages
        )
    finally:
        store.close()


async def test_book_is_unknown_until_the_run_binds_it_even_with_a_checkpoint_on_disk(tmp_path):
    """Restart window: the notifier starts before the coordinator has recovered.

    A checkpoint left by the previous process is not read. Until the run binds
    the recovered book, cleanup stays unconfirmed; once bound, a follow-up
    confirms it.
    """
    from ohlryn.application.live.persistence import FileExecutionRepository
    from ohlryn.live import ExecutionCheckpoint

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    sink = LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 1})
    await FileExecutionRepository(tmp_path / "checkpoint.json").save_checkpoint(
        ExecutionCheckpoint(1, clock.now(), (), (), (), 0)
    )
    try:
        await sink.emit(fill(clock))
        await sink.emit(
            fill(
                clock,
                event_id="close:1",
                client_order_id="close",
                order_id="venue-close",
                side=OrderSide.SELL,
            )
        )
        await confirm_fee(store, clock)
        clock.advance(10)
        await adapter.process_pending()
        (closed,) = [message for message in messages if "청산 완료" in message]
        assert "정리 확인 중" in closed
        adapter.observe_orders(lambda: ())
        await adapter.process_pending()
        assert messages[-1].startswith("✅ 지연 항목 확인") and "정리 ✓" in messages[-1]
    finally:
        store.close()


async def test_journal_opens_one_connection_across_passes(tmp_path, monkeypatch):
    import sqlite3

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    journal = tmp_path / "telegram-receipts.sqlite3"
    opened: list[object] = []
    connect = sqlite3.connect

    def counted(target, *args, **kwargs):
        if str(target) == str(journal):
            opened.append(target)
        return connect(target, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counted)
    try:
        await LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 10}).emit(fill(clock))
        before = len(opened)
        for _ in range(3):
            clock.advance(5)
            await adapter.process_pending()
        assert messages
        assert len(opened) == before
    finally:
        store.close()


async def test_protection_failure_during_a_pass_is_not_followed_by_a_false_recovery(
    tmp_path, monkeypatch
):
    """The book is read where it is used, under the lock, not before the ledger read.

    The venue cancels a stop while the worker reads the ledger. The coordinator
    updates its book, then emits; the failure is recorded. A book read before
    that would still show the stop resting and announce it recovered, clearing
    the failure for good.
    """
    import asyncio

    from ohlryn.live import ExecutionOrderRole, ExecutionOrderSnapshot

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    sink = LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 10})
    try:
        await sink.emit(fill(clock))
        await confirm_fee(store, clock)
        await apply_local_protection(store, clock.now())
        trade = (await store.get_trades())[0]
        trade.custom_data["live_notification_stop_loss"]["placement"] = "venue"
        trade.set_custom_data("live_position_order_id:vsl", "stop")
        await store.save_trade(trade)
        stop = ExecutionOrderSnapshot(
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
            last_venue_observed_at=clock.now(),
        )
        book = [stop]
        adapter.observe_orders(lambda: tuple(book))
        clock.advance(10)
        await adapter.process_pending()
        sent = len(messages)
        entered, release = held_ledger_read(monkeypatch)
        worker = asyncio.create_task(adapter.process_pending())
        await asyncio.wait_for(entered.wait(), timeout=1)
        book[0] = replace(stop, status=ExecutionStatus.CANCELED)
        await adapter.emit(
            fill(
                clock,
                event_id="stop:canceled",
                client_order_id="stop",
                order_id="venue-stop",
                kind=ExecutionEventKind.TERMINAL_CONFIRMED,
                role=ExecutionOrderRole.PROTECTIVE,
                status=ExecutionStatus.CANCELED,
                order_type=OrderType.STOP_MARKET,
                fill_quantity=0,
            )
        )
        release.set()
        await worker
        await adapter.process_pending()
        later = messages[sent:]
        (failure,) = [message for message in later if "🚨 보호 실패" in message]
        # The failure's own [보호] reads the current book, not the last pass's.
        assert "거래소 ✓" not in failure
        assert not any("✅ 보호 복구" in message for message in later), later
    finally:
        store.close()


async def test_a_held_back_fill_still_suppresses_a_protection_change(tmp_path, monkeypatch):
    """A batch deferred to the next pass still counts as an unannounced fill.

    The pass reads the trade after its stop is first set, then the same order
    fills again and the batch is held back. The stop belongs in that fill's
    message; announcing it on its own first would put the change ahead of the
    fill that explains it.
    """
    import asyncio
    import re

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    sink = LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 10})
    try:
        await sink.emit(fill(clock))
        await adapter.process_pending()
        assert messages == []
        await apply_local_protection(store, clock.now())
        entered, release = held_ledger_read(monkeypatch, "get_trades", after=True)
        worker = asyncio.create_task(adapter.process_pending())
        await asyncio.wait_for(entered.wait(), timeout=1)
        await sink.emit(
            fill(
                clock,
                event_id="entry:2",
                cumulative_filled_quantity=2,
                cumulative_filled_quote=200,
            )
        )
        release.set()
        await worker
        assert messages == []
        for _ in range(2):
            clock.advance(10)
            await adapter.process_pending()
        assert not any("🛡" in message for message in messages), messages
        quantities = [
            float(quantity)
            for message in messages
            for quantity in re.findall(r"체결 [\d,.]+ × ([\d.]+) BTC", message)
        ]
        assert quantities == [2], messages
    finally:
        store.close()


async def test_a_market_fill_measures_slippage_against_its_decision_price(tmp_path):
    """2026-10-05: 시장가 체결은 기준가가 없어 슬리피지가 늘 "미측정"이었다.

    시장가 주문에는 자기 가격이 없으니, 주문을 결정할 때 본 가격이 기준이다.
    """

    from ohlryn.live import ExecutionOrderRole, ExecutionOrderSnapshot

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    sink = LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 1})
    try:
        order = ExecutionOrderSnapshot(
            client_order_id="entry",
            order_id="venue-entry",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            amount=1,
            price=None,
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
            reference_price=99,
        )
        adapter.observe_orders(lambda: (order,))
        await sink.emit(fill(clock, reference_price=99))
        await confirm_fee(store, clock, 0.2)
        await apply_local_protection(store, clock.now(), stop=90.3437)
        await adapter.process_pending()

        assert "슬리피지 +1.0101%" in messages[-1]
        # A computed distance reads as two decimals at most.
        assert "SL 90.3437 (−9.66%)" in messages[-1]

        clock.advance(1)
        await sink.emit(
            fill(
                clock,
                event_id="exit:1",
                client_order_id="exit",
                order_id="venue-exit",
                side=OrderSide.SELL,
                fill_price=99.6131,
                fill_quote=99.6131,
                tag="stop_loss",
            )
        )
        await confirm_fee(store, clock, 0.3)
        await adapter.process_pending()
        (pnl,) = [line for line in messages[-1].splitlines() if "손익" in line and "%" in line]
        assert re.search(r"\((-?[\d,]+(\.\d{1,2})?)%\)$", pnl), pnl
    finally:
        store.close()


def test_a_computed_percentage_reads_as_at_most_two_decimals():
    """2026-10-05: 청산 알림이 "-0.386847195358%", SL 거리가 "−0.656923030974%"였다."""

    from ohlryn.application.live.trade_notifications import percent

    assert percent(-0.386847195358) == "-0.39"
    assert percent(0.656923030974) == "0.66"
    assert percent(10.0) == "10"
    assert percent(-0.001) == "0"
    assert percent(1234.5678) == "1,234.57"


async def test_a_manual_holding_fill_is_announced_without_waiting_for_protection(tmp_path):
    """The operator's own order: nothing protects it, so nothing is awaited or flagged."""

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    sink = LedgerFedSink(LivePositionLedger(store), adapter, {})
    try:
        await sink.emit(fill(clock, strategy_id="manual", tag="operator_manual_entry"))
        await confirm_fee(store, clock)
        await adapter.process_pending()
        assert len(messages) == 1
        assert "🟢 진입 완료" in messages[0]
        assert "수동 보유분 (manual)" in messages[0]
        assert "수동 보유분 · SL·TP 없음" in messages[0]
        assert "보호 확인 지연" not in messages[0]
    finally:
        store.close()


def test_a_venue_target_capped_to_nothing_reads_as_covered_not_missing():
    """Offset entirely by another owner on the account, the target is rightly absent."""

    from datetime import UTC
    from datetime import datetime as moment

    from ohlryn.application.live.trade_notifications import protection_state
    from ohlryn.models.trade import PositionSide, TakeProfitRequest, Trade

    trade = Trade(
        pair="BTC/USDT:USDT",
        entry_date=moment(2026, 10, 13, tzinfo=UTC),
        entry_price=100.0,
        side=PositionSide.LONG,
        stake_amount=100.0,
        amount=1.0,
        leverage=1,
        strategy_id="breakout",
    )
    trade.take_profit_request = TakeProfitRequest(price=120.0)
    for kind, placement, amount in (("stop_loss", "local", 1.0), ("take_profit", "venue", 0.0)):
        trade.set_custom_data(
            f"live_notification_{kind}",
            {
                "placement": placement,
                "fill_count": len(trade.orders),
                "quantity": trade.current_amount,
                "venue_price": 120.0,
                "venue_amount": amount,
            },
        )

    states = protection_state(trade, [])[2]

    assert states["TP"]["ready"] is True
    trade.set_custom_data("live_venue_protection_shortfall:vtp", "120:0")
    assert protection_state(trade, [])[2]["TP"]["ready"] is False


async def test_a_cash_account_names_its_currency_and_no_margin_leverage_or_funding(tmp_path):
    """A US stock carries no quote currency in its symbol, and its account no margin."""

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    adapter.observe_venue("USD", cash_account=True)
    sink = LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 1})
    try:
        await sink.emit(fill(clock, symbol="AAPL"))
        await confirm_fee(store, clock, 0.2)
        await apply_local_protection(store, clock.now())
        await adapter.process_pending()
        clock.advance(1)
        await sink.emit(
            fill(
                clock,
                symbol="AAPL",
                event_id="exit:1",
                client_order_id="exit",
                order_id="venue-exit",
                side=OrderSide.SELL,
                fill_price=110,
                fill_quote=110,
                tag="stop_loss",
            )
        )
        await confirm_fee(store, clock, 0.3)
        clock.advance(10)
        await adapter.process_pending()

        entry, close = messages
        assert "체결 100 × 1 AAPL · 금액 100 USD" in entry
        assert "증거금" not in entry and "배" not in entry
        assert "손익 10 USD (10%)" in close
        # Where a margin account reads "· 펀딩 미확인", a cash account has none to confirm.
        assert "펀딩" not in close
    finally:
        store.close()


async def test_a_pair_that_names_its_quote_keeps_it_on_a_bound_account(tmp_path):
    """A USDC pair on a USDT-settled account is counted in USDC, as it always was."""

    clock, messages = Clock(), []
    store = SqliteTradeStore(tmp_path / "trades.db")
    adapter = notifier(tmp_path, clock, messages)
    adapter.observe_venue("USDT", cash_account=False)
    sink = LedgerFedSink(LivePositionLedger(store), adapter, {"breakout": 10})
    try:
        await sink.emit(fill(clock, symbol="ETH/USDC:USDC"))
        clock.advance(10)
        await adapter.process_pending()
        assert "증거금 10 USDC · 10배" in messages[0]
    finally:
        store.close()


async def test_a_position_entered_in_parts_is_protected_once_its_evaluation_is_current(tmp_path):
    # A live short of 0.14 filled as 0.09 and 0.05 of one order: two ledger
    # rows. Its evaluation was current, and still the result read
    # "SL 확인 1/2 · 보호 확인 지연".
    from ohlryn.application.live.trade_notifications import (
        protection_fill_count,
        protection_state,
    )

    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    at = datetime(2026, 10, 16, 11, 30, tzinfo=UTC)
    for event, quantity, cumulative in (("first", 0.09, 0.09), ("second", 0.05, 0.14)):
        await ledger.apply_fill(
            pair="IWM/USDT:USDT",
            strategy_id="portfolio",
            side=OrderSide.SELL,
            quantity=quantity,
            price=276.05,
            at=at,
            order_id="42885661",
            client_order_id="portfolio-iwm",
            event_id=event,
            cumulative_filled_quantity=cumulative,
        )
    trade = (await store.get_trades())[0]
    assert len(trade.orders) == 2
    assert protection_fill_count(trade) == 1
    for kind in ("stop_loss", "take_profit"):
        trade.set_custom_data(
            f"live_notification_{kind}",
            {
                "placement": "local",
                "fill_count": protection_fill_count(trade),
                "quantity": trade.current_amount,
            },
        )

    assert protection_state(trade, [])[2]["SL"]["ready"] is True
