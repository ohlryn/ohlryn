"""Offline Telegram provider behavior through the standalone live application."""

import json
import logging
from contextlib import asynccontextmanager

import pytest

from ohlryn.cli import main
from ohlryn.config import parse_jsonc

SETTINGS = {
    "type": "telegram",
    "token_env": "TELEGRAM_TOKEN",
    "chat_id_env": "TELEGRAM_CHAT_ID",
    "server_name_env": "SERVER_NAME",
}


@pytest.fixture
def telegram(monkeypatch):
    class Session:
        closed = False

        def __init__(self):
            self.payloads = []

        @asynccontextmanager
        async def post(self, url, *, json, timeout):
            assert url == "https://api.telegram.org/botfixture-token/sendMessage"
            self.payloads.append(json)
            yield type("Response", (), {"status": 200})()

        async def close(self):
            self.closed = True

    session = Session()
    monkeypatch.setattr("aiohttp.ClientSession", lambda: session)
    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "fixture-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "fixture-secret")
    monkeypatch.setenv("TELEGRAM_TOKEN", "fixture-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "fixture-chat")
    monkeypatch.setenv("SERVER_NAME", "fixture-server")
    return session


def test_standalone_cli_sends_startup_and_shutdown_using_only_config(tmp_path, telegram):
    from pathlib import Path

    example = Path(__file__).parents[1] / "examples/live-walkthrough"
    document = parse_jsonc((example / "bot.jsonc").read_text())
    document["workspace"]["path"] = str(example / "workspace")
    document["runtime"]["directory"] = str(tmp_path / "runtime")
    document["runtime"]["notifier"] = SETTINGS
    path = tmp_path / "bot.json"
    path.write_text(json.dumps(document))
    assert main(["live", "run", "--config", str(path), "--rounds", "1"]) == 0
    texts = [item["text"] for item in telegram.payloads]
    assert texts == [
        "[fixture-server] Live Trader startup complete.",
        "[fixture-server] Telegram Notifier stopped.",
    ]
    assert telegram.closed


@asynccontextmanager
async def provider(runtime_directory):
    from ohlryn.application.live.bot_config import TelegramSettings
    from ohlryn.application.live.telegram import TelegramNotifier

    notifier = TelegramNotifier(
        runtime_directory,
        TelegramSettings(
            token_env="TELEGRAM_TOKEN",
            chat_id_env="TELEGRAM_CHAT_ID",
            server_name_env="SERVER_NAME",
        ),
    )
    try:
        await notifier.start()
        yield notifier
    finally:
        await notifier.close()


async def test_fill_lifecycle_fans_out_and_deduplicates_across_restart(tmp_path, telegram):
    import json
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
    from ohlryn.application.live.trade_store import SqliteTradeStore
    from ohlryn.live import (
        ExecutionEvent,
        ExecutionEventKind,
        ExecutionEventSeverity,
        ExecutionStatus,
        OrderSide,
    )
    from ohlryn.models.trade import OrderType

    now = datetime(2026, 9, 13, tzinfo=UTC)
    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    base = ExecutionEvent(
        event_id="fill-1",
        kind=ExecutionEventKind.FILL_APPLIED,
        severity=ExecutionEventSeverity.INFO,
        client_order_id="entry",
        order_id="order-entry",
        symbol="BTC/USDT:USDT",
        occurred_at=now,
        status=ExecutionStatus.PARTIALLY_FILLED,
        strategy_id="grid",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        fill_quantity=2,
        fill_price=100,
        fill_quote=200,
        cumulative_filled_quantity=2,
        cumulative_filled_quote=200,
        tag="grid-entry",
    )
    events = [
        base,
        replace(
            base,
            event_id="fill-2",
            occurred_at=now + timedelta(seconds=1),
            fill_quantity=1,
            fill_quote=100,
            cumulative_filled_quantity=3,
            cumulative_filled_quote=300,
            status=ExecutionStatus.FILLED,
        ),
        replace(
            base,
            event_id="fill-3",
            client_order_id="exit",
            order_id="order-exit",
            side=OrderSide.SELL,
            occurred_at=now + timedelta(seconds=2),
            fill_quantity=1,
            fill_price=110,
            fill_quote=110,
            cumulative_filled_quantity=1,
            cumulative_filled_quote=110,
            tag="grid-exit",
        ),
        replace(
            base,
            event_id="fill-4",
            client_order_id="exit",
            order_id="order-exit",
            side=OrderSide.SELL,
            occurred_at=now + timedelta(seconds=3),
            fill_quantity=2,
            fill_price=120,
            fill_quote=240,
            cumulative_filled_quantity=3,
            cumulative_filled_quote=350,
            status=ExecutionStatus.FILLED,
            tag="grid-exit",
        ),
    ]
    try:
        async with provider(tmp_path) as adapter:
            sink = LedgerFedSink(ledger, adapter, {"grid": 10})
            for event in events:
                await sink.emit(event)
                await sink.emit(event)
            terminal = replace(
                events[-1],
                event_id="terminal",
                kind=ExecutionEventKind.TERMINAL_CONFIRMED,
                fill_quantity=0,
                fill_quote=0,
            )
            await sink.emit(terminal)
        texts = [p["text"] for p in telegram.payloads]
        assert sum("진입 " in text for text in texts) == 1
        assert sum("청산 완료" in text for text in texts) == 1
        assert any("손익 50 USDT" in text and "grid-exit" in text for text in texts)
        assert any("× 3 BTC" in text and "09:00:00 KST ~" in text for text in texts)
        assert all("[fixture-server]" in text for text in texts)
        async with provider(tmp_path) as adapter:
            for event in events:
                await adapter.emit(event)
        assert sum("진입 " in p["text"] for p in telegram.payloads) == 1
        assert len(telegram.payloads) == len(texts) + 1  # shutdown only
        logged = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
        assert [e["event_id"] for e in logged] == [e.event_id for e in events for _ in range(2)] + [
            "terminal"
        ] + [e.event_id for e in events]
    finally:
        store.close()


async def test_limit_batch_uses_durable_order_price_amount_and_skips_market(tmp_path, telegram):
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    from ohlryn.application.live.persistence import FileExecutionRepository
    from ohlryn.live import (
        ExecutionCheckpoint,
        ExecutionEvent,
        ExecutionEventKind,
        ExecutionEventSeverity,
        ExecutionOrderRole,
        ExecutionOrderSnapshot,
        ExecutionStatus,
        OrderSide,
    )
    from ohlryn.models.trade import OrderType

    now = datetime(2026, 9, 13, tzinfo=UTC)
    order = ExecutionOrderSnapshot(
        client_order_id="limit-1",
        order_id="venue-1",
        symbol="BTC/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        amount=2,
        price=100,
        reduce_only=False,
        role=ExecutionOrderRole.PRIMARY,
        strategy_id="grid",
        status=ExecutionStatus.PENDING,
        cumulative_filled_quantity=0,
        cumulative_filled_quote=0,
        average_fill_price=0,
        created_at=now,
        updated_at=now,
        deadline=now + timedelta(hours=1),
        cancel_requested_at=None,
        last_fill_at=None,
        event_sequence=2,
        tag="buy-grid",
    )
    orders = (
        order,
        replace(
            order,
            client_order_id="limit-2",
            order_id="venue-2",
            side=OrderSide.SELL,
            amount=3,
            price=110,
            tag="sell-grid",
        ),
        replace(order, client_order_id="market", order_id="venue-3", order_type=OrderType.MARKET),
    )
    events = tuple(
        ExecutionEvent(
            event_id=f"accepted-{o.client_order_id}",
            kind=ExecutionEventKind.ORDER_ACCEPTED,
            severity=ExecutionEventSeverity.INFO,
            client_order_id=o.client_order_id,
            order_id=o.order_id,
            symbol=o.symbol,
            occurred_at=now,
            status=o.status,
            strategy_id=o.strategy_id,
            side=o.side,
            order_type=o.order_type,
            tag=o.tag,
        )
        for o in orders
    )
    checkpoint = ExecutionCheckpoint(1, now, orders, (), events, 0)
    await FileExecutionRepository(tmp_path / "checkpoint.json").save_checkpoint(checkpoint)
    async with provider(tmp_path) as adapter:
        for event in events:
            await adapter.emit(event)
            await adapter.emit(event)
    texts = [p["text"] for p in telegram.payloads]
    placed = [text for text in texts if "Order Placed" in text]
    assert len(placed) == 2
    assert "BTC/USDT:USDT (BUY)" in placed[0]
    assert "100.000000" in placed[0] and "2.0000" in placed[0] and "buy-grid" in placed[0]
    assert "BTC/USDT:USDT (SELL)" in placed[1]
    assert "110.000000" in placed[1] and "3.0000" in placed[1] and "sell-grid" in placed[1]


async def test_unprojected_fill_keeps_jsonl_evidence_and_retries_after_ledger_recovers(
    tmp_path, telegram
):
    from datetime import UTC, datetime

    from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
    from ohlryn.application.live.trade_store import SqliteTradeStore
    from ohlryn.live import (
        ExecutionEvent,
        ExecutionEventKind,
        ExecutionEventSeverity,
        ExecutionStatus,
        OrderSide,
    )
    from ohlryn.models.trade import OrderType

    event = ExecutionEvent(
        event_id="unprojected",
        kind=ExecutionEventKind.FILL_APPLIED,
        severity=ExecutionEventSeverity.INFO,
        client_order_id="entry",
        order_id="order-entry",
        symbol="BTC/USDT:USDT",
        occurred_at=datetime(2026, 9, 13, tzinfo=UTC),
        status=ExecutionStatus.FILLED,
        strategy_id="grid",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        fill_quantity=1,
        fill_price=100,
        fill_quote=100,
        cumulative_filled_quantity=1,
    )
    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        async with provider(tmp_path) as adapter:
            with pytest.raises(RuntimeError, match="projection is not durable"):
                await adapter.emit(event)
            assert (tmp_path / "events.jsonl").read_text().count("unprojected") == 1
            assert not telegram.payloads
            await LedgerFedSink(LivePositionLedger(store), adapter, {"grid": 5}).emit(event)
        assert sum("진입 " in p["text"] for p in telegram.payloads) == 1
    finally:
        store.close()


async def test_http_rejections_retry_three_times_without_error_bridge_recursion(
    tmp_path, monkeypatch, telegram
):
    import asyncio

    original_sleep = asyncio.sleep
    attempts = []
    sleeps = []

    async def fast_sleep(delay):
        sleeps.append(delay)
        await original_sleep(0)

    class Rejected:
        status = 429
        headers = {"Retry-After": "2"}

        async def text(self):
            return '{"ok":false,"error_code":429}'

    @asynccontextmanager
    async def rejecting_post(url, *, json, timeout):
        attempts.append(json["text"])
        yield Rejected()

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(telegram, "post", rejecting_post)
    async with provider(tmp_path) as adapter:
        logging.getLogger("ohlryn.live").error("fixture error")
        await adapter.drain(10)
        assert len(attempts) == 3
        assert sleeps == [2, 2, 2]
    assert len(attempts) == 6  # three stop-message attempts, no recursive ERROR alerts
    assert telegram.closed


async def test_shutdown_cancels_hung_http_and_removes_handler(tmp_path, monkeypatch, telegram):
    import asyncio
    import time

    from ohlryn.application.live.telegram_transport import TelegramTransport

    @asynccontextmanager
    async def hanging_post(*args, **kwargs):
        await asyncio.Event().wait()
        yield

    monkeypatch.setattr(telegram, "post", hanging_post)
    monkeypatch.setattr(TelegramTransport, "STOP_DRAIN_TIMEOUT", 0.02)
    handlers = list(logging.getLogger().handlers)
    started = time.monotonic()
    async with provider(tmp_path) as adapter:
        await adapter.notify("info", "live run started on fixture with orders disabled")
    assert time.monotonic() - started < 1
    assert telegram.closed
    assert logging.getLogger().handlers == handlers


async def test_no_credentials_logs_without_opening_http(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.setattr(
        "aiohttp.ClientSession", lambda: pytest.fail("logging-only must not open HTTP")
    )
    async with provider(tmp_path) as adapter:
        logging.getLogger("ohlryn.live").error("offline error")
        await adapter.drain(10)
    assert "offline error" in caplog.text


async def test_retired_limit_redelivery_does_not_block_later_fill_projection(tmp_path, telegram):
    import json
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    from ohlryn.application.live.persistence import FileExecutionRepository
    from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
    from ohlryn.application.live.trade_store import SqliteTradeStore
    from ohlryn.live import (
        ExecutionCheckpoint,
        ExecutionEvent,
        ExecutionEventKind,
        ExecutionEventSeverity,
        ExecutionOrderRole,
        ExecutionOrderSnapshot,
        ExecutionStatus,
        LiveExecutionCoordinator,
        OrderSide,
    )
    from ohlryn.models.trade import OrderType

    at = datetime(2026, 9, 13, tzinfo=UTC)
    retired = ExecutionOrderSnapshot(
        client_order_id="retired-limit",
        order_id="venue-retired",
        symbol="BTC/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        amount=2,
        price=100,
        reduce_only=False,
        role=ExecutionOrderRole.PRIMARY,
        strategy_id="grid",
        status=ExecutionStatus.CANCELED,
        cumulative_filled_quantity=0,
        cumulative_filled_quote=0,
        average_fill_price=0,
        created_at=at,
        updated_at=at,
        deadline=at + timedelta(minutes=1),
        cancel_requested_at=at,
        last_fill_at=None,
        event_sequence=3,
    )
    accepted = ExecutionEvent(
        event_id="retired-accepted",
        kind=ExecutionEventKind.ORDER_ACCEPTED,
        severity=ExecutionEventSeverity.INFO,
        client_order_id=retired.client_order_id,
        order_id=retired.order_id,
        symbol=retired.symbol,
        occurred_at=at,
        status=ExecutionStatus.PENDING,
        strategy_id="grid",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
    )
    later = replace(
        accepted,
        event_id="later-fill",
        kind=ExecutionEventKind.FILL_APPLIED,
        client_order_id="later-entry",
        order_id="venue-later",
        order_type=OrderType.MARKET,
        status=ExecutionStatus.FILLED,
        fill_quantity=1,
        fill_quote=110,
        fill_price=110,
        cumulative_filled_quantity=1,
        cumulative_filled_quote=110,
    )
    repo = FileExecutionRepository(tmp_path / "checkpoint.json")
    filled_order = replace(
        retired,
        client_order_id=later.client_order_id,
        order_id=later.order_id,
        order_type=OrderType.MARKET,
        price=None,
        status=ExecutionStatus.FILLED,
        cumulative_filled_quantity=1,
        cumulative_filled_quote=110,
        average_fill_price=110,
        last_fill_at=at,
        cancel_requested_at=None,
    )
    await repo.save_checkpoint(
        ExecutionCheckpoint(1, at, (retired, filled_order), (), (accepted, later), 0)
    )
    store = SqliteTradeStore(tmp_path / "trades.db")

    class InterruptedDelivery:
        unavailable = True

        async def emit(self, event):
            if self.unavailable:
                raise OSError("fixture transient storage failure")
            await delegate.emit(event)

    try:
        async with provider(tmp_path) as adapter:
            delegate = LedgerFedSink(LivePositionLedger(store), adapter, {"grid": 5})
            delivery = InterruptedDelivery()
            coordinator = LiveExecutionCoordinator(object(), repo, delivery)
            await coordinator.recover(())
            delivery.unavailable = False
            await coordinator.tick(at + timedelta(minutes=6))
            checkpoint = await repo.load_checkpoint()
            assert [order.client_order_id for order in checkpoint.orders] == [later.client_order_id]
            assert checkpoint.pending_events == ()
            await adapter.emit(accepted)  # same unavailable notice is not dispatched twice
        texts = [p["text"] for p in telegram.payloads]
        assert sum("LIMIT order details unavailable" in text for text in texts) == 1
        assert not any("Order Placed" in text for text in texts)
        assert sum("진입 " in text for text in texts) == 1
        assert (await store.get_trades())[0].current_amount == 1
        logged = [
            json.loads(line)["event_id"]
            for line in (tmp_path / "events.jsonl").read_text().splitlines()
        ]
        assert logged == [accepted.event_id, later.event_id, accepted.event_id]
    finally:
        store.close()


async def test_native_runner_failure_drains_before_teardown_and_closes_after_errors(
    tmp_path, monkeypatch, telegram
):
    from _bot_configs import bot, write_bot

    from ohlryn.application.live.composition import LiveComposition
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.orders import decide_order_gate
    from ohlryn.application.live.runner import LiveApplication, SystemClock
    from ohlryn.application.live.telegram_transport import TelegramTransport
    from ohlryn.live.exchange.declarations import VenueDeclarations

    budgets = []
    original = TelegramTransport.drain

    async def measured_drain(self, timeout=None):
        budgets.append(timeout)
        return await original(self, timeout)

    monkeypatch.setattr(TelegramTransport, "drain", measured_drain)
    config = load_live_run_config(write_bot(tmp_path, bot(runtime={"notifier": SETTINGS})))
    handlers = list(logging.getLogger().handlers)

    class FailingVenue:
        name = "fixture"
        closed = False

        def clean_symbol(self, symbol):
            return symbol

        async def initialize(self):
            raise RuntimeError("fixture <initialization> refused")

        async def close(self):
            assert any("initialization" in p["text"] for p in telegram.payloads)
            logging.getLogger("ohlryn.cleanup").error("fixture cleanup error")
            self.closed = True

    venue = FailingVenue()
    composition = LiveComposition(
        config=config,
        venue=venue,
        venue_reference="fixture",
        strategies=(),
        gate=decide_order_gate(account_id="fixture", mode="disabled", verified=False),
        # Read from this venue rather than defaulted: a composition holding
        # declarations that are not its venue's would be a fixture that agrees
        # with nothing.
        declarations=VenueDeclarations.of(venue),
        testnet_confirmed=None,
    )
    with pytest.raises(Exception, match="fixture <initialization> refused"):
        await LiveApplication(composition, clock=SystemClock()).run(rounds=0)
    texts = [p["text"] for p in telegram.payloads]
    assert budgets == [40.0]
    assert len(texts) == 3
    assert "fixture &lt;initialization&gt; refused" in texts[0]
    assert "fixture cleanup error" in texts[1]
    assert texts[-1] == "[fixture-server] Telegram Notifier stopped."
    assert venue.closed and telegram.closed
    assert logging.getLogger().handlers == handlers


async def test_network_failure_retries_without_leaking_token(
    tmp_path, monkeypatch, telegram, caplog
):
    import asyncio

    import aiohttp

    original_sleep = asyncio.sleep
    sleeps = []
    attempts = []

    async def fast_sleep(delay):
        sleeps.append(delay)
        await original_sleep(0)

    @asynccontextmanager
    async def flaky_post(url, *, json, timeout):
        attempts.append(json["text"])
        if len(attempts) < 3:
            raise aiohttp.ClientConnectionError(f"cannot connect to {url}")
        telegram.payloads.append(json)
        yield type("Response", (), {"status": 200})()

    monkeypatch.setattr(telegram, "post", flaky_post)
    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    async with provider(tmp_path) as notifier:
        await notifier.notify("error", "live run failed to start: fixture failure")
        await notifier.drain(10)
    assert attempts[:3] == [attempts[0]] * 3
    assert sleeps[:2] == [1, 2]
    assert "fixture-token" not in caplog.text


async def test_custom_event_sink_and_repository_are_preserved(tmp_path, telegram):
    from dataclasses import replace
    from datetime import UTC, datetime

    from ohlryn.live import (
        ExecutionEvent,
        ExecutionEventKind,
        ExecutionEventSeverity,
        ExecutionStatus,
    )
    from ohlryn.models.trade import OrderType

    delivered = []

    class Repository:
        async def load_checkpoint(self):
            return type("Checkpoint", (), {"orders": ()})()

    class Sink:
        async def emit(self, event):
            delivered.append(event.event_id)

    event = ExecutionEvent(
        event_id="custom-accepted",
        kind=ExecutionEventKind.ORDER_ACCEPTED,
        severity=ExecutionEventSeverity.INFO,
        client_order_id="retired",
        order_id="venue-order",
        symbol="BTC/USDT:USDT",
        occurred_at=datetime.now(UTC),
        status=ExecutionStatus.PENDING,
        order_type=OrderType.LIMIT,
    )
    async with provider(tmp_path) as notifier:
        sink = notifier.connect_events(Repository(), Sink())
        await sink.emit(event)
        await sink.emit(event)
        await sink.emit(
            replace(event, event_id="custom-terminal", kind=ExecutionEventKind.TERMINAL_CONFIRMED)
        )
    assert delivered == ["custom-accepted", "custom-accepted", "custom-terminal"]
    assert sum("LIMIT order details unavailable" in p["text"] for p in telegram.payloads) == 1
    assert not (tmp_path / "events.jsonl").exists()


async def test_rate_limit_uses_telegram_response_parameters(tmp_path, monkeypatch, telegram):
    import asyncio

    original_sleep = asyncio.sleep
    sleeps = []

    async def fast_sleep(delay):
        sleeps.append(delay)
        await original_sleep(0)

    class RateLimited:
        status = 429
        headers = {}

        async def json(self):
            return {"ok": False, "parameters": {"retry_after": 3}}

        async def text(self):
            return '{"ok":false,"parameters":{"retry_after":3}}'

    @asynccontextmanager
    async def limited_post(*args, **kwargs):
        yield RateLimited()

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(telegram, "post", limited_post)
    async with provider(tmp_path) as notifier:
        await notifier.notify("error", "fixture")
        await notifier.drain(10)
        assert sleeps == [3, 3, 3]


async def test_rejected_strategy_stop_sends_one_failure_alert(tmp_path, telegram):
    from datetime import UTC, datetime

    from ohlryn.live import (
        ExecutionEvent,
        ExecutionEventKind,
        ExecutionEventSeverity,
        ExecutionOrderRole,
        ExecutionStatus,
    )
    from ohlryn.models.trade import OrderType

    event = ExecutionEvent(
        event_id="stop-rejected:1",
        kind=ExecutionEventKind.SUBMISSION_REJECTED,
        severity=ExecutionEventSeverity.WARNING,
        client_order_id="stop-rejected",
        order_id=None,
        symbol="BTC/USDT:USDT",
        occurred_at=datetime.now(UTC),
        status=ExecutionStatus.REJECTED,
        strategy_id="ensemble-a",
        order_type=OrderType.STOP_MARKET,
        role=ExecutionOrderRole.PROTECTIVE,
    )
    async with provider(tmp_path) as notifier:
        await notifier.emit(event)
        await notifier.emit(event)

    alerts = [p["text"] for p in telegram.payloads if "stop-rejected" in p["text"]]
    assert len(alerts) == 1
    assert "ensemble-a" in alerts[0]
    assert "BTC/USDT:USDT" in alerts[0]


async def test_unrequested_stop_cancellation_alerts_but_own_cancellation_does_not(
    tmp_path, telegram
):
    from dataclasses import replace
    from datetime import UTC, datetime

    from ohlryn.live import (
        ExecutionEvent,
        ExecutionEventKind,
        ExecutionEventSeverity,
        ExecutionOrderRole,
        ExecutionStatus,
    )
    from ohlryn.models.trade import OrderType

    event = ExecutionEvent(
        event_id="venue-cancel:1",
        kind=ExecutionEventKind.TERMINAL_CONFIRMED,
        severity=ExecutionEventSeverity.INFO,
        client_order_id="venue-cancel",
        order_id="venue-1",
        symbol="BTC/USDT:USDT",
        occurred_at=datetime.now(UTC),
        status=ExecutionStatus.CANCELED,
        strategy_id="ensemble-a",
        order_type=OrderType.STOP_MARKET,
        role=ExecutionOrderRole.PROTECTIVE,
    )
    async with provider(tmp_path) as notifier:
        await notifier.emit(event)
        await notifier.emit(
            replace(
                event, event_id="own-cancel:1", client_order_id="own-cancel", cancel_requested=True
            )
        )

    alerts = [p["text"] for p in telegram.payloads if "venue-cancel" in p["text"]]
    assert len(alerts) == 1
    assert not any("own-cancel" in p["text"] for p in telegram.payloads)


async def test_ambiguous_strategy_stop_alerts_once_across_repeated_queries(tmp_path, telegram):
    from dataclasses import replace
    from datetime import UTC, datetime

    from ohlryn.live import (
        ExecutionEvent,
        ExecutionEventKind,
        ExecutionEventSeverity,
        ExecutionOrderRole,
        ExecutionStatus,
    )
    from ohlryn.models.trade import OrderType

    event = ExecutionEvent(
        event_id="ambiguous-stop:1",
        kind=ExecutionEventKind.RECOVERY_REQUIRED,
        severity=ExecutionEventSeverity.WARNING,
        client_order_id="ambiguous-stop",
        order_id=None,
        symbol="BTC/USDT:USDT",
        occurred_at=datetime.now(UTC),
        status=ExecutionStatus.SUBMITTING,
        strategy_id="ensemble-a",
        order_type=OrderType.STOP_MARKET,
        role=ExecutionOrderRole.PROTECTIVE,
    )
    async with provider(tmp_path) as notifier:
        await notifier.emit(event)
        await notifier.emit(replace(event, event_id="ambiguous-stop:2"))

    alerts = [p["text"] for p in telegram.payloads if "ambiguous-stop" in p["text"]]
    assert len(alerts) == 1


def test_standalone_cli_automatically_projects_fills_to_telegram(tmp_path, telegram):
    from test_live_runner import _enabled_config

    path = _enabled_config(tmp_path)
    document = json.loads(path.read_text())
    document["runtime"]["notifier"] = SETTINGS
    path.write_text(json.dumps(document))
    assert main(["live", "run", "--config", str(path), "--rounds", "1"]) == 0
    texts = [item["text"] for item in telegram.payloads]
    assert not any("진입 " in text for text in texts)
    # Stopping before readiness/deadline preserves the notification for restart.
    import sqlite3

    with sqlite3.connect(tmp_path / "runtime/telegram-receipts.sqlite3") as db:
        assert (
            db.execute("SELECT COUNT(*) FROM notification_batches WHERE state = '{}' ").fetchone()[
                0
            ]
            == 1
        )
    events = (tmp_path / "runtime/events.jsonl").read_text()
    assert '"kind": "fill_applied"' in events
    assert (tmp_path / "runtime/telegram-receipts.sqlite3").exists()
    assert telegram.closed


async def test_a_resting_ladder_level_is_not_announced_when_it_is_placed(tmp_path, telegram):
    """A grid re-arming its ladder is not twenty things happening.

    An alert is for something that happened. A level resting at the venue is
    the grid standing still: it waits for the market, and if the market reaches
    it the fill is announced on its own. Announcing the placement as well turns
    one restart into twenty messages and buries the fills among them.
    """

    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    from ohlryn.application.live.persistence import FileExecutionRepository
    from ohlryn.live import (
        ExecutionCheckpoint,
        ExecutionEvent,
        ExecutionEventKind,
        ExecutionEventSeverity,
        ExecutionOrderRole,
        ExecutionOrderSnapshot,
        ExecutionStatus,
        OrderSide,
    )
    from ohlryn.models.trade import OrderType

    now = datetime(2026, 9, 15, tzinfo=UTC)
    working = ExecutionOrderSnapshot(
        client_order_id="limit-decision",
        order_id="venue-1",
        symbol="BTC/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        amount=2,
        price=100,
        reduce_only=False,
        role=ExecutionOrderRole.PRIMARY,
        strategy_id="grid",
        status=ExecutionStatus.PENDING,
        cumulative_filled_quantity=0,
        cumulative_filled_quote=0,
        average_fill_price=0,
        created_at=now,
        updated_at=now,
        deadline=now + timedelta(hours=1),
        cancel_requested_at=None,
        last_fill_at=None,
        event_sequence=2,
        tag="entry",
    )
    ladder = replace(
        working,
        client_order_id="limit-ladder",
        order_id="venue-2",
        price=90,
        rests=True,
        tag="9:L:90",
    )
    orders = (working, ladder)
    events = tuple(
        ExecutionEvent(
            event_id=f"accepted-{o.client_order_id}",
            kind=ExecutionEventKind.ORDER_ACCEPTED,
            severity=ExecutionEventSeverity.INFO,
            client_order_id=o.client_order_id,
            order_id=o.order_id,
            symbol=o.symbol,
            occurred_at=now,
            status=o.status,
            strategy_id=o.strategy_id,
            side=o.side,
            order_type=o.order_type,
            tag=o.tag,
        )
        for o in orders
    )
    checkpoint = ExecutionCheckpoint(1, now, orders, (), events, 0)
    await FileExecutionRepository(tmp_path / "checkpoint.json").save_checkpoint(checkpoint)
    async with provider(tmp_path) as adapter:
        for event in events:
            await adapter.emit(event)

    placed = [p["text"] for p in telegram.payloads if "Order Placed" in p["text"]]
    assert len(placed) == 1
    assert "entry" in placed[0]


class _RecordingTransport:
    """Stands in for the transport: what the handler would have queued."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    def send_error(self, context: str, error: str) -> None:
        self.sent.append(error)


def _error_record(message: str, *, at: float, key=None, exc=None) -> logging.LogRecord:
    from ohlryn.application.live.notify import REPEAT_KEY

    record = logging.LogRecord(
        "ohlryn.application.live.runner",
        logging.ERROR,
        __file__,
        1,
        message,
        (),
        None if exc is None else (type(exc), exc, exc.__traceback__),
    )
    record.created = at
    if key is not None:
        setattr(record, REPEAT_KEY, key)
    return record


def test_an_error_alert_carries_its_root_cause_in_one_line_without_the_traceback():
    """증상만 오던 알림이 거래소의 원래 답을 한 줄로 싣는다."""

    from ohlryn.application.live.telegram_transport import TelegramLoggingHandler
    from ohlryn.live.errors import BinanceAPIError, DefinitiveOrderRejection

    transport = _RecordingTransport()
    handler = TelegramLoggingHandler(transport)  # type: ignore[arg-type]
    try:
        try:
            raise BinanceAPIError(-2019, "Margin is\ninsufficient.")
        except BinanceAPIError as venue:
            raise DefinitiveOrderRejection("binance", venue.code, venue.message) from venue
    except DefinitiveOrderRejection as exc:
        refused = exc

    handler.emit(_error_record("strategy s: SubmitOrder was refused", at=0.0, exc=refused))

    (alert,) = transport.sent
    assert alert.splitlines() == [
        "strategy s: SubmitOrder was refused",
        "Cause: BinanceAPIError: binance API error -2019: Margin is insufficient.",
    ]
    assert "Traceback" not in alert


def test_an_error_suppressing_its_context_is_its_own_root_cause():
    from ohlryn.application.live.telegram_transport import TelegramLoggingHandler

    transport = _RecordingTransport()
    handler = TelegramLoggingHandler(transport)  # type: ignore[arg-type]
    try:
        try:
            raise KeyError("internal")
        except KeyError:
            raise ValueError("leverage_admission_refused") from None
    except ValueError as exc:
        refused = exc

    handler.emit(_error_record("refused", at=0.0, exc=refused))
    handler.emit(_error_record("no exception", at=0.0))

    assert transport.sent == [
        "refused\nCause: ValueError: leverage_admission_refused",
        "no exception",
    ]


def test_a_repeating_refusal_sends_its_first_alert_and_then_a_periodic_count():
    """같은 거부가 매 tick 반복돼도 첫 건과 주기 요약만 간다."""

    from datetime import timedelta

    from ohlryn.application.live.telegram_transport import TelegramLoggingHandler

    transport = _RecordingTransport()
    handler = TelegramLoggingHandler(
        transport,  # type: ignore[arg-type]
        repeat_summary_interval=timedelta(minutes=10),
    )
    stuck = ("s", "SubmitOrder", "PUMPUSDT", "buy", "stop_loss", "-2019")
    other = ("s", "SubmitOrder", "PUMPUSDT", "buy", "stop_loss", "-4164")

    # One refusal a minute for 25 minutes, and a different code once.
    for minute in range(25):
        handler.emit(_error_record(f"refused #{minute}", at=minute * 60.0, key=stuck))
        if minute == 1:
            handler.emit(_error_record("another reason", at=90.0, key=other))

    assert transport.sent == [
        "refused #0",
        "another reason",
        "refused #10\nRepeated 10 more times in the last 10m; first at 00:00:00 UTC",
        "refused #20\nRepeated 10 more times in the last 10m; first at 00:00:00 UTC",
    ]


def test_a_refusal_that_stops_and_returns_reports_what_was_never_counted():
    from datetime import timedelta

    from ohlryn.application.live.telegram_transport import TelegramLoggingHandler

    transport = _RecordingTransport()
    handler = TelegramLoggingHandler(
        transport,  # type: ignore[arg-type]
        repeat_summary_interval=timedelta(minutes=10),
    )
    key = ("s", "SubmitOrder", "PUMPUSDT", "buy", "stop_loss", "-2019")
    for minute in (0, 1, 2):
        handler.emit(_error_record(f"refused #{minute}", at=minute * 60.0, key=key))
    # Quiet for longer than the interval: a new episode, not a repeat.
    handler.emit(_error_record("refused again", at=3600.0, key=key))

    assert transport.sent == [
        "refused #0",
        "refused again\n2 more of these were not sent before it stopped at 00:02:00 UTC",
    ]


async def test_a_plain_text_state_alert_is_escaped_for_telegrams_html(tmp_path, telegram):
    """A state alert names venue values; one carrying `<` must not be refused as bad HTML."""

    async with provider(tmp_path) as notifier:
        await notifier.notify("warning", "⚠️ PUMP/USDT:USDT: ledger holds -1 < venue 0 & more")
        await notifier.drain(5.0)

    assert telegram.payloads[0]["text"] == (
        "[fixture-server]\n⚠️ PUMP/USDT:USDT: ledger holds -1 &lt; venue 0 &amp; more"
    )


def test_a_timeout_alert_preserves_the_timeout_instead_of_its_internal_cancellation():
    import asyncio

    from ohlryn.application.live.telegram_transport import TelegramLoggingHandler

    transport = _RecordingTransport()
    handler = TelegramLoggingHandler(transport)  # type: ignore[arg-type]
    try:
        try:
            raise asyncio.CancelledError()
        except asyncio.CancelledError as cancelled:
            raise TimeoutError("timed out during opening handshake") from cancelled
    except TimeoutError as exc:
        timed_out = exc
    handler.emit(_error_record("websocket connection failed", at=0.0, exc=timed_out))
    assert transport.sent == [
        "websocket connection failed\nCause: TimeoutError: timed out during opening handshake",
    ]


def test_an_actual_cancelled_operation_is_reported_as_cancelled():
    import asyncio

    from ohlryn.application.live.telegram_transport import TelegramLoggingHandler

    transport = _RecordingTransport()
    handler = TelegramLoggingHandler(transport)  # type: ignore[arg-type]
    handler.emit(_error_record("cancelled", at=0.0, exc=asyncio.CancelledError()))
    assert transport.sent == ["cancelled\nCause: CancelledError"]
