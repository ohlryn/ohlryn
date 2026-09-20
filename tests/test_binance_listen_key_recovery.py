"""A live private socket must not hide an expired user-data session."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ohlryn.live import ConnectionState, Secret, StreamType
from ohlryn.live.errors import BinanceAPIError, BinanceRateLimited
from ohlryn.live.exchange.binance import BinanceStreamManager


class Socket:
    def __init__(self):
        self.frames = asyncio.Queue()
        self.closed = False

    async def recv(self):
        value = await self.frames.get()
        if isinstance(value, Exception):
            raise value
        return value

    async def close(self):
        self.closed = True
        self.frames.put_nowait(RuntimeError("socket closed"))


@pytest.fixture
def transport(monkeypatch):
    sockets, endpoints = [], []

    async def connect(endpoint):
        endpoints.append(endpoint)
        socket = Socket()
        sockets.append(socket)
        return socket

    import websockets

    monkeypatch.setattr(websockets, "connect", connect)
    client = SimpleNamespace(
        _request_async=AsyncMock(side_effect=[{"listenKey": "first"}, {"listenKey": "renewed"}]),
        close=AsyncMock(),
    )
    monkeypatch.setattr(
        "ohlryn.live.exchange.binance._stream.BinanceFuturesClient", lambda **_: client
    )
    manager = BinanceStreamManager(
        StreamType.PRIVATE, api_key=Secret("key"), secret_key=Secret("secret")
    )
    return manager, client, sockets, endpoints


async def eventually(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0)


async def test_expiration_event_replaces_a_still_open_socket(transport):
    manager, client, sockets, endpoints = transport
    await manager.start()
    first_epoch = manager.connection_epoch
    try:
        sockets[0].frames.put_nowait('{"e":"listenKeyExpired","listenKey":"first"}')
        await eventually(lambda: len(sockets) == 2)
        assert sockets[0].closed
        assert endpoints[-1].endswith("/private/ws/renewed")
        assert manager.connection_epoch == first_epoch + 1
        assert [c.args[0] for c in client._request_async.await_args_list] == ["POST", "POST"]
    finally:
        await manager.stop()


async def test_network_reconnect_revalidates_the_listen_key(transport):
    manager, client, sockets, endpoints = transport
    await manager.start()
    try:
        sockets[0].frames.put_nowait(RuntimeError("network dropped"))
        await eventually(lambda: len(sockets) == 2)
        assert endpoints[-1].endswith("/private/ws/renewed")
    finally:
        await manager.stop()


@pytest.mark.parametrize(
    "error",
    [
        BinanceAPIError(-1125, "expired"),
        BinanceRateLimited(-1003, "throttled"),
    ],
)
async def test_failed_keepalive_replaces_the_socket_and_recovers(transport, monkeypatch, error):
    manager, client, sockets, endpoints = transport
    client._request_async.side_effect = [{"listenKey": "first"}, error, {"listenKey": "renewed"}]
    renew = asyncio.Event()
    original_sleep = asyncio.sleep

    async def sleep(delay):
        if delay == manager.LISTEN_KEY_KEEPALIVE_SEC:
            await renew.wait()
            renew.clear()
        else:
            await original_sleep(delay)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    await manager.start()
    try:
        renew.set()
        await eventually(lambda: len(sockets) == 2)
        assert sockets[0].closed
        assert endpoints[-1].endswith("/private/ws/renewed")
        assert manager.connection_epoch == 2
        assert [c.args[0] for c in client._request_async.await_args_list] == ["POST", "PUT", "POST"]
        assert all(
            c.kwargs["retry_rate_limit"] is False for c in client._request_async.await_args_list
        )
    finally:
        await manager.stop()


async def test_rate_limited_recovery_backs_off_and_eventually_reports_disconnected(
    transport,
    monkeypatch,
):
    from ohlryn.live.exchange.stream import MAX_CONSECUTIVE_FAILURES

    manager, client, sockets, endpoints = transport
    calls = 0

    async def request(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"listenKey": "first"}
        raise BinanceRateLimited(-1003, "throttled")

    client._request_async.side_effect = request
    original_sleep = asyncio.sleep
    waits = []

    async def sleep(delay):
        if delay == 60:
            waits.append(delay)
            await original_sleep(0)
        else:
            await original_sleep(delay)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    await manager.start()
    try:
        sockets[0].frames.put_nowait('{"e":"listenKeyExpired"}')
        await eventually(lambda: not manager.running)
        assert len(waits) == MAX_CONSECUTIVE_FAILURES - 1
        assert calls == MAX_CONSECUTIVE_FAILURES + 1
        assert len(endpoints) == 1
        status = await manager.get_subscription_status()
        assert status["connection_state"] == ConnectionState.DISCONNECTED
    finally:
        await manager.stop()


async def test_shutdown_cancels_recovery_and_closes_the_owned_rest_client(transport):
    manager, client, sockets, endpoints = transport
    waiting = asyncio.Event()

    async def request(*args, **kwargs):
        if not sockets:
            return {"listenKey": "first"}
        waiting.set()
        await asyncio.Future()

    client._request_async.side_effect = request
    await manager.start()
    sockets[0].frames.put_nowait('{"e":"listenKeyExpired"}')
    await asyncio.wait_for(waiting.wait(), timeout=1)
    await manager.stop()
    assert not manager.running
    assert sockets[0].closed
    assert client.close.await_count == 1
    assert len(endpoints) == 1


async def test_late_keepalive_failure_cannot_close_a_replacement_socket(transport):
    manager, client, _, _ = transport
    manager.running = True
    manager.LISTEN_KEY_KEEPALIVE_SEC = 0
    connection = manager.connection_manager
    connection._connection_epoch = 1
    connection.state = ConnectionState.CONNECTED
    client._request_async.side_effect = BinanceAPIError(-1125, "expired old key")
    replacement = SimpleNamespace(close=AsyncMock())
    await connection._connection_lock.acquire()
    keepalive = asyncio.create_task(manager._keepalive(client))
    try:
        await eventually(lambda: client._request_async.await_count == 1)
        # A reconnect handshake held the lock while the old PUT failed.
        # Publishing the new epoch must make that queued failure harmless.
        connection.websocket = replacement
        connection._connection_epoch = 2
        connection.state = ConnectionState.CONNECTED
        manager.running = False
    finally:
        connection._connection_lock.release()
    await asyncio.wait_for(keepalive, timeout=1)
    replacement.close.assert_not_awaited()
    assert connection.state is ConnectionState.CONNECTED


async def test_failed_handshake_retries_with_revalidated_credentials(transport, monkeypatch):
    import websockets

    manager, client, sockets, endpoints = transport
    client._request_async.side_effect = [
        {"listenKey": "first"},
        {"listenKey": "second"},
        {"listenKey": "third"},
    ]
    connect = websockets.connect
    attempts = []

    async def flaky_connect(endpoint):
        attempts.append(endpoint)
        if len(attempts) == 2:
            raise OSError("handshake failed")
        return await connect(endpoint)

    original_sleep = asyncio.sleep
    waits = []

    async def sleep(delay):
        if delay == 2:
            waits.append(delay)
            await original_sleep(0)
        else:
            await original_sleep(delay)

    monkeypatch.setattr(websockets, "connect", flaky_connect)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    await manager.start()
    try:
        sockets[0].frames.put_nowait('{"e":"listenKeyExpired"}')
        await eventually(lambda: len(sockets) == 2)
        assert [url.rsplit("/", 1)[-1] for url in attempts] == ["first", "second", "third"]
        assert waits == [2]
        assert manager.connection_epoch == 2
        assert await manager.connection_manager.get_state() is ConnectionState.CONNECTED
    finally:
        await manager.stop()
