"""Credential rejection and socket flaps must converge without venue traffic loops."""

from __future__ import annotations

import asyncio
import json

import pytest

from ohlryn.live import ConnectionState
from ohlryn.live.exchange.kis._stream import KisStreamManager
from ohlryn.live.exchange.stream import MAX_CONSECUTIVE_FAILURES


async def test_successful_handshakes_do_not_erase_immediate_disconnect_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = KisStreamManager(approval_key="fake-old-key")
    manager.running = True
    attempts = 0
    failures: list[int] = []

    async def disconnected() -> None:
        manager.connection_manager.state = ConnectionState.DISCONNECTED

    async def reconnect(endpoint: str) -> bool:
        nonlocal attempts
        attempts += 1
        manager.connection_manager.state = ConnectionState.CONNECTED
        if attempts > MAX_CONSECUTIVE_FAILURES:
            manager.running = False  # bound the broken implementation too
        return True

    async def backoff_or_stop(count: int) -> bool:
        failures.append(count)
        if count >= MAX_CONSECUTIVE_FAILURES:
            manager.running = False
            await manager.connection_manager.disconnect()
            return True
        return False

    monkeypatch.setattr(manager.connection_manager, "receive_message", disconnected)
    monkeypatch.setattr(manager.connection_manager, "reconnect", reconnect)
    monkeypatch.setattr(manager, "_backoff_or_stop", backoff_or_stop)

    await manager._message_loop("ws://fake.invalid")

    assert attempts == MAX_CONSECUTIVE_FAILURES
    assert failures == list(range(1, MAX_CONSECUTIVE_FAILURES + 1))
    assert not manager.connected


class ApprovalSocket:
    """Accept or reject subscriptions, without touching a real account."""

    def __init__(self, *, reject: bool) -> None:
        self.reject = reject
        self.frames: asyncio.Queue[str] = asyncio.Queue()
        self.sent_keys: list[str] = []
        self.closed = False

    async def send(self, raw: str) -> None:
        request = json.loads(raw)
        self.sent_keys.append(request["header"]["approval_key"])
        subscription = request["body"]["input"]
        self.frames.put_nowait(
            json.dumps(
                {
                    "header": subscription,
                    "body": {
                        "msg_cd": "OPSP0011" if self.reject else "OPSP0000",
                        "msg1": f"invalid approval: {self.sent_keys[-1]}" if self.reject else "OK",
                        "output": {"key": "fake-cipher", "iv": "fake-iv"},
                    },
                }
            )
        )

    async def recv(self) -> str:
        return await self.frames.get()

    async def close(self) -> None:
        self.closed = True


async def test_two_streams_rejected_on_the_old_key_share_one_renewal(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import websockets
    from _kis_fixtures import approval_response, initialized_client

    from ohlryn.live import Secret

    connector, session = await initialized_client(hts_id=Secret("fake-hts"))
    session.queue("/oauth2/Approval", approval_response("fake-renewed-key"))
    bindings = [connector.market_stream(("AAPL",)), connector.order_stream()]
    managers = [binding.manager for binding in bindings]
    sockets: list[ApprovalSocket] = []
    restored = [asyncio.Event(), asyncio.Event()]

    async def connect(endpoint: str) -> ApprovalSocket:
        socket = ApprovalSocket(reject=not sockets)
        sockets.append(socket)
        return socket

    async def no_wait(count: int) -> bool:
        assert count < MAX_CONSECUTIVE_FAILURES
        return False

    monkeypatch.setattr(websockets, "connect", connect)
    monkeypatch.setattr(connector._shared_stream, "_backoff_or_stop", no_wait)
    for index, manager in enumerate(managers):
        manager.add_connection_listener(lambda epoch, i=index: restored[i].set())
    try:
        # Open both before either can process the refusal.
        await managers[0].start()
        await managers[1].start()
        await managers[0].subscribe("HDFSCNT0:DNASAAPL")
        await managers[1].subscribe("H0GSCNI0:fake-hts")
        assert not managers[0].connected
        assert not managers[1].connected
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in restored)), 0.5)
        assert all(manager.connected for manager in managers)
        assert len([r for r in session.requests if r["path"] == "/oauth2/Approval"]) == 1
        assert [s.sent_keys for s in sockets] == [
            ["test-approval-key", "test-approval-key"],
            ["fake-renewed-key", "fake-renewed-key"],
        ]
        assert "test-approval-key" not in caplog.text
        assert "fake-renewed-key" not in caplog.text
    finally:
        await asyncio.gather(*(manager.stop() for manager in managers))
        await connector.close()


@pytest.mark.parametrize("mode", ["renewal-fails", "keepalive-without-ack", "silent"])
async def test_unrecoverable_subscriptions_stop_with_a_bounded_budget(
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import websockets
    from _kis_fixtures import FakeResponse, initialized_client

    from ohlryn.live.exchange.kis import _stream
    from ohlryn.live.exchange.stream import BaseStreamManager

    connector, session = await initialized_client()
    connector.market_stream(("AAPL",))
    manager = connector._shared_stream
    assert manager is not None
    session.always("/oauth2/Approval", FakeResponse({}, status=503))
    monkeypatch.setattr(_stream, "_SUBSCRIPTION_TIMEOUT", 0.005)
    failures: list[int] = []
    sockets: list[ApprovalSocket] = []
    original_sleep = asyncio.sleep

    class UnacknowledgedSocket(ApprovalSocket):
        async def send(self, raw: str) -> None:
            if mode == "renewal-fails":
                await super().send(raw)

        async def recv(self) -> str:
            if mode != "keepalive-without-ack":
                return await super().recv()
            await original_sleep(0.001)
            return '{"header":{"tr_id":"PINGPONG"}}'

        async def pong(self, payload: bytes) -> None:
            pass

    async def connect(endpoint: str) -> ApprovalSocket:
        socket = UnacknowledgedSocket(reject=True)
        sockets.append(socket)
        return socket

    async def no_wait(count: int) -> bool:
        failures.append(count)
        if count >= MAX_CONSECUTIVE_FAILURES:
            return await BaseStreamManager._backoff_or_stop(manager, count)
        return False

    monkeypatch.setattr(websockets, "connect", connect)
    monkeypatch.setattr(manager, "_backoff_or_stop", no_wait)
    try:
        await manager.start()
        await manager.subscribe("HDFSCNT0:DNASAAPL")
        await asyncio.wait_for(asyncio.shield(manager.message_task), 1.0)
        assert failures == list(range(1, MAX_CONSECUTIVE_FAILURES + 1))
        assert not manager.running
        assert not manager.connected
        assert all(socket.closed for socket in sockets)
        if mode == "renewal-fails":
            assert len(sockets) == 1
            assert len(session.requests) == MAX_CONSECUTIVE_FAILURES
    finally:
        await manager.stop()
        await connector.close()


async def test_confirmed_subscription_recovery_resets_the_reconnect_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = KisStreamManager(approval_key="fake-key")
    manager.running = True
    manager.connection_manager.state = ConnectionState.CONNECTED
    await manager.subscribe("HDFSCNT0:DNASAAPL")
    events = ["drop"] * 3 + ["ack"] + ["drop"] * 3
    failures: list[int] = []
    announced: list[int] = []
    manager.add_connection_listener(announced.append)

    async def receive() -> str | None:
        if not events:
            manager.running = False
            return None
        event = events.pop(0)
        if event == "drop":
            manager.connection_manager.state = ConnectionState.DISCONNECTED
            return None
        return json.dumps(
            {
                "header": {"tr_id": "HDFSCNT0", "tr_key": "DNASAAPL"},
                "body": {"msg_cd": "OPSP0000"},
            }
        )

    async def reconnect(endpoint: str) -> bool:
        manager.connection_manager.state = ConnectionState.CONNECTED
        manager.connection_manager._connection_epoch += 1
        return True

    async def no_wait(count: int) -> bool:
        failures.append(count)
        return False

    monkeypatch.setattr(manager.connection_manager, "receive_message", receive)
    monkeypatch.setattr(manager.connection_manager, "reconnect", reconnect)
    monkeypatch.setattr(manager, "_backoff_or_stop", no_wait)
    await manager._message_loop("ws://fake.invalid")
    assert failures == [1, 2, 1, 2]
    assert announced == [3]  # only the socket whose subscription was acknowledged


async def test_reconnect_delay_grows_and_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    from ohlryn.live.exchange import stream

    manager = KisStreamManager(approval_key="fake-key")
    manager.running = True
    delays: list[float] = []

    async def record_sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(stream.asyncio, "sleep", record_sleep)
    for count in range(1, MAX_CONSECUTIVE_FAILURES + 1):
        assert await manager._backoff_or_stop(count) is (count == MAX_CONSECUTIVE_FAILURES)
    assert delays == [2, 4, 8, 16, 32, 60, 60, 60, 60]
    assert not manager.running


async def test_an_ack_received_before_send_returns_completes_the_handshake(monkeypatch):
    manager = KisStreamManager(approval_key="fake-key")
    manager.running = True
    manager.connection_manager.state = ConnectionState.CONNECTED

    async def acknowledge_while_sending(request):
        await manager._handle_exchange_message(
            {
                "kind": "control",
                "header": request["body"]["input"],
                "body": {"msg_cd": "OPSP0000"},
            }
        )

    monkeypatch.setattr(manager.connection_manager, "send_message", acknowledge_while_sending)
    await manager.subscribe("HDFSCNT0:DNASAAPL")
    assert manager.connected
    assert manager._subscription_deadline is None


async def test_a_quiet_private_session_resets_failures_after_sustained_uptime(monkeypatch):
    from ohlryn.live import Secret, StreamType
    from ohlryn.live.exchange import stream
    from ohlryn.live.exchange.binance import BinanceStreamManager

    manager = BinanceStreamManager(
        StreamType.PRIVATE,
        api_key=Secret("fake-key"),
        secret_key=Secret("fake-secret"),
    )
    manager.running = True
    manager.connection_manager.state = ConnectionState.CONNECTED
    moments = iter([0.0, 0.0, 3600.0])
    now = 0.0
    failures = []

    async def receive():
        nonlocal now
        try:
            now = next(moments)
        except StopIteration:
            manager.running = False
        manager.connection_manager.state = ConnectionState.DISCONNECTED
        return None

    async def reconnect(endpoint):
        manager.connection_manager.state = ConnectionState.CONNECTED
        return True

    async def backoff(count):
        failures.append(count)
        return False

    monkeypatch.setattr(stream.time, "monotonic", lambda: now)
    monkeypatch.setattr(manager.connection_manager, "receive_message", receive)
    monkeypatch.setattr(manager, "_reconnect", reconnect)
    monkeypatch.setattr(manager, "_backoff_or_stop", backoff)
    await manager._message_loop("ws://fake.invalid")
    assert failures == [1]
