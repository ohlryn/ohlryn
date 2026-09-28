from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from ohlryn.live import (
    AsyncRateLimiter,
    BinanceStreamManager,
    BybitFuturesClient,
    BybitStreamManager,
    DefinitiveOrderRejection,
    ExchangeOrder,
    ExecutionOrderRole,
    ExecutionStatus,
    LiveExecutionCoordinator,
    OrderIntent,
    OrderSide,
    OrderStatus,
    Secret,
    StreamData,
    StreamType,
)
from ohlryn.models.trade import OrderType
from tests._bybit_fixtures import FakeResponse as BybitResponse
from tests._bybit_fixtures import FakeSession as BybitSession
from tests._live_fixtures import client_with as binance_with
from tests._live_fixtures import error as binance_error
from tests._live_fixtures import exchange_info as binance_exchange_info
from tests._live_fixtures import order_row as binance_order
from tests._live_fixtures import order_trade_update
from tests._live_fixtures import user_trade as binance_trade
from tests._live_fixtures import with_instruments as binance_with_instruments

_CLIENT_ORDER_ID = "oh1_" + "a" * 32


class MemoryRepository:
    def __init__(self) -> None:
        self.checkpoint = None

    async def load_checkpoint(self):
        return self.checkpoint

    async def save_checkpoint(self, checkpoint) -> None:
        self.checkpoint = checkpoint


class NullSink:
    async def emit(self, _event) -> None:
        return None


class SubmissionExchange:
    def __init__(
        self,
        acknowledgement: ExchangeOrder,
        poll_observation: ExchangeOrder | None = None,
    ) -> None:
        self.acknowledgement = acknowledgement
        self.poll_observation = poll_observation
        self.created = 0

    async def create_order(self, **_kwargs: Any) -> ExchangeOrder:
        self.created += 1
        return replace(
            self.acknowledgement,
            status=OrderStatus.PENDING,
            exec_qty=0.0,
            exec_quote=0.0,
            avg_price=0.0,
        )

    async def get_order(self, **_kwargs: Any) -> ExchangeOrder | None:
        return self.poll_observation


class BlockingSubmissionExchange(SubmissionExchange):
    def __init__(self, acknowledgement: ExchangeOrder) -> None:
        super().__init__(acknowledgement)
        self.started = asyncio.Event()

    async def create_order(self, **_kwargs: Any) -> ExchangeOrder:
        self.created += 1
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


async def _binance_partial() -> ExchangeOrder:
    client, _ = binance_with(
        binance_order(
            order_id="venue-1",
            status="PARTIALLY_FILLED",
            executed_qty="4",
            avg_price="100",
            cum_quote="400",
            clientOrderId=_CLIENT_ORDER_ID,
            origQty="10",
            price="100",
        ),
        [
            binance_trade(
                order_id="venue-1",
                price="100",
                qty="4",
                commission="0.1",
            )
        ],
    )
    order = await client.get_order("BTC/USDT:USDT", order_id="venue-1")
    assert order is not None
    return order


async def _bybit_partial() -> ExchangeOrder:
    response = BybitResponse(
        {
            "retCode": 0,
            "retMsg": "OK",
            "result": {
                "list": [
                    {
                        "orderId": "venue-1",
                        "orderLinkId": _CLIENT_ORDER_ID,
                        "symbol": "BTCUSDT",
                        "orderStatus": "PartiallyFilled",
                        "orderType": "Limit",
                        "side": "Buy",
                        "positionIdx": 0,
                        "price": "100",
                        "avgPrice": "100",
                        "qty": "10",
                        "cumExecQty": "4",
                        "cumExecValue": "400",
                        "cumFeeDetail": {"USDT": "0.1"},
                        "timeInForce": "GTC",
                        "updatedTime": "1700000000000",
                    }
                ]
            },
        }
    )
    client = BybitFuturesClient(api_key=Secret("test-key"), secret_key=Secret("test-secret"))
    client.async_session = BybitSession(
        [
            response,
            BybitResponse({"retCode": 0, "retMsg": "OK", "result": {"list": []}}),
        ]
    )
    order = await client.get_order("BTC/USDT:USDT", order_id="venue-1")
    assert order is not None
    return order


@pytest.mark.asyncio
async def test_binance_and_bybit_observations_share_one_cumulative_lifecycle_contract() -> None:
    for observation in (await _binance_partial(), await _bybit_partial()):
        repository = MemoryRepository()
        checkpoint_source = LiveExecutionCoordinator(
            exchange=SubmissionExchange(observation),  # type: ignore[arg-type]
            repository=repository,
            event_sink=NullSink(),
        )
        intent = OrderIntent(
            client_order_id=_CLIENT_ORDER_ID,
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=10.0,
            price=100.0,
        )

        await checkpoint_source.submit(intent)
        coordinator = LiveExecutionCoordinator(
            exchange=SubmissionExchange(observation),  # type: ignore[arg-type]
            repository=repository,
            event_sink=NullSink(),
        )
        await coordinator.recover([observation])

        order = coordinator.get_order(_CLIENT_ORDER_ID)
        assert order is not None
        assert order.status is ExecutionStatus.PARTIALLY_FILLED
        assert order.cumulative_filled_quantity == pytest.approx(4.0)
        assert order.cumulative_filled_quote == pytest.approx(400.0)


@pytest.mark.asyncio
async def test_pre_ack_algo_checkpoint_recovers_by_the_owned_client_id_without_resubmission() -> (
    None
):
    client, _ = binance_with(
        [],
        {
            "orders": [
                {
                    "algoId": "77",
                    "clientAlgoId": _CLIENT_ORDER_ID,
                    "symbol": "BTCUSDT",
                    "side": "SELL",
                    "orderType": "STOP_MARKET",
                    "triggerPrice": "19000",
                    "quantity": "1",
                }
            ]
        },
    )
    (open_algo,) = await client.get_open_orders("BTC/USDT:USDT")
    repository = MemoryRepository()
    blocked_exchange = BlockingSubmissionExchange(open_algo)
    first = LiveExecutionCoordinator(
        exchange=blocked_exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=NullSink(),
    )
    submission = asyncio.create_task(
        first.submit(
            OrderIntent(
                client_order_id=_CLIENT_ORDER_ID,
                symbol="BTC/USDT:USDT",
                side=OrderSide.SELL,
                order_type=OrderType.STOP_MARKET,
                amount=1.0,
                price=19_000,
            )
        )
    )
    await blocked_exchange.started.wait()
    submission.cancel()
    with pytest.raises(asyncio.CancelledError):
        await submission

    recovery_exchange = SubmissionExchange(open_algo)
    recovered = LiveExecutionCoordinator(
        exchange=recovery_exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=NullSink(),
    )
    await recovered.recover([open_algo])

    order = recovered.get_order(_CLIENT_ORDER_ID)
    assert order is not None
    assert order.order_id == "77"
    assert order.status is ExecutionStatus.PENDING
    assert recovery_exchange.created == 0


async def test_bybit_pre_ack_stop_recovers_from_open_order_without_resubmission() -> None:
    client = BybitFuturesClient(api_key=Secret("test-key"), secret_key=Secret("test-secret"))
    client.async_session = BybitSession(
        [
            BybitResponse(
                {
                    "retCode": 0,
                    "retMsg": "OK",
                    "result": {
                        "list": [
                            {
                                "orderId": "venue-stop",
                                "orderLinkId": _CLIENT_ORDER_ID,
                                "symbol": "BTCUSDT",
                                "orderStatus": "Untriggered",
                                "orderType": "Market",
                                "stopOrderType": "Stop",
                                "side": "Sell",
                                "positionIdx": 0,
                                "triggerPrice": "19000",
                                "triggerDirection": 2,
                                "qty": "1",
                                "cumExecQty": "0",
                                "cumExecValue": "0",
                                "timeInForce": "GTC",
                                "updatedTime": "1700000000000",
                            }
                        ],
                        "nextPageCursor": "",
                    },
                }
            )
        ]
    )
    (open_stop,) = await client.get_open_orders("BTC/USDT:USDT")
    assert open_stop.type is OrderType.STOP_MARKET
    assert open_stop.price == 19_000

    repository = MemoryRepository()
    blocked = BlockingSubmissionExchange(open_stop)
    first = LiveExecutionCoordinator(blocked, repository, NullSink())  # type: ignore[arg-type]
    pending = asyncio.create_task(
        first.submit(
            OrderIntent(
                client_order_id=_CLIENT_ORDER_ID,
                symbol="BTC/USDT:USDT",
                side=OrderSide.SELL,
                order_type=OrderType.STOP_MARKET,
                amount=1.0,
                price=19_000,
                reduce_only=False,
                role=ExecutionOrderRole.PROTECTIVE,
                rests=True,
                strategy_id="ensemble-a",
            )
        )
    )
    await blocked.started.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending

    recovered_exchange = SubmissionExchange(open_stop)
    recovered = LiveExecutionCoordinator(
        recovered_exchange,
        repository,
        NullSink(),  # type: ignore[arg-type]
    )
    await recovered.recover([open_stop])
    snapshot = recovered.get_order(_CLIENT_ORDER_ID)
    assert snapshot is not None
    assert snapshot.order_id == "venue-stop"
    assert snapshot.status is ExecutionStatus.PENDING
    assert snapshot.last_venue_observed_at is not None
    assert recovered_exchange.created == 0


async def test_restart_requires_a_fresh_venue_observation_before_reporting_stop_coverage() -> None:
    observed = ExchangeOrder(
        order_id="venue-stop",
        client_order_id=_CLIENT_ORDER_ID,
        symbol="BTC/USDT:USDT",
        status=OrderStatus.PENDING,
        type=OrderType.STOP_MARKET,
        side=OrderSide.SELL,
        position_side=None,
        time_in_force=None,
        price=19_000,
        avg_price=0.0,
        orig_qty=1.0,
        exec_qty=0.0,
        exec_quote=0.0,
        updated_at=datetime.now(tz=UTC),
    )
    repository = MemoryRepository()
    exchange = SubmissionExchange(observed)
    first = LiveExecutionCoordinator(exchange, repository, NullSink())  # type: ignore[arg-type]
    await first.submit(
        OrderIntent(
            client_order_id=_CLIENT_ORDER_ID,
            symbol="BTC/USDT:USDT",
            side=OrderSide.SELL,
            order_type=OrderType.STOP_MARKET,
            amount=1.0,
            price=19_000,
            reduce_only=False,
            role=ExecutionOrderRole.PROTECTIVE,
            rests=True,
            strategy_id="ensemble-a",
        )
    )
    await first.on_exchange_update(observed)
    assert first.get_order(_CLIENT_ORDER_ID).last_venue_observed_at is not None

    restarted = LiveExecutionCoordinator(exchange, repository, NullSink())  # type: ignore[arg-type]
    await restarted.recover([])
    pending = restarted.get_order(_CLIENT_ORDER_ID)
    assert pending is not None
    assert pending.status is ExecutionStatus.PENDING
    assert pending.last_venue_observed_at is None


async def test_binance_missing_trigger_rejection_is_terminal_without_a_phantom_cancel() -> None:
    client, session = binance_with(
        binance_error(
            -1102,
            "Mandatory parameter 'triggerprice' was not sent, was empty/null, or malformed.",
        )
    )
    binance_with_instruments(client, binance_exchange_info())
    client.rate_limiter = AsyncRateLimiter(max_calls=300, period=10.0)
    coordinator = LiveExecutionCoordinator(
        exchange=client,
        repository=MemoryRepository(),
        event_sink=NullSink(),
    )

    with pytest.raises(DefinitiveOrderRejection):
        await coordinator.submit(
            OrderIntent(
                client_order_id=_CLIENT_ORDER_ID,
                symbol="BTC/USDT:USDT",
                side=OrderSide.SELL,
                order_type=OrderType.TAKE_PROFIT_MARKET,
                amount=1.0,
                price=21_000,
                reduce_only=True,
                role=ExecutionOrderRole.PROTECTIVE,
                rests=True,
            )
        )

    rejected = coordinator.get_order(_CLIENT_ORDER_ID)
    assert rejected is not None
    assert rejected.status is ExecutionStatus.REJECTED
    assert coordinator.pending_orders(include_protective=True) == ()

    cancelled = await coordinator.cancel(_CLIENT_ORDER_ID)
    assert cancelled.status is ExecutionStatus.REJECTED

    await coordinator.tick(datetime.now(tz=UTC) + timedelta(days=1))
    assert len(session.requests) == 1


@pytest.mark.asyncio
async def test_pre_ack_algo_stream_update_correlates_by_client_algo_id_without_resubmission() -> (
    None
):
    manager = BinanceStreamManager(stream_type=StreamType.FUTURES)
    (stream_update,) = manager.parse_order_streams(
        StreamData(
            stream="ALGO_UPDATE",
            timestamp=1,
            data={
                "o": {
                    "aid": "77",
                    "caid": _CLIENT_ORDER_ID,
                    "s": "BTCUSDT",
                    "X": "TRIGGERED",
                    "S": "SELL",
                    "tp": "19000",
                    "ap": "19000",
                    "q": "1",
                    "aq": "1",
                }
            },
        )
    )
    assert stream_update.conditional_triggered
    acknowledgement = replace(
        stream_update,
        client_order_id=_CLIENT_ORDER_ID,
        status=OrderStatus.PENDING,
        exec_qty=0.0,
        exec_quote=0.0,
        avg_price=0.0,
    )
    repository = MemoryRepository()
    blocked_exchange = BlockingSubmissionExchange(acknowledgement)
    first = LiveExecutionCoordinator(
        exchange=blocked_exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=NullSink(),
    )
    submission = asyncio.create_task(
        first.submit(
            OrderIntent(
                client_order_id=_CLIENT_ORDER_ID,
                symbol="BTC/USDT:USDT",
                side=OrderSide.SELL,
                order_type=OrderType.STOP_MARKET,
                amount=1.0,
                price=19_000,
            )
        )
    )
    await blocked_exchange.started.wait()
    submission.cancel()
    with pytest.raises(asyncio.CancelledError):
        await submission

    recovery_exchange = SubmissionExchange(acknowledgement)
    recovered = LiveExecutionCoordinator(
        exchange=recovery_exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=NullSink(),
    )
    await recovered.recover([])

    observed = await recovered.on_exchange_update(stream_update)

    assert observed is not None
    assert observed.order_id == "77"
    assert observed.status is ExecutionStatus.FILLED
    assert recovery_exchange.created == 0


@pytest.mark.asyncio
async def test_finished_algo_partial_child_becomes_terminal_on_the_next_poll() -> None:
    manager = BinanceStreamManager(stream_type=StreamType.FUTURES)
    (partial,) = manager.parse_order_streams(
        StreamData(
            stream="ALGO_UPDATE",
            timestamp=1,
            data={
                "o": {
                    "aid": "77",
                    "caid": _CLIENT_ORDER_ID,
                    "s": "BTCUSDT",
                    "X": "FINISHED",
                    "S": "SELL",
                    "tp": "19000",
                    "ap": "19000",
                    "q": "1",
                    "aq": "0.4",
                }
            },
        )
    )
    terminal_child = replace(partial, status=OrderStatus.CANCELED)
    exchange = SubmissionExchange(partial, terminal_child)
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=NullSink(),
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id=_CLIENT_ORDER_ID,
            symbol="BTC/USDT:USDT",
            side=OrderSide.SELL,
            order_type=OrderType.STOP_MARKET,
            amount=1.0,
            price=19_000,
        )
    )

    observed = await coordinator.on_exchange_update(partial)

    assert observed is not None
    assert observed.status is ExecutionStatus.PARTIALLY_FILLED
    assert observed.cumulative_filled_quantity == pytest.approx(0.4)

    await coordinator.tick(datetime.now(tz=UTC) + timedelta(days=1))

    resolved = coordinator.get_order(_CLIENT_ORDER_ID)
    assert resolved is not None
    assert resolved.status is ExecutionStatus.CANCELED
    assert resolved.cumulative_filled_quantity == pytest.approx(0.4)
    assert coordinator.pending_orders(include_protective=True) == ()


def _binance_stream_fill(quantity: str, status: str) -> ExchangeOrder:
    manager = BinanceStreamManager(stream_type=StreamType.FUTURES)
    payload = order_trade_update(
        c=_CLIENT_ORDER_ID,
        i="venue-1",
        X=status,
        x="TRADE",
        q="10",
        p="100",
        ap="100",
        z=quantity,
        Z=str(float(quantity) * 100),
    )
    (order,) = manager.parse_order_streams(
        StreamData(stream="ORDER_TRADE_UPDATE", timestamp=1, data=payload)
    )
    return order


def _bybit_stream_fill(quantity: str, status: str) -> ExchangeOrder:
    manager = BybitStreamManager(stream_type=StreamType.FUTURES)
    (order,) = manager.parse_order_streams(
        StreamData(
            stream="order",
            timestamp=1,
            data={
                "data": [
                    {
                        "orderId": "venue-1",
                        "orderLinkId": _CLIENT_ORDER_ID,
                        "symbol": "BTCUSDT",
                        "orderStatus": status,
                        "orderType": "Limit",
                        "side": "Buy",
                        "positionIdx": 0,
                        "price": "100",
                        "avgPrice": "100",
                        "qty": "10",
                        "cumExecQty": quantity,
                        "cumExecValue": str(float(quantity) * 100),
                        "cumFeeDetail": {},
                        "timeInForce": "GTC",
                        "updatedTime": "1700000000000",
                    }
                ]
            },
        )
    )
    return order


@pytest.mark.asyncio
async def test_binance_and_bybit_stream_duplicates_and_reordering_cannot_reapply_fills() -> None:
    venue_updates = (
        (
            _binance_stream_fill("4", "PARTIALLY_FILLED"),
            _binance_stream_fill("2", "PARTIALLY_FILLED"),
            _binance_stream_fill("4", "PARTIALLY_FILLED"),
        ),
        (
            _bybit_stream_fill("4", "PartiallyFilled"),
            _bybit_stream_fill("2", "PartiallyFilled"),
            _bybit_stream_fill("4", "PartiallyFilled"),
        ),
    )
    for updates in venue_updates:
        repository = MemoryRepository()
        coordinator = LiveExecutionCoordinator(
            exchange=SubmissionExchange(updates[0]),  # type: ignore[arg-type]
            repository=repository,
            event_sink=NullSink(),
        )
        await coordinator.submit(
            OrderIntent(
                client_order_id=_CLIENT_ORDER_ID,
                symbol="BTC/USDT:USDT",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                amount=10.0,
                price=100.0,
            )
        )

        for update in updates:
            await coordinator.on_exchange_update(update)

        order = coordinator.get_order(_CLIENT_ORDER_ID)
        assert order is not None
        assert order.status is ExecutionStatus.PARTIALLY_FILLED
        assert order.cumulative_filled_quantity == pytest.approx(4.0)
        assert order.cumulative_filled_quote == pytest.approx(400.0)
