"""Built-in Telegram lifecycle provider and durable execution-event projection."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from html import escape
from pathlib import Path

from ohlryn.application.live.bot_config import TelegramSettings
from ohlryn.application.live.persistence import FileExecutionRepository, JsonlEventSink
from ohlryn.application.live.telegram_transport import TelegramLoggingHandler, TelegramTransport
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import (
    EventSink,
    ExecutionEvent,
    ExecutionEventKind,
    ExecutionOrderRole,
    ExecutionRepository,
    ExecutionStatus,
)
from ohlryn.models.trade import OrderType, PositionEffect


class TelegramNotifier:
    def __init__(self, runtime_directory: Path, settings: TelegramSettings) -> None:
        self.runtime_directory = runtime_directory
        self.transport = TelegramTransport(
            os.getenv(settings.token_env),
            os.getenv(settings.chat_id_env),
            os.getenv(settings.server_name_env),
        )
        self._handler = TelegramLoggingHandler(self.transport)
        self._events: EventSink = JsonlEventSink(runtime_directory / "events.jsonl")
        self._repository: ExecutionRepository = FileExecutionRepository(
            runtime_directory / "checkpoint.json"
        )
        self._emit_lock = asyncio.Lock()
        self._started = False
        self._startup_failed = False

    def connect_events(self, repository: ExecutionRepository, events: EventSink) -> EventSink:
        """Preserve the configured sink and use the runner's canonical repository."""
        self._repository = repository
        self._events = events
        return self

    async def start(self) -> None:
        if not self._started:
            await self.transport.start()
            logging.getLogger().addHandler(self._handler)
            self._started = True

    async def notify(self, level: str, message: str) -> None:
        if level == "error":
            self._startup_failed = message.startswith("live run failed to start:")
            self.transport.send_error("Logger: ohlryn.live", message)
        elif message.startswith("live run started on "):
            self.transport.send_message(
                f"[{escape(str(self.transport.server_name))}] Live Trader startup complete."
            )
        else:
            self.transport._log_and_notify(message)

    async def drain(self, timeout: float) -> None:
        budget = (
            self.transport.STARTUP_DRAIN_TIMEOUT
            if self._startup_failed
            else min(timeout, self.transport.STOP_DRAIN_TIMEOUT)
        )
        await self.transport.drain(timeout=budget)
        self._startup_failed = False

    async def emit(self, event: ExecutionEvent) -> None:
        # The canonical log intentionally records every delivery, including retries.
        async with self._emit_lock:
            await self._events.emit(event)
            dispatch_id = (
                f"{event.client_order_id}:stop-recovery-alert"
                if event.kind is ExecutionEventKind.RECOVERY_REQUIRED
                and event.role is ExecutionOrderRole.PROTECTIVE
                and event.order_type is OrderType.STOP_MARKET
                and event.client_order_id is not None
                else event.event_id
            )
            if await asyncio.to_thread(self._already_dispatched, dispatch_id):
                return
            message = await self._render(event)
            if message is None:
                return
            # Claim before enqueueing: redelivery must not enqueue a second alert.
            # This is a local dispatch receipt, NOT proof of Telegram delivery.
            if not await asyncio.to_thread(self._already_dispatched, dispatch_id, claim=True):
                self.transport._log_and_notify(message)

    def _already_dispatched(self, event_id: str, *, claim: bool = False) -> bool:
        path = self.runtime_directory / "telegram-receipts.sqlite3"
        connection = sqlite3.connect(path)
        try:
            with connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS dispatched (event_id TEXT PRIMARY KEY)"
                )
                if claim:
                    cursor = connection.execute(
                        "INSERT OR IGNORE INTO dispatched VALUES (?)", (event_id,)
                    )
                    return cursor.rowcount == 0
                return (
                    connection.execute(
                        "SELECT 1 FROM dispatched WHERE event_id = ?", (event_id,)
                    ).fetchone()
                    is not None
                )
        finally:
            connection.close()

    async def _render(self, event: ExecutionEvent) -> str | None:
        renderer = _MessageRenderer()
        if (
            event.role is ExecutionOrderRole.PROTECTIVE
            and event.order_type is OrderType.STOP_MARKET
            and event.kind is ExecutionEventKind.RECOVERY_REQUIRED
        ):
            renderer.send_error(
                "Ohlryn venue stop",
                f"{event.strategy_id or 'unknown strategy'} on {event.symbol}: "
                f"stop {event.client_order_id or 'unknown order'} has an unknown venue state; "
                "query the venue before retrying or replacing protection",
            )
        elif (
            event.role is ExecutionOrderRole.PROTECTIVE
            and event.order_type is OrderType.STOP_MARKET
            and (
                event.kind is ExecutionEventKind.SUBMISSION_REJECTED
                or event.kind is ExecutionEventKind.TERMINAL_CONFIRMED
                and (
                    event.status in {ExecutionStatus.REJECTED, ExecutionStatus.EXPIRED}
                    or event.status is ExecutionStatus.CANCELED
                    and not event.cancel_requested
                )
            )
        ):
            outcome = event.status.value if event.status else "rejected"
            renderer.send_error(
                "Ohlryn venue stop",
                f"{event.strategy_id or 'unknown strategy'} on {event.symbol}: "
                f"stop {event.client_order_id or 'unknown order'} was {outcome}; "
                "verify the remaining strategy position and restore protection",
            )
        elif (
            event.kind is ExecutionEventKind.ORDER_ACCEPTED and event.order_type is OrderType.LIMIT
        ):
            checkpoint = await self._repository.load_checkpoint()
            if checkpoint is None:
                raise RuntimeError(
                    f"accepted LIMIT order has no durable checkpoint for {event.event_id}"
                )
            order_snapshot = next(
                (o for o in checkpoint.orders if o.client_order_id == event.client_order_id), None
            )
            if order_snapshot is None:
                # Ohlryn may retire an unfilled terminal order while its accepted
                # event still awaits delivery. An alert cannot hold later fills
                # behind an order whose details can never reappear.
                renderer.send_error(
                    "Ohlryn notification",
                    f"LIMIT order details unavailable for {event.symbol}, event {event.event_id}. "
                    "The order is no longer in checkpoint.json; see the configured event sink.",
                )
                return renderer.message
            if order_snapshot.rests:
                # A level placed to sit there until the market reaches it. The
                # grid re-arms its whole ladder whenever it opens a position or
                # this process restarts, so announcing each placement turns one
                # restart into as many messages as the ladder has levels and
                # buries the fills among them. What actually happens to a level
                # -- its fill -- is announced on its own.
                return None
            if order_snapshot.price is None:
                raise RuntimeError(
                    f"accepted LIMIT order has no durable price for {event.event_id}"
                )
            renderer.send_order_placed(
                pair=order_snapshot.symbol,
                side=order_snapshot.side.value,
                order_type=order_snapshot.order_type.value,
                price=order_snapshot.price,
                amount=order_snapshot.amount,
                tag=order_snapshot.tag,
            )
        elif event.kind is ExecutionEventKind.FILL_APPLIED and event.fill_quantity > 0:
            if event.strategy_id is None or event.side is None:
                return None  # The canonical ledger cannot attribute this fill.
            store = SqliteTradeStore(self.runtime_directory / "trades.db", read_only=True)
            try:
                if not await store.fill_projection_applied(
                    event_id=event.event_id,
                    client_order_id=event.client_order_id or "",
                    cumulative_quantity=event.cumulative_filled_quantity,
                ):
                    raise RuntimeError(f"fill projection is not durable for {event.event_id}")
                trades = await store.get_trades(pair=event.symbol, strategy_id=event.strategy_id)
            finally:
                store.close()
            matches = [
                (trade, order)
                for trade in trades
                for order in trade.orders
                if order.client_order_id == event.client_order_id
            ]
            if len(matches) != 1:
                raise RuntimeError(f"fill has no unique trade/order for {event.event_id}")
            trade, order = matches[0]
            if order.position_effect is PositionEffect.OPEN:
                renderer.send_trade_entry(trade)
            elif order.position_effect is PositionEffect.CLOSE:
                renderer.send_trade_exit(trade)
            else:
                renderer.send_order_filled(order, trade)
        return renderer.message

    async def close(self) -> None:
        try:
            if self._started:
                await self.transport.stop()
        finally:
            logging.getLogger().removeHandler(self._handler)
            self._handler.close()
            self._started = False


class _MessageRenderer(TelegramTransport):
    """Reuse the legacy formatting methods without opening or enqueueing transport."""

    def __init__(self) -> None:
        super().__init__(None, None, None)
        self.message: str | None = None

    def _log_and_notify(self, message: str, level: int = logging.INFO):
        self.message = message
