"""KIS's overseas real-time price websocket.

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
- **Subscriptions are capped at 40 per connection**, and the cap belongs to the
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
from ohlryn.live.exchange.stream import BaseStreamManager, _loads
from ohlryn.live.models import (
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
#: HTS id rather than with an instrument, so one subscription covers the whole
#: account -- and costs one slot of the cap rather than one per instrument.
NOTICE_TR_ID: Final = {"real": "H0GSCNI0", "demo": "H0GSCNI9"}

#: Per connection, and the vendor's own client raises rather than truncating.
MAX_SUBSCRIPTIONS: Final = 40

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


class KisStreamManager(BaseStreamManager):
    """Keeps one KIS price socket connected and its subscriptions agreeing."""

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

    async def start(self) -> None:
        await self._start(self._endpoint)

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
        # The notice stream's cipher arrives here and nowhere else.
        output = body.get("output") or {}
        if output.get("key"):
            self._notice_key = str(output["key"])
        if output.get("iv"):
            self._notice_iv = str(output["iv"])
        code = str(body.get("msg_cd", ""))
        stream = f"{header.get('tr_id', '')}:{header.get('tr_key', '')}"
        if code in (_SUBSCRIBED, _UNSUBSCRIBED):
            # KIS acknowledges by naming the stream, not by echoing the id the
            # request was made under, so the pending request is found by what it
            # was for.
            pending = self.subscription_manager.pending_subscriptions
            request_id = next(
                (key for key, request in pending.items() if request.stream == stream), None
            )
            if request_id is None:
                logger.debug("kis stream acknowledged %s with nothing pending for it", stream)
                return
            await self.subscription_manager.confirm_subscription(request_id, success=True)
            if self._subscriptions_ready():
                self._subscription_deadline = None
            return
        # KIS may echo approval_key inside msg1; never log that free text.
        logger.warning("kis stream refused %s: [%s]", stream, code)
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
            logger.debug(
                "kis notice frame carried %d of %d fields", len(fields), len(_NOTICE_COLUMNS)
            )
            return
        row = dict(zip(_NOTICE_COLUMNS, fields, strict=False))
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
        transaction, _, key = stream.partition(":")
        if not transaction or not key:
            raise ValueError(f"a kis stream is spelled 'TR_ID:KEY', not {stream!r}")
        if subscribing and stream not in self._subscribed:
            if len(self._subscribed) >= MAX_SUBSCRIPTIONS:
                raise KisSubscriptionLimitReached(
                    f"one kis socket carries {MAX_SUBSCRIPTIONS} instruments and "
                    f"{len(self._subscribed) + 1} were asked for; run this universe "
                    "without the stream rather than with part of it"
                )

        request_id = await (
            self.subscription_manager.subscribe(stream)
            if subscribing
            else self.subscription_manager.unsubscribe(stream)
        )
        if request_id == -1:
            return -1

        # Publish intent before send yields: the read task can receive ACK
        # before the transport's send coroutine has returned.
        if subscribing:
            if self._subscription_deadline is None:
                self._subscription_deadline = time.monotonic() + _SUBSCRIPTION_TIMEOUT
            self._subscribed.add(stream)
        else:
            self._subscribed.discard(stream)
            if not self._subscribed:
                self._subscription_deadline = None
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
        if not isinstance(row, dict) or row.get("CNTG_YN") != "2":
            return []
        if str(row.get("RFUS_YN", "")).strip() == "1":
            return []
        quantity = _number(row.get("CNTG_QTY"))
        price = _number(row.get("CNTG_UNPR"))
        if quantity <= 0:
            return []
        ordered = _number(row.get("ODER_QTY"))
        side = _notice_side(row)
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
