"""Bybit V5 linear and private websocket streams.

Private sockets authenticate with an ``op: auth`` message on every connection,
including reconnects. Both public and private sockets use Bybit's JSON ping
operation every twenty seconds. Linear ticker deltas are partial updates and
are merged into the last snapshot before a public mark-price fact is emitted.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from typing import Any

from ohlryn.live.credentials import Secret
from ohlryn.live.exchange.bybit._rest import BybitFuturesClient
from ohlryn.live.exchange.stream import BaseStreamManager, _loads
from ohlryn.live.models import (
    ConnectionState,
    ExchangeOrder,
    MarkPrice,
    StreamData,
    StreamType,
)

logger = logging.getLogger(__name__)


class BybitStreamManager(BaseStreamManager):
    """Bybit V5 stream manager with reconnect authentication and heartbeat."""

    PUBLIC_URL = "wss://stream.bybit.com/v5/public/linear"
    PRIVATE_URL = "wss://stream.bybit.com/v5/private"
    HEARTBEAT_SEC = 20.0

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
        if api_key is not None and not isinstance(api_key, Secret):
            raise TypeError("api_key must be a Secret value")
        if secret_key is not None and not isinstance(secret_key, Secret):
            raise TypeError("secret_key must be a Secret value")
        super().__init__(stream_type=stream_type, api_key=api_key, secret_key=secret_key)
        self.base_url = self.PUBLIC_URL if stream_type == StreamType.FUTURES else self.PRIVATE_URL
        self.heartbeat_task: asyncio.Task[None] | None = None
        self._ticker_cache: dict[str, dict[str, Any]] = {}

    async def start(self) -> None:
        """Connect, authenticate private streams, then start the read loops."""

        if self.stream_type == StreamType.PRIVATE:
            await self.connection_manager.connect(self.base_url)
            self.running = True
            if not await self._authenticate():
                self.running = False
                await self.connection_manager.disconnect()
                raise RuntimeError("Bybit websocket authentication failed")
            self.message_task = asyncio.create_task(self._message_loop(self.base_url))
            self.cleanup_task = asyncio.create_task(self._cleanup_loop())
        else:
            await self._start(self.base_url)
        self.heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def stop(self) -> None:
        if self.heartbeat_task is not None:
            await self._cancel_and_await(self.heartbeat_task)
            self.heartbeat_task = None
        await super().stop()

    async def _heartbeat_loop(self) -> None:
        while self.running:
            try:
                await asyncio.sleep(self.HEARTBEAT_SEC)
                state = await self.connection_manager.get_state()
                if state == ConnectionState.CONNECTED:
                    await self.connection_manager.send_message({"op": "ping"})
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Bybit heartbeat failed: %s", exc)
                await asyncio.sleep(5)

    async def _on_reconnect(self) -> bool:
        if self.stream_type == StreamType.PRIVATE:
            return await self._authenticate()
        return True

    async def _authenticate(self) -> bool:
        """Send the auth operation and wait for its response before reading normally."""

        assert self.api_key is not None
        assert self.secret_key is not None
        expires = int((time.time() + 10) * 1000)
        signature = hmac.new(
            self.secret_key.reveal().encode(),
            f"GET/realtime{expires}".encode(),
            hashlib.sha256,
        ).hexdigest()
        await self.connection_manager.send_message(
            {"op": "auth", "args": [self.api_key.reveal(), expires, signature]}
        )

        deadline = time.monotonic() + 10
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                raw = await asyncio.wait_for(
                    self.connection_manager.receive_message(), timeout=remaining
                )
            except TimeoutError:
                return False
            if not raw:
                if await self.connection_manager.get_state() != ConnectionState.CONNECTED:
                    return False
                await asyncio.sleep(0.1)
                continue
            data = self._parse_message(raw)
            if data and data.get("op") == "auth":
                return bool(data.get("success"))

    def _parse_message(self, message: str) -> dict | None:
        try:
            data = _loads(message)
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    async def _handle_exchange_message(self, data: dict) -> None:
        op = data.get("op")
        if op in {"auth", "ping", "pong"}:
            return
        if op in {"subscribe", "unsubscribe"}:
            request_id = data.get("req_id")
            if request_id not in (None, ""):
                try:
                    await self.subscription_manager.confirm_subscription(
                        int(request_id),
                        success=bool(data.get("success")),
                        error_message=str(data.get("ret_msg") or ""),
                    )
                except ValueError:
                    logger.error("invalid Bybit req_id: %s", request_id)
            return
        topic = data.get("topic")
        if not topic:
            return
        timestamp = data.get("ts") or data.get("creationTime")
        if timestamp is None:
            logger.warning("Bybit push without a venue timestamp on topic %s", topic)
            return
        stream_data = StreamData(
            stream=str(topic),
            timestamp=int(timestamp),
            data=data,
        )
        if self.stream_type == StreamType.PRIVATE:
            await self.subscription_manager.handle_user_data_stream_message(stream_data)
        else:
            await self.subscription_manager.handle_stream_message(stream_data)

    async def subscribe(self, stream: str) -> int:
        request_id = await self.subscription_manager.subscribe(stream)
        if request_id == -1:
            return -1
        await self.connection_manager.send_message(
            {"op": "subscribe", "args": [stream], "req_id": str(request_id)}
        )
        return request_id

    async def unsubscribe(self, stream: str) -> int:
        request_id = await self.subscription_manager.unsubscribe(stream)
        if request_id == -1:
            return -1
        await self.connection_manager.send_message(
            {"op": "unsubscribe", "args": [stream], "req_id": str(request_id)}
        )
        return request_id

    def parse_order_streams(self, stream_data: StreamData) -> list[ExchangeOrder]:
        if stream_data.stream != "order" or not isinstance(stream_data.data, dict):
            return []
        rows = stream_data.data.get("data")
        if not isinstance(rows, list):
            return []
        if not all(isinstance(row, dict) for row in rows):
            raise ValueError("Bybit order stream data must contain only order objects")
        return [BybitFuturesClient._parse_order(row) for row in rows]

    def parse_mark_price_stream(self, stream_data: StreamData) -> MarkPrice | None:
        if not isinstance(stream_data.data, dict):
            return None
        data = stream_data.data.get("data")
        if not isinstance(data, dict):
            return None
        symbol = data.get("symbol")
        if not symbol:
            return None
        message_type = stream_data.data.get("type", "snapshot")
        if message_type == "snapshot":
            self._ticker_cache[str(symbol)] = dict(data)
        elif message_type == "delta":
            if str(symbol) not in self._ticker_cache:
                return None
            self._ticker_cache[str(symbol)].update(data)
        else:
            return None
        merged = self._ticker_cache[str(symbol)]
        required = ("markPrice", "indexPrice", "fundingRate", "nextFundingTime")
        if any(merged.get(field) in (None, "") for field in required):
            return None
        return MarkPrice(
            symbol=str(symbol),
            price=float(merged["markPrice"]),
            index_price=float(merged["indexPrice"]),
            funding_rate=float(merged["fundingRate"]),
            next_funding_time=int(merged["nextFundingTime"]),
            timestamp=stream_data.timestamp,
        )


__all__ = ["BybitStreamManager"]
