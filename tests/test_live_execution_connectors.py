from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from ohlryn.live import (
    BinanceStreamManager,
    BybitFuturesClient,
    BybitStreamManager,
    ExchangeOrder,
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
from tests._live_fixtures import order_row as binance_order
from tests._live_fixtures import order_trade_update
from tests._live_fixtures import user_trade as binance_trade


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
    def __init__(self, acknowledgement: ExchangeOrder) -> None:
        self.acknowledgement = acknowledgement

    async def create_order(self, **_kwargs: Any) -> ExchangeOrder:
        return replace(
            self.acknowledgement,
            status=OrderStatus.PENDING,
            exec_qty=0.0,
            exec_quote=0.0,
            avg_price=0.0,
        )


async def _binance_partial() -> ExchangeOrder:
    client, _ = binance_with(
        binance_order(
            order_id="venue-1",
            status="PARTIALLY_FILLED",
            executed_qty="4",
            avg_price="100",
            cum_quote="400",
            clientOrderId="client-1",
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
                        "orderLinkId": "client-1",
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
    client.async_session = BybitSession([response])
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
            client_order_id="client-1",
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

        order = coordinator.get_order("client-1")
        assert order is not None
        assert order.status is ExecutionStatus.PARTIALLY_FILLED
        assert order.cumulative_filled_quantity == pytest.approx(4.0)
        assert order.cumulative_filled_quote == pytest.approx(400.0)


def _binance_stream_fill(quantity: str, status: str) -> ExchangeOrder:
    manager = BinanceStreamManager(stream_type=StreamType.FUTURES)
    payload = order_trade_update(
        c="client-1",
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
                        "orderLinkId": "client-1",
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
                client_order_id="client-1",
                symbol="BTC/USDT:USDT",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                amount=10.0,
                price=100.0,
            )
        )

        for update in updates:
            await coordinator.on_exchange_update(update)

        order = coordinator.get_order("client-1")
        assert order is not None
        assert order.status is ExecutionStatus.PARTIALLY_FILLED
        assert order.cumulative_filled_quantity == pytest.approx(4.0)
        assert order.cumulative_filled_quote == pytest.approx(400.0)
