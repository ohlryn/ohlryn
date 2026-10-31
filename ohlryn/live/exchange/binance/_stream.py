"""Binance USDⓈ-M futures market and user-data streams.

The base endpoint routes by path: ``/market`` for regular market data and
``/private`` for user data (``/public`` carries the high-frequency feeds these
managers do not subscribe to). Checked against the documentation on
2026-08-18, which also states that a single connection is closed after 24
hours — so a reconnect is ordinary operation here, not an incident.

**Commission is absent, not zero, when there was none.** The order stream omits
``n`` and ``N`` entirely on an event with no fee, so they are read defensively;
see :func:`_parse_order_stream_payload`.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from ohlryn.live.credentials import Secret
from ohlryn.live.errors import ExchangeRateLimited
from ohlryn.live.exchange.binance._rest import (
    BinanceFuturesClient,
    _algo_order_status,
    _float_field,
    _optional_bool,
    _parse_time_in_force,
)
from ohlryn.live.exchange.rate_limit import AsyncRateLimiter
from ohlryn.live.exchange.stream import MAX_CONSECUTIVE_FAILURES, BaseStreamManager, _loads
from ohlryn.live.models import (
    ExchangeOrder,
    ExchangePositionSide,
    MarkPrice,
    OrderFill,
    OrderSide,
    OrderStatus,
    StreamData,
    StreamType,
)
from ohlryn.models.trade import OrderType

logger = logging.getLogger(__name__)


def _order_type(value: str) -> tuple[OrderType, str]:
    """An order type, and who placed it when the type says so.

    A liquidation order is typed ``LIQUIDATION`` -- the venue's order, not
    the account holder's. It closes at market, so it is read as one and
    marked, rather than refused and its fill lost from the stream.
    """

    if value == "LIQUIDATION":
        return OrderType.MARKET, "LIQUIDATION"
    return OrderType(value), ""


def _parse_order_stream_payload(order_data: Mapping[str, Any]) -> ExchangeOrder:
    """Read one ``ORDER_TRADE_UPDATE`` ``o`` object into an order.

    Binance omits ``n`` (commission) and ``N`` (commission asset) entirely on
    an event that carried no fee — a new or cancelled order, for instance — and
    omits ``ps`` outside hedge mode. Reading them directly raises on exactly
    those events, and because the read happens inside a handler the exception
    is caught and logged rather than surfaced: the order update is dropped
    silently. So every optional field is read with a documented default.
    """

    last_fill_qty = _float_field(order_data, "l")
    last_fill_price = _float_field(order_data, "L")
    last_fill_commission = _float_field(order_data, "n")
    order_type, created_by = _order_type(order_data["o"])
    return ExchangeOrder(
        order_id=str(order_data["i"]),
        client_order_id=str(order_data["c"]),
        symbol=order_data["s"],
        status=OrderStatus(order_data["X"]),
        type=order_type,
        created_by=created_by,
        side=OrderSide(order_data["S"]),
        position_side=ExchangePositionSide(order_data.get("ps") or "BOTH"),
        position_side_known=order_data.get("ps") in {"BOTH", "LONG", "SHORT"},
        reduce_only=_optional_bool(order_data.get("R")),
        close_position=order_data.get("cp") in (True, "true"),
        close_position_known=_optional_bool(order_data.get("cp")) is not None,
        price=_float_field(order_data, "p"),
        avg_price=_float_field(order_data, "ap"),
        orig_qty=_float_field(order_data, "q"),
        exec_qty=_float_field(order_data, "z"),
        # The stream publishes no cumulative quote value; callers derive it.
        exec_quote=0.0,
        time_in_force=_parse_time_in_force(order_data.get("f")),
        updated_at=datetime.fromtimestamp(int(order_data["T"]) / 1000, tz=UTC),
        commission=last_fill_commission,
        commission_asset=order_data.get("N") or "",
        last_fill_qty=last_fill_qty,
        last_fill_price=last_fill_price,
        last_fill_commission=last_fill_commission,
        fills=(
            (OrderFill(qty=last_fill_qty, price=last_fill_price, commission=last_fill_commission),)
            if last_fill_qty > 0
            else ()
        ),
    )


def _parse_algo_stream_payload(
    algo_data: Mapping[str, Any], envelope: Mapping[str, Any] | None = None
) -> ExchangeOrder | None:
    """Read one ``ALGO_UPDATE`` ``o`` object into an order, or ``None``.

    A conditional order on Binance lives on its own endpoint, under its own
    identifier, and publishes its own event -- so a stop this run placed is
    invisible on ``ORDER_TRADE_UPDATE`` and would only be seen by polling. That
    is the one order whose lateness costs the most, which is why this is read
    rather than left to the poll.

    The payload is not the ordinary one. It names the algo id (``aid``) where
    an order names ``i``, carries the trigger as ``tp`` and the filled quantity
    as ``aq``, and publishes the client algo identity as ``caid``. That client
    identity is what lets a pre-ACK event match the durable submitting record.

    ``None`` for a status this does not recognise, rather than a guess: an
    invented status would be applied to a real order, and polling still answers
    for it.
    """

    filled = _float_field(algo_data, "aq")
    original = _float_field(algo_data, "q")
    status = _algo_order_status(algo_data.get("X"), filled, original)
    if status is None:
        logger.debug("algo update with an unrecognised status: %r", algo_data.get("X"))
        return None
    average = _float_field(algo_data, "ap")
    envelope = envelope or {}
    updated = envelope.get("T") or envelope.get("E") or algo_data.get("T") or algo_data.get("E")
    return ExchangeOrder(
        order_id=str(algo_data.get("aid", "")),
        client_order_id=str(algo_data.get("caid", "")),
        symbol=str(algo_data.get("s", "")),
        status=status,
        type=OrderType(str(algo_data.get("o", "STOP_MARKET"))),
        side=OrderSide(str(algo_data.get("S", "SELL"))),
        position_side=ExchangePositionSide(algo_data.get("ps") or "BOTH"),
        position_side_known=algo_data.get("ps") in {"BOTH", "LONG", "SHORT"},
        price=_float_field(algo_data, "tp"),
        avg_price=average,
        orig_qty=original,
        exec_qty=filled,
        exec_quote=average * filled,
        time_in_force=_parse_time_in_force(algo_data.get("f")),
        updated_at=(
            datetime.now(tz=UTC)
            if updated is None
            else datetime.fromtimestamp(int(updated) / 1000, tz=UTC)
        ),
        order_family="algo",
        actual_order_id=str(algo_data.get("ai") or algo_data.get("actualOrderId") or ""),
        event_at=datetime.fromtimestamp(int(envelope["E"]) / 1000, tz=UTC)
        if envelope.get("E")
        else None,
        close_position=algo_data.get("cp") in (True, "true"),
        close_position_known=_optional_bool(algo_data.get("cp")) is not None,
        reduce_only=_optional_bool(algo_data.get("R")),
        conditional_triggered=str(algo_data.get("X")) in {"TRIGGERING", "TRIGGERED", "FINISHED"},
    )


class BinanceStreamManager(BaseStreamManager):
    """Binance USDⓈ-M futures market and user-data streams.

    The base endpoint routes by path: ``/market`` for regular market data and
    ``/private`` for user data (``/public`` carries the high-frequency feeds
    this manager does not subscribe to). Checked against the documentation on
    2026-08-18.

    A market connection carries a receive timeout because these streams push
    continuously — silence means the venue stopped delivering, and only a
    timeout distinguishes that from a healthy socket. A private stream has no
    timeout: it is legitimately quiet whenever the account is idle, so a
    timeout there would reconnect a working connection.
    """

    BASE_URL = "wss://fstream.binance.com"
    MARKET_PATH = "/market/stream"
    PRIVATE_PATH_PREFIX = "/private/ws"

    #: Market streams push at least once a second; a minute of silence is a stall.
    MARKET_RECV_TIMEOUT_SEC = 60.0

    #: The venue closes a user data stream after 60 minutes; renew well inside that.
    LISTEN_KEY_KEEPALIVE_SEC = 30 * 60

    def __init__(
        self,
        stream_type: StreamType,
        api_key: Secret | None = None,
        secret_key: Secret | None = None,
    ) -> None:
        if stream_type not in (StreamType.FUTURES, StreamType.PRIVATE):
            raise ValueError("stream type must be FUTURES or PRIVATE")
        if stream_type == StreamType.PRIVATE and (api_key is None or secret_key is None):
            raise ValueError("api_key and secret_key are required for a private stream")

        super().__init__(
            stream_type=stream_type,
            api_key=api_key,
            secret_key=secret_key,
            recv_timeout=(
                self.MARKET_RECV_TIMEOUT_SEC if stream_type == StreamType.FUTURES else None
            ),
        )
        self.base_url = self.BASE_URL
        # Binance counts each JSON control frame against its 10/s socket limit.
        # Leave room for ping/pong frames while a large universe is registered
        # or restored after reconnecting.
        self._control_rate_limiter = AsyncRateLimiter(max_calls=8, period=1.0)
        self.keepalive_task: asyncio.Task[None] | None = None
        # A private stream needs a REST client for the whole time it is open,
        # to renew its listen key. The manager owns that client, so stopping
        # the manager closes it.
        self._listen_key_client: BinanceFuturesClient | None = None
        self._listen_key_throttled = False

    async def start(self) -> None:
        """Connect to the stream this manager was built for."""

        if self.stream_type == StreamType.FUTURES:
            await self._start(f"{self.base_url}{self.MARKET_PATH}")
            return

        assert self.api_key is not None
        assert self.secret_key is not None
        client = BinanceFuturesClient(api_key=self.api_key, secret_key=self.secret_key)
        self._listen_key_client = client
        try:
            await self._start(await self._private_endpoint())
        except BaseException:
            # Opening the client already opened a session; a start that fails
            # would otherwise leave it open with nothing left to close it.
            await client.close()
            self._listen_key_client = None
            raise
        self.keepalive_task = asyncio.create_task(self._keepalive(client))

    async def _private_endpoint(self) -> str:
        assert self._listen_key_client is not None
        response = await self._listen_key_client._request_async(
            "POST", "/fapi/v1/listenKey", retry_rate_limit=False
        )
        key = response["listenKey"]
        if not isinstance(key, str) or not key:
            raise ValueError("Binance returned no usable listen key")
        return f"{self.base_url}{self.PRIVATE_PATH_PREFIX}/{key}"

    async def _reconnect(self, endpoint: str) -> bool:
        if self.stream_type != StreamType.PRIVATE:
            return await super()._reconnect(endpoint)
        # POST renews a valid key or creates its replacement. Never reconnect
        # to the key captured when the manager first started: it may be expired.
        try:
            endpoint = await self._private_endpoint()
        except Exception as exc:
            self._listen_key_throttled = isinstance(exc, ExchangeRateLimited)
            logger.warning("could not renew private stream credentials (%s)", type(exc).__name__)
            return False
        self._listen_key_throttled = False
        return await self.connection_manager.reconnect(endpoint)

    async def _backoff_or_stop(self, failures: int) -> bool:
        if self._listen_key_throttled and failures < MAX_CONSECUTIVE_FAILURES:
            # The REST client also honors Retry-After / IP-ban expiry. Do not
            # spin on its local refusals while waiting for that window to end.
            await asyncio.sleep(60)
            return False
        return await super()._backoff_or_stop(failures)

    async def _keepalive(self, client: BinanceFuturesClient) -> None:
        """Renew the listen key before the venue expires it."""

        while self.running:
            await asyncio.sleep(self.LISTEN_KEY_KEEPALIVE_SEC)
            if not self.running:
                return
            epoch = self.connection_epoch
            try:
                await client._request_async("PUT", "/fapi/v1/listenKey", retry_rate_limit=False)
                logger.info("listen key keepalive ok")
            except Exception as exc:
                logger.warning("listen key keepalive failed (%s)", type(exc).__name__)
                # A failure makes validity unproven, even if TCP is still up.
                # The message loop alone owns reconnect/retry; a late PUT
                # failure must not disconnect a socket already replaced.
                if self.running:
                    await self.connection_manager.disconnect(expected_epoch=epoch)

    async def stop(self) -> None:
        """Stop reading, end the keepalive, and close what it was using."""

        await super().stop()
        if self.keepalive_task:
            await self._cancel_and_await(self.keepalive_task)
            self.keepalive_task = None
        if self._listen_key_client is not None:
            await self._listen_key_client.close()
            self._listen_key_client = None

    def _parse_message(self, message: str) -> dict | None:
        """Decode a frame, or ``None`` when it is not JSON.

        The frame itself is never logged. On a private stream it is the
        account's own user-data payload — balances, positions, fills — and the
        error path is exactly where it would end up in a support bundle.
        """

        try:
            return _loads(message)
        except Exception as exc:
            logger.error("failed to parse a %d-byte frame: %s", len(message), exc)
            return None

    async def _handle_exchange_message(self, data: dict) -> None:
        """Route a frame: a subscription answer, a market push, or an event."""

        if self.stream_type == StreamType.PRIVATE and data.get("e") == "listenKeyExpired":
            logger.warning("private stream listen key expired; renewing the session")
            await self.connection_manager.disconnect()
            return

        if "id" in data and ("result" in data or "error" in data):
            request_id = data.get("id")
            if not isinstance(request_id, int):
                logger.warning("subscription answer with non-integer id: %r", request_id)
                return
            if "error" in data:
                error = data.get("error") or {}
                await self.subscription_manager.handle_response_message(
                    request_id, False, error.get("msg", "unknown")
                )
            else:
                await self.subscription_manager.handle_response_message(request_id, True)
            return

        if "stream" in data and "data" in data:
            await self.subscription_manager.handle_stream_message(
                StreamData(
                    stream=data["stream"],
                    timestamp=int(time.time() * 1000),
                    data=data["data"],
                )
            )
            return

        if "e" in data:
            await self.subscription_manager.handle_user_data_stream_message(
                StreamData(stream=data["e"], timestamp=int(time.time() * 1000), data=data)
            )

    async def subscribe(self, stream: str) -> int:
        """Ask for a stream. ``-1`` when it is already subscribed."""

        await self._control_rate_limiter.acquire()
        request_id = await self.subscription_manager.subscribe(stream)
        if request_id == -1:
            return -1
        await self.connection_manager.send_message(
            {"method": "SUBSCRIBE", "params": [stream], "id": request_id}
        )
        return request_id

    async def unsubscribe(self, stream: str) -> int:
        """Stop a stream. ``-1`` when it is not subscribed."""

        await self._control_rate_limiter.acquire()
        request_id = await self.subscription_manager.unsubscribe(stream)
        if request_id == -1:
            return -1
        await self.connection_manager.send_message(
            {"method": "UNSUBSCRIBE", "params": [stream], "id": request_id}
        )
        return request_id

    def parse_order_streams(self, stream_data: StreamData) -> list[ExchangeOrder]:
        """Read an order event, ordinary or conditional, into orders.

        Two events rather than one, because Binance keeps conditional orders on
        their own endpoint and publishes their life under their own name. A run
        that read only the ordinary one would hear every entry and exit in the
        second it happened, and hear its stops a poll later.
        """

        if not isinstance(stream_data.data, dict) or "o" not in stream_data.data:
            logger.warning("order event without an order payload: %s", stream_data.stream)
            return []
        if stream_data.stream == "ORDER_TRADE_UPDATE":
            return [_parse_order_stream_payload(stream_data.data["o"])]
        if stream_data.stream == "ALGO_UPDATE":
            parsed = _parse_algo_stream_payload(stream_data.data["o"], stream_data.data)
            return [] if parsed is None else [parsed]
        logger.warning("not an order stream: %s", stream_data.stream)
        return []

    def parse_mark_price_stream(self, stream_data: StreamData) -> MarkPrice | None:
        """Read a mark price update, or ``None`` if it is not one."""

        data = stream_data.data
        if not isinstance(data, dict) or "p" not in data:
            return None
        return MarkPrice(
            symbol=data.get("s", "UNKNOWN"),
            price=float(data["p"]),
            index_price=float(data["i"]),
            funding_rate=float(data["r"]),
            next_funding_time=int(data["T"]),
            timestamp=int(data["E"]),
        )


__all__ = ["BinanceStreamManager"]
