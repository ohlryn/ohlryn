"""KIS's shared overseas price and execution-notice websocket.

Checked against the vendor's own ``open-trading-api`` on 2026-09-17:
``examples_llm/overseas_stock/delayed_ccnl`` for the frame's fields and
``examples_user/kis_auth.py`` for the connection, the subscription cap and the
keepalive.

Four things about this socket differ from the crypto venues beside it, and each
one is a place a borrowed assumption would be wrong:

- **It is not JSON.** A data frame is pipe-delimited — encrypted flag, then
  transaction id, then a record count, then a caret-separated body — and only
  the control frames are JSON. So a parser cannot start by decoding JSON.
- **It authenticates with its own credential.** Not the REST bearer token: an
  ``approval_key`` from a separate endpoint, sent in every subscribe frame
  rather than once at connect.
- **The keepalive is answered with a pong frame**, not with a JSON message.
  KIS sends a ``PINGPONG`` transaction and the vendor's own client replies with
  ``ws.pong(raw)``.
- **Subscriptions are capped at 41 per connection**, and the cap belongs to the
  connection rather than to any one instrument.

What it publishes is *not* candles. Ohlryn reads those over REST, and this
stream exists for the other half of what a tick costs: a strategy asks what an
instrument is worth several times a tick, and a pushed price answers all of
those for free.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from ohlryn.live.exchange.kis._crypto import decrypt_notice
from ohlryn.live.exchange.stream import BaseStreamManager, SubscriptionManager, _loads
from ohlryn.live.models import (
    ConnectionState,
    ExchangeOrder,
    ExchangePositionSide,
    MarkPrice,
    OrderSide,
    OrderStatus,
    StreamData,
    StreamType,
    TimeInForce,
)
from ohlryn.models.trade import OrderType

logger = logging.getLogger(__name__)

_REAL_WS_URL: Final = "ws://ops.koreainvestment.com:21000"
_DEMO_WS_URL: Final = "ws://ops.koreainvestment.com:31000"
#: The vendor connects to one path for every real-time transaction.
_WS_PATH: Final = "/tryitout"

#: Overseas real-time trade price. Free at zero delay for US markets; the other
#: overseas markets are delayed fifteen minutes, which is one more reason this
#: connector stops at the US.
PRICE_TR_ID: Final = "HDFSCNT0"

#: Overseas execution notice, per environment. Subscribed with the account's
#: HTS id rather than an instrument. Notices may cover multiple linked accounts;
#: the logical order feed filters ACNT_NO before handing any event to its caller.
#: This costs one slot of the cap rather than one per instrument.
NOTICE_TR_ID: Final = {"real": "H0GSCNI0", "demo": "H0GSCNI9"}

#: Per account connection: KIS service notice of 2026-04-20 permits 41 registrations.
MAX_SUBSCRIPTIONS: Final = 41

#: Field order of an ``HDFSCNT0`` body, measured against a live frame on
#: 2026-09-17 rather than taken from the vendor's column list.
#:
#: The two disagree, and the difference matters: a real frame carries the
#: subscription key first and *then* the columns the vendor documents, so every
#: documented position is off by one. Reading the vendor's list literally puts
#: the session low where the last price should be — a plausible number, close
#: to the right one, wrong in a way no fixture built from the same list could
#: expose.
_PRICE_COLUMNS: Final[tuple[str, ...]] = (
    "RSYM",
    "SYMB",
    "ZDIV",
    "TYMD",
    "XYMD",
    "XHMS",
    "KYMD",
    "KHMS",
    "OPEN",
    "HIGH",
    "LOW",
    "LAST",
    "SIGN",
    "DIFF",
    "RATE",
    "PBID",
    "PASK",
    "VBID",
    "VASK",
    "EVOL",
    "TVOL",
    "TAMT",
    "BIVL",
    "ASVL",
    "STRN",
    "MTYP",
)

#: Field order of an execution notice, as the vendor publishes it.
_NOTICE_COLUMNS: Final[tuple[str, ...]] = (
    "CUST_ID",
    "ACNT_NO",
    "ODER_NO",
    "OODER_NO",
    "SELN_BYOV_CLS",
    "RCTF_CLS",
    "ODER_KIND2",
    "STCK_SHRN_ISCD",
    "CNTG_QTY",
    "CNTG_UNPR",
    "STCK_CNTG_HOUR",
    "RFUS_YN",
    "CNTG_YN",
    "ACPT_YN",
    "BRNC_NO",
    "ODER_QTY",
    "ACNT_NAME",
    "CNTG_ISNM",
    "ODER_COND",
    "DEBT_GB",
    "DEBT_DATE",
    "START_TM",
    "END_TM",
    "TM_DIV_TP",
    "CNTG_UNPR12",
)

_SUBSCRIBED: Final = "OPSP0000"
_UNSUBSCRIBED: Final = "OPSP0002"
_INVALID_APPROVAL: Final = "OPSP0011"
_SUBSCRIPTION_TIMEOUT = 30.0


class KisSubscriptionLimitReached(RuntimeError):
    """More instruments were asked for than one connection carries.

    Loud on purpose, and the vendor's own client agrees — it raises too. The
    alternative is what makes it worth a named exception: a manager that logged
    and carried on would leave some instruments pushed and the rest silently
    stale, and nothing downstream can tell a quiet instrument from an
    unsubscribed one. A universe too large for this socket should run without
    it, not half inside it.
    """


def price_stream_name(realtime_symbol: str) -> str:
    """The stream key KIS wants for one instrument, as ``HDFSCNT0:DNASAAPL``.

    Built from the instrument master's own realtime name rather than from the
    market and ticker: the master publishes ``NASAAPL`` for ``AAPL`` and
    ``NYSBRK/B`` for ``BRK/B``, and assembling it here would be guessing at a
    spelling the venue already states.
    """

    if not realtime_symbol:
        raise ValueError("this instrument has no realtime name to subscribe with")
    return f"{PRICE_TR_ID}:D{realtime_symbol.upper()}"


class _KisSubscriptions(SubscriptionManager):
    @staticmethod
    async def _dispatch(callbacks: list[Callable], stream_data: StreamData) -> None:
        for callback in callbacks:
            try:
                if asyncio.iscoroutinefunction(callback):
                    await callback(stream_data)
                else:
                    callback(stream_data)
            except Exception as exc:
                # A callback may put account fields in its exception text.
                logger.error("KIS stream handler failed (%s)", type(exc).__name__)

    def _loggable_stream(self, stream: str) -> str:
        transaction, _, _key = stream.partition(":")
        return f"{transaction}:<private>" if transaction in NOTICE_TR_ID.values() else stream


class KisStreamManager(BaseStreamManager):
    """Keeps one KIS account socket and its logical feeds agreeing."""

    def __init__(
        self,
        *,
        approval_key: str,
        testnet: bool = False,
        approval_key_provider: Callable[[str | None], Awaitable[str]] | None = None,
    ) -> None:
        if not approval_key:
            raise ValueError("a kis websocket needs an approval key")
        super().__init__(stream_type=StreamType.SPOT)
        self.subscription_manager = _KisSubscriptions()
        self._consumer_lock = asyncio.Lock()
        self._subscription_change_lock = asyncio.Lock()
        self._consumers: dict[str, _KisStreamConsumer] = {}
        self._approval_key = approval_key
        self._approval_key_provider = approval_key_provider
        self._rejected_key: str | None = None
        self._subscription_deadline: float | None = None
        self._endpoint = (_DEMO_WS_URL if testnet else _REAL_WS_URL) + _WS_PATH
        self._notice_tr_id = NOTICE_TR_ID["demo" if testnet else "real"]
        self._subscribed: set[str] = set()
        # Handed over by the subscription response for the notice stream, and
        # only for that one. Until both arrive an encrypted frame cannot be
        # read, which is reported rather than skipped.
        self._notice_key: str | None = None
        self._notice_iv: str | None = None

    def consumer(
        self, transaction: str, *, account_ids: tuple[str, str] | None = None
    ) -> _KisStreamConsumer:
        """Return a stable logical feed backed by this account socket."""

        if transaction not in self._consumers:
            self._consumers[transaction] = _KisStreamConsumer(self, transaction, account_ids)
        elif self._consumers[transaction]._account_ids != account_ids:
            raise ValueError("a KIS feed cannot change its account identity")
        return self._consumers[transaction]

    def _announce_reconnection(self) -> None:
        super()._announce_reconnection()
        for consumer in self._consumers.values():
            consumer._announce_if_ready()

    async def start(self) -> None:
        if self._rejected_key is not None:
            if self._approval_key_provider is None:
                raise RuntimeError(
                    "kis stream cannot restart without renewing its rejected approval"
                )
            try:
                renewed = await self._approval_key_provider(self._rejected_key)
            except Exception:
                raise RuntimeError("kis approval renewal failed before stream start") from None
            if not renewed or renewed == self._rejected_key:
                raise RuntimeError("kis approval renewal did not replace the rejected credential")
            self._approval_key = renewed
            self._rejected_key = None
        await self._start(self._endpoint)
        self._restoring_connection = False

    @property
    def connected(self) -> bool:
        # KIS authenticates in SUBSCRIBE, not in the WebSocket handshake.
        return super().connected and self._subscriptions_ready()

    def _subscriptions_ready(self) -> bool:
        return (
            bool(self._subscribed)
            and self._subscribed <= self.subscription_manager.active_subscriptions.keys()
            and (
                not any(stream.startswith(f"{self._notice_tr_id}:") for stream in self._subscribed)
                or (self._notice_key is not None and self._notice_iv is not None)
            )
        )

    async def _reconnect(self, endpoint: str) -> bool:
        if self._approval_key_provider is not None:
            try:
                self._approval_key = await self._approval_key_provider(self._rejected_key)
            except Exception as exc:
                logger.warning("kis approval renewal failed (%s)", type(exc).__name__)
                return False
        elif self._rejected_key is not None:
            # A directly constructed manager has no issuer. Retry policy still
            # bounds it, but never resend a credential the venue rejected.
            return False
        self._rejected_key = None
        self._notice_key = self._notice_iv = None
        self._subscription_deadline = None
        return await super()._reconnect(endpoint)

    async def _receive_message(self) -> str | None:
        # A deadline belongs to the subscribe batch, so keepalives cannot
        # extend it. No deadline means an idle private stream can stay quiet.
        while self.running:
            remaining = (
                max(0.001, self._subscription_deadline - time.monotonic())
                if self._subscription_deadline is not None
                else _SUBSCRIPTION_TIMEOUT
            )
            try:
                return await asyncio.wait_for(
                    self.connection_manager.receive_message(),
                    timeout=remaining,
                )
            except TimeoutError:
                if self._subscription_deadline is not None:
                    logger.warning("kis subscription acknowledgement timed out")
                    await self.connection_manager.disconnect()
                    return None
        return None

    # ---- framing ---------------------------------------------------------

    def _parse_message(self, message: str) -> dict | None:
        """Split a frame into a control message or a data body.

        JSON is a control frame — a subscribe acknowledgement or the keepalive.
        Everything else is pipe-delimited data, and that order matters: trying
        JSON first on a data frame throws on every single push.
        """

        if message.startswith("{"):
            try:
                decoded = dict(_loads(message))
            except Exception:
                logger.debug("kis stream sent JSON it could not decode")
                return None
            if decoded.get("header", {}).get("tr_id") == "PINGPONG":
                return {"kind": "keepalive", "raw": message}
            return {"kind": "control", **decoded}

        parts = message.split("|")
        if len(parts) < 4:
            if "PINGPONG" in message:
                return {"kind": "keepalive", "raw": message}
            logger.debug("kis stream sent a frame in no known shape")
            return None
        encrypted = parts[0] == "1"
        transaction, body = parts[1], parts[3]
        if not encrypted:
            return {"kind": "data", "tr_id": transaction, "body": body}
        if self._notice_key is None or self._notice_iv is None:
            logger.error(
                "kis pushed an encrypted %s frame before handing over its key; "
                "the fill it carries will be seen by polling instead",
                transaction,
            )
            return None
        try:
            return {
                "kind": "data",
                "tr_id": transaction,
                "body": decrypt_notice(self._notice_key, self._notice_iv, body),
            }
        except Exception:
            logger.exception("could not decrypt a kis %s frame", transaction)
            return None

    async def _handle_exchange_message(self, data: dict) -> None:
        kind = data.get("kind")
        if kind == "keepalive":
            # Answered with a pong frame rather than a message, which is what
            # the vendor's own client does.
            await self.connection_manager.send_pong(data.get("raw", "PINGPONG"))
            return
        if kind == "control":
            await self._handle_control(data)
            return
        if kind != "data":
            return
        transaction = data.get("tr_id")
        if transaction == PRICE_TR_ID:
            await self._handle_price(str(data.get("body", "")))
        elif transaction == self._notice_tr_id:
            await self._handle_notice(str(data.get("body", "")))

    async def _handle_control(self, data: dict) -> None:
        header = data.get("header", {})
        body = data.get("body") or {}
        code = str(body.get("msg_cd", ""))
        stream = f"{header.get('tr_id', '')}:{header.get('tr_key', '')}"
        # Cipher material belongs only to the requested notice subscription.
        output = body.get("output") or {}
        if (
            code == _SUBSCRIBED
            and stream in self._subscribed
            and header.get("tr_id") == self._notice_tr_id
        ):
            if output.get("key"):
                self._notice_key = str(output["key"])
            if output.get("iv"):
                self._notice_iv = str(output["iv"])
        if code in (_SUBSCRIBED, _UNSUBSCRIBED):
            # KIS acknowledges by naming the stream, not by echoing the id the
            # request was made under, so the pending request is found by what it
            # was for.
            pending = self.subscription_manager.pending_subscriptions
            request_id = next(
                (
                    key
                    for key, request in pending.items()
                    if request.stream == stream
                    and request.method == ("SUBSCRIBE" if code == _SUBSCRIBED else "UNSUBSCRIBE")
                ),
                None,
            )
            if request_id is None:
                if self._subscriptions_ready():
                    self._subscription_deadline = None
                logger.debug(
                    "kis stream acknowledged %s with nothing pending for it",
                    self.subscription_manager._loggable_stream(stream),
                )
                for consumer in self._consumers.values():
                    consumer._announce_if_ready()
                return
            active = self.subscription_manager.active_subscriptions.get(stream)
            if code == _UNSUBSCRIBED and active is not None and active.id > request_id:
                # A newer subscribe already won: this ACK closes the old request,
                # not the replacement subscription on the same socket.
                pending.pop(request_id, None)
            elif code == _SUBSCRIBED and stream not in self._subscribed:
                pending.pop(request_id, None)
            else:
                await self.subscription_manager.confirm_subscription(request_id, success=True)
            if self._subscriptions_ready():
                self._subscription_deadline = None
            for consumer in self._consumers.values():
                consumer._announce_if_ready()
            return
        # KIS may echo approval_key inside msg1; never log that free text.
        logger.warning(
            "kis stream refused %s: [%s]", self.subscription_manager._loggable_stream(stream), code
        )
        if code == _INVALID_APPROVAL:
            self._rejected_key = self._approval_key
            await self.connection_manager.disconnect()

    async def _handle_price(self, body: str) -> None:
        fields = body.split("^")
        if len(fields) < len(_PRICE_COLUMNS):
            logger.debug(
                "kis price frame carried %d of %d fields", len(fields), len(_PRICE_COLUMNS)
            )
            return
        row = dict(zip(_PRICE_COLUMNS, fields, strict=False))
        await self.subscription_manager.handle_stream_message(
            StreamData(
                # Routed by the key it was subscribed under, not the ticker:
                # handlers sit on ``DNASTQQQ``, and ``TQQQ`` reaches none.
                stream=f"{PRICE_TR_ID}:{row['RSYM']}",
                timestamp=int(time.time() * 1000),
                data=row,
            )
        )

    async def _handle_notice(self, body: str) -> None:
        fields = body.split("^")
        if len(fields) < len(_NOTICE_COLUMNS):
            logger.warning(
                "kis notice dropped: reason=short_frame fields=%d expected=%d",
                len(fields),
                len(_NOTICE_COLUMNS),
            )
            return
        row = dict(zip(_NOTICE_COLUMNS, fields, strict=False))
        logger.info(
            "kis notice received: %s cntg_yn=%s acpt_yn=%s rfus_yn=%s",
            _notice_identity(row),
            _flag(row, "CNTG_YN"),
            _flag(row, "ACPT_YN"),
            _flag(row, "RFUS_YN"),
        )
        # Keyed by the event name the consumer registered for, because that is
        # what the dispatcher matches on -- not by the account the notice names.
        await self.subscription_manager.handle_user_data_stream_message(
            StreamData(
                stream=self._notice_tr_id,
                timestamp=int(time.time() * 1000),
                data=row,
            )
        )

    # ---- subscriptions ---------------------------------------------------

    async def subscribe(self, stream: str) -> int:
        return await self._change_subscription(stream, subscribing=True)

    async def unsubscribe(self, stream: str) -> int:
        return await self._change_subscription(stream, subscribing=False)

    async def _change_subscription(self, stream: str, *, subscribing: bool) -> int:
        async with self._subscription_change_lock:
            return await self._send_subscription(stream, subscribing=subscribing)

    async def _send_subscription(self, stream: str, *, subscribing: bool) -> int:
        transaction, _, key = stream.partition(":")
        if not transaction or not key:
            raise ValueError("a kis stream must be spelled 'TR_ID:KEY'")
        if subscribing and stream not in self._subscribed:
            if len(self._subscribed) >= MAX_SUBSCRIPTIONS:
                raise KisSubscriptionLimitReached(
                    f"one kis socket carries {MAX_SUBSCRIPTIONS} instruments and "
                    f"{len(self._subscribed) + 1} were asked for; run this universe "
                    "without the stream rather than with part of it"
                )

        if subscribing and any(
            request.stream == stream and request.method == "UNSUBSCRIBE"
            for request in self.subscription_manager.pending_subscriptions.values()
        ):
            self.subscription_manager.active_subscriptions.pop(stream, None)
        request_id = await (
            self.subscription_manager.subscribe(stream)
            if subscribing
            else self.subscription_manager.unsubscribe(stream)
        )
        if request_id == -1 and subscribing:
            return -1

        # Publish intent before send yields: the read task can receive ACK
        # before the transport's send coroutine has returned.
        if subscribing:
            if self._subscription_deadline is None:
                self._subscription_deadline = time.monotonic() + _SUBSCRIPTION_TIMEOUT
            self._subscribed.add(stream)
        else:
            self._subscribed.discard(stream)
            subscriptions = self.subscription_manager
            for pending_id, request in tuple(subscriptions.pending_subscriptions.items()):
                if request.stream == stream and request.method == "SUBSCRIBE":
                    subscriptions.pending_subscriptions.pop(pending_id, None)
            subscriptions.active_subscriptions.pop(stream, None)
            subscriptions.registered_streams.discard(stream)
            subscriptions.failed_subscriptions.pop(stream, None)
            if transaction == self._notice_tr_id:
                self._notice_key = self._notice_iv = None
            if not self._subscribed or self._subscriptions_ready():
                self._subscription_deadline = None
        if request_id == -1:
            return -1
        await self.connection_manager.send_message(
            {
                "header": {
                    "approval_key": self._approval_key,
                    "custtype": "P",
                    "tr_type": "1" if subscribing else "2",
                    "content-type": "utf-8",
                },
                "body": {"input": {"tr_id": transaction, "tr_key": key}},
            }
        )
        return request_id

    async def _restore_subscriptions(self) -> None:
        # ACKs describe the old socket, while this set records caller intent.
        # In particular a late subscribe ACK must not resurrect a cancellation.
        streams = tuple(self._subscribed)
        await self.subscription_manager.clear_for_reconnection()
        self._subscription_retry_counts.clear()
        for stream in streams:
            async with self._subscription_change_lock:
                if stream in self._subscribed:
                    await self._send_subscription(stream, subscribing=True)

    async def _retry_failed_subscriptions(self, max_retries: int = 3) -> None:
        # A timed-out cancellation is not permission to subscribe again. Keep
        # this check and send atomic with caller intent changes.
        for stream in tuple(self.subscription_manager.failed_subscriptions):
            async with self._subscription_change_lock:
                request = self.subscription_manager.failed_subscriptions.get(stream)
                if request is None:
                    continue
                if stream not in self._subscribed or request.method != "SUBSCRIBE":
                    self.subscription_manager.failed_subscriptions.pop(stream, None)
                    continue
                retries = self._subscription_retry_counts.get(stream, 0)
                if retries >= max_retries:
                    continue
                self._subscription_retry_counts[stream] = retries + 1
                self.subscription_manager.failed_subscriptions.pop(stream, None)
                await self._send_subscription(stream, subscribing=True)

    # ---- what a push means -----------------------------------------------

    def parse_mark_price_stream(self, stream_data: StreamData) -> MarkPrice | None:
        """The traded price this push carried, or ``None`` for anything else.

        KIS publishes a trade price, not a mark price, and a US cash equity has
        no funding to publish either — so the funding fields carry zero and say
        so here rather than being read as a rate of zero somewhere downstream.
        """

        row = stream_data.data
        if not isinstance(row, dict) or "LAST" not in row:
            return None
        try:
            last = float(row["LAST"])
        except (TypeError, ValueError):
            return None
        if last <= 0:
            return None
        return MarkPrice(
            symbol=str(row.get("SYMB", "")),
            price=last,
            index_price=last,
            funding_rate=0.0,
            next_funding_time=0,
            timestamp=_exchange_timestamp(row) or stream_data.timestamp,
        )

    def parse_order_streams(self, stream_data: StreamData) -> list[ExchangeOrder]:
        """The order this notice reports, or nothing when it reports no fill.

        A notice is not only a fill. KIS sends one when an order is accepted
        (``ACPT_YN``) and when it is refused (``RFUS_YN``) too, and only
        ``CNTG_YN`` says something traded. Reading an acceptance as a fill would
        credit a position with shares the venue never matched, so anything but a
        fill answers empty and lets the poll speak.

        One notice is one execution, not an order's running total: KIS reports
        *this* fill's quantity and price. The coordinator accumulates through
        its own watermark, which is why the quantity here is reported as the
        last fill rather than as a cumulative figure it is not.
        """

        row = stream_data.data
        if not isinstance(row, dict):
            return []
        if row.get("CNTG_YN") != "2":
            logger.info("kis notice dropped: reason=not_a_fill %s", _notice_identity(row))
            return []
        if str(row.get("RFUS_YN", "")).strip() == "1":
            logger.info("kis notice dropped: reason=refused %s", _notice_identity(row))
            return []
        quantity = _number(row.get("CNTG_QTY"))
        price = _number(row.get("CNTG_UNPR"))
        if quantity <= 0:
            logger.warning("kis notice dropped: reason=no_fill_quantity %s", _notice_identity(row))
            return []
        ordered = _number(row.get("ODER_QTY"))
        side = _notice_side(row)
        logger.info(
            "kis notice parsed as a fill: %s quantity=%s price=%s",
            _notice_identity(row),
            quantity,
            price,
        )
        return [
            ExchangeOrder(
                order_id=str(row.get("ODER_NO", "")).strip(),
                client_order_id="",
                symbol=str(row.get("STCK_SHRN_ISCD", "")).strip().upper(),
                # Cumulative state belongs to the coordinator's watermark. What
                # this frame knows is that at least this much has traded.
                status=(
                    OrderStatus.FILLED
                    if ordered > 0 and quantity >= ordered
                    else OrderStatus.PARTIALLY_FILLED
                ),
                type=OrderType.LIMIT,
                side=side,
                position_side=ExchangePositionSide.BOTH,
                price=price,
                avg_price=price,
                orig_qty=ordered or quantity,
                exec_qty=quantity,
                exec_quote=quantity * price,
                time_in_force=TimeInForce.GTC,
                updated_at=_notice_time(row),
                last_fill_qty=quantity,
                last_fill_price=price,
            )
        ]


class _KisStreamConsumer:
    """Subscription ownership and readiness for one feed on an account socket.

    The transport owns recovery and cipher material. Consumers own start/stop,
    handlers and health, so refreshing prices cannot unsubscribe account notices.
    """

    def __init__(
        self, transport: KisStreamManager, transaction: str, account_ids: tuple[str, str] | None
    ) -> None:
        self._account_ids = account_ids
        self._transport = transport
        self._transaction = transaction
        self._started = False
        self._streams: set[str] = set()
        self._listeners: list[Callable[[int], None]] = []
        self._announced_epoch = 0
        self._feed_epoch = 0
        self._transport_epoch = 0
        self._ever_started = False
        self._handlers: dict[tuple[str, Callable], Callable] = {}

    @property
    def connection_epoch(self) -> int:
        # A notice gap also exists when its consumer restarts while prices
        # retain the socket. The runner must audit that gap before exposure.
        transport_epoch = self._transport.connection_epoch
        if transport_epoch != self._transport_epoch:
            self._feed_epoch += transport_epoch - self._transport_epoch
            self._transport_epoch = transport_epoch
        return self._feed_epoch

    @property
    def connected(self) -> bool:
        transport = self._transport
        subscriptions = transport.subscription_manager
        return (
            self._started
            and transport.running
            and not transport._restoring_connection
            and transport.connection_manager.state == ConnectionState.CONNECTED
            and bool(self._streams)
            and self._streams <= subscriptions.active_subscriptions.keys()
            and not any(
                request.stream in self._streams and request.method == "SUBSCRIBE"
                for request in subscriptions.pending_subscriptions.values()
            )
            and not self._streams.intersection(subscriptions.failed_subscriptions)
            and (
                self._transaction == PRICE_TR_ID
                or (transport._notice_key is not None and transport._notice_iv is not None)
            )
        )

    async def start(self) -> None:
        transport = self._transport
        async with transport._consumer_lock:
            if self._started:
                return
            if not any(consumer._started for consumer in transport._consumers.values()):
                await transport.start()
            self._started = True
            current_epoch = self.connection_epoch
            if self._ever_started:
                self._feed_epoch += 1
            else:
                # Only the first start is covered by the startup audit.
                self._announced_epoch = current_epoch
                self._ever_started = True

    async def stop(self) -> None:
        transport = self._transport
        async with transport._consumer_lock:
            if not self._started:
                return
            self._started = False
            for stream in tuple(self._streams):
                await self.unsubscribe(stream)
            if not any(consumer._started for consumer in transport._consumers.values()):
                await transport.stop()
                await transport.subscription_manager.clear_for_reconnection()
                transport._subscribed.clear()
                transport._notice_key = transport._notice_iv = None
                transport._subscription_deadline = None

    async def subscribe(self, stream: str) -> int:
        if stream.partition(":")[0] != self._transaction:
            raise ValueError("subscription belongs to another KIS feed")
        if stream in self._streams:
            return -1
        self._streams.add(stream)
        try:
            return await self._transport.subscribe(stream)
        except BaseException:
            self._streams.discard(stream)
            raise

    async def unsubscribe(self, stream: str) -> int:
        if stream not in self._streams:
            return -1
        self._streams.discard(stream)
        return await self._transport.unsubscribe(stream)

    def add_connection_listener(self, callback: Callable[[int], None]) -> None:
        if callback not in self._listeners:
            self._listeners.append(callback)

    def _announce_if_ready(self) -> None:
        if not self.connected or self.connection_epoch <= self._announced_epoch:
            return
        self._announced_epoch = self.connection_epoch
        for callback in tuple(self._listeners):
            try:
                callback(self.connection_epoch)
            except Exception as exc:
                logger.error("a KIS feed connection listener failed (%s)", type(exc).__name__)

    def add_stream_data_handler(self, stream: str, callback: Callable) -> None:
        key = (stream, callback)
        if key not in self._handlers:

            async def deliver(event: StreamData) -> None:
                if self._started and event.stream in self._streams:
                    await _KisSubscriptions._dispatch([callback], event)

            self._handlers[key] = deliver
            self._transport.add_stream_data_handler(stream, deliver)

    def add_user_stream_event_handler(self, event_type: str, callback: Callable) -> None:
        key = (event_type, callback)
        if key not in self._handlers:

            async def deliver(event: StreamData) -> None:
                reason: str | None
                if not self._started:
                    reason = "consumer_stopped"
                elif not self._streams:
                    reason = "no_notice_subscription"
                else:
                    reason = self._notice_rejection(event)
                if reason is not None:
                    self._log_rejected_notice(event, reason)
                    return
                await _KisSubscriptions._dispatch([callback], event)

            self._handlers[key] = deliver
            self._transport.add_user_stream_event_handler(event_type, deliver)

    def parse_mark_price_stream(self, stream_data: StreamData) -> MarkPrice | None:
        return self._transport.parse_mark_price_stream(stream_data)

    def _owns_notice(self, event: StreamData) -> bool:
        return self._notice_rejection(event) is None

    def _notice_rejection(self, event: StreamData) -> str | None:
        """Why this notice is not for the configured account, or ``None`` if it is.

        The reasons are the log's vocabulary: which of them a real notice trips
        is what says whether the wire format or the account is what differs.
        """

        if self._account_ids is None:
            return "no_account_configured"
        if not isinstance(event.data, dict):
            return "payload_not_a_mapping"
        account = event.data.get("ACNT_NO")
        if account is None:
            return "account_missing"
        if not isinstance(account, str):
            return "account_not_text"
        account = account.strip()
        if len(account) == 11 and account[8] == "-":
            account = account[:8] + account[9:]
        # The official sample names ACNT_NO but does not document omission of
        # the product code. Bare CANO is ambiguous and must fall back to REST.
        if not (len(account) == 10 and account.isascii() and account.isdigit()):
            return "account_format"
        if account != "".join(self._account_ids):
            return "account_mismatch"
        return None

    def _log_rejected_notice(self, event: StreamData, reason: str) -> None:
        row = event.data if isinstance(event.data, dict) else {}
        expected = "".join(self._account_ids) if self._account_ids else ""
        # A well-formed notice for another account of the same HTS ID is
        # ordinary; every other reason means a notice this run may have owned
        # was left to the poll, which is what has to be visible.
        level = logging.INFO if reason == "account_mismatch" else logging.WARNING
        logger.log(
            level,
            "kis notice dropped: reason=%s %s expected_account=%s",
            reason,
            _notice_identity(row),
            _mask_account(expected),
        )

    def parse_order_streams(self, stream_data: StreamData) -> list[ExchangeOrder]:
        if not self._owns_notice(stream_data):
            return []
        return self._transport.parse_order_streams(stream_data)

    async def get_subscription_status(self) -> dict[str, Any]:
        status = await self._transport.get_subscription_status()
        status["connection_epoch"] = self.connection_epoch
        for field in ("active", "pending", "registered"):
            status[field] = [
                stream for stream in status[field] if stream.partition(":")[0] == self._transaction
            ]
        status["failed"] = {
            stream: request
            for stream, request in status["failed"].items()
            if stream.partition(":")[0] == self._transaction
        }
        return status


def _mask_account(value: object) -> str:
    """The last two characters of an account number, and nothing else."""

    text = value.strip() if isinstance(value, str) else ""
    return f"****{text[-2:]}" if len(text) > 2 else "<short>"


def _account_format(value: object) -> str:
    """The shape of an account field -- digits as ``9``, anything else as ``x``.

    Enough to tell ``1234567801`` from ``12345678-01`` or a bare ``12345678``
    without quoting any of it.
    """

    if not isinstance(value, str):
        return f"<{type(value).__name__}>"
    text = value.strip()[:24]
    return "".join(
        "9" if ch.isascii() and ch.isdigit() else "-" if ch == "-" else "x" for ch in text
    )


def _notice_text(row: dict[str, Any], key: str) -> str:
    """A notice field for a log line: stripped, bounded, and printable."""

    return "".join(ch for ch in str(row.get(key, "")).strip()[:32] if ch.isprintable())


def _flag(row: dict[str, Any], key: str) -> str:
    return _notice_text(row, key) or "<empty>"


def _notice_identity(row: dict[str, Any]) -> str:
    """What names a notice in a log, without the account number or HTS ID.

    ``order_no`` is the venue's order number, the same one the order carries
    when the coordinator applies it, so a single grep follows one fill from the
    frame to the ledger.
    """

    account = row.get("ACNT_NO")
    return (
        f"order_no={_notice_text(row, 'ODER_NO') or '<empty>'} "
        f"symbol={_notice_text(row, 'STCK_SHRN_ISCD') or '<empty>'} "
        f"account={_mask_account(account)} account_format={_account_format(account)}"
    )


def _number(value: Any) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return 0.0


def _notice_side(row: dict[str, Any]) -> OrderSide:
    """The venue's sell/buy code on a notice, without a silent default.

    Spelled ``01``/``02`` here as it is on the account reads, and defaulting an
    unrecognized code would attribute a sale to a purchase in the one place
    that moves a position.
    """

    code = str(row.get("SELN_BYOV_CLS", "")).strip()
    if code == "02":
        return OrderSide.BUY
    if code == "01":
        return OrderSide.SELL
    raise ValueError(f"unknown KIS notice buy/sell code: {code!r}")


def _notice_time(row: dict[str, Any]) -> datetime:
    """When the venue matched this fill, in UTC.

    ``STCK_CNTG_HOUR`` is a local time with no date, so it is read against the
    exchange's current session date. A fill has no venue date to take, and the
    alternative -- the host clock -- would report when this process heard about
    it instead.
    """

    from ohlryn.live.exchange.kis._rest import ET

    now = datetime.now(ET)
    stamp = str(row.get("STCK_CNTG_HOUR", "")).strip()
    if len(stamp) != 6 or not stamp.isdigit():
        raise ValueError("kis execution notice carries no usable fill time")
    matched = now.replace(
        hour=int(stamp[:2]), minute=int(stamp[2:4]), second=int(stamp[4:]), microsecond=0
    )
    # A notice arriving just after local midnight is about the session that
    # just ended, not the one starting in twenty-three hours.
    if matched - now > timedelta(hours=12):
        matched -= timedelta(days=1)
    return matched.astimezone(UTC)


def _exchange_timestamp(row: dict[str, Any]) -> int | None:
    """The venue's own millisecond stamp for this trade, in UTC.

    The frame carries both the exchange-local pair and the Korean one, which is
    what makes reading the local one unambiguous. ``None`` when the venue sent
    neither, so a caller falls back to arrival rather than to a wrong instant.
    """

    from ohlryn.live.exchange.kis._rest import ET

    stamp = f"{row.get('XYMD', '')}{row.get('XHMS', '')}"
    if len(stamp) != 14 or not stamp.isdigit():
        return None
    moment = datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=ET).astimezone(UTC)
    return int(moment.timestamp() * 1000)


__all__ = [
    "MAX_SUBSCRIPTIONS",
    "NOTICE_TR_ID",
    "PRICE_TR_ID",
    "KisStreamManager",
    "KisSubscriptionLimitReached",
    "price_stream_name",
]
