"""Keeping a venue's websocket connected, subscribed, and honest about it.

Three responsibilities are kept apart because they fail apart. A socket can be
open while no data arrives; subscriptions can be confirmed while the socket
underneath them is being replaced; a handler can throw without the connection
being at fault. So :class:`ConnectionManager` owns the socket,
:class:`SubscriptionManager` owns what we asked for, and
:class:`BaseStreamManager` owns the loop that keeps them agreeing.

The parts that look like paranoia and are not:

- **Connection epochs.** A send or receive that fails after the socket was
  already replaced is stale, not a new failure. Without the epoch check a
  reconnect races its own predecessor's errors and marks the fresh connection
  disconnected.
- **Two failure counters.** Reconnect failures and handler failures are
  counted separately. Summed, four reconnect failures plus six handler
  failures trip a cutoff that neither cause reached on its own.
- **The cutoff disconnects.** On giving up, the connection is actually closed.
  Leaving the state alone would report ``CONNECTED`` for a loop that has
  stopped reading, so a private stream that silently stopped delivering fills
  would look healthy.
- **``registered_streams`` outlives a reconnect.** Active and pending
  subscriptions belong to a socket and are cleared with it; what the caller
  asked for does not, and is what the restore replays.
"""

from __future__ import annotations

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from ohlryn.live.credentials import Secret
from ohlryn.live.errors import LiveDependencyError
from ohlryn.live.models import (
    ConnectionState,
    ExchangeOrder,
    MarkPrice,
    StreamData,
    StreamType,
    SubscriptionRequest,
)

logger = logging.getLogger(__name__)

# One policy for both failure kinds: how many consecutive failures before the
# loop stops, and how the wait between attempts grows.
MAX_CONSECUTIVE_FAILURES = 10
RECONNECT_BASE_DELAY = 2
RECONNECT_MAX_DELAY = 60
# A private feed may be silent for hours; a sustained session is evidence too.
_RECONNECT_STABLE_AFTER = 60.0


def require_websockets() -> Any:
    """Return the ``websockets`` module, or say what to install."""

    try:
        import websockets
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise LiveDependencyError(
            "live streaming needs the optional live dependency. "
            "Install it with: pip install 'ohlryn[live]'"
        ) from exc
    return websockets


def require_orjson() -> Any:
    """Return the ``orjson`` module, or say what to install."""

    try:
        import orjson
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise LiveDependencyError(
            "live streaming needs the optional live dependency. "
            "Install it with: pip install 'ohlryn[live]'"
        ) from exc
    return orjson


def _loads(payload: str | bytes) -> Any:
    """Parse a frame or response body."""

    return require_orjson().loads(payload)


def _dumps(payload: Any) -> str:
    """Serialize a control message as the text a socket sends."""

    return require_orjson().dumps(payload).decode("utf-8")


def _loggable(endpoint: str) -> str:
    """The part of a stream URL that is safe to write down: scheme and host.

    The path is dropped whole rather than trimmed to a few segments. A venue
    puts its credential somewhere in that path — Binance's listen key sits at
    ``/private/ws/<key>``, and at ``/ws/<key>`` in the shallower documented
    form — so any rule of the shape "keep the first N segments" leaks a key
    that happens to sit at depth N, and it does so silently, on a live account,
    while every test written against the deeper form still passes. There is no
    N that is safe against a route this package does not control.

    What a log actually needs — which venue, which stream family — is written
    by the caller that knows it, in :meth:`BaseStreamManager._start`.
    """

    scheme, separator, rest = endpoint.partition("://")
    if not separator:
        return "<malformed endpoint>"
    authority = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    # ``user:password@host`` puts a secret before the host. No venue in scope
    # uses it, which is exactly why it would go unnoticed.
    host = authority.rsplit("@", 1)[-1]
    return f"{scheme}://{host}" if host else "<malformed endpoint>"


class ConnectionManager:
    """Owns one websocket and the state it is in.

    ``recv_timeout`` guards the failure where TCP stays up but the venue stops
    pushing. ``None`` means no timeout, which is right for a stream whose
    normal idle is long — a private stream may legitimately say nothing for
    hours.
    """

    def __init__(self, recv_timeout: float | None = None) -> None:
        self.websocket: Any = None
        self.state = ConnectionState.DISCONNECTED
        self._connection_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        self._connection_epoch: int = 0
        self._recv_timeout = recv_timeout

    async def connect(self, endpoint: str = "") -> None:
        """Open ``endpoint``, replacing any socket already held."""

        websockets = require_websockets()
        async with self._connection_lock:
            reconnecting = self.state == ConnectionState.RECONNECTING
            try:
                self.state = ConnectionState.CONNECTING
                if not endpoint.startswith(("wss://", "ws://")):
                    raise ValueError(f"invalid websocket endpoint: {_loggable(endpoint)}")

                if self.websocket:
                    try:
                        await asyncio.wait_for(self.websocket.close(), timeout=2.0)
                    except Exception:
                        pass
                    self.websocket = None

                logger.info("connecting to %s", _loggable(endpoint))
                self.websocket = await websockets.connect(endpoint)
                self._connection_epoch += 1
                self.state = ConnectionState.CONNECTED
                logger.info("websocket connected")
            except Exception as exc:
                from websockets.exceptions import InvalidMessage

                # A dropped handshake is recoverable inside the reconnect
                # budget. ERROR here pages the operator before the next attempt
                # can succeed; the loop already alerts when that budget runs out.
                # Keep initial failures and unexpected errors at ERROR.
                transient = isinstance(exc, OSError) or (
                    isinstance(exc, InvalidMessage) and isinstance(exc.__cause__, EOFError)
                )
                if reconnecting and transient:
                    logger.warning("websocket connection failed while reconnecting", exc_info=True)
                else:
                    logger.exception("websocket connection failed")
                self.state = ConnectionState.DISCONNECTED
                raise

    @property
    def connection_epoch(self) -> int:
        """How many sockets this manager has opened.

        Published because a consumer downstream of a stream cannot otherwise
        tell "still connected" from "connected again". The state alone says
        ``CONNECTED`` either way, and a reconnect that completes between two of
        a caller's checks is invisible to it -- which is exactly the reconnect
        worth knowing about, because the gap it left is the data nobody pushed.
        """

        return self._connection_epoch

    async def disconnect(self, *, expected_epoch: int | None = None) -> None:
        """Close the socket, optionally only if it is still the observed one."""

        async with self._connection_lock:
            if expected_epoch is not None and self._connection_epoch != expected_epoch:
                return
            if self.websocket:
                try:
                    await asyncio.wait_for(self.websocket.close(), timeout=2.0)
                except TimeoutError:
                    logger.warning("websocket close timed out, forcing disconnect")
                except Exception:
                    logger.exception("error closing websocket")
                finally:
                    self.websocket = None
            self.state = ConnectionState.DISCONNECTED
            logger.info("websocket disconnected")

    async def send_message(self, message: dict) -> None:
        """Send a JSON message, ignoring failures from a replaced socket."""

        async with self._send_lock:
            if self.websocket and self.state == ConnectionState.CONNECTED:
                epoch_at_send = self._connection_epoch
                try:
                    await self.websocket.send(_dumps(message))
                except Exception as exc:
                    await self._fail_unless_stale(epoch_at_send, "send", exc)

    async def send_pong(self, payload: str = "") -> None:
        """Answer a venue keepalive with a pong frame.

        A protocol-level reply rather than a message, for a venue whose
        keepalive is a ping it wants ponged instead of a heartbeat it wants
        echoed. It takes the same lock and the same staleness check as
        :meth:`send_message`, because a pong written to a socket that has
        already been replaced is the same failure.
        """

        async with self._send_lock:
            if self.websocket and self.state == ConnectionState.CONNECTED:
                epoch_at_send = self._connection_epoch
                try:
                    await self.websocket.pong(payload.encode())
                except Exception as exc:
                    await self._fail_unless_stale(epoch_at_send, "pong", exc)

    async def receive_message(self) -> str | None:
        """Return the next frame, or ``None`` once the connection is gone."""

        if self.websocket and self.state == ConnectionState.CONNECTED:
            websockets = require_websockets()
            epoch_at_recv = self._connection_epoch
            try:
                if self._recv_timeout is not None:
                    return await asyncio.wait_for(self.websocket.recv(), timeout=self._recv_timeout)
                return await self.websocket.recv()
            except TimeoutError:
                await self._fail_unless_stale(
                    epoch_at_recv,
                    "recv",
                    f"no message for {self._recv_timeout}s",
                )
            except websockets.exceptions.ConnectionClosed as exc:
                await self._fail_unless_stale(epoch_at_recv, "recv", exc)
            except Exception as exc:
                await self._fail_unless_stale(epoch_at_recv, "recv", exc)
        return None

    async def _fail_unless_stale(self, epoch: int, what: str, cause: object) -> None:
        """Mark disconnected, unless this failure belongs to a replaced socket.

        The epoch is compared *inside* the lock, not before taking it. Reading
        it first is a race with a real window: ``connect`` holds this lock for
        the whole handshake and publishes the new epoch only at the end, so a
        failure from the old socket can read an epoch that still looks current,
        block here until the successful connect releases the lock, and then
        write DISCONNECTED over the connection that just came up.
        """

        async with self._connection_lock:
            if self._connection_epoch != epoch:
                logger.debug("ignoring stale %s failure (epoch changed): %s", what, cause)
                return
            logger.warning("websocket %s failed: %s", what, cause)
            self.state = ConnectionState.DISCONNECTED

    async def reconnect(self, endpoint: str = "") -> bool:
        """Try to reopen ``endpoint``. ``True`` when the socket is back."""

        try:
            async with self._connection_lock:
                self.state = ConnectionState.RECONNECTING
            await self.connect(endpoint)
            return True
        except Exception as exc:
            logger.warning("reconnection failed: %s", exc)
            return False

    async def get_state(self) -> ConnectionState:
        """The current state, read under the connection lock."""

        async with self._connection_lock:
            return self.state


class SubscriptionManager:
    """Tracks what was asked for, what the server confirmed, and what failed."""

    def __init__(self) -> None:
        self.active_subscriptions: dict[str, SubscriptionRequest] = {}
        self.pending_subscriptions: dict[int, SubscriptionRequest] = {}
        self.failed_subscriptions: dict[str, SubscriptionRequest] = {}
        self.registered_streams: set[str] = set()
        self.user_stream_event_handlers: dict[str, list[Callable]] = {}
        self.stream_data_handlers: dict[str, list[Callable]] = {}
        self._lock = asyncio.Lock()
        self._id_counter = int(time.time())

    def _loggable_stream(self, stream: str) -> str:
        """A subscription name safe for logs; venues may hide private identities."""

        return stream

    def _generate_id(self) -> int:
        self._id_counter += 1
        return self._id_counter

    async def subscribe(self, stream: str) -> int:
        """Record a subscribe request. ``-1`` when already active."""

        async with self._lock:
            if stream in self.active_subscriptions:
                logger.warning("stream already active: %s", self._loggable_stream(stream))
                return -1

            # An earlier unconfirmed subscribe for the same stream would
            # otherwise stay pending forever and be reported as in flight.
            superseded = [
                req_id
                for req_id, req in self.pending_subscriptions.items()
                if req.stream == stream and req.method == "SUBSCRIBE"
            ]
            for req_id in superseded:
                del self.pending_subscriptions[req_id]

            request_id = self._generate_id()
            self.pending_subscriptions[request_id] = SubscriptionRequest(
                id=request_id,
                stream=stream,
                method="SUBSCRIBE",
                timestamp=int(time.time() * 1000),
            )
            logger.info(
                "subscribe requested: %s (id %d)", self._loggable_stream(stream), request_id
            )
            return request_id

    async def unsubscribe(self, stream: str) -> int:
        """Stop an active or pending subscribe; ``-1`` if neither exists."""

        async with self._lock:
            pending_subscribe = any(
                req.stream == stream and req.method == "SUBSCRIBE"
                for req in self.pending_subscriptions.values()
            )
            if stream not in self.active_subscriptions and not pending_subscribe:
                self.failed_subscriptions.pop(stream, None)
                self.registered_streams.discard(stream)
                logger.warning("stream not active: %s", self._loggable_stream(stream))
                return -1

            request_id = self._generate_id()
            self.pending_subscriptions[request_id] = SubscriptionRequest(
                id=request_id,
                stream=stream,
                method="UNSUBSCRIBE",
                timestamp=int(time.time() * 1000),
            )
            logger.info(
                "unsubscribe requested: %s (id %d)", self._loggable_stream(stream), request_id
            )
            return request_id

    async def confirm_subscription(
        self,
        request_id: int,
        success: bool = True,
        error_message: str | None = None,
    ) -> None:
        """Apply the server's answer to a pending request."""

        async with self._lock:
            request = self.pending_subscriptions.pop(request_id, None)
            if request is None:
                logger.warning("no pending request for id %s", request_id)
                return

            stream = request.stream
            if not success:
                self.failed_subscriptions[stream] = request
                logger.error(
                    "request failed: %s (id %d) %s",
                    self._loggable_stream(stream),
                    request_id,
                    error_message,
                )
                return

            if request.method == "SUBSCRIBE":
                self.active_subscriptions[stream] = request
                self.failed_subscriptions.pop(stream, None)
                self.registered_streams.add(stream)
                logger.info("subscription confirmed: %s", self._loggable_stream(stream))
            elif request.method == "UNSUBSCRIBE":
                self.active_subscriptions.pop(stream, None)
                self.registered_streams.discard(stream)
                logger.info("unsubscription confirmed: %s", self._loggable_stream(stream))

    def add_stream_data_handler(self, stream: str, callback: Callable) -> None:
        """Register ``callback`` for a market stream, at most once."""

        handlers = self.stream_data_handlers.setdefault(stream, [])
        if callback not in handlers:
            handlers.append(callback)

    def add_user_stream_event_handler(self, event_type: str, callback: Callable) -> None:
        """Register ``callback`` for a user-data event type."""

        self.user_stream_event_handlers.setdefault(event_type, []).append(callback)

    async def handle_stream_message(self, stream_data: StreamData) -> None:
        """Deliver a market message to its handlers."""

        async with self._lock:
            callbacks = self.stream_data_handlers.get(stream_data.stream)
        if not callbacks:
            logger.warning("data for %s with no subscription", stream_data.stream)
            return
        await self._dispatch(callbacks, stream_data)

    async def handle_user_data_stream_message(self, stream_data: StreamData) -> None:
        """Deliver a user-data event to its handlers."""

        async with self._lock:
            callbacks = self.user_stream_event_handlers.get(stream_data.stream)
        if not callbacks:
            logger.debug("event %s with no handler", stream_data.stream)
            return
        await self._dispatch(callbacks, stream_data)

    @staticmethod
    async def _dispatch(callbacks: list[Callable], stream_data: StreamData) -> None:
        """Run every handler, letting one failure not silence the rest."""

        for callback in callbacks:
            try:
                if asyncio.iscoroutinefunction(callback):
                    await callback(stream_data)
                else:
                    callback(stream_data)
            except Exception:
                logger.exception("handler error for %s", stream_data.stream)

    async def handle_response_message(
        self, request_id: int, success: bool, error_msg: str | None = None
    ) -> None:
        """Alias for :meth:`confirm_subscription` at the message boundary."""

        await self.confirm_subscription(request_id, success, error_msg)

    async def get_subscription_status(self) -> dict[str, Any]:
        """Active, pending and failed streams, for a health endpoint."""

        async with self._lock:
            return {
                "active": list(self.active_subscriptions.keys()),
                "pending": [req.stream for req in self.pending_subscriptions.values()],
                "failed": dict(self.failed_subscriptions),
            }

    async def get_active_streams(self) -> list[str]:
        """Streams the server has confirmed."""

        async with self._lock:
            return list(self.active_subscriptions.keys())

    async def get_registered_streams(self) -> list[str]:
        """Streams the caller asked for, which survive a reconnect."""

        async with self._lock:
            return list(self.registered_streams)

    async def cleanup_expired_requests(self, timeout_seconds: int = 30) -> None:
        """Fail requests the server never answered."""

        current_time = int(time.time() * 1000)
        async with self._lock:
            expired = [
                request_id
                for request_id, request in self.pending_subscriptions.items()
                if current_time - request.timestamp > timeout_seconds * 1000
            ]
        for request_id in expired:
            await self.confirm_subscription(
                request_id, success=False, error_message="request timeout"
            )

    async def clear_for_reconnection(self) -> None:
        """Drop socket-bound state, keeping what the caller asked for."""

        async with self._lock:
            for request in self.pending_subscriptions.values():
                if request.method == "UNSUBSCRIBE":
                    self.registered_streams.discard(request.stream)
                    self.failed_subscriptions.pop(request.stream, None)
            self.active_subscriptions.clear()
            self.pending_subscriptions.clear()
            logger.info("cleared active and pending subscriptions for reconnection")


class MarketStreamManager(Protocol):
    """What a run calls on the manager behind a :class:`MarketStreamBinding`.

    Every :class:`BaseStreamManager` is one. A venue whose prices do not come
    from a socket of its own -- a wrapper over another venue's stream, say --
    can hand over anything with these members. A run also reads
    ``get_subscription_status()`` where the manager has it, and reports the
    subscription state as unknown where it does not.
    """

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def subscribe(self, stream: str) -> int: ...

    async def unsubscribe(self, stream: str) -> int: ...

    def add_stream_data_handler(self, stream: str, callback: Callable) -> None: ...

    def parse_mark_price_stream(self, stream_data: StreamData) -> MarkPrice | None: ...


class OrderStreamManager(Protocol):
    """What a run calls on the manager behind an :class:`OrderStreamBinding`.

    Every :class:`BaseStreamManager` is one. A run also reads ``connected``
    and ``connection_epoch`` where the manager has them: without both it
    cannot tell a live stream from a quiet one, so it keeps polling at the
    pace it would with no stream at all.
    """

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def subscribe(self, stream: str) -> int: ...

    def add_user_stream_event_handler(self, event_type: str, callback: Callable) -> None: ...

    def parse_order_streams(self, stream_data: StreamData) -> list[ExchangeOrder]: ...


@dataclass(frozen=True, slots=True)
class OrderStreamBinding:
    """A venue's push feed for its own order updates, and how to read it.

    Three things a consumer cannot know for itself. The manager is the socket.
    ``order_events`` are what this venue calls an order update -- Binance pushes
    ``ORDER_TRADE_UPDATE`` on a listen-key stream and Bybit publishes a topic
    named ``order`` -- and ``subscriptions`` are the topics it will not send
    until they are asked for, which for a listen-key stream is none.

    Returned by the venue rather than looked up from a table here, so a
    connector Ohlryn has never seen can offer a stream on its own terms.
    """

    manager: OrderStreamManager
    #: Every user-data event this venue publishes order life under. More than
    #: one where a venue keeps conditional orders apart from ordinary ones, as
    #: Binance does -- reading only the ordinary event would hear every entry
    #: in the second it happened and every stop a poll later.
    order_events: tuple[str, ...]
    subscriptions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MarketStreamBinding:
    """A venue's public feed for prices, and which stream carries which one.

    The names are the venue's: Binance publishes ``btcusdt@markPrice@1s`` and
    Bybit publishes ``tickers.BTCUSDT``, from the same instrument. So the venue
    builds the mapping and a consumer only subscribes to what it is handed.
    """

    manager: MarketStreamManager
    #: The instrument as the caller spells it, to the stream that carries it.
    mark_price_streams: Mapping[str, str]


class BaseStreamManager(ABC):
    """The loop that keeps a connection and its subscriptions agreeing."""

    def __init__(
        self,
        stream_type: StreamType,
        api_key: Secret | None = None,
        secret_key: Secret | None = None,
        recv_timeout: float | None = None,
    ) -> None:
        if api_key is not None and not isinstance(api_key, Secret):
            raise TypeError("api_key must be a Secret value")
        if secret_key is not None and not isinstance(secret_key, Secret):
            raise TypeError("secret_key must be a Secret value")
        self.stream_type = stream_type
        self.connection_manager = ConnectionManager(recv_timeout=recv_timeout)
        self.subscription_manager = SubscriptionManager()
        self.running = False
        self.message_task: asyncio.Task | None = None
        self.cleanup_task: asyncio.Task | None = None
        self.api_key = api_key
        self.secret_key = secret_key
        self._subscription_retry_counts: dict[str, int] = {}
        self._last_health_check: float = 0
        self._connection_listeners: list[Callable[[int], None]] = []
        self._restoring_connection = False

    # ---- lifecycle -------------------------------------------------------

    @abstractmethod
    async def start(self) -> None:
        """Connect and begin reading."""

    async def _start(self, endpoint: str) -> None:
        logger.info("opening %s stream on %s", self.stream_type.value, _loggable(endpoint))
        await self.connection_manager.connect(endpoint)
        self.running = True
        self.message_task = asyncio.create_task(self._message_loop(endpoint))
        self.cleanup_task = asyncio.create_task(self._cleanup_loop())

    @staticmethod
    async def _cancel_and_await(task: asyncio.Task[None], timeout: float = 5.0) -> None:
        """Cancel a task and wait for it to actually finish.

        Waiting matters: a cancelled task still holds the connection lock until
        it unwinds, so disconnecting without waiting deadlocks against it.
        """

        task.cancel()
        try:
            await asyncio.wait_for(task, timeout=timeout)
        except (TimeoutError, asyncio.CancelledError):
            pass

    async def stop(self) -> None:
        """Stop reading and close the connection."""

        logger.info("closing stream manager")
        self.running = False
        coros = [
            self._cancel_and_await(task) for task in (self.message_task, self.cleanup_task) if task
        ]
        if coros:
            await asyncio.gather(*coros, return_exceptions=True)
        await self.connection_manager.disconnect()

    # ---- venue hooks -----------------------------------------------------

    @abstractmethod
    def _parse_message(self, message: str) -> dict | None:
        """Decode a frame, or ``None`` when it is not usable."""

    @abstractmethod
    async def _handle_exchange_message(self, data: dict) -> None:
        """Route a decoded frame to subscriptions or handlers."""

    @abstractmethod
    async def subscribe(self, stream: str) -> int:
        """Ask the venue for a stream."""

    @abstractmethod
    async def unsubscribe(self, stream: str) -> int:
        """Tell the venue to stop a stream."""

    @abstractmethod
    def parse_order_streams(self, stream_data: StreamData) -> list[ExchangeOrder]:
        """Read every order update in a push, or an empty list when it is not one."""

    @abstractmethod
    def parse_mark_price_stream(self, stream_data: StreamData) -> MarkPrice | None:
        """Read a mark price update, or ``None`` when the message is not one."""

    async def _on_reconnect(self) -> bool:
        """Venue work after the socket is back, before subscriptions restore."""

        return True

    # ---- handlers and status --------------------------------------------

    def add_stream_data_handler(self, stream: str, callback: Callable) -> None:
        """Register a market stream handler."""

        self.subscription_manager.add_stream_data_handler(stream, callback)

    def add_user_stream_event_handler(self, event_type: str, callback: Callable) -> None:
        """Register a user-data event handler."""

        self.subscription_manager.add_user_stream_event_handler(event_type, callback)

    @property
    def connection_epoch(self) -> int:
        """How many sockets this manager has opened; see the connection manager."""

        return self.connection_manager.connection_epoch

    def add_connection_listener(self, callback: Callable[[int], None]) -> None:
        """Be told, with the socket count, each time a dropped socket comes back.

        Synchronous and never awaited by the loop that calls it: a listener
        records that the gap exists, and whatever reconciles it runs on its
        own. The first connection is not announced -- the run audits before
        it starts -- only the ones that replace a socket that dropped.
        """

        if callback not in self._connection_listeners:
            self._connection_listeners.append(callback)

    def _announce_reconnection(self) -> None:
        epoch = self.connection_manager.connection_epoch
        for listener in tuple(self._connection_listeners):
            try:
                listener(epoch)
            except Exception:
                logger.exception("a connection listener failed")

    @property
    def connected(self) -> bool:
        """Whether a socket is up now and this manager still means to keep one.

        Read without awaiting, because a trading loop asks it every tick to
        choose how often to poll. ``running`` goes false when the manager gives
        up after its reconnect budget, which is a stream that will not come
        back by itself however long the socket state says what it last was.
        """

        subscriptions = self.subscription_manager
        return (
            self.running
            and not self._restoring_connection
            and self.connection_manager.state == ConnectionState.CONNECTED
            and subscriptions.registered_streams <= subscriptions.active_subscriptions.keys()
            and not any(
                request.method == "SUBSCRIBE"
                for request in subscriptions.pending_subscriptions.values()
            )
            and not subscriptions.failed_subscriptions
        )

    async def get_subscription_status(self) -> dict[str, Any]:
        """What is subscribed and what the connection state is."""

        status = await self.subscription_manager.get_subscription_status()
        status["registered"] = await self.subscription_manager.get_registered_streams()
        status["connection_state"] = await self.connection_manager.get_state()
        status["connection_epoch"] = self.connection_manager.connection_epoch
        return status

    # ---- loops -----------------------------------------------------------

    async def _cleanup_loop(self) -> None:
        while self.running:
            try:
                await asyncio.sleep(30)
                await self.subscription_manager.cleanup_expired_requests()
                await self._retry_failed_subscriptions()
                now = time.monotonic()
                if now - self._last_health_check >= 300:
                    self._last_health_check = now
                    await self._subscription_health_check()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("cleanup loop error: %s", exc)

    async def _backoff_or_stop(self, failures: int) -> bool:
        """Wait out one failure, or give up. ``True`` means stop the loop."""

        if failures >= MAX_CONSECUTIVE_FAILURES:
            logger.error("giving up after %d consecutive failures", MAX_CONSECUTIVE_FAILURES)
            self.running = False
            await self.connection_manager.disconnect()
            return True
        await asyncio.sleep(min(RECONNECT_BASE_DELAY * (2 ** (failures - 1)), RECONNECT_MAX_DELAY))
        return False

    async def _message_loop(self, endpoint: str) -> None:
        reconnect_failures = 0
        handler_failures = 0
        healthy_since = time.monotonic() if self.connected else None
        awaiting_reconnection = False

        while self.running:
            try:
                message = await self._receive_message()
                if message:
                    data = self._parse_message(message)
                    if data:
                        await self._handle_exchange_message(data)
                        handler_failures = 0
                        if self.connected:
                            reconnect_failures = 0
                            if healthy_since is None:
                                healthy_since = time.monotonic()
                            if awaiting_reconnection:
                                self._announce_reconnection()
                                awaiting_reconnection = False
                elif await self.connection_manager.get_state() == ConnectionState.DISCONNECTED:
                    # Quiet private streams need no data to remain healthy, but
                    # a handshake followed by an immediate close proves nothing.
                    if (
                        healthy_since is not None
                        and time.monotonic() - healthy_since >= _RECONNECT_STABLE_AFTER
                    ):
                        reconnect_failures = 0
                    healthy_since = None
                    self._restoring_connection = True
                    reconnected = False
                    while self.running and not reconnected:
                        # Recover a single dropped socket immediately. Failed
                        # recovery and repeated short sessions share backoff.
                        if reconnect_failures and await self._backoff_or_stop(reconnect_failures):
                            break
                        reconnect_failures += 1
                        logger.warning(
                            "connection lost, reconnecting (failure #%d)", reconnect_failures
                        )
                        reconnected = await self._reconnect(endpoint)
                        if reconnected:
                            logger.info("reconnected, restoring subscriptions")
                            if await self._on_reconnect():
                                await self._restore_subscriptions()
                                self._restoring_connection = False
                                awaiting_reconnection = True
                                if self.connected:
                                    healthy_since = time.monotonic()
                                    self._announce_reconnection()
                                    awaiting_reconnection = False
                            else:
                                logger.warning("post-reconnect setup failed, retrying")
                                reconnected = False

            except asyncio.CancelledError:
                break
            except Exception as exc:
                # Same policy as the reconnect branch. A flat retry with no
                # cutoff here would spin at 1Hz forever whenever receiving
                # keeps failing, while the reconnect path stops.
                handler_failures += 1
                logger.error("message loop error (failure #%d): %s", handler_failures, exc)
                if await self._backoff_or_stop(handler_failures):
                    break

    async def _receive_message(self) -> str | None:
        """Read a frame; venues may bound their subscription handshake here."""

        return await self.connection_manager.receive_message()

    async def _reconnect(self, endpoint: str) -> bool:
        """Reconnect, allowing a venue to renew credentials before opening a socket."""

        return await self.connection_manager.reconnect(endpoint)

    async def _restore_subscriptions(self) -> None:
        """Re-ask for everything the caller registered."""

        streams_to_restore = set(await self.subscription_manager.get_registered_streams())
        # The first socket may die before acknowledging the first subscribe.
        streams_to_restore.update(
            request.stream
            for request in self.subscription_manager.pending_subscriptions.values()
            if request.method == "SUBSCRIBE"
        )
        # The caller may cancel even that first, still-unacknowledged request.
        streams_to_restore.difference_update(
            request.stream
            for request in self.subscription_manager.pending_subscriptions.values()
            if request.method == "UNSUBSCRIBE"
        )
        await self.subscription_manager.clear_for_reconnection()
        self._subscription_retry_counts.clear()

        restored = 0
        for stream in streams_to_restore:
            try:
                if await self.subscribe(stream) != -1:
                    restored += 1
            except Exception:
                logger.exception(
                    "error restoring subscription %s",
                    self.subscription_manager._loggable_stream(stream),
                )
        logger.info("restored %d/%d subscriptions", restored, len(streams_to_restore))

    async def _retry_failed_subscriptions(self, max_retries: int = 3) -> None:
        """Retry subscriptions the server refused, a bounded number of times."""

        failed = (await self.subscription_manager.get_subscription_status())["failed"]
        for stream in list(failed):
            retry_count = self._subscription_retry_counts.get(stream, 0)
            if retry_count >= max_retries:
                continue

            self._subscription_retry_counts[stream] = retry_count + 1
            logger.info(
                "retrying failed subscription %s (attempt %d/%d)",
                self.subscription_manager._loggable_stream(stream),
                retry_count + 1,
                max_retries,
            )
            async with self.subscription_manager._lock:
                self.subscription_manager.failed_subscriptions.pop(stream, None)
            try:
                await self.subscribe(stream)
            except Exception:
                logger.exception(
                    "error retrying subscription %s",
                    self.subscription_manager._loggable_stream(stream),
                )

    async def _subscription_health_check(self) -> None:
        """Re-subscribe anything registered that is neither active nor pending."""

        registered = set(await self.subscription_manager.get_registered_streams())
        active = set(await self.subscription_manager.get_active_streams())
        status = await self.subscription_manager.get_subscription_status()
        pending = set(status["pending"])
        failed = set(status["failed"])

        missing = registered - active - pending
        if missing:
            logger.warning("health check: %d registered streams not active", len(missing))
            for stream in missing:
                try:
                    await self.subscribe(stream)
                    logger.info(
                        "health check: re-subscribed to %s",
                        self.subscription_manager._loggable_stream(stream),
                    )
                except Exception:
                    logger.exception(
                        "health check: failed to re-subscribe %s",
                        self.subscription_manager._loggable_stream(stream),
                    )
        elif failed:
            logger.warning("health check: %d failed streams", len(failed))
        else:
            logger.debug("health check ok (%d active)", len(active))


__all__ = [
    "MAX_CONSECUTIVE_FAILURES",
    "RECONNECT_BASE_DELAY",
    "RECONNECT_MAX_DELAY",
    "BaseStreamManager",
    "ConnectionManager",
    "MarketStreamBinding",
    "OrderStreamBinding",
    "SubscriptionManager",
    "require_orjson",
    "require_websockets",
]
