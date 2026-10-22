"""Staying connected, and being honest when we are not.

A stream fails in ways that look like quiet. The socket stays open while the
venue stops pushing; a reconnect succeeds but comes back subscribed to nothing;
the read loop dies while the status endpoint still says ``CONNECTED``. Every
test here is one of those, because none of them raises on its own.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from ohlryn.live import AsyncRateLimiter, ConnectionState, Secret, StreamData, StreamType
from ohlryn.live.exchange.binance import BinanceStreamManager
from ohlryn.live.exchange.stream import (
    MAX_CONSECUTIVE_FAILURES,
    BaseStreamManager,
    ConnectionManager,
    SubscriptionManager,
)


class RecordingStreamManager(BaseStreamManager):
    """A manager that records subscribe calls instead of sending them."""

    def __init__(self, **kwargs) -> None:
        super().__init__(stream_type=StreamType.FUTURES, **kwargs)
        self.subscribed: list[str] = []

    async def start(self) -> None:  # pragma: no cover - not exercised
        raise NotImplementedError

    def _parse_message(self, message: str) -> dict | None:
        return {"raw": message}

    async def _handle_exchange_message(self, data: dict) -> None:
        return None

    async def subscribe(self, stream: str) -> int:
        self.subscribed.append(stream)
        return await self.subscription_manager.subscribe(stream)

    async def unsubscribe(self, stream: str) -> int:
        return await self.subscription_manager.unsubscribe(stream)

    def parse_order_streams(self, stream_data: StreamData):  # pragma: no cover
        return []

    def parse_mark_price_stream(self, stream_data: StreamData):  # pragma: no cover
        return None


async def _confirm_all(manager: BaseStreamManager) -> None:
    """Answer every outstanding request with a success."""

    pending = list(manager.subscription_manager.pending_subscriptions)
    for request_id in pending:
        await manager.subscription_manager.confirm_subscription(request_id, success=True)


# ---------------------------------------------------------------------------
# What a reconnect must not lose
# ---------------------------------------------------------------------------


async def test_what_the_caller_asked_for_outlives_the_socket() -> None:
    """Active subscriptions belong to a connection; registrations do not.

    Clearing both on reconnect is how a stream comes back apparently healthy
    and subscribed to nothing.
    """

    manager = RecordingStreamManager()
    await manager.subscribe("btcusdt@markPrice@1s")
    await _confirm_all(manager)

    await manager.subscription_manager.clear_for_reconnection()

    assert await manager.subscription_manager.get_active_streams() == []
    assert await manager.subscription_manager.get_registered_streams() == ["btcusdt@markPrice@1s"]


async def test_a_restore_re_asks_for_everything_registered() -> None:
    manager = RecordingStreamManager()
    await manager.subscribe("a@stream")
    await manager.subscribe("b@stream")
    await _confirm_all(manager)
    manager.subscribed.clear()

    await manager._restore_subscriptions()

    assert sorted(manager.subscribed) == ["a@stream", "b@stream"]


async def test_registrations_survive_two_reconnects_in_a_row() -> None:
    """The second restore must not consume what the first one replayed."""

    manager = RecordingStreamManager()
    await manager.subscribe("a@stream")
    await _confirm_all(manager)

    for _ in range(2):
        await manager._restore_subscriptions()
        await _confirm_all(manager)

    assert await manager.subscription_manager.get_registered_streams() == ["a@stream"]


async def test_an_unsubscribed_stream_is_not_replayed_on_reconnect() -> None:
    manager = RecordingStreamManager()
    await manager.subscribe("a@stream")
    await _confirm_all(manager)
    await manager.unsubscribe("a@stream")
    await _confirm_all(manager)

    assert await manager.subscription_manager.get_registered_streams() == []


async def test_a_pending_subscription_can_be_cancelled_before_its_ack() -> None:
    manager = RecordingStreamManager()
    subscribe_id = await manager.subscribe("a@stream")
    unsubscribe_id = await manager.unsubscribe("a@stream")

    assert unsubscribe_id != -1
    await manager.subscription_manager.confirm_subscription(subscribe_id)
    await manager.subscription_manager.confirm_subscription(unsubscribe_id)

    assert await manager.subscription_manager.get_registered_streams() == []


async def test_a_refused_subscription_is_not_treated_as_registered() -> None:
    """Replaying a refusal every reconnect would never converge."""

    manager = RecordingStreamManager()
    request_id = await manager.subscribe("bad@stream")
    await manager.subscription_manager.confirm_subscription(
        request_id, success=False, error_message="unknown stream"
    )

    assert await manager.subscription_manager.get_registered_streams() == []
    status = await manager.subscription_manager.get_subscription_status()
    assert "bad@stream" in status["failed"]


async def test_a_refused_subscription_is_retried_a_bounded_number_of_times() -> None:
    """Unbounded retries of a permanently invalid stream never stop."""

    manager = RecordingStreamManager()
    for _ in range(5):
        request_id = await manager.subscribe("bad@stream")
        await manager.subscription_manager.confirm_subscription(
            request_id, success=False, error_message="nope"
        )
        await manager._retry_failed_subscriptions()

    assert manager._subscription_retry_counts["bad@stream"] == 3


async def test_the_health_check_re_asks_for_a_stream_that_went_missing() -> None:
    """A stream can be registered, not active, and not pending — silently."""

    manager = RecordingStreamManager()
    await manager.subscribe("a@stream")
    await _confirm_all(manager)
    manager.subscription_manager.active_subscriptions.clear()
    manager.subscribed.clear()

    await manager._subscription_health_check()

    assert manager.subscribed == ["a@stream"]


async def test_the_health_check_leaves_a_stream_that_is_still_pending() -> None:
    """An unanswered request is in flight, not missing."""

    manager = RecordingStreamManager()
    await manager.subscribe("a@stream")
    await _confirm_all(manager)
    manager.subscription_manager.active_subscriptions.clear()
    await manager.subscription_manager.subscribe("a@stream")
    manager.subscribed.clear()

    await manager._subscription_health_check()

    assert manager.subscribed == []


async def test_subscribing_to_an_already_active_stream_is_refused() -> None:
    manager = RecordingStreamManager()
    await manager.subscribe("a@stream")
    await _confirm_all(manager)

    assert await manager.subscription_manager.subscribe("a@stream") == -1


async def test_registering_the_same_handler_twice_delivers_once() -> None:
    """A duplicate registration would double every fill it reports."""

    manager = RecordingStreamManager()
    seen: list[StreamData] = []

    manager.add_stream_data_handler("a@stream", seen.append)
    manager.add_stream_data_handler("a@stream", seen.append)
    await manager.subscription_manager.handle_stream_message(
        StreamData(stream="a@stream", timestamp=0, data={})
    )

    assert len(seen) == 1


async def test_one_failing_handler_does_not_silence_the_others() -> None:
    manager = RecordingStreamManager()
    seen: list[StreamData] = []

    def boom(_data: StreamData) -> None:
        raise RuntimeError("handler is broken")

    manager.add_stream_data_handler("a@stream", boom)
    manager.add_stream_data_handler("a@stream", seen.append)
    await manager.subscription_manager.handle_stream_message(
        StreamData(stream="a@stream", timestamp=0, data={})
    )

    assert len(seen) == 1


async def test_an_unanswered_request_eventually_fails_rather_than_pending_forever() -> None:
    manager = RecordingStreamManager()
    await manager.subscribe("a@stream")

    await manager.subscription_manager.cleanup_expired_requests(timeout_seconds=-1)

    status = await manager.subscription_manager.get_subscription_status()
    assert status["pending"] == []
    assert "a@stream" in status["failed"]


# ---------------------------------------------------------------------------
# The connection itself
# ---------------------------------------------------------------------------


class FakeWebSocket:
    """A socket that yields queued frames and then stalls."""

    def __init__(self, frames: list[str] | None = None) -> None:
        self._frames = list(frames or [])
        self.sent: list[str] = []
        self.closed = False

    async def recv(self) -> str:
        if self._frames:
            return self._frames.pop(0)
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    async def send(self, message: str) -> None:
        self.sent.append(message)

    async def pong(self, data: bytes) -> None:
        return None

    async def close(self) -> None:
        self.closed = True


async def test_a_stream_that_stops_pushing_is_treated_as_disconnected() -> None:
    """TCP staying up is not the same as data arriving."""

    manager = ConnectionManager(recv_timeout=0.01)
    manager.websocket = FakeWebSocket()
    manager.state = ConnectionState.CONNECTED

    assert await manager.receive_message() is None
    assert await manager.get_state() is ConnectionState.DISCONNECTED


async def test_a_live_connection_returns_the_frame_it_was_sent() -> None:
    manager = ConnectionManager(recv_timeout=5.0)
    manager.websocket = FakeWebSocket(['{"ok":true}'])
    manager.state = ConnectionState.CONNECTED

    assert await manager.receive_message() == '{"ok":true}'
    assert await manager.get_state() is ConnectionState.CONNECTED


async def test_a_failure_from_a_replaced_socket_does_not_fault_the_new_one() -> None:
    """Otherwise a reconnect races its predecessor's errors and undoes itself."""

    manager = ConnectionManager(recv_timeout=5.0)
    manager.state = ConnectionState.CONNECTED
    stale_epoch = manager._connection_epoch
    manager._connection_epoch += 1

    await manager._fail_unless_stale(stale_epoch, "recv", "an old error")

    assert await manager.get_state() is ConnectionState.CONNECTED


async def test_an_endpoint_that_is_not_a_websocket_url_is_refused() -> None:
    manager = ConnectionManager()

    with pytest.raises(ValueError, match="invalid websocket endpoint"):
        await manager.connect("https://fapi.binance.com")


@pytest.fixture
async def truncated_handshake_endpoint():
    """Reproduce KIS closing an HTTP status line after exactly 113 bytes."""

    async def respond(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"x" * 113)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    async with server:
        yield f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/tryitout"


@pytest.mark.parametrize("retrying", [True, False])
async def test_truncated_handshake_alerts_only_when_not_retrying(
    truncated_handshake_endpoint, retrying, caplog
) -> None:
    import websockets

    manager = ConnectionManager()
    with caplog.at_level(logging.WARNING, logger="ohlryn.live.exchange.stream"):
        if retrying:
            assert not await manager.reconnect(truncated_handshake_endpoint)
        else:
            with pytest.raises(websockets.exceptions.InvalidMessage):
                await manager.connect(truncated_handshake_endpoint)

    assert await manager.get_state() is ConnectionState.DISCONNECTED
    assert manager.connection_epoch == 0
    assert "stream ends after 113 bytes, before end of line" in caplog.text
    alerts = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert bool(alerts) is not retrying


async def test_exhausted_handshake_retries_still_alert(
    truncated_handshake_endpoint, monkeypatch, caplog
) -> None:
    manager = RecordingStreamManager()
    manager.running = True
    original_sleep = asyncio.sleep

    async def no_wait(delay):
        await original_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    with caplog.at_level(logging.WARNING, logger="ohlryn.live.exchange.stream"):
        await asyncio.wait_for(manager._message_loop(truncated_handshake_endpoint), timeout=5)

    assert not manager.running
    assert await manager.connection_manager.get_state() is ConnectionState.DISCONNECTED
    alerts = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(alerts) == 1
    assert "giving up after 10 consecutive failures" in alerts[0].getMessage()


@pytest.mark.parametrize(
    ("failure", "level"),
    [
        (OSError("connection reset"), logging.WARNING),
        (TimeoutError("opening handshake timed out"), logging.WARNING),
        (ValueError("invalid endpoint"), logging.ERROR),
        (RuntimeError("unexpected connector failure"), logging.ERROR),
    ],
)
async def test_reconnect_only_downgrades_transient_connection_errors(
    failure, level, monkeypatch, caplog
) -> None:
    import websockets

    async def fail(endpoint):
        raise failure

    monkeypatch.setattr(websockets, "connect", fail)
    with caplog.at_level(logging.WARNING, logger="ohlryn.live.exchange.stream"):
        assert not await ConnectionManager().reconnect("wss://example.invalid/stream")

    failures = [
        r for r in caplog.records if r.getMessage().startswith("websocket connection failed")
    ]
    assert len(failures) == 1
    assert failures[0].levelno == level
    assert failures[0].exc_info is not None


# ---------------------------------------------------------------------------
# The read loop's failure policy
# ---------------------------------------------------------------------------


async def test_a_loop_that_keeps_failing_stops_and_says_it_is_disconnected() -> None:
    """A stopped loop reporting CONNECTED is a stream that silently died.

    The status endpoint is what an operator watches, so giving up has to close
    the connection rather than merely stop reading.
    """

    manager = RecordingStreamManager()
    manager.running = True
    attempts = 0

    async def always_fails() -> str:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("receive is broken")

    manager.connection_manager.receive_message = always_fails  # type: ignore[method-assign]
    manager._backoff_or_stop = _instant_backoff(manager)  # type: ignore[method-assign]

    await manager._message_loop("wss://example.invalid/stream")

    assert attempts == MAX_CONSECUTIVE_FAILURES
    assert manager.running is False
    assert await manager.connection_manager.get_state() is ConnectionState.DISCONNECTED


async def test_one_good_message_clears_the_failure_count() -> None:
    """Intermittent errors must not accumulate into a shutdown."""

    manager = RecordingStreamManager()
    manager.running = True
    # Fail almost to the cutoff, recover, then fail again just as far.
    script = (
        ["fail"] * (MAX_CONSECUTIVE_FAILURES - 1)
        + ["ok"]
        + ["fail"] * (MAX_CONSECUTIVE_FAILURES - 1)
    )
    calls = 0

    async def scripted() -> str:
        nonlocal calls
        if calls >= len(script):
            manager.running = False
            return "ok"
        step = script[calls]
        calls += 1
        if step == "fail":
            raise RuntimeError("transient")
        return "ok"

    manager.connection_manager.receive_message = scripted  # type: ignore[method-assign]
    manager._backoff_or_stop = _instant_backoff(manager)  # type: ignore[method-assign]

    await manager._message_loop("wss://example.invalid/stream")

    # It never reached the cutoff, so it stopped because the script ran out.
    assert calls == len(script)


def _instant_backoff(manager: BaseStreamManager):
    """The real cutoff policy, without the real waiting."""

    async def backoff_or_stop(failures: int) -> bool:
        if failures >= MAX_CONSECUTIVE_FAILURES:
            manager.running = False
            await manager.connection_manager.disconnect()
            return True
        return False

    return backoff_or_stop


async def test_stopping_waits_for_the_loops_it_cancelled() -> None:
    """A cancelled task still holds the connection lock until it unwinds."""

    manager = RecordingStreamManager()
    manager.running = True

    async def sleeps_forever() -> None:
        await asyncio.sleep(3600)

    manager.message_task = asyncio.create_task(sleeps_forever())
    manager.cleanup_task = asyncio.create_task(sleeps_forever())

    await asyncio.wait_for(manager.stop(), timeout=5)

    assert manager.message_task.done()
    assert manager.cleanup_task.done()
    assert manager.running is False


# ---------------------------------------------------------------------------
# Binance's own stream wiring
# ---------------------------------------------------------------------------


def test_a_market_stream_uses_the_market_path() -> None:
    """``/market`` is the documented route for regular market data."""

    manager = BinanceStreamManager(stream_type=StreamType.FUTURES)

    assert manager.MARKET_PATH == "/market/stream"
    assert manager.base_url == "wss://fstream.binance.com"


def test_a_private_stream_uses_the_private_path() -> None:
    manager = BinanceStreamManager(
        stream_type=StreamType.PRIVATE, api_key=Secret("k"), secret_key=Secret("s")
    )

    assert manager.PRIVATE_PATH_PREFIX == "/private/ws"


def test_a_market_stream_expects_to_hear_something_within_the_minute() -> None:
    """These push at least once a second, so silence is a stall."""

    manager = BinanceStreamManager(stream_type=StreamType.FUTURES)

    assert manager.connection_manager._recv_timeout == 60.0


def test_a_private_stream_is_allowed_to_be_quiet() -> None:
    """An idle account says nothing; a timeout there would reconnect for no reason."""

    manager = BinanceStreamManager(
        stream_type=StreamType.PRIVATE, api_key=Secret("k"), secret_key=Secret("s")
    )

    assert manager.connection_manager._recv_timeout is None


def test_the_listen_key_is_renewed_well_inside_the_venues_expiry() -> None:
    """The venue closes a user data stream after sixty minutes."""

    assert BinanceStreamManager.LISTEN_KEY_KEEPALIVE_SEC < 60 * 60


def test_a_private_stream_without_credentials_is_refused() -> None:
    """Connecting unauthenticated would subscribe to nothing and look fine."""

    with pytest.raises(ValueError, match="api_key and secret_key are required"):
        BinanceStreamManager(stream_type=StreamType.PRIVATE)


def test_a_stream_family_this_venue_does_not_serve_is_refused() -> None:
    with pytest.raises(ValueError, match="FUTURES or PRIVATE"):
        BinanceStreamManager(stream_type=StreamType.SPOT)


async def test_a_subscription_answer_confirms_the_request_it_names() -> None:
    manager = BinanceStreamManager(stream_type=StreamType.FUTURES)
    request_id = await manager.subscription_manager.subscribe("btcusdt@markPrice@1s")

    await manager._handle_exchange_message({"id": request_id, "result": None})

    assert await manager.subscription_manager.get_active_streams() == ["btcusdt@markPrice@1s"]


async def test_a_refusal_answer_marks_the_subscription_failed() -> None:
    manager = BinanceStreamManager(stream_type=StreamType.FUTURES)
    request_id = await manager.subscription_manager.subscribe("nonsense@stream")

    await manager._handle_exchange_message({"id": request_id, "error": {"msg": "Invalid request"}})

    status = await manager.subscription_manager.get_subscription_status()
    assert "nonsense@stream" in status["failed"]


async def test_a_combined_market_frame_reaches_its_stream_handler() -> None:
    manager = BinanceStreamManager(stream_type=StreamType.FUTURES)
    seen: list[StreamData] = []
    manager.add_stream_data_handler("btcusdt@markPrice@1s", seen.append)

    await manager._handle_exchange_message(
        {"stream": "btcusdt@markPrice@1s", "data": {"p": "20000"}}
    )

    assert seen[0].data == {"p": "20000"}


async def test_a_user_data_event_reaches_its_event_handler() -> None:
    manager = BinanceStreamManager(
        stream_type=StreamType.PRIVATE, api_key=Secret("k"), secret_key=Secret("s")
    )
    seen: list[StreamData] = []
    manager.add_user_stream_event_handler("ORDER_TRADE_UPDATE", seen.append)

    await manager._handle_exchange_message({"e": "ORDER_TRADE_UPDATE", "o": {"i": 1}})

    assert seen[0].stream == "ORDER_TRADE_UPDATE"


def test_a_mark_price_frame_is_read_into_its_funding_fields() -> None:
    manager = BinanceStreamManager(stream_type=StreamType.FUTURES)

    mark = manager.parse_mark_price_stream(
        StreamData(
            stream="btcusdt@markPrice@1s",
            timestamp=0,
            data={
                "s": "BTCUSDT",
                "p": "20000.5",
                "i": "20001.0",
                "r": "0.0001",
                "T": 1_700_000_000_000,
                "E": 1_699_999_999_000,
            },
        )
    )

    assert mark is not None
    assert mark.price == pytest.approx(20000.5)
    assert mark.funding_rate == pytest.approx(0.0001)


def test_a_frame_that_is_not_a_mark_price_is_not_read_as_one() -> None:
    manager = BinanceStreamManager(stream_type=StreamType.FUTURES)

    assert (
        manager.parse_mark_price_stream(
            StreamData(stream="x", timestamp=0, data={"nothing": "here"})
        )
        is None
    )


def test_an_event_that_is_not_an_order_update_is_not_read_as_one() -> None:
    manager = BinanceStreamManager(stream_type=StreamType.FUTURES)

    assert (
        manager.parse_order_streams(
            StreamData(stream="ACCOUNT_UPDATE", timestamp=0, data={"a": {}})
        )
        == []
    )


async def test_subscribing_sends_the_venues_own_request_shape() -> None:
    manager = BinanceStreamManager(stream_type=StreamType.FUTURES)
    socket = FakeWebSocket()
    manager.connection_manager.websocket = socket
    manager.connection_manager.state = ConnectionState.CONNECTED

    request_id = await manager.subscribe("btcusdt@markPrice@1s")

    assert '"method":"SUBSCRIBE"' in socket.sent[0].replace(" ", "")
    assert str(request_id) in socket.sent[0]


async def test_binance_subscriptions_do_not_burst_past_its_message_budget() -> None:
    manager = BinanceStreamManager(stream_type=StreamType.FUTURES)
    manager._control_rate_limiter = AsyncRateLimiter(max_calls=2, period=0.1)
    socket = FakeWebSocket()
    manager.connection_manager.websocket = socket
    manager.connection_manager.state = ConnectionState.CONNECTED

    started = asyncio.get_running_loop().time()
    for symbol in ("btc", "eth", "sol"):
        await manager.subscribe(f"{symbol}usdt@markPrice@1s")

    assert len(socket.sent) == 3
    assert asyncio.get_running_loop().time() - started >= 0.08


async def test_a_subscription_manager_starts_with_nothing_registered() -> None:
    subscriptions = SubscriptionManager()

    status = await subscriptions.get_subscription_status()

    assert status == {"active": [], "pending": [], "failed": {}}


class ClosableClient:
    """Stands in for the REST client a private stream keeps for its listen key."""

    def __init__(self, *, fails: bool = False) -> None:
        self.closed = False
        self._fails = fails

    async def _request_async(self, *args: object, **kwargs: object) -> dict:
        if self._fails:
            raise RuntimeError("listen key refused")
        return {"listenKey": "a-listen-key"}

    async def close(self) -> None:
        self.closed = True


async def test_stopping_a_private_stream_closes_the_client_it_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listen-key client lives as long as the stream, so stop must close it.

    Left open it leaks a connection per restart, and the leak is invisible
    until a long-running process runs out of them.
    """

    client = ClosableClient()
    monkeypatch.setattr(
        "ohlryn.live.exchange.binance._stream.BinanceFuturesClient", lambda **kwargs: client
    )
    manager = BinanceStreamManager(
        stream_type=StreamType.PRIVATE, api_key=Secret("k"), secret_key=Secret("s")
    )

    started: list[str] = []

    async def fake_start(endpoint: str) -> None:
        started.append(endpoint)

    monkeypatch.setattr(manager, "_start", fake_start)

    await manager.start()
    assert started == ["wss://fstream.binance.com/private/ws/a-listen-key"]

    await manager.stop()

    assert client.closed is True


async def test_a_private_stream_that_fails_to_start_does_not_leak_its_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused listen key leaves nothing behind to close the session later."""

    client = ClosableClient(fails=True)
    monkeypatch.setattr(
        "ohlryn.live.exchange.binance._stream.BinanceFuturesClient", lambda **kwargs: client
    )
    manager = BinanceStreamManager(
        stream_type=StreamType.PRIVATE, api_key=Secret("k"), secret_key=Secret("s")
    )

    with pytest.raises(RuntimeError, match="listen key refused"):
        await manager.start()

    assert client.closed is True


async def test_a_stale_failure_cannot_undo_a_reconnect_that_finished_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure from the old socket must not disconnect the new one.

    The window is real: ``connect`` holds the connection lock for the whole
    handshake and only publishes the new epoch at the end. A failure raised
    just before that reads an epoch that still looks current, then waits for
    the lock — and by the time it gets it, the reconnect has succeeded. Marking
    DISCONNECTED there sends a healthy connection back around the reconnect
    loop, toward the hard cutoff.
    """

    import websockets

    manager = ConnectionManager()
    handshake = asyncio.Event()

    async def slow_connect(*args: object, **kwargs: object) -> FakeWebSocket:
        await handshake.wait()
        return FakeWebSocket()

    monkeypatch.setattr(websockets, "connect", slow_connect)

    epoch_of_the_old_socket = manager._connection_epoch
    connecting = asyncio.create_task(manager.connect("wss://example.invalid/a/b"))
    await asyncio.sleep(0)  # let connect take the lock and reach the handshake

    failing = asyncio.create_task(
        manager._fail_unless_stale(epoch_of_the_old_socket, "send", "old socket died")
    )
    await asyncio.sleep(0)  # let the failure queue behind the lock

    handshake.set()
    await asyncio.wait_for(connecting, timeout=5)
    await asyncio.wait_for(failing, timeout=5)

    assert await manager.get_state() is ConnectionState.CONNECTED


@pytest.mark.parametrize("confirmed", [False, True])
async def test_reconnection_does_not_restore_a_subscription_the_caller_cancelled(confirmed) -> None:
    manager = RecordingStreamManager()
    await manager.subscribe("a@stream")
    if confirmed:
        await _confirm_all(manager)
    await manager.unsubscribe("a@stream")
    manager.subscribed.clear()

    await manager._restore_subscriptions()

    assert manager.subscribed == []
    assert await manager.subscription_manager.get_registered_streams() == []
