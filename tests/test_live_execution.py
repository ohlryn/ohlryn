import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from _execution_doubles import (
    NOW,
    MemoryEventSink,
    MemoryRepository,
    MutableClock,
    RecordingExchange,
    exchange_order,
)
from _unacknowledged_orders import (
    GRACE,
    LEDGER_LOT,
    STUCK_CLOSE_ID,
    account_agrees,
    restored,
    stuck_close,
    stuck_entry,
    tick_until,
    venue_long,
)

from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import (
    AmbiguousOrderSubmission,
    DefinitiveOrderRejection,
    ExchangeOrder,
    ExchangePosition,
    ExchangePositionDirection,
    ExchangePositionSide,
    ExecutionEventKind,
    ExecutionEventSeverity,
    ExecutionOrderRole,
    ExecutionStatus,
    InstrumentSymbols,
    InvalidClientOrderIdentity,
    LiveExecutionCoordinator,
    OrderIntent,
    OrderNotSent,
    OrderSide,
    OrderStatus,
    PositionExpectation,
    PositionReconciliationKind,
    StrategyRisk,
    TimeInForce,
    UnsupportedOperation,
)
from ohlryn.models.trade import OrderType


class WireOrderExchange(RecordingExchange):
    async def create_order(self, **kwargs: object) -> ExchangeOrder:
        self.created += 1
        self.submissions.append(kwargs)
        return replace(
            exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0),
            client_order_id=str(kwargs["client_order_id"]),
            symbol="DOGEUSDT",
        )


class RejectingCreateExchange(RecordingExchange):
    async def create_order(self, **_kwargs: object) -> ExchangeOrder:
        self.created += 1
        raise DefinitiveOrderRejection("binance", -1022, "Signature is not valid")


class AmbiguousCreateExchange(RecordingExchange):
    async def create_order(self, **_kwargs: object) -> ExchangeOrder:
        self.created += 1
        raise AmbiguousOrderSubmission("binance", -1007, "execution status unknown")


class LegacyIdentityQueryExchange(RecordingExchange):
    async def get_order(self, **kwargs: object) -> ExchangeOrder | None:
        self.order_reads.append(kwargs)
        if kwargs["client_order_id"] == "client-1":
            raise InvalidClientOrderIdentity("legacy client order id")
        return replace(
            exchange_order(status=OrderStatus.CANCELED, executed_quantity=0.0),
            order_id="venue-2",
            client_order_id="client-2",
        )


class InvalidIdentityCreateExchange(RecordingExchange):
    async def create_order(self, **_kwargs: object) -> ExchangeOrder:
        self.created += 1
        raise InvalidClientOrderIdentity("local client order id is invalid")


class BlockingCreateExchange(RecordingExchange):
    def __init__(self) -> None:
        super().__init__()
        self.create_started = asyncio.Event()
        self.release_create = asyncio.Event()

    async def create_order(self, **_kwargs: object) -> ExchangeOrder:
        self.created += 1
        self.create_started.set()
        await self.release_create.wait()
        return exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0)


def doge_symbols() -> InstrumentSymbols:
    return InstrumentSymbols.bind(
        ("DOGE/USDT:USDT",),
        lambda symbol: symbol.split(":", maxsplit=1)[0].replace("/", ""),
    )


class FailingFillSink(MemoryEventSink):
    async def emit(self, event) -> None:
        if event.kind is ExecutionEventKind.FILL_APPLIED:
            raise RuntimeError("sink unavailable")
        await super().emit(event)


@pytest.mark.asyncio
async def test_prepared_grid_attempt_is_adopted_from_venue_without_another_submit() -> None:
    exchange = RecordingExchange()
    repository = MemoryRepository()
    sink = MemoryEventSink()
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=sink,
    )
    await coordinator.recover([])
    intent = OrderIntent(
        client_order_id="client-1",
        symbol="BTC/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        amount=10.0,
        price=100.0,
        strategy_id="grid",
        role=ExecutionOrderRole.PRIMARY,
        rests=True,
        tag="1:L:100",
    )
    observed = replace(
        exchange_order(status=OrderStatus.PARTIALLY_FILLED, executed_quantity=3.0),
        orig_qty=9.9,
    )

    adopted = await coordinator.adopt_prepared(intent, observed)
    await coordinator.on_exchange_update(observed)

    assert adopted.client_order_id == intent.client_order_id
    assert adopted.amount == 9.9
    assert adopted.cumulative_filled_quantity == 3.0
    assert repository.checkpoint is not None
    assert exchange.created == 0
    assert [event.kind for event in sink.events].count(ExecutionEventKind.FILL_APPLIED) == 1


@pytest.mark.asyncio
async def test_prepared_grid_attempt_with_conflicting_venue_identity_is_not_adopted() -> None:
    coordinator = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=MemoryEventSink(),
    )
    await coordinator.recover([])
    intent = OrderIntent(
        client_order_id="client-1",
        symbol="BTC/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        amount=10.0,
        price=100.0,
        strategy_id="grid",
        rests=True,
        tag="1:L:100",
    )

    with pytest.raises(ValueError, match="prepared order"):
        await coordinator.adopt_prepared(
            intent,
            replace(exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0), price=99.0),
        )
    assert coordinator.get_order(intent.client_order_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "quantity"),
    [(OrderStatus.PARTIALLY_FILLED, 3.0), (OrderStatus.FILLED, 10.0)],
)
async def test_adopting_an_offline_grid_fill_projects_it_once_to_the_trade_ledger(
    tmp_path, status: OrderStatus, quantity: float
) -> None:
    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        ledger = LivePositionLedger(store)
        coordinator = LiveExecutionCoordinator(
            exchange=RecordingExchange(),  # type: ignore[arg-type]
            repository=MemoryRepository(),
            event_sink=LedgerFedSink(ledger, MemoryEventSink(), {"grid": 1}),
            clock=MutableClock(),
        )
        await coordinator.recover([])
        intent = OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
            strategy_id="grid",
            rests=True,
            tag="1:L:100",
        )
        filled = exchange_order(status=status, executed_quantity=quantity)

        await coordinator.adopt_prepared(intent, filled)
        await coordinator.on_exchange_update(filled)

        position = ledger.position("BTC/USDT:USDT", "grid")
        assert position is not None
        assert position.current_amount == pytest.approx(quantity)
        assert len(position.orders) == 1
    finally:
        store.close()


class FailingCancelSink(MemoryEventSink):
    async def emit(self, event) -> None:
        if event.kind is ExecutionEventKind.CANCEL_REQUESTED:
            raise RuntimeError("sink unavailable")
        await super().emit(event)


class FailingPositionSink(MemoryEventSink):
    async def emit(self, event) -> None:
        if event.kind is ExecutionEventKind.POSITION_RECONCILIATION_REQUIRED:
            raise RuntimeError("sink unavailable")
        await super().emit(event)


class FailsFirstCancelExchange(RecordingExchange):
    async def cancel_order(self, **kwargs: object) -> dict[str, str]:
        self.cancelled.append(kwargs)
        if len(self.cancelled) == 1:
            raise RuntimeError("cancel transport unavailable")
        return {"id": "venue-1", "status": "CANCELED"}


class AliasConcurrencyExchange(RecordingExchange):
    def __init__(self) -> None:
        super().__init__()
        self.active = 0
        self.max_active = 0
        self.release = asyncio.Event()

    async def create_order(self, **kwargs: object) -> ExchangeOrder:
        self.created += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        await self.release.wait()
        self.active -= 1
        return ExchangeOrder(
            order_id=f"venue-{self.created}",
            client_order_id=str(kwargs["client_order_id"]),
            symbol=str(kwargs["symbol"]),
            status=OrderStatus.PENDING,
            type=OrderType.LIMIT,
            side=OrderSide.BUY,
            position_side=ExchangePositionSide.BOTH,
            price=100.0,
            avg_price=0.0,
            orig_qty=1.0,
            exec_qty=0.0,
            exec_quote=0.0,
            time_in_force=TimeInForce.GTC,
            updated_at=NOW,
        )


@pytest.mark.asyncio
async def test_definitive_submit_rejection_is_durable_terminal_before_refusal_returns() -> None:
    exchange = RejectingCreateExchange()
    repository = MemoryRepository()
    sink = MemoryEventSink()
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=sink,
    )
    intent = OrderIntent(
        client_order_id="client-1",
        symbol="BTC/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        amount=10.0,
        price=100.0,
    )

    with pytest.raises(DefinitiveOrderRejection):
        await coordinator.submit(intent)

    order = coordinator.get_order("client-1")
    assert order is not None
    assert order.status is ExecutionStatus.REJECTED
    assert repository.checkpoint.orders == (order,)
    assert [event.kind for event in sink.events] == [
        ExecutionEventKind.SUBMISSION_REGISTERED,
        ExecutionEventKind.SUBMISSION_REJECTED,
    ]
    assert coordinator.pending_orders() == ()

    await coordinator.tick(NOW + timedelta(minutes=1))
    assert exchange.order_reads == []
    assert exchange.cancelled == []


@pytest.mark.asyncio
async def test_ambiguous_submit_stays_recoverable_and_restart_queries_the_same_identity() -> None:
    repository = MemoryRepository()
    sink = MemoryEventSink()
    clock = MutableClock()
    first_exchange = AmbiguousCreateExchange()
    first = LiveExecutionCoordinator(
        exchange=first_exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=sink,
        clock=clock,
    )
    intent = OrderIntent(
        client_order_id="client-1",
        symbol="BTC/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        amount=10.0,
        price=100.0,
    )

    with pytest.raises(AmbiguousOrderSubmission):
        await first.submit(intent)

    waiting = first.get_order("client-1")
    assert waiting is not None
    assert waiting.status is ExecutionStatus.SUBMITTING
    assert repository.checkpoint.orders == (waiting,)
    assert sink.events[-1].kind is ExecutionEventKind.RECOVERY_REQUIRED

    restart_exchange = RecordingExchange()
    restarted = LiveExecutionCoordinator(
        exchange=restart_exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
        clock=clock,
    )
    await restarted.recover([])
    await restarted.tick(NOW + timedelta(minutes=1))

    assert restart_exchange.created == 0
    assert restart_exchange.order_reads == [
        {
            "symbol": "BTC/USDT:USDT",
            "order_id": None,
            "client_order_id": "client-1",
        }
    ]
    assert restarted.get_order("client-1").status is ExecutionStatus.SUBMITTING


@pytest.mark.asyncio
async def test_local_identity_refusal_is_terminal_without_venue_recovery() -> None:
    exchange = InvalidIdentityCreateExchange()
    sink = MemoryEventSink()
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=sink,
    )

    with pytest.raises(InvalidClientOrderIdentity):
        await coordinator.submit(
            OrderIntent(
                client_order_id="invalid-local-id",
                symbol="BTC/USDT:USDT",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                amount=10.0,
                price=100.0,
            )
        )

    assert coordinator.get_order("invalid-local-id").status is ExecutionStatus.REJECTED
    assert [event.kind for event in sink.events] == [
        ExecutionEventKind.SUBMISSION_REGISTERED,
        ExecutionEventKind.SUBMISSION_REJECTED,
    ]
    await coordinator.tick(NOW + timedelta(minutes=1))
    assert exchange.order_reads == []


@pytest.mark.asyncio
async def test_ambiguous_submission_emits_acceptance_when_recovery_finds_the_order() -> None:
    sink = MemoryEventSink()
    coordinator = LiveExecutionCoordinator(
        exchange=AmbiguousCreateExchange(),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=sink,
    )
    intent = OrderIntent(
        client_order_id="client-1",
        symbol="BTC/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        amount=10.0,
        price=100.0,
    )
    with pytest.raises(AmbiguousOrderSubmission):
        await coordinator.submit(intent)

    await coordinator.on_exchange_update(
        exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0)
    )

    assert [event.kind for event in sink.events] == [
        ExecutionEventKind.SUBMISSION_REGISTERED,
        ExecutionEventKind.RECOVERY_REQUIRED,
        ExecutionEventKind.ORDER_ACCEPTED,
    ]


@pytest.mark.asyncio
async def test_unmatched_wire_order_update_is_buffered_under_canonical_identity() -> None:
    repository = MemoryRepository()
    coordinator = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
        instrument_symbols=doge_symbols(),
        clock=MutableClock(),
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="DOGE/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
        )
    )
    update = replace(
        exchange_order(status=OrderStatus.PARTIALLY_FILLED, executed_quantity=1.0),
        order_id="venue-before-ack",
        client_order_id="",
        symbol="DOGEUSDT",
    )

    assert await coordinator.on_exchange_update(update) is None

    (buffered,) = repository.checkpoint.unmatched_updates
    assert buffered.update.symbol == "DOGE/USDT:USDT"


@pytest.mark.asyncio
async def test_restart_canonicalizes_a_legacy_wire_symbol_without_changing_order_ownership() -> (
    None
):
    repository = MemoryRepository()
    first = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
    )
    legacy_client_id = "legacy:doge:entry:1787868480"
    submitted = await first.submit(
        OrderIntent(
            client_order_id=legacy_client_id,
            symbol="DOGEUSDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
        )
    )

    restarted = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
        instrument_symbols=doge_symbols(),
    )
    (restored,) = await restarted.recover([])

    assert restored.client_order_id == legacy_client_id
    assert restored.order_id == submitted.order_id
    assert restored.symbol == "DOGE/USDT:USDT"


@pytest.mark.asyncio
async def test_submit_ack_and_poll_keep_wire_order_observations_canonical() -> None:
    exchange = WireOrderExchange()
    repository = MemoryRepository()
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
        instrument_symbols=doge_symbols(),
        clock=MutableClock(),
    )
    submitted = await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="DOGE/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
        )
    )
    exchange.observations.append(
        replace(
            exchange_order(status=OrderStatus.FILLED, executed_quantity=10.0),
            symbol="DOGEUSDT",
        )
    )

    (polled,) = await coordinator.tick(NOW + timedelta(minutes=1))

    assert submitted.symbol == "DOGE/USDT:USDT"
    assert polled.symbol == "DOGE/USDT:USDT"
    assert repository.checkpoint.orders[0].symbol == "DOGE/USDT:USDT"


@pytest.mark.asyncio
async def test_startup_recovery_applies_a_wire_observation_by_venue_order_id() -> None:
    repository = MemoryRepository()
    first = LiveExecutionCoordinator(
        exchange=WireOrderExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
        instrument_symbols=doge_symbols(),
    )
    await first.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="DOGE/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
        )
    )
    observation = replace(
        exchange_order(status=OrderStatus.FILLED, executed_quantity=10.0),
        client_order_id="",
        symbol="DOGEUSDT",
    )
    restarted = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
        instrument_symbols=doge_symbols(),
    )

    (restored,) = await restarted.recover([observation])

    assert restored.symbol == "DOGE/USDT:USDT"
    assert restored.status is ExecutionStatus.FILLED


@pytest.mark.asyncio
async def test_order_ids_remain_authoritative_and_external_orders_are_not_adopted() -> None:
    coordinator = LiveExecutionCoordinator(
        exchange=WireOrderExchange(),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=MemoryEventSink(),
        instrument_symbols=doge_symbols(),
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="DOGE/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
        )
    )
    owned = replace(
        exchange_order(status=OrderStatus.FILLED, executed_quantity=10.0),
        symbol="MANUALUSDT",
    )
    external = replace(
        exchange_order(status=OrderStatus.FILLED, executed_quantity=10.0),
        client_order_id="manual-client",
        order_id="manual-order",
        symbol="DOGEUSDT",
    )

    applied = await coordinator.on_exchange_update(owned)
    ignored = await coordinator.on_exchange_update(external)

    assert applied is not None
    assert applied.status is ExecutionStatus.FILLED
    assert applied.symbol == "DOGE/USDT:USDT"
    assert ignored is None
    assert [order.client_order_id for order in coordinator.orders()] == ["client-1"]


@pytest.mark.asyncio
async def test_ambiguous_market_partial_recovery_still_emits_acceptance() -> None:
    sink = MemoryEventSink()
    coordinator = LiveExecutionCoordinator(
        exchange=AmbiguousCreateExchange(),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=sink,
    )
    with pytest.raises(AmbiguousOrderSubmission):
        await coordinator.submit(
            OrderIntent(
                client_order_id="client-1",
                symbol="BTC/USDT:USDT",
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                amount=10.0,
            )
        )

    await coordinator.on_exchange_update(
        exchange_order(
            status=OrderStatus.PARTIALLY_FILLED,
            executed_quantity=1.0,
            order_type=OrderType.MARKET,
        )
    )

    assert [event.kind for event in sink.events] == [
        ExecutionEventKind.SUBMISSION_REGISTERED,
        ExecutionEventKind.RECOVERY_REQUIRED,
        ExecutionEventKind.ORDER_ACCEPTED,
    ]


@pytest.mark.asyncio
async def test_one_legacy_identity_does_not_stop_other_order_reconciliation() -> None:
    exchange = LegacyIdentityQueryExchange()
    clock = MutableClock()
    sink = MemoryEventSink()
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=sink,
        clock=clock,
    )
    for client_order_id in ("client-1", "client-2"):
        await coordinator.submit(
            OrderIntent(
                client_order_id=client_order_id,
                symbol="BTC/USDT:USDT",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                amount=10.0,
                price=100.0,
            )
        )
    clock.current += timedelta(minutes=1)

    changed = await coordinator.tick(clock.current)

    assert [order.client_order_id for order in changed] == ["client-1", "client-2"]
    assert coordinator.get_order("client-1").status is ExecutionStatus.PENDING
    assert coordinator.get_order("client-2").status is ExecutionStatus.CANCELED
    assert [event.kind for event in sink.events].count(ExecutionEventKind.RECOVERY_REQUIRED) == 1


@pytest.mark.asyncio
async def test_out_of_order_cumulative_fill_cannot_move_the_public_watermark_backwards() -> None:
    repository = MemoryRepository()
    sink = MemoryEventSink()
    coordinator = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=sink,
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
        )
    )

    await coordinator.on_exchange_update(
        exchange_order(
            status=OrderStatus.PARTIALLY_FILLED,
            executed_quantity=4.0,
            updated_at=datetime(2026, 8, 21, 1, 0, 2, tzinfo=UTC),
        )
    )
    await coordinator.on_exchange_update(
        exchange_order(
            status=OrderStatus.PARTIALLY_FILLED,
            executed_quantity=2.0,
            updated_at=datetime(2026, 8, 21, 1, 0, 1, tzinfo=UTC),
        )
    )

    order = coordinator.get_order("client-1")
    assert order is not None
    assert order.status is ExecutionStatus.PARTIALLY_FILLED
    assert order.cumulative_filled_quantity == pytest.approx(4.0)
    assert [
        event.fill_quantity
        for event in sink.events
        if event.kind is ExecutionEventKind.FILL_APPLIED
    ] == [pytest.approx(4.0)]
    fill_event = next(
        event for event in sink.events if event.kind is ExecutionEventKind.FILL_APPLIED
    )
    assert fill_event.fill_quote == pytest.approx(400.0)
    assert fill_event.fill_price == pytest.approx(100.0)
    assert fill_event.side is OrderSide.BUY


@pytest.mark.asyncio
async def test_stale_fill_price_cannot_advance_the_cumulative_quote_watermark() -> None:
    coordinator = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=MemoryEventSink(),
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
        )
    )
    await coordinator.on_exchange_update(
        exchange_order(
            status=OrderStatus.PARTIALLY_FILLED,
            executed_quantity=4.0,
            average_price=200.0,
            executed_quote=0.0,
        )
    )
    await coordinator.on_exchange_update(
        exchange_order(
            status=OrderStatus.PARTIALLY_FILLED,
            executed_quantity=2.0,
            average_price=300.0,
            executed_quote=0.0,
        )
    )

    order = coordinator.get_order("client-1")
    assert order is not None
    assert order.cumulative_filled_quantity == pytest.approx(4.0)
    assert order.cumulative_filled_quote == pytest.approx(800.0)
    assert order.average_fill_price == pytest.approx(200.0)


@pytest.mark.asyncio
async def test_cancel_ack_waits_for_a_terminal_exchange_observation() -> None:
    exchange = RecordingExchange()
    sink = MemoryEventSink()
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=sink,
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
        )
    )

    await coordinator.cancel("client-1")

    waiting = coordinator.get_order("client-1")
    assert waiting is not None
    assert waiting.status is ExecutionStatus.CANCEL_PENDING
    assert coordinator.has_pending_order("BTC/USDT:USDT") is True
    assert exchange.created == 1
    assert exchange.cancelled == [
        {
            "symbol": "BTC/USDT:USDT",
            "order_id": "venue-1",
            "client_order_id": "client-1",
        }
    ]

    await coordinator.on_exchange_update(
        exchange_order(status=OrderStatus.CANCELED, executed_quantity=0.0)
    )

    terminal = coordinator.get_order("client-1")
    assert terminal is not None
    assert terminal.status is ExecutionStatus.CANCELED
    assert coordinator.has_pending_order("BTC/USDT:USDT") is False
    assert exchange.created == 1
    terminal_event = next(
        event for event in sink.events if event.kind is ExecutionEventKind.TERMINAL_CONFIRMED
    )
    assert terminal_event.cancel_requested


@pytest.mark.asyncio
async def test_repeated_cancel_waits_for_confirmation_without_moving_its_deadline() -> None:
    exchange = RecordingExchange()
    clock = MutableClock()
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=MemoryEventSink(),
        clock=clock,
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
            rests=True,
        )
    )
    first = await coordinator.cancel("client-1")
    clock.current += timedelta(seconds=5)

    repeated = await coordinator.cancel("client-1")

    assert repeated.status is ExecutionStatus.CANCEL_PENDING
    assert repeated.deadline == first.deadline
    assert len(exchange.cancelled) == 1
    exchange.observations.append(exchange_order(status=OrderStatus.CANCELED, executed_quantity=0.0))
    clock.current = first.deadline
    await coordinator.tick(clock.current)
    assert coordinator.get_order("client-1").status is ExecutionStatus.CANCELED
    assert len(exchange.order_reads) == 1
    assert len(exchange.cancelled) == 1


@pytest.mark.asyncio
async def test_unconfirmed_resting_cancel_retries_after_observing_an_open_order() -> None:
    exchange = RecordingExchange()
    clock = MutableClock()
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=MemoryEventSink(),
        clock=clock,
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
            rests=True,
        )
    )
    first = await coordinator.cancel("client-1")
    exchange.observations.append(exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0))
    clock.current = first.deadline

    await coordinator.tick(clock.current)

    retry = coordinator.get_order("client-1")
    assert retry is not None
    assert retry.status is ExecutionStatus.CANCEL_PENDING
    assert len(exchange.order_reads) == 1
    assert len(exchange.cancelled) == 2
    assert retry.deadline == clock.current + timedelta(seconds=10)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("terminal_status", "filled_quantity", "expected_status"),
    [
        (OrderStatus.CANCELED, 0.0, ExecutionStatus.CANCELED),
        (OrderStatus.FILLED, 10.0, ExecutionStatus.FILLED),
    ],
)
async def test_recovered_cancel_ack_is_confirmed_before_another_cancel_request(
    terminal_status: OrderStatus, filled_quantity: float, expected_status: ExecutionStatus
) -> None:
    repository = MemoryRepository()
    clock = MutableClock()
    first_exchange = RecordingExchange()
    first = LiveExecutionCoordinator(
        exchange=first_exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
        clock=clock,
    )
    await first.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
            rests=True,
        )
    )
    first_cancel = await first.cancel("client-1")

    recovered_exchange = RecordingExchange()
    recovered_exchange.observations.append(
        exchange_order(status=terminal_status, executed_quantity=filled_quantity)
    )
    recovered = LiveExecutionCoordinator(
        exchange=recovered_exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
        clock=clock,
    )
    await recovered.recover([])
    clock.current += timedelta(seconds=5)
    await recovered.cancel("client-1")
    assert recovered.get_order("client-1").deadline == first_cancel.deadline
    assert recovered_exchange.cancelled == []

    clock.current = first_cancel.deadline
    await recovered.tick(clock.current)

    assert recovered.get_order("client-1").status is expected_status
    assert len(recovered_exchange.order_reads) == 1
    assert recovered_exchange.cancelled == []


@pytest.mark.asyncio
async def test_timeout_cancels_once_and_never_creates_a_semantic_retry() -> None:
    exchange = RecordingExchange()
    clock = MutableClock()
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=MemoryEventSink(),
        clock=clock,
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
            timeout=timedelta(seconds=10),
        )
    )
    exchange.observations.append(exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0))
    clock.current += timedelta(seconds=11)

    await coordinator.tick(clock.current)

    order = coordinator.get_order("client-1")
    assert order is not None
    assert order.status is ExecutionStatus.CANCEL_PENDING
    assert len(exchange.cancelled) == 1
    assert exchange.created == 1

    exchange.observations.append(exchange_order(status=OrderStatus.CANCELED, executed_quantity=0.0))
    clock.current += timedelta(seconds=11)
    await coordinator.tick(clock.current)

    terminal = coordinator.get_order("client-1")
    assert terminal is not None
    assert terminal.status is ExecutionStatus.CANCELED
    assert len(exchange.cancelled) == 1
    assert exchange.created == 1


@pytest.mark.asyncio
async def test_limit_time_in_force_is_preserved_on_the_wire_and_checkpoint() -> None:
    exchange = RecordingExchange()
    repository = MemoryRepository()
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
    )

    snapshot = await coordinator.submit(
        OrderIntent(
            client_order_id="tif-client",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=1.0,
            price=100.0,
            time_in_force=TimeInForce.FOK,
        )
    )

    assert exchange.submissions[0]["params"] == {"timeInForce": TimeInForce.FOK}
    assert snapshot.time_in_force is TimeInForce.FOK
    assert repository.checkpoint.orders[0].time_in_force is TimeInForce.FOK


@pytest.mark.asyncio
async def test_order_id_only_stream_fill_is_replayed_after_rest_ack() -> None:
    exchange = BlockingCreateExchange()
    repository = MemoryRepository()
    sink = MemoryEventSink()
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=sink,
    )
    intent = OrderIntent(
        client_order_id="client-1",
        symbol="BTC/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        amount=10.0,
        price=100.0,
    )

    submission = asyncio.create_task(coordinator.submit(intent))
    await exchange.create_started.wait()
    early_fill = exchange_order(
        status=OrderStatus.PARTIALLY_FILLED,
        executed_quantity=4.0,
    )
    object.__setattr__(early_fill, "client_order_id", "")
    assert await coordinator.on_exchange_update(early_fill) is None

    exchange.release_create.set()
    await submission

    order = coordinator.get_order("client-1")
    assert order is not None
    assert order.status is ExecutionStatus.PARTIALLY_FILLED
    assert order.cumulative_filled_quantity == pytest.approx(4.0)
    assert [
        event.fill_quantity
        for event in sink.events
        if event.kind is ExecutionEventKind.FILL_APPLIED
    ] == [pytest.approx(4.0)]
    assert repository.checkpoint.unmatched_updates == ()


@pytest.mark.asyncio
async def test_recovery_resumes_from_the_durable_watermark_and_applies_only_the_delta() -> None:
    repository = MemoryRepository()
    first = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
    )
    await first.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
        )
    )
    await first.on_exchange_update(
        exchange_order(status=OrderStatus.PARTIALLY_FILLED, executed_quantity=4.0)
    )

    recovered_sink = MemoryEventSink()
    recovered = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=recovered_sink,
    )
    await recovered.recover([exchange_order(status=OrderStatus.CANCELED, executed_quantity=6.0)])

    order = recovered.get_order("client-1")
    assert order is not None
    assert order.status is ExecutionStatus.CANCELED
    assert order.cumulative_filled_quantity == pytest.approx(6.0)
    assert [
        event.fill_quantity
        for event in recovered_sink.events
        if event.kind is ExecutionEventKind.FILL_APPLIED
    ] == [pytest.approx(2.0)]

    await recovered.on_exchange_update(
        exchange_order(status=OrderStatus.CANCELED, executed_quantity=6.0)
    )
    assert [
        event.fill_quantity
        for event in recovered_sink.events
        if event.kind is ExecutionEventKind.FILL_APPLIED
    ] == [pytest.approx(2.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", [OrderStatus.CANCELED, OrderStatus.EXPIRED])
async def test_zero_delta_terminal_after_partial_fill_schedules_one_durable_cost_reconcile(
    tmp_path,
    terminal_status: OrderStatus,
) -> None:
    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    ledger = LivePositionLedger(store)
    coordinator = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=LedgerFedSink(ledger, MemoryEventSink(), {"momentum": 1}),
        clock=MutableClock(),
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
            strategy_id="momentum",
        )
    )

    await coordinator.on_exchange_update(
        exchange_order(status=OrderStatus.PARTIALLY_FILLED, executed_quantity=4.0)
    )
    await coordinator.on_exchange_update(
        exchange_order(
            status=terminal_status,
            executed_quantity=4.0,
            updated_at=NOW + timedelta(seconds=1),
        )
    )
    await coordinator.on_exchange_update(
        exchange_order(
            status=terminal_status,
            executed_quantity=4.0,
            updated_at=NOW + timedelta(seconds=2),
        )
    )

    position = ledger.position("BTC/USDT:USDT", "momentum")
    assert position is not None
    assert position.current_amount == pytest.approx(4.0)
    assert [order.amount for order in position.orders] == [pytest.approx(4.0)]
    store.close()

    reopened = SqliteTradeStore(path)
    (restored,) = await reopened.get_trades()
    assert restored.current_amount == pytest.approx(4.0)
    assert [order.amount for order in restored.orders] == [pytest.approx(4.0)]
    jobs = await reopened.claim_due_commission_jobs(
        now=NOW + timedelta(minutes=1),
        scheduled_before=NOW + timedelta(minutes=1),
        limit=10,
        lease=timedelta(minutes=1),
    )
    assert [(job.symbol, job.venue_order_id) for job in jobs] == [("BTC/USDT:USDT", "venue-1")]
    reopened.close()


@pytest.mark.asyncio
async def test_recovery_redelivers_a_checkpointed_event_with_the_same_id() -> None:
    from ohlryn.live.trace import TraceStage, trace_run

    records = []
    repository = MemoryRepository()
    first = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=FailingFillSink(),
    )
    await first.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
        )
    )

    with trace_run(records.append):
        await first.on_exchange_update(
            exchange_order(status=OrderStatus.PARTIALLY_FILLED, executed_quantity=4.0)
        )

    (pending_event,) = repository.checkpoint.pending_events
    assert pending_event.event_id == "client-1:3"
    recovered_sink = MemoryEventSink()
    recovered = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=recovered_sink,
    )

    with trace_run(records.append):
        await recovered.recover([])

    assert [event.event_id for event in recovered_sink.events] == [pending_event.event_id]
    assert repository.checkpoint.pending_events == ()
    order = recovered.get_order("client-1")
    assert order is not None
    assert order.cumulative_filled_quantity == pytest.approx(4.0)
    first_fill, replay = [row for row in records if row["stage"] == TraceStage.ORDER_EVENT]
    assert first_fill["run_id"] != replay["run_id"]
    assert first_fill["attributes"] == replay["attributes"]
    assert len(first_fill["attributes"]["ohlryn.event.key"]) == 32
    assert first_fill["attributes"]["ohlryn.event.kind"] == "fill_applied"
    assert "client-1" not in repr(records)


@pytest.mark.asyncio
async def test_market_partial_is_deferred_until_the_cumulative_terminal_fill() -> None:
    sink = MemoryEventSink()
    coordinator = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=sink,
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            amount=10.0,
        )
    )

    await coordinator.on_exchange_update(
        exchange_order(
            status=OrderStatus.PARTIALLY_FILLED,
            executed_quantity=4.0,
            order_type=OrderType.MARKET,
        )
    )
    waiting = coordinator.get_order("client-1")
    assert waiting is not None
    assert waiting.cumulative_filled_quantity == 0.0

    await coordinator.on_exchange_update(
        exchange_order(
            status=OrderStatus.FILLED,
            executed_quantity=10.0,
            order_type=OrderType.MARKET,
        )
    )
    terminal = coordinator.get_order("client-1")
    assert terminal is not None
    assert terminal.status is ExecutionStatus.FILLED
    assert terminal.cumulative_filled_quantity == pytest.approx(10.0)
    assert [
        event.fill_quantity
        for event in sink.events
        if event.kind is ExecutionEventKind.FILL_APPLIED
    ] == [pytest.approx(10.0)]


@pytest.mark.asyncio
async def test_missing_position_is_deferred_during_the_recent_fill_grace() -> None:
    clock = MutableClock()
    sink = MemoryEventSink()
    coordinator = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=sink,
        clock=clock,
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
        )
    )
    await coordinator.on_exchange_update(
        exchange_order(status=OrderStatus.FILLED, executed_quantity=10.0)
    )
    expected = PositionExpectation(
        symbol="BTC/USDT:USDT",
        direction=ExchangePositionDirection.LONG,
        quantity=10.0,
    )

    clock.current += timedelta(seconds=1)
    recent = await coordinator.reconcile_position(expected, None, now=clock.current)
    assert recent.kind is PositionReconciliationKind.DEFERRED_RECENT_FILL
    assert sink.events[-1].severity is ExecutionEventSeverity.WARNING
    assert (
        sink.events[-1].position_reconciliation is PositionReconciliationKind.DEFERRED_RECENT_FILL
    )

    delivered = len(sink.events)
    clock.current += timedelta(seconds=1)
    repeated = await coordinator.reconcile_position(expected, None, now=clock.current)
    assert repeated.kind is PositionReconciliationKind.DEFERRED_RECENT_FILL
    assert len(sink.events) == delivered

    clock.current += timedelta(seconds=29)
    stale = await coordinator.reconcile_position(expected, None, now=clock.current)
    assert stale.kind is PositionReconciliationKind.MISSING
    assert len(sink.events) == delivered + 1


@pytest.mark.asyncio
async def test_pending_query_can_exclude_protective_orders_and_filter_strategy_owner() -> None:
    coordinator = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=MemoryEventSink(),
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.SELL,
            order_type=OrderType.STOP_MARKET,
            amount=10.0,
            price=90.0,
            reduce_only=True,
            role=ExecutionOrderRole.PROTECTIVE,
            strategy_id="strategy-a",
        )
    )

    assert coordinator.has_pending_order("BTC/USDT:USDT") is False
    assert (
        coordinator.has_pending_order(
            "BTC/USDT:USDT",
            strategy_id="strategy-a",
            include_protective=True,
        )
        is True
    )
    assert (
        coordinator.has_pending_order(
            "BTC/USDT:USDT",
            strategy_id="strategy-b",
            include_protective=True,
        )
        is False
    )


@pytest.mark.asyncio
async def test_unowned_exchange_update_is_not_absorbed_into_the_canonical_checkpoint() -> None:
    clock = MutableClock()
    repository = MemoryRepository()
    coordinator = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
        clock=clock,
    )
    unmatched = exchange_order(status=OrderStatus.FILLED, executed_quantity=1.0)
    object.__setattr__(unmatched, "client_order_id", "unknown")

    assert await coordinator.on_exchange_update(unmatched) is None
    assert repository.checkpoint is None


@pytest.mark.asyncio
async def test_owned_pair_unmatched_replay_buffer_expires_on_tick() -> None:
    clock = MutableClock()
    repository = MemoryRepository()
    coordinator = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
        clock=clock,
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
        )
    )
    unmatched = exchange_order(status=OrderStatus.FILLED, executed_quantity=1.0)
    object.__setattr__(unmatched, "client_order_id", "unknown")
    object.__setattr__(unmatched, "order_id", "unknown-venue-order")

    assert await coordinator.on_exchange_update(unmatched) is None
    assert len(repository.checkpoint.unmatched_updates) == 1

    clock.current += timedelta(seconds=31)
    await coordinator.tick(clock.current)

    assert repository.checkpoint.unmatched_updates == ()


@pytest.mark.asyncio
async def test_terminal_order_identity_is_retained_only_for_the_late_fill_window() -> None:
    clock = MutableClock()
    repository = MemoryRepository()
    coordinator = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
        clock=clock,
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
        )
    )
    await coordinator.on_exchange_update(
        exchange_order(status=OrderStatus.CANCELED, executed_quantity=0.0)
    )
    assert coordinator.get_order("client-1") is not None

    clock.current += timedelta(minutes=5, seconds=1)
    await coordinator.tick(clock.current)

    assert coordinator.get_order("client-1") is None
    assert repository.checkpoint.orders == ()


@pytest.mark.asyncio
async def test_terminal_status_is_immutable_while_a_greater_late_fill_advances() -> None:
    sink = MemoryEventSink()
    coordinator = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=sink,
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
        )
    )
    await coordinator.on_exchange_update(
        exchange_order(status=OrderStatus.CANCELED, executed_quantity=4.0)
    )
    await coordinator.on_exchange_update(
        exchange_order(status=OrderStatus.FILLED, executed_quantity=10.0)
    )

    order = coordinator.get_order("client-1")
    assert order is not None
    assert order.status is ExecutionStatus.CANCELED
    assert order.cumulative_filled_quantity == pytest.approx(10.0)
    assert [
        event.fill_quantity
        for event in sink.events
        if event.kind is ExecutionEventKind.FILL_APPLIED
    ] == [pytest.approx(4.0), pytest.approx(6.0)]
    assert sum(event.kind is ExecutionEventKind.TERMINAL_CONFIRMED for event in sink.events) == 1


@pytest.mark.asyncio
async def test_recovery_does_not_treat_absence_from_open_snapshot_as_terminal() -> None:
    repository = MemoryRepository()
    first = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
    )
    await first.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
        )
    )

    recovered = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
    )
    await recovered.recover([])

    order = recovered.get_order("client-1")
    assert order is not None
    assert order.status is ExecutionStatus.PENDING
    assert recovered.has_pending_order("BTC/USDT:USDT") is True


@pytest.mark.asyncio
async def test_cancel_sink_failure_does_not_prevent_the_durable_cancel_command() -> None:
    exchange = RecordingExchange()
    repository = MemoryRepository()
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=FailingCancelSink(),
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
        )
    )

    order = await coordinator.cancel("client-1")

    assert order.status is ExecutionStatus.CANCEL_PENDING
    assert len(exchange.cancelled) == 1
    assert [event.kind for event in repository.checkpoint.pending_events] == [
        ExecutionEventKind.CANCEL_REQUESTED
    ]


@pytest.mark.asyncio
async def test_recovery_reissues_an_unconfirmed_cancel_transport_command() -> None:
    repository = MemoryRepository()
    first_exchange = FailsFirstCancelExchange()
    clock = MutableClock()
    first = LiveExecutionCoordinator(
        exchange=first_exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
        clock=clock,
    )
    await first.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
            rests=True,
        )
    )
    with pytest.raises(RuntimeError, match="cancel transport unavailable"):
        await first.cancel("client-1")

    recovered_exchange = RecordingExchange()
    recovered_exchange.observations.append(
        exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0)
    )
    recovered = LiveExecutionCoordinator(
        exchange=recovered_exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
        clock=clock,
    )
    await recovered.recover([])
    clock.current += timedelta(seconds=11)
    await recovered.tick(clock.current)

    assert len(recovered_exchange.cancelled) == 1
    assert recovered.get_order("client-1").status is ExecutionStatus.CANCEL_PENDING


@pytest.mark.asyncio
async def test_first_post_recovery_identity_observation_replays_checkpointed_fill() -> None:
    exchange = BlockingCreateExchange()
    repository = MemoryRepository()
    first = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
    )
    submission = asyncio.create_task(
        first.submit(
            OrderIntent(
                client_order_id="client-1",
                symbol="BTC/USDT:USDT",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                amount=10.0,
                price=100.0,
            )
        )
    )
    await exchange.create_started.wait()
    early_fill = exchange_order(status=OrderStatus.PARTIALLY_FILLED, executed_quantity=4.0)
    object.__setattr__(early_fill, "client_order_id", "")
    await first.on_exchange_update(early_fill)
    submission.cancel()
    with pytest.raises(asyncio.CancelledError):
        await submission

    recovered = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
    )
    await recovered.recover([])
    await recovered.on_exchange_update(
        exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0)
    )

    order = recovered.get_order("client-1")
    assert order is not None
    assert order.cumulative_filled_quantity == pytest.approx(4.0)
    assert repository.checkpoint.unmatched_updates == ()


@pytest.mark.asyncio
async def test_symbol_aliases_share_one_pair_lock() -> None:
    exchange = AliasConcurrencyExchange()
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=MemoryEventSink(),
    )
    submissions = [
        asyncio.create_task(
            coordinator.submit(
                OrderIntent(
                    client_order_id=f"client-{index}",
                    symbol=symbol,
                    side=OrderSide.BUY,
                    order_type=OrderType.LIMIT,
                    amount=1.0,
                    price=100.0,
                )
            )
        )
        for index, symbol in enumerate(("BTC/USDT:USDT", "BTCUSDT"), start=1)
    ]
    for _ in range(10):
        await asyncio.sleep(0)
    exchange.release.set()
    await asyncio.gather(*submissions)

    assert exchange.max_active == 1


@pytest.mark.asyncio
async def test_position_mismatch_emits_a_canonical_info_event_with_context() -> None:
    sink = MemoryEventSink()
    coordinator = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=sink,
    )
    expected = PositionExpectation(
        symbol="BTC/USDT:USDT",
        direction=ExchangePositionDirection.LONG,
        quantity=1.0,
    )

    result = await coordinator.reconcile_position(expected, None, now=NOW)

    assert result.kind is PositionReconciliationKind.MISSING
    event = sink.events[-1]
    assert event.kind is ExecutionEventKind.POSITION_RECONCILIATION_REQUIRED
    assert event.severity is ExecutionEventSeverity.INFO
    assert event.position_reconciliation is PositionReconciliationKind.MISSING
    assert event.expected_position_direction is ExchangePositionDirection.LONG
    assert event.expected_position_quantity == pytest.approx(1.0)
    assert event.observed_position_direction is None
    assert event.observed_position_quantity is None


@pytest.mark.asyncio
async def test_observed_position_divergences_share_the_canonical_event_boundary() -> None:
    expected = PositionExpectation(
        symbol="BTC/USDT:USDT",
        direction=ExchangePositionDirection.LONG,
        quantity=1.0,
    )
    observed_long = ExchangePosition(
        symbol="BTCUSDT",
        leverage=1.0,
        mark_price=100.0,
        avg_price=100.0,
        position_side=ExchangePositionSide.BOTH,
        direction=ExchangePositionDirection.LONG,
        position_amount=2.0,
        initial_margin=200.0,
        maintenance_margin=1.0,
        unrealized_pnl=0.0,
    )
    observed_short = ExchangePosition(
        symbol="BTCUSDT",
        leverage=1.0,
        mark_price=100.0,
        avg_price=100.0,
        position_side=ExchangePositionSide.BOTH,
        direction=ExchangePositionDirection.SHORT,
        position_amount=1.0,
        initial_margin=100.0,
        maintenance_margin=1.0,
        unrealized_pnl=0.0,
    )
    cases = (
        (None, observed_long, PositionReconciliationKind.DISCOVERED),
        (expected, observed_long, PositionReconciliationKind.QUANTITY_CHANGED),
        (expected, observed_short, PositionReconciliationKind.SIDE_CHANGED),
    )
    for expected_position, observed_position, expected_kind in cases:
        sink = MemoryEventSink()
        coordinator = LiveExecutionCoordinator(
            exchange=RecordingExchange(),  # type: ignore[arg-type]
            repository=MemoryRepository(),
            event_sink=sink,
        )

        result = await coordinator.reconcile_position(
            expected_position,
            observed_position,
            now=NOW,
        )

        assert result.kind is expected_kind
        assert sink.events[-1].position_reconciliation is expected_kind
        assert sink.events[-1].severity is ExecutionEventSeverity.INFO


@pytest.mark.asyncio
async def test_position_dust_is_absent_without_emitting_a_mismatch() -> None:
    sink = MemoryEventSink()
    coordinator = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=sink,
    )
    dust = ExchangePosition(
        symbol="BTCUSDT",
        leverage=1.0,
        mark_price=100.0,
        avg_price=100.0,
        position_side=ExchangePositionSide.BOTH,
        direction=ExchangePositionDirection.LONG,
        position_amount=0.001,
        initial_margin=0.1,
        maintenance_margin=0.0,
        unrealized_pnl=0.0,
    )

    result = await coordinator.reconcile_position(
        None,
        dust,
        now=NOW,
        minimum_quantity=0.01,
    )

    assert result.kind is PositionReconciliationKind.MATCHED
    assert sink.events == []


@pytest.mark.asyncio
async def test_position_event_keeps_its_id_across_sink_failure_and_recovery() -> None:
    repository = MemoryRepository()
    first = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=FailingPositionSink(),
    )
    expected = PositionExpectation(
        symbol="BTC/USDT:USDT",
        direction=ExchangePositionDirection.LONG,
        quantity=1.0,
    )
    await first.reconcile_position(expected, None, now=NOW)
    (pending_event,) = repository.checkpoint.pending_events

    recovered_sink = MemoryEventSink()
    recovered = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=recovered_sink,
    )
    await recovered.recover([])

    assert recovered_sink.events[0].event_id == pending_event.event_id
    assert repository.checkpoint.pending_events == ()


class ConditionalOrderExchange(RecordingExchange):
    """A venue that keeps conditional orders on their own endpoint.

    ``keeps_conditional_apart=False`` is the other kind: one book, one
    identifier space, and no separate cancel to try.
    """

    def __init__(self, *, keeps_conditional_apart: bool = True) -> None:
        super().__init__()
        self._apart = keeps_conditional_apart
        self.algo_cancelled: list[str] = []
        self.ordinary_cancelled: list[str] = []

    async def create_order(self, **kwargs: object) -> ExchangeOrder:
        self.created += 1
        return exchange_order(
            status=OrderStatus.PENDING,
            executed_quantity=0.0,
            order_type=OrderType.STOP_MARKET,
        )

    async def cancel_algo_order(self, symbol: str, algo_id: str) -> dict[str, str]:
        if not self._apart:
            raise UnsupportedOperation("this venue keeps one order book")
        self.algo_cancelled.append(algo_id)
        return {"id": algo_id, "status": "CANCELED"}

    async def cancel_order(self, **kwargs: object) -> dict[str, str]:
        self.ordinary_cancelled.append(str(kwargs.get("client_order_id")))
        return await super().cancel_order(**kwargs)


async def test_a_conditional_order_is_cancelled_where_that_venue_keeps_it() -> None:
    """Some venues keep stops on their own endpoint, with their own identifiers.

    Cancelling one through the ordinary path finds nothing and reports success,
    which leaves a stop resting behind a position that is gone -- and that stop
    is what opens the next one.
    """

    venue = ConditionalOrderExchange()
    coordinator = LiveExecutionCoordinator(
        exchange=venue,  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=MemoryEventSink(),
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="stop-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.SELL,
            order_type=OrderType.STOP_MARKET,
            amount=1.0,
            price=90.0,
            reduce_only=True,
        )
    )

    await coordinator.cancel("stop-1")

    assert venue.algo_cancelled == ["venue-1"]
    assert venue.ordinary_cancelled == []


async def test_a_venue_with_one_order_book_cancels_a_stop_the_ordinary_way() -> None:
    """A venue whose conditional orders are ordinary ones says so, and is believed."""

    venue = ConditionalOrderExchange(keeps_conditional_apart=False)
    coordinator = LiveExecutionCoordinator(
        exchange=venue,  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=MemoryEventSink(),
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="stop-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.SELL,
            order_type=OrderType.STOP_MARKET,
            amount=1.0,
            price=90.0,
            reduce_only=True,
        )
    )

    await coordinator.cancel("stop-1")

    assert venue.algo_cancelled == []
    assert venue.ordinary_cancelled == ["stop-1"]


async def _resting(clock: MutableClock) -> tuple[LiveExecutionCoordinator, RecordingExchange]:
    exchange = RecordingExchange()
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=MemoryEventSink(),
        clock=clock,
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
            rests=True,
        )
    )
    return coordinator, exchange


async def _poll_once(coordinator, exchange, clock) -> datetime:
    """Advance to the order's deadline, let it be polled, and return the next one."""

    deadline = coordinator.get_order("client-1").deadline
    clock.current = deadline
    exchange.observations.append(exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0))
    await coordinator.tick(clock.current)
    return coordinator.get_order("client-1").deadline


def _on_the_cadence(deadline: datetime, now: datetime, cadence: timedelta) -> bool:
    """Due again within the run's cadence, never after it, and spread by at most its tenth."""

    return now + cadence * 0.9 <= deadline <= now + cadence


@pytest.mark.asyncio
async def test_a_resting_order_is_polled_on_the_safety_net_while_the_stream_is_healthy() -> None:
    clock = MutableClock()
    coordinator, exchange = await _resting(clock)

    # Without a stream, every ten seconds -- the cadence three grid bots of
    # forty levels each spent half a shared IP's request budget on.
    assert await _poll_once(coordinator, exchange, clock) == clock.current + timedelta(seconds=10)

    coordinator.poll_resting_every(timedelta(minutes=5))
    deadline = await _poll_once(coordinator, exchange, clock)
    assert _on_the_cadence(deadline, clock.current, timedelta(minutes=5))
    assert len(exchange.order_reads) == 2


@pytest.mark.asyncio
async def test_a_routine_poll_on_a_healthy_stream_applies_what_it_finds_and_says_so() -> None:
    """A difference the routine poll finds is an update the stream did not push.

    Applied, as every observation is -- left alone it would stay wrong until
    the next reconnection -- and recorded for the runner to announce, so the
    stream's miss is never corrected quietly. A poll that finds the order as
    known says nothing.
    """

    clock = MutableClock()
    coordinator, exchange = await _resting(clock)
    coordinator.poll_resting_every(timedelta(minutes=5))
    # The first poll after submission is not routine yet; it confirms the
    # order as resting and puts it on the cadence.
    await _poll_once(coordinator, exchange, clock)
    assert coordinator.take_observed_mismatches() == ()

    # Routine, and as known: nothing to say.
    clock.current = coordinator.get_order("client-1").deadline
    exchange.observations.append(exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0))
    await coordinator.tick(clock.current, announce_resting_polls=True)
    assert coordinator.take_observed_mismatches() == ()
    assert coordinator.get_order("client-1").status is ExecutionStatus.PENDING

    # Routine, and filled at the venue without a push: applied, and said once.
    clock.current = coordinator.get_order("client-1").deadline
    exchange.observations.append(exchange_order(status=OrderStatus.FILLED, executed_quantity=10.0))
    await coordinator.tick(clock.current, announce_resting_polls=True)
    order = coordinator.get_order("client-1")
    assert order.status is ExecutionStatus.FILLED
    assert order.cumulative_filled_quantity == 10.0
    (mismatch,) = coordinator.take_observed_mismatches()
    assert mismatch.client_order_id == "client-1"
    assert mismatch.known_status is ExecutionStatus.PENDING
    assert mismatch.known_filled == 0.0
    assert mismatch.seen_status is ExecutionStatus.FILLED
    assert mismatch.seen_filled == 10.0
    assert coordinator.take_observed_mismatches() == ()


@pytest.mark.asyncio
async def test_a_routine_poll_with_the_stream_down_applies_and_says_nothing() -> None:
    """Without the stream the poll is how the run learns, and a fill it finds is no surprise."""

    clock = MutableClock()
    coordinator, exchange = await _resting(clock)
    await _poll_once(coordinator, exchange, clock)
    clock.current = coordinator.get_order("client-1").deadline
    exchange.observations.append(exchange_order(status=OrderStatus.FILLED, executed_quantity=10.0))
    await coordinator.tick(clock.current)
    assert coordinator.get_order("client-1").status is ExecutionStatus.FILLED
    assert coordinator.take_observed_mismatches() == ()


@pytest.mark.asyncio
async def test_losing_the_stream_brings_every_resting_order_back_to_the_fast_poll() -> None:
    clock = MutableClock()
    coordinator, exchange = await _resting(clock)
    coordinator.poll_resting_every(timedelta(minutes=5))
    deadline = await _poll_once(coordinator, exchange, clock)
    assert _on_the_cadence(deadline, clock.current, timedelta(minutes=5))

    clock.current += timedelta(seconds=30)
    coordinator.poll_resting_every(None)

    # Not four and a half minutes more: what the stream would have reported in
    # that time is exactly what is now unreported.
    assert coordinator.get_order("client-1").deadline == clock.current + timedelta(seconds=10)


@pytest.mark.asyncio
async def test_an_update_for_an_order_this_run_did_not_place_is_told_apart() -> None:
    coordinator, _ = await _resting(MutableClock())

    own = exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0)
    foreign = replace(own, order_id="venue-9", client_order_id="web_manual_1")

    assert coordinator.knows(own)
    assert not coordinator.knows(foreign)


@pytest.mark.asyncio
async def test_a_resting_order_recovered_after_hours_follows_the_run_s_cadence() -> None:
    """A restart must not turn a resting order's age into its polling interval.

    Recovery rebuilds each order's timeout as its deadline minus its creation.
    A resting order's deadline moves on with every poll, so after hours on the
    book that difference is its age -- and a grid level six hours old came back
    polled every six hours, on the safety net and with the stream down alike.
    """

    repository = MemoryRepository()
    clock = MutableClock()
    first = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
        clock=clock,
    )
    await first.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
            rests=True,
        )
    )
    for _ in range(3):  # hours on the book, polled all along
        clock.current += timedelta(hours=2)
        first._exchange.observations.append(
            exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0)
        )
        await first.tick(clock.current)
    assert first.get_order("client-1").deadline == clock.current + timedelta(seconds=10)

    exchange = RecordingExchange()
    recovered = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
        clock=clock,
    )
    await recovered.recover([])

    recovered.poll_resting_every(timedelta(minutes=5))
    deadline = await _poll_once(recovered, exchange, clock)
    assert _on_the_cadence(deadline, clock.current, timedelta(minutes=5))
    recovered.poll_resting_every(None)
    assert await _poll_once(recovered, exchange, clock) == clock.current + timedelta(seconds=10)


async def test_fill_event_preserves_venue_timestamp_when_delivery_is_late():
    clock = MutableClock()
    clock.current = NOW + timedelta(seconds=30)
    sink = MemoryEventSink()
    coordinator = LiveExecutionCoordinator(
        RecordingExchange(),
        MemoryRepository(),
        sink,
        clock=clock,
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-1",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10,
            price=100,
        )
    )
    await coordinator.on_exchange_update(
        exchange_order(
            status=OrderStatus.FILLED,
            executed_quantity=10,
            updated_at=NOW,
        )
    )
    fills = [event for event in sink.events if event.kind is ExecutionEventKind.FILL_APPLIED]
    assert len(fills) == 1
    assert fills[0].occurred_at == NOW


class RefusesBeforeSendingExchange(RecordingExchange):
    def __init__(self, refusal: Exception) -> None:
        super().__init__()
        self.refusal = refusal

    async def create_order(self, **kwargs: object) -> ExchangeOrder:
        self.created += 1
        self.submissions.append(kwargs)
        raise self.refusal


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal",
    [
        OrderNotSent(
            "binance",
            "not-sent",
            "order amount 0.0009999999999999992 for BTC/USDT:USDT rounds to zero",
        ),
        UnsupportedOperation("quantity step unavailable for BTC/USDT:USDT"),
    ],
    ids=["not-sent", "unsupported"],
)
@pytest.mark.parametrize(
    ("order_type", "price", "rests"),
    [
        (OrderType.MARKET, None, False),
        (OrderType.LIMIT, 100.0, False),
        (OrderType.STOP_MARKET, 90.0, True),
    ],
    ids=["market", "limit", "stop"],
)
async def test_a_refusal_before_sending_is_terminal_and_frees_the_decision(
    refusal: Exception, order_type: OrderType, price: float | None, rests: bool
) -> None:
    """Nothing left the process, so nothing can be resting at the venue.

    Left `SUBMITTING`, the order is polled for ever and every driver that owns
    it waits behind it -- a live account's last BTC lot sat unclosed that way.
    """

    exchange = RefusesBeforeSendingExchange(refusal)
    repository = MemoryRepository()
    sink = MemoryEventSink()
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=sink,
    )

    with pytest.raises(type(refusal)):
        await coordinator.submit(
            OrderIntent(
                client_order_id="client-1",
                symbol="BTC/USDT:USDT",
                side=OrderSide.SELL,
                order_type=order_type,
                amount=0.0009999999999999992,
                price=price,
                rests=rests,
            )
        )

    order = coordinator.get_order("client-1")
    assert order is not None
    assert order.status is ExecutionStatus.REJECTED
    assert repository.checkpoint.orders == (order,)
    assert [event.kind for event in sink.events] == [
        ExecutionEventKind.SUBMISSION_REGISTERED,
        ExecutionEventKind.SUBMISSION_REJECTED,
    ]
    assert coordinator.pending_orders() == ()
    await coordinator.tick(NOW + timedelta(minutes=1))
    assert exchange.order_reads == []


@pytest.mark.asyncio
async def test_an_unclassified_connector_failure_still_stays_recoverable() -> None:
    """Only a refusal that says nothing was sent is terminal.

    A connector's own bug after the request went out reads as any other
    exception, and that one may have left an order behind.
    """

    coordinator = LiveExecutionCoordinator(
        exchange=RefusesBeforeSendingExchange(RuntimeError("bug")),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=MemoryEventSink(),
    )

    with pytest.raises(RuntimeError):
        await coordinator.submit(
            OrderIntent(
                client_order_id="client-1",
                symbol="BTC/USDT:USDT",
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                amount=1.0,
            )
        )

    assert coordinator.get_order("client-1").status is ExecutionStatus.SUBMITTING


@pytest.mark.asyncio
async def test_a_restored_unacknowledged_market_order_closes_after_a_steady_denial():
    """The venue that carries our label says it has never seen it, for minutes.

    A market order does not rest: had the venue taken it, a lookup by its label
    would find it filled or expired. Until the grace has passed it stays, in
    case the venue is only slow to show it.
    """

    clock = MutableClock()
    exchange = RecordingExchange()
    sink = MemoryEventSink()
    coordinator = await restored(stuck_close(), exchange, clock, sink)

    await coordinator.tick(NOW)
    await tick_until(coordinator, clock, NOW + GRACE - timedelta(seconds=1))

    assert coordinator.get_order(STUCK_CLOSE_ID).status is ExecutionStatus.SUBMITTING
    assert len(exchange.order_reads) > 1
    assert {read["client_order_id"] for read in exchange.order_reads} == {STUCK_CLOSE_ID}

    await account_agrees(coordinator, NOW + GRACE)
    await tick_until(coordinator, clock, NOW + GRACE + timedelta(seconds=10))

    order = coordinator.get_order(STUCK_CLOSE_ID)
    assert order.status is ExecutionStatus.REJECTED
    assert order.cumulative_filled_quantity == 0.0
    rejected = [e for e in sink.events if e.kind is ExecutionEventKind.SUBMISSION_REJECTED]
    assert len(rejected) == 1
    assert rejected[0].severity is ExecutionEventSeverity.WARNING
    assert rejected[0].status is ExecutionStatus.REJECTED
    assert coordinator.pending_orders() == ()
    assert exchange.cancelled == []

    reads = len(exchange.order_reads)
    await tick_until(coordinator, clock, clock.current + timedelta(minutes=1))
    assert len(exchange.order_reads) == reads


@pytest.mark.asyncio
async def test_the_grace_counts_from_the_first_denial_this_process_saw_not_the_order_age():
    """A day-old order is not closed on the first not-found after a restart."""

    clock = MutableClock()
    coordinator = await restored(stuck_close(), RecordingExchange(), clock)

    await coordinator.tick(NOW)

    assert coordinator.get_order(STUCK_CLOSE_ID).status is ExecutionStatus.SUBMITTING


@pytest.mark.asyncio
async def test_a_fill_the_venue_reports_within_the_grace_is_applied_not_rejected():
    clock = MutableClock()
    exchange = RecordingExchange()
    sink = MemoryEventSink()
    coordinator = await restored(stuck_close(), exchange, clock, sink)

    await coordinator.tick(NOW)
    await tick_until(coordinator, clock, NOW + GRACE / 2)
    exchange.observations.append(
        replace(
            exchange_order(
                status=OrderStatus.FILLED,
                executed_quantity=0.001,
                order_type=OrderType.MARKET,
                updated_at=clock.current,
            ),
            client_order_id=STUCK_CLOSE_ID,
            side=OrderSide.SELL,
            orig_qty=0.001,
        )
    )
    # Past the grace, and short of the retired-order TTL that would drop it.
    await tick_until(coordinator, clock, NOW + GRACE + timedelta(seconds=10))

    order = coordinator.get_order(STUCK_CLOSE_ID)
    assert order.status is ExecutionStatus.FILLED
    assert order.cumulative_filled_quantity == 0.001
    assert not any(e.kind is ExecutionEventKind.SUBMISSION_REJECTED for e in sink.events)


@pytest.mark.asyncio
async def test_an_order_the_venue_has_shown_once_is_never_closed_on_a_later_denial():
    """Not-found, then found open, then not-found: it exists, whatever comes after."""

    clock = MutableClock()
    exchange = RecordingExchange()
    coordinator = await restored(stuck_close(), exchange, clock)

    await coordinator.tick(NOW)
    await account_agrees(coordinator, NOW + timedelta(seconds=1))
    await tick_until(coordinator, clock, NOW + GRACE - timedelta(seconds=30))
    exchange.observations.append(
        replace(
            exchange_order(
                status=OrderStatus.PENDING,
                executed_quantity=0.0,
                order_type=OrderType.MARKET,
            ),
            order_id="",
            client_order_id=STUCK_CLOSE_ID,
        )
    )
    await account_agrees(coordinator, NOW + GRACE)
    await tick_until(coordinator, clock, NOW + GRACE * 3)

    # Withdrawn by the ordinary deadline path instead, not closed on a denial.
    order = coordinator.get_order(STUCK_CLOSE_ID)
    assert order.status is ExecutionStatus.CANCEL_PENDING


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"order_type": OrderType.LIMIT, "price": 100.0},
        {"order_type": OrderType.MARKET, "rests": True},
        {
            "order_type": OrderType.STOP_MARKET,
            "price": 90.0,
            "rests": True,
            "role": ExecutionOrderRole.PROTECTIVE,
        },
        {"cumulative_filled_quantity": 0.0005, "cumulative_filled_quote": 50.0},
    ],
    ids=["limit", "resting", "conditional", "partly-filled"],
)
async def test_orders_that_can_rest_or_have_filled_are_never_closed_on_a_denial(
    changes: dict,
) -> None:
    """A resting order can sit where a lookup does not reach; a fill is proof it existed."""

    clock = MutableClock()
    exchange = RecordingExchange()
    coordinator = await restored(stuck_close(**changes), exchange, clock)

    await coordinator.tick(NOW)
    await account_agrees(coordinator, NOW + GRACE)
    await tick_until(coordinator, clock, NOW + GRACE * 3)

    assert exchange.order_reads
    assert not coordinator.get_order(STUCK_CLOSE_ID).status.is_terminal


@pytest.mark.asyncio
async def test_an_ambiguous_market_submission_is_kept_through_the_grace() -> None:
    """A timeout may have placed the order; it is asked about, not closed, meanwhile."""

    clock = MutableClock()
    first = LiveExecutionCoordinator(
        exchange=AmbiguousCreateExchange(),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=MemoryEventSink(),
        clock=clock,
    )
    with pytest.raises(AmbiguousOrderSubmission):
        await first.submit(
            OrderIntent(
                client_order_id="client-1",
                symbol="BTC/USDT:USDT",
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                amount=1.0,
            )
        )

    await first.reconcile_position(None, None, now=NOW)
    await tick_until(first, clock, NOW + GRACE - timedelta(seconds=1))

    assert first.get_order("client-1").status is ExecutionStatus.SUBMITTING


@pytest.mark.asyncio
async def test_only_a_refusal_in_the_submitting_call_reads_as_refused_on_submission() -> None:
    """Both end `REJECTED` with no venue id; only one certainly never reached the venue.

    The other was a lost request the venue later kept denying. It was closed as
    never placed on evidence, after a grace, and a caller that would place an
    order again on a refusal must not read it as one.
    """

    intent = OrderIntent(
        client_order_id="client-1",
        symbol="BTC/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        amount=0.001,
        logical_risk=StrategyRisk.INCREASE,
    )
    refused = LiveExecutionCoordinator(
        exchange=RejectingCreateExchange(),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=MemoryEventSink(),
    )
    with pytest.raises(DefinitiveOrderRejection):
        await refused.submit(intent)

    clock = MutableClock()
    lost = LiveExecutionCoordinator(
        exchange=AmbiguousCreateExchange(),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=MemoryEventSink(),
        clock=clock,
    )
    with pytest.raises(AmbiguousOrderSubmission):
        await lost.submit(intent)
    await tick_until(lost, clock, NOW + timedelta(seconds=11))
    await account_agrees(lost, NOW + GRACE + timedelta(seconds=11))
    await tick_until(lost, clock, NOW + GRACE + timedelta(seconds=30))

    assert refused.get_order("client-1").refused_on_submission
    closed = lost.get_order("client-1")
    assert closed.status is ExecutionStatus.REJECTED
    assert closed.order_id is None
    assert not closed.refused_on_submission


class UnlabelledExchange(RecordingExchange):
    CLIENT_ORDER_ID_SUPPORTED = False


@pytest.mark.asyncio
async def test_a_venue_that_carries_no_label_cannot_deny_an_order_it_was_never_told_about():
    clock = MutableClock()
    exchange = UnlabelledExchange()
    coordinator = await restored(stuck_close(), exchange, clock)
    await account_agrees(coordinator, NOW)

    await tick_until(coordinator, clock, NOW + GRACE * 3)

    assert exchange.order_reads == []
    assert coordinator.get_order(STUCK_CLOSE_ID).status is ExecutionStatus.SUBMITTING


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "account",
    [
        # The close filled and the venue has not shown the order yet: the lot
        # is gone from the account and not from the ledger.
        pytest.param(None, id="filled-and-flat"),
        # Or it filled into the other side.
        pytest.param(
            replace(venue_long(0.001), direction=ExchangePositionDirection.SHORT),
            id="side-changed",
        ),
        pytest.param(venue_long(0.002), id="quantity-changed"),
    ],
)
async def test_a_denied_close_stays_while_the_account_disagrees_with_the_ledger(
    account: ExchangePosition | None,
) -> None:
    """A fill the coordinator never saw moved the account, not the ledger.

    Closing the order there would let the driver send a second close, which is
    not reduce-only and opens the opposite position.
    """

    clock = MutableClock()
    exchange = RecordingExchange()
    sink = MemoryEventSink()
    coordinator = await restored(stuck_close(), exchange, clock, sink)

    await coordinator.tick(NOW)
    await account_agrees(coordinator, NOW + GRACE)
    await coordinator.reconcile_position(
        LEDGER_LOT, account, now=NOW + GRACE + timedelta(seconds=1)
    )
    await tick_until(coordinator, clock, NOW + GRACE * 3)

    assert coordinator.get_order(STUCK_CLOSE_ID).status is ExecutionStatus.SUBMITTING
    assert sink.events[-1].kind is ExecutionEventKind.RECOVERY_REQUIRED
    assert not any(e.kind is ExecutionEventKind.SUBMISSION_REJECTED for e in sink.events)


@pytest.mark.asyncio
async def test_a_denied_close_stays_when_the_account_was_never_compared() -> None:
    clock = MutableClock()
    coordinator = await restored(stuck_close(), RecordingExchange(), clock)

    await coordinator.tick(NOW)
    await tick_until(coordinator, clock, NOW + GRACE * 3)

    assert coordinator.get_order(STUCK_CLOSE_ID).status is ExecutionStatus.SUBMITTING


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "agreed",
    [-timedelta(seconds=1), GRACE - timedelta(seconds=1)],
    ids=["before-the-denial", "inside-the-grace"],
)
async def test_an_agreement_short_of_a_grace_after_the_first_denial_does_not_count(agreed) -> None:
    """The account has to be read a whole grace after the order was first denied.

    A run reads its account before it ticks and stamps the read when it ends,
    so a read inside the grace can predate the denial it seems to follow.
    """

    clock = MutableClock()
    coordinator = await restored(stuck_close(), RecordingExchange(), clock)
    await account_agrees(coordinator, NOW + agreed)

    await coordinator.tick(NOW)
    await tick_until(coordinator, clock, NOW + GRACE * 3)

    assert coordinator.get_order(STUCK_CLOSE_ID).status is ExecutionStatus.SUBMITTING

    await account_agrees(coordinator, clock.current)
    await tick_until(coordinator, clock, clock.current + timedelta(seconds=20))

    assert coordinator.get_order(STUCK_CLOSE_ID).status is ExecutionStatus.REJECTED


class LabelEchoExchange(RecordingExchange):
    """Acknowledges each order under the label it was sent with."""

    async def create_order(self, **kwargs: object) -> ExchangeOrder:
        self.created += 1
        self.submissions.append(kwargs)
        return replace(
            exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0),
            order_id=f"venue-{self.created}",
            client_order_id=str(kwargs["client_order_id"]),
            side=OrderSide(str(kwargs["side"])),
            orig_qty=float(kwargs["amount"]),
        )


@pytest.mark.asyncio
async def test_partial_fills_reach_the_ledger_as_whole_lots(tmp_path) -> None:
    """A cumulative 0.001 then 0.011 is a fill of 0.01, not 0.009999999999999998.

    Taken as a float difference the ledger ends a hair under 0.011, and a
    0.001 + 0.009 exit leaves 0.000999999999999999 -- the lot that account could
    not close.
    """

    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        ledger = LivePositionLedger(store)
        sink = MemoryEventSink()
        coordinator = LiveExecutionCoordinator(
            exchange=LabelEchoExchange(),  # type: ignore[arg-type]
            repository=MemoryRepository(),
            event_sink=LedgerFedSink(ledger, sink, {"grid": 1}),
            clock=MutableClock(),
        )

        async def fill_in_steps(client_order_id: str, side: OrderSide, steps) -> None:
            await coordinator.submit(
                OrderIntent(
                    client_order_id=client_order_id,
                    symbol="BTC/USDT:USDT",
                    side=side,
                    order_type=OrderType.LIMIT,
                    amount=steps[-1],
                    price=100.0,
                    strategy_id="grid",
                    rests=True,
                    logical_risk=(
                        StrategyRisk.INCREASE if side is OrderSide.BUY else StrategyRisk.DECREASE
                    ),
                )
            )
            venue_id = coordinator.get_order(client_order_id).order_id
            for cumulative in steps:
                await coordinator.on_exchange_update(
                    replace(
                        exchange_order(
                            status=(
                                OrderStatus.FILLED
                                if cumulative == steps[-1]
                                else OrderStatus.PARTIALLY_FILLED
                            ),
                            executed_quantity=cumulative,
                        ),
                        order_id=venue_id,
                        client_order_id=client_order_id,
                        side=side,
                        orig_qty=steps[-1],
                    )
                )

        await fill_in_steps("entry", OrderSide.BUY, (0.001, 0.011))
        fills = [e.fill_quantity for e in sink.events if e.kind is ExecutionEventKind.FILL_APPLIED]
        assert fills == [0.001, 0.01]
        assert ledger.position("BTC/USDT:USDT", "grid").current_amount == 0.011

        await fill_in_steps("exit", OrderSide.SELL, (0.001, 0.01))
        assert ledger.position("BTC/USDT:USDT", "grid").current_amount == 0.001
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("snapshot", "ledger", "account"),
    [
        # The entry filled: the account holds a lot the ledger never heard of.
        pytest.param(stuck_entry, None, 0.001, id="entry"),
        # The close filled: the lot left the account and is still on the ledger.
        pytest.param(stuck_close, LEDGER_LOT, None, id="close"),
    ],
)
async def test_a_filled_order_the_venue_is_slow_to_show_is_never_closed(
    snapshot, ledger, account
) -> None:
    """Closed on the denial, a filled entry is entered again and the position doubles;
    a filled close is closed again into the opposite side.
    """

    clock = MutableClock()
    exchange = RecordingExchange()
    sink = MemoryEventSink()
    coordinator = await restored(snapshot(), exchange, clock, sink)

    await coordinator.tick(NOW)
    result = await coordinator.reconcile_position(
        ledger, None if account is None else venue_long(account), now=NOW + GRACE
    )
    await tick_until(coordinator, clock, NOW + GRACE * 3)

    assert result.kind is not PositionReconciliationKind.MATCHED
    assert len(exchange.order_reads) > 2
    assert coordinator.get_order(STUCK_CLOSE_ID).status is ExecutionStatus.SUBMITTING
    assert not any(e.kind is ExecutionEventKind.SUBMISSION_REJECTED for e in sink.events)


@pytest.mark.asyncio
async def test_an_entry_the_venue_never_took_is_closed_once_the_account_is_flat_too() -> None:
    """The counterpart: nothing in the account and nothing on the ledger."""

    clock = MutableClock()
    coordinator = await restored(stuck_entry(), RecordingExchange(), clock)

    await coordinator.tick(NOW)
    result = await coordinator.reconcile_position(
        None, None, now=NOW + GRACE, symbol="BTC/USDT:USDT"
    )
    await tick_until(coordinator, clock, NOW + GRACE + timedelta(seconds=20))

    assert result.kind is PositionReconciliationKind.MATCHED
    assert coordinator.get_order(STUCK_CLOSE_ID).status is ExecutionStatus.REJECTED


async def test_a_recovered_order_keeps_the_price_it_was_decided_at() -> None:
    """재시작 뒤에도 시장가 주문의 결정 가격이 남아야 체결 슬리피지를 잴 수 있다."""

    from dataclasses import replace

    from _execution_doubles import MutableClock, RecordingExchange
    from _unacknowledged_orders import STUCK_CLOSE_ID, restored, stuck_close

    coordinator = await restored(
        replace(stuck_close(), reference_price=101.5), RecordingExchange(), MutableClock()
    )

    order = coordinator.get_order(STUCK_CLOSE_ID)
    assert order is not None
    assert order.reference_price == 101.5


async def test_the_account_an_entry_was_sized_against_reaches_the_trade_on_its_fill(
    tmp_path,
) -> None:
    """의도에 실린 진입 자본은 체결 이벤트로만 장부에 닿고, 그 거래에 남는다."""

    from ohlryn.live import EntryCapital

    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        ledger = LivePositionLedger(store)
        sink = MemoryEventSink()
        coordinator = LiveExecutionCoordinator(
            exchange=LabelEchoExchange(),  # type: ignore[arg-type]
            repository=MemoryRepository(),
            event_sink=LedgerFedSink(ledger, sink, {"grid": 1}),
            clock=MutableClock(),
        )
        capital = EntryCapital(account_capital=5_000.0, account_unrealized_pnl=12.0, weight=0.5)
        await coordinator.submit(
            OrderIntent(
                client_order_id="entry",
                symbol="BTC/USDT:USDT",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                amount=0.01,
                price=100.0,
                strategy_id="grid",
                rests=True,
                logical_risk=StrategyRisk.INCREASE,
                entry_capital=capital,
            )
        )
        assert coordinator.get_order("entry").entry_capital == capital
        await coordinator.on_exchange_update(
            replace(
                exchange_order(status=OrderStatus.FILLED, executed_quantity=0.01),
                order_id=coordinator.get_order("entry").order_id,
                client_order_id="entry",
                orig_qty=0.01,
            )
        )

        assert {e.kind: e.entry_capital for e in sink.events} == {
            ExecutionEventKind.ORDER_ACCEPTED: None,
            ExecutionEventKind.FILL_APPLIED: capital,
            **{
                e.kind: None
                for e in sink.events
                if e.kind
                not in {ExecutionEventKind.ORDER_ACCEPTED, ExecutionEventKind.FILL_APPLIED}
            },
        }
        (trade,) = await store.get_trades()
        assert (
            trade.entry_account_capital,
            trade.entry_account_unrealized_pnl,
            trade.entry_capital_weight,
        ) == (5_000.0, 12.0, 0.5)
    finally:
        store.close()


async def test_a_recovered_order_keeps_the_account_it_was_sized_against() -> None:
    from _execution_doubles import MutableClock, RecordingExchange
    from _unacknowledged_orders import STUCK_CLOSE_ID, restored, stuck_close

    from ohlryn.live import EntryCapital

    capital = EntryCapital(account_capital=900.0, account_unrealized_pnl=None, weight=1.0)
    coordinator = await restored(
        replace(stuck_close(), entry_capital=capital), RecordingExchange(), MutableClock()
    )

    assert coordinator.get_order(STUCK_CLOSE_ID).entry_capital == capital
