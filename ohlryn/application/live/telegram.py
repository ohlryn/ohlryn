"""Built-in Telegram lifecycle provider and durable execution-event projection."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from html import escape
from pathlib import Path

from ohlryn.application.live.bot_config import TelegramSettings
from ohlryn.application.live.persistence import FileExecutionRepository, JsonlEventSink
from ohlryn.application.live.telegram_transport import TelegramLoggingHandler, TelegramTransport
from ohlryn.application.live.trade_notifications import (
    NotificationJournal,
    header,
    instant,
    number,
    project_protection,
    protection_state,
    render_fill,
)
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import (
    EventSink,
    ExecutionEvent,
    ExecutionEventKind,
    ExecutionOrderRole,
    ExecutionOrderSnapshot,
    ExecutionRepository,
    ExecutionStatus,
)
from ohlryn.live._quantity import quantity_difference
from ohlryn.models.trade import OrderType, Trade


class TelegramNotifier:
    def __init__(
        self,
        runtime_directory: Path,
        settings: TelegramSettings,
        *,
        clock: Callable[[], datetime] | None = None,
        strategy_names: Mapping[str, str] | None = None,
        paper: bool = False,
    ) -> None:
        self.runtime_directory = runtime_directory
        self._paper = paper
        server_name = os.getenv(settings.server_name_env)
        self.transport = TelegramTransport(
            os.getenv(settings.token_env),
            os.getenv(settings.chat_id_env),
            # Every message carries the server's name, so a paper run says so
            # in the one place no message leaves out: a fill reported from a
            # paper book must never be read as one from the account.
            f"{server_name or 'live'} · PAPER" if paper else server_name,
        )
        self._handler = TelegramLoggingHandler(self.transport)
        self._events: EventSink = JsonlEventSink(runtime_directory / "events.jsonl")
        self._repository: ExecutionRepository = FileExecutionRepository(
            runtime_directory / "checkpoint.json"
        )
        self._emit_lock = asyncio.Lock()
        self._started = False
        self._startup_failed = False
        self._strategy_names = strategy_names or {}
        self._clock = clock or (lambda: datetime.now(UTC))
        self._journal = NotificationJournal(runtime_directory / "telegram-receipts.sqlite3")
        self._worker: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self._order_source: Callable[[], tuple[ExecutionOrderSnapshot, ...]] | None = None
        self._portfolio_prices: Callable[[str], Awaitable[float]] | None = None
        # What amounts are counted in and whether the account has margin.
        # Unbound, a message reads the currency off the pair and speaks of
        # margin, which is what every crypto venue this was written for wants.
        self._currency: str | None = None
        self._cash_account = False

    def observe_venue(self, currency: str, *, cash_account: bool) -> None:
        """Bind the account's settlement currency and whether it is a cash account.

        A cash account has no margin, leverage or funding, and its instruments
        (``AAPL``) carry no quote currency to read an amount's unit from.
        """
        self._currency = currency
        self._cash_account = cash_account

    def observe_orders(self, source: Callable[[], tuple[ExecutionOrderSnapshot, ...]]) -> None:
        """Read protection facts from the coordinator's own book.

        Bound by the run once the coordinator has recovered. Until then every
        order fact is unknown rather than empty: a book not yet restored is not
        evidence that no protective order rests.

        A caller that uses this notifier outside the live runner binds it
        itself, typically ``notifier.observe_orders(coordinator.orders)`` after
        recovery. Unbound, venue protection and post-exit cleanup stay
        "확인 중" in every message (bot-local protection does not need the
        book), and slippage is never measured, because the order reference
        price comes from the same book. Those batches never complete either,
        so they stay queued and their trades are re-read on every pass.
        """
        self._order_source = source

    def observe_portfolio_prices(self, source: Callable[[str], Awaitable[float]]) -> None:
        """Bind current read-only marks for result-time portfolio valuation."""
        self._portfolio_prices = source

    def _book(self) -> tuple[ExecutionOrderSnapshot, ...] | None:
        """The coordinator's orders now, or ``None`` before the run binds them.

        Read where a decision is made: an order can change while the ledger is
        read, and the coordinator updates its book before it emits the event.
        """
        return self._order_source() if self._order_source is not None else None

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
            self._stopping.clear()
            self._worker = asyncio.create_task(self._run_pending(), name="live-trade-notifications")

    async def notify(self, level: str, message: str) -> None:
        if level == "error":
            self._startup_failed = message.startswith("live run failed to start:")
            self.transport.send_error("Logger: ohlryn.live", message)
        elif message.startswith("live run started on "):
            paper = (
                " PAPER trading: orders fill in this run's own book and none reaches the venue."
                if self._paper
                else ""
            )
            self.transport.send_message(
                f"[{escape(str(self.transport.server_name))}] Live Trader startup complete.{paper}"
            )
        else:
            # The lifecycle contract carries plain text; Telegram is sent HTML.
            self.transport._log_and_notify(escape(message))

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
                and event.order_type
                in {OrderType.STOP_MARKET, OrderType.TAKE_PROFIT_MARKET, OrderType.LIMIT}
                and event.client_order_id is not None
                else event.event_id
            )
            if await asyncio.to_thread(self._already_dispatched, dispatch_id):
                return
            if (
                event.client_order_id
                and event.status is not None
                and event.status.is_terminal
                and (self.runtime_directory / "trades.db").exists()
            ):
                store = SqliteTradeStore(self.runtime_directory / "trades.db", read_only=True)
                try:
                    attribution = await store.get_kv(f"portfolio.order:{event.client_order_id}")
                finally:
                    store.close()
                if attribution and attribution.get("summary"):
                    from ohlryn.application.live.portfolio_notifications import record_terminal

                    await record_terminal(
                        self._journal,
                        attribution,
                        event.client_order_id,
                        event.status.value,
                        event.cumulative_filled_quantity,
                    )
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
            and event.order_type
            in {OrderType.STOP_MARKET, OrderType.TAKE_PROFIT_MARKET, OrderType.LIMIT}
            and (
                event.kind
                in {ExecutionEventKind.RECOVERY_REQUIRED, ExecutionEventKind.SUBMISSION_REJECTED}
                or event.kind is ExecutionEventKind.TERMINAL_CONFIRMED
                and (
                    event.status in {ExecutionStatus.REJECTED, ExecutionStatus.EXPIRED}
                    or event.status is ExecutionStatus.CANCELED
                    and not event.cancel_requested
                )
            )
        ):
            trade = None
            if (self.runtime_directory / "trades.db").exists():
                store = SqliteTradeStore(self.runtime_directory / "trades.db", read_only=True)
                try:
                    trades = await store.get_trades(
                        pair=event.symbol, strategy_id=event.strategy_id, is_open=True
                    )
                    trade = trades[0] if len(trades) == 1 else None
                finally:
                    store.close()
            label = "SL" if event.order_type is OrderType.STOP_MARKET else "TP"
            if trade is not None:
                state = await self._journal.protection(str(trade.id))
                state.setdefault("failed", {})[label] = event.client_order_id
                await self._journal.save_protection(str(trade.id), state)
                title = header(trade, "🚨 보호 실패")
                protection, _, _ = protection_state(trade, self._book())
            else:
                title = (
                    f"🚨 보호 실패 · {escape(event.symbol)}\n"
                    f"{escape(event.strategy_id or '전략 미확인')} · 거래 미확인"
                )
                protection = f"{label} 거래소 상태 미확인"
            outcome = (
                "unknown venue state"
                if event.kind is ExecutionEventKind.RECOVERY_REQUIRED
                else event.status.value
                if event.status
                else "rejected"
            )
            return (
                title
                + "\n\n[보호]\n"
                + protection
                + f"\n{label} 실패"
                + "\n\n[사유]\n"
                + escape(f"{event.client_order_id}: {outcome}; verify and restore protection")
                + "\n발생 "
                + instant(event.occurred_at.isoformat())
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
                attribution = await store.get_kv(f"portfolio.order:{event.client_order_id}")
                if attribution and attribution.get("summary"):
                    return None
                trades = await store.get_trades(pair=event.symbol, strategy_id=event.strategy_id)
            finally:
                store.close()
            matches = [
                trade
                for trade in trades
                if any(order.client_order_id == event.client_order_id for order in trade.orders)
            ]
            if len(matches) != 1:
                raise RuntimeError(f"fill has no unique trade/order for {event.event_id}")
            trade = matches[0]
            fills = [o for o in trade.orders if o.client_order_id == event.client_order_id]
            # Later increments can already be durable when an older outbox
            # event is replayed. Its cumulative watermark identifies its fill.
            # A legacy single row or a capped excess close still uses that row.
            order = fills[-1]
            remaining = event.cumulative_filled_quantity
            for candidate in fills:
                remaining = quantity_difference(remaining, candidate.amount)
                if remaining <= 0:
                    order = candidate
                    break
            if trade.strategy_id is not None and trade.strategy_id in self._strategy_names:
                trade.set_custom_data(
                    "live_notification_name", self._strategy_names[trade.strategy_id]
                )
            await self._journal.enqueue(event, trade, order, reference=order.reference_price)
            return None
        return renderer.message

    async def process_pending(self) -> None:
        """One deterministic notification pass; execution never waits for the ledger.

        `emit` enqueues fills under `_emit_lock`, and the coordinator awaits
        `emit` while it holds its checkpoint lock. So the ledger is read with
        that lock released, and the lock covers only the journal: reading the
        pending batches, then deciding and recording each one. A batch is acted
        on only if it is unchanged since the costs for it were read. A fill
        that landed on it in between changed its payload, and those costs may
        not cover that fill, so it waits for the next pass instead of being
        sent and closed without it.
        """
        if not (self.runtime_directory / "trades.db").exists():
            return
        async with self._emit_lock:
            read = await self._journal.batches()
        store = SqliteTradeStore(self.runtime_directory / "trades.db", read_only=True)
        try:
            # Open trades are watched for protection changes; a closed one only
            # while a batch for it still waits. The rest of the ledger is history.
            trades = {trade.id: trade for trade in await store.get_trades(is_open=True)}
            waiting = {json.loads(row["payload"])["trade_id"] for row in read}
            trades.update(
                (trade.id, trade) for trade in await store.get_trades_by_id(waiting - trades.keys())
            )
            portfolio_initial = set()
            for initial_trade in trades.values():
                if not initial_trade.orders:
                    continue
                last = initial_trade.orders[-1]
                attribution = await store.get_kv(f"portfolio.order:{last.client_order_id}")
                if attribution and attribution.get("summary"):
                    protection_row = await self._journal.protection(str(initial_trade.id))
                    if protection_row.get("portfolio_initialized_count") != len(
                        initial_trade.orders
                    ):
                        portfolio_initial.add(initial_trade.id)
                        _, ready, _ = protection_state(initial_trade, self._book())
                        if ready:
                            protection_row["portfolio_initialized_count"] = len(
                                initial_trade.orders
                            )
                            await self._journal.save_protection(
                                str(initial_trade.id), protection_row
                            )
            costs: dict[int, tuple[float | None, float | None, float | None]] = {}
            for row in read:
                payload = json.loads(row["payload"])
                trade = trades.get(payload["trade_id"])
                if trade is None or trade.id is None:
                    continue
                fee = await store.notification_order_fee(
                    trade.id, trade.pair, payload["order_id"] or ""
                )
                closing = payload["effect"] == "close"
                costs[row["id"]] = (
                    fee,
                    await store.notification_total_fee(trade.id) if closing else fee,
                    await store.notification_funding(trade.id) if closing else None,
                )
        finally:
            store.close()
        async with self._emit_lock:
            # The coordinator's memory, not checkpoint.json, and read now rather
            # than before the ledger: a protective order canceled meanwhile has
            # already reached this book and, through `emit`, the failure record.
            orders = self._book()
            pending = await self._journal.batches()
            unchanged = {row["id"]: row for row in read}
            rows = [row for row in pending if unchanged.get(row["id"]) == row]
            protection_confirmed: set[int] = set()
            for row in rows:
                state = json.loads(row["state"])
                payload = json.loads(row["payload"])
                trade = trades.get(payload["trade_id"])
                if trade is None or trade.id is None:
                    continue
                view = Trade.from_dict(payload["trade"])
                view.id = payload["trade_id"]
                # Keep the fill-time position/PnL while enriching protection.
                view.stop_loss = trade.stop_loss
                view.take_profit_request = trade.take_profit_request
                view.custom_data = {**view.custom_data, **trade.custom_data}
                name = self._strategy_names.get(trade.strategy_id or "")
                if name is not None:
                    view.set_custom_data("live_notification_name", name)
                protection, ready, facts = protection_state(
                    trade if trade.is_open else view, orders
                )
                fee, total_fee, payload["funding"] = costs[row["id"]]
                payload["total_fee"] = total_fee
                payload["protection_ready"] = ready
                if not state:
                    if not (
                        ready and total_fee is not None
                    ) and self._clock() < datetime.fromisoformat(payload["deadline"]):
                        continue
                    payload["trade"] = view.to_dict()
                    await self._journal.state(
                        row["id"],
                        {
                            "sent": True,
                            "protection": facts,
                            "fee": fee,
                            "done": ready and total_fee is not None,
                            "total_fee": total_fee,
                        },
                    )
                    self.transport._log_and_notify(
                        render_fill(
                            payload,
                            protection,
                            fee,
                            currency=self._currency,
                            cash_account=self._cash_account,
                        )
                    )
                else:
                    sections = []
                    prior = state.get("protection", {})
                    resolved = [
                        key
                        for key, fact in facts.items()
                        if fact["ready"] and not prior.get(key, {}).get("ready")
                    ]
                    followup_title = "✅ 지연 항목 확인"
                    if resolved:
                        protection_row = await self._journal.protection(str(trade.id))
                        failed = protection_row.get("failed", {})
                        recovered = [label for label in failed if facts.get(label, {}).get("ready")]
                        if recovered:
                            for label in recovered:
                                failed.pop(label)
                            protection_row["failed"] = failed
                            await self._journal.save_protection(str(trade.id), protection_row)
                            followup_title = "✅ 보호 복구"
                        if trade.id not in protection_confirmed:
                            sections.append("[보호]\n" + protection)
                            protection_confirmed.add(trade.id)
                        state["protection"] = facts
                    confirmed = total_fee if payload["effect"] == "close" else fee
                    previous_fee = (
                        state.get("total_fee") if payload["effect"] == "close" else state.get("fee")
                    )
                    if previous_fee is None and confirmed is not None:
                        asset = (
                            trade.pair.split(":")[-1]
                            if ":" in trade.pair
                            else trade.pair.split("/")[-1]
                        )
                        fee_label = (
                            "총 수수료"
                            if payload["effect"] == "close"
                            else "주문 누적 수수료"
                            if payload.get("previous_batch")
                            else "수수료"
                        )
                        sections.append(f"[비용]\n{fee_label} {number(confirmed)} {escape(asset)}")
                        state["fee"] = fee
                        state["total_fee"] = total_fee
                    state["done"] = ready and total_fee is not None
                    await self._journal.state(row["id"], state)
                    if sections:
                        sections.insert(0, header(view, followup_title))
                        sections.append("확인 " + instant(self._clock().isoformat()))
                        self.transport._log_and_notify("\n\n".join(sections))
            # Every waiting batch, including one held back above: a fill
            # not yet announced still suppresses a protection change.
            pending_ids = {json.loads(row["payload"])["trade_id"] for row in pending}
            for trade in trades.values():
                if not trade.is_open and trade.id not in pending_ids:
                    continue
                related = [
                    row for row in pending if json.loads(row["payload"])["trade_id"] == trade.id
                ]
                suppress = trade.id in protection_confirmed or any(
                    not json.loads(row["state"])
                    or any(
                        not fact.get("ready")
                        for fact in json.loads(row["state"]).get("protection", {}).values()
                    )
                    for row in related
                )
                await project_protection(
                    self._journal,
                    trade,
                    orders,
                    self._clock(),
                    self.transport._log_and_notify,
                    suppress_change=suppress or trade.id in portfolio_initial,
                )

        from ohlryn.application.live.portfolio_notifications import process_results

        portfolio_store = SqliteTradeStore(self.runtime_directory / "trades.db", read_only=True)
        try:
            await process_results(
                portfolio_store,
                self._journal,
                self._book(),
                self._clock(),
                self._strategy_names,
                self.transport._log_and_notify,
                self._portfolio_prices,
                currency=self._currency or "USDT",
                cash_account=self._cash_account,
            )
        finally:
            portfolio_store.close()

    async def _run_pending(self) -> None:
        while not self._stopping.is_set():
            try:
                await self.process_pending()
            except Exception:
                logging.getLogger("ohlryn.notification").exception("notification projection failed")
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=0.5)
            except TimeoutError:
                pass

    async def close(self) -> None:
        self._stopping.set()
        if self._worker is not None:
            # Let outstanding SQLite thread calls finish before closing readers.
            await self._worker
            self._worker = None
        try:
            await self.process_pending()
        except Exception:
            logging.getLogger("ohlryn.notification").exception(
                "final notification projection failed"
            )
        try:
            if self._started:
                await self.transport.stop()
        finally:
            logging.getLogger().removeHandler(self._handler)
            self._handler.close()
            self._journal.close()
            self._started = False


class _MessageRenderer(TelegramTransport):
    """Reuse the legacy formatting methods without opening or enqueueing transport."""

    def __init__(self) -> None:
        super().__init__(None, None, None)
        self.message: str | None = None

    def _log_and_notify(self, message: str, level: int = logging.INFO):
        self.message = message
