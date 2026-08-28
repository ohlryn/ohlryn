"""Bybit V5 websocket authentication, heartbeat, routing, and delta state."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from ohlryn.live import (
    BybitStreamManager,
    ConnectionState,
    ExchangePositionSide,
    OrderStatus,
    Secret,
    StreamData,
    StreamType,
    TimeInForce,
)


def private_manager() -> BybitStreamManager:
    manager = BybitStreamManager(
        stream_type=StreamType.PRIVATE,
        api_key=Secret("test-key"),
        secret_key=Secret("test-secret"),
    )
    manager.connection_manager.send_message = AsyncMock()
    manager.connection_manager.receive_message = AsyncMock(
        return_value='{"op":"auth","success":true,"ret_msg":""}'
    )
    manager.connection_manager.state = ConnectionState.CONNECTED
    return manager


async def test_private_socket_authenticates_with_op_message() -> None:
    manager = private_manager()

    assert await manager._authenticate() is True

    message = manager.connection_manager.send_message.await_args.args[0]
    assert message["op"] == "auth"
    assert message["args"][0] == "test-key"
    assert "test-secret" not in repr(message)


async def test_private_reconnect_authenticates_before_restoring_subscriptions() -> None:
    manager = private_manager()

    assert await manager._on_reconnect() is True
    manager.connection_manager.send_message.assert_awaited_once()


async def test_private_start_disconnects_when_authentication_is_refused() -> None:
    manager = private_manager()
    manager.connection_manager.connect = AsyncMock()
    manager.connection_manager.disconnect = AsyncMock()
    manager.connection_manager.receive_message = AsyncMock(
        return_value='{"op":"auth","success":false,"ret_msg":"refused"}'
    )

    with pytest.raises(RuntimeError, match="authentication failed"):
        await manager.start()

    assert manager.running is False
    manager.connection_manager.disconnect.assert_awaited_once()
    assert manager.message_task is None
    assert manager.cleanup_task is None


async def test_public_reconnect_needs_no_authentication() -> None:
    manager = BybitStreamManager(stream_type=StreamType.FUTURES)

    assert await manager._on_reconnect() is True


async def test_heartbeat_sends_bybit_ping_every_twenty_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = BybitStreamManager(stream_type=StreamType.FUTURES)
    manager.running = True
    manager.connection_manager.state = ConnectionState.CONNECTED
    manager.connection_manager.send_message = AsyncMock()

    async def one_interval(seconds: float) -> None:
        assert seconds == 20
        manager.running = False

    monkeypatch.setattr("ohlryn.live.exchange.bybit._stream.asyncio.sleep", one_interval)

    await manager._heartbeat_loop()

    manager.connection_manager.send_message.assert_awaited_once_with({"op": "ping"})


def test_ticker_delta_merges_with_the_last_snapshot() -> None:
    manager = BybitStreamManager(stream_type=StreamType.FUTURES)
    snapshot = StreamData(
        stream="tickers.BTCUSDT",
        timestamp=1_700_000_000_000,
        data={
            "type": "snapshot",
            "data": {
                "symbol": "BTCUSDT",
                "markPrice": "100",
                "indexPrice": "99",
                "fundingRate": "0.0001",
                "nextFundingTime": "1700003600000",
            },
        },
    )
    delta = StreamData(
        stream="tickers.BTCUSDT",
        timestamp=1_700_000_000_100,
        data={"type": "delta", "data": {"symbol": "BTCUSDT", "markPrice": "101"}},
    )

    assert manager.parse_mark_price_stream(snapshot) is not None
    mark = manager.parse_mark_price_stream(delta)

    assert mark is not None
    assert mark.price == pytest.approx(101.0)
    assert mark.index_price == pytest.approx(99.0)
    assert mark.funding_rate == pytest.approx(0.0001)


def test_delta_without_snapshot_does_not_invent_missing_ticker_fields() -> None:
    manager = BybitStreamManager(stream_type=StreamType.FUTURES)

    mark = manager.parse_mark_price_stream(
        StreamData(
            stream="tickers.BTCUSDT",
            timestamp=1,
            data={"type": "delta", "data": {"symbol": "BTCUSDT", "markPrice": "101"}},
        )
    )

    assert mark is None


def test_order_stream_returns_every_order_in_a_batched_push() -> None:
    manager = private_manager()
    orders = manager.parse_order_streams(
        StreamData(
            stream="order",
            timestamp=1,
            data={
                "data": [
                    {
                        "orderId": "order-1",
                        "orderLinkId": "client-1",
                        "symbol": "BTCUSDT",
                        "orderStatus": "PartiallyFilled",
                        "orderType": "Limit",
                        "side": "Sell",
                        "positionIdx": 2,
                        "price": "100",
                        "avgPrice": "100",
                        "qty": "2",
                        "cumExecQty": "1",
                        "cumExecValue": "100",
                        "cumFeeDetail": {"USDT": "0.03"},
                        "timeInForce": "PostOnly",
                        "updatedTime": "1700000000000",
                    },
                    {
                        "orderId": "order-2",
                        "orderLinkId": "client-2",
                        "symbol": "ETHUSDT",
                        "orderStatus": "New",
                        "orderType": "Limit",
                        "side": "Buy",
                        "positionIdx": 0,
                        "price": "200",
                        "avgPrice": "",
                        "qty": "3",
                        "cumExecQty": "0",
                        "cumExecValue": "0",
                        "cumFeeDetail": {},
                        "timeInForce": "RPI",
                        "updatedTime": "1700000000100",
                    },
                ]
            },
        )
    )

    assert [order.order_id for order in orders] == ["order-1", "order-2"]
    assert orders[0].position_side is ExchangePositionSide.SHORT
    assert orders[0].time_in_force is TimeInForce.POST_ONLY
    assert orders[0].commission == pytest.approx(0.03)
    assert orders[1].time_in_force is TimeInForce.RPI


def test_cancel_fill_race_keeps_both_filled_updates_and_their_cumulative_quantity() -> None:
    """Bybit documents duplicate Filled pushes when cancel races a fill."""

    manager = private_manager()
    base = {
        "orderId": "order-1",
        "orderLinkId": "client-1",
        "symbol": "BTCUSDT",
        "orderStatus": "Filled",
        "orderType": "Market",
        "side": "Sell",
        "positionIdx": 0,
        "price": "0",
        "avgPrice": "100",
        "qty": "1",
        "cumExecQty": "1",
        "cumExecValue": "100",
        "timeInForce": "IOC",
        "updatedTime": "1700000000000",
        "rpiTakerAccess": False,
        "somethingAddedLater": "ignored",
    }

    orders = manager.parse_order_streams(
        StreamData(
            stream="order",
            timestamp=1,
            data={
                "data": [
                    {**base, "rejectReason": "EC_NoError"},
                    {
                        **base,
                        "cancelType": "CancelByUser",
                        "rejectReason": "EC_OrigClOrdIDDoesNotExist",
                    },
                ]
            },
        )
    )

    assert [order.status for order in orders] == [OrderStatus.FILLED, OrderStatus.FILLED]
    assert [order.exec_qty for order in orders] == pytest.approx([1.0, 1.0])


async def test_subscription_response_confirms_the_named_request() -> None:
    manager = BybitStreamManager(stream_type=StreamType.FUTURES)
    manager.connection_manager.send_message = AsyncMock()
    request_id = await manager.subscribe("tickers.BTCUSDT")

    await manager._handle_exchange_message(
        {"op": "subscribe", "req_id": str(request_id), "success": True, "ret_msg": ""}
    )

    assert await manager.subscription_manager.get_active_streams() == ["tickers.BTCUSDT"]


async def test_private_push_uses_bybit_creation_time_and_never_host_time() -> None:
    manager = private_manager()
    handler = AsyncMock()
    manager.subscription_manager.handle_user_data_stream_message = handler

    await manager._handle_exchange_message(
        {"topic": "order", "creationTime": 1_700_000_000_123, "data": []}
    )
    await manager._handle_exchange_message({"topic": "order", "data": []})

    handler.assert_awaited_once()
    assert handler.await_args.args[0].timestamp == 1_700_000_000_123


def test_private_stream_requires_wrapped_credentials() -> None:
    with pytest.raises(ValueError, match="required"):
        BybitStreamManager(stream_type=StreamType.PRIVATE)


def test_only_linear_futures_and_private_streams_are_supported() -> None:
    with pytest.raises(ValueError, match="FUTURES or PRIVATE"):
        BybitStreamManager(stream_type=StreamType.SPOT)
