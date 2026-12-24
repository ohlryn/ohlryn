"""Binance USDⓈ-M futures over REST.

Checked against the official documentation on 2026-08-28. The behaviours below
are the ones a reader would otherwise assume wrongly:

- **Fills are not in the order response.** An order acknowledgement can come
  back with no average price even when it filled, so a filled order is enriched
  from ``userTrades`` rather than reported as having filled at zero.
- **``fromId`` and a time range are mutually exclusive.** The documentation
  states ``fromId`` "cannot be sent with ``startTime`` or ``endTime``", so
  windowed fill collection asks by time once and then pages by id.
- **A query window may not exceed seven days.** Longer ranges are split rather
  than sent and silently truncated.
- **Initial margin is republished at the entry average.** Binance reports
  ``positionInitialMargin`` against the mark notional, which moves with the
  market; a caller reconciling against its own entries needs the margin
  committed at entry, so leverage is derived from the raw pair and the margin
  is recomputed.
- **Timestamp recovery is bounded to signed reads.** Server time is sampled at
  the request RTT midpoint. An explicit ``-1021`` refreshes that offset and
  signs a GET once more, but never turns an order write into another attempt.
- **Signed query bytes are transport bytes.** The encoded query passed to HMAC
  is installed on the aiohttp URL as-is, so yarl cannot normalize reserved
  characters differently after signing.
- **Conditional identity uses the algo contract.** Algo submissions send
  ``clientAlgoId`` and owned client-ID lookup falls back to the separate algo
  endpoint, preserving one identity across ACK, REST, stream, and recovery.

The rate limits, retry delays and error classification below are chosen
values, not defaults waiting to be tuned. They are transport behaviour a live
account depends on, so changing one is a deliberate decision rather than a
cleanup.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final
from urllib.parse import urlencode

import pandas as pd

from ohlryn.data.timeframes import parse_timeframe
from ohlryn.instrument_classification import binance_product_class
from ohlryn.linear_perpetuals import linear_balance_currency
from ohlryn.live._quantity import quantity_total
from ohlryn.live.catalog import (
    InstrumentCatalogEntry,
    InstrumentCatalogSnapshot,
    instrument_id,
)
from ohlryn.live.credentials import Secret
from ohlryn.live.errors import (
    AmbiguousOrderSubmission,
    BinanceAPIError,
    BinanceRateLimited,
    CredentialsNotGiven,
    DefinitiveOrderRejection,
    ExchangeRateLimited,
    HistoryBudgetDeferred,
    HistoryReadDeferred,
    InvalidClientOrderIdentity,
    LiveDependencyError,
    OrderNotSent,
)
from ohlryn.live.exchange._trace import exchange_response, exchange_retry
from ohlryn.live.exchange.base import (
    STEP_TOLERANCE,
    IExchange,
    UnsupportedOperation,
    floor_to_step,
)
from ohlryn.live.exchange.binance._history import HistoryBudget, HistorySession, HistoryStore
from ohlryn.live.exchange.rate_limit import (
    AsyncRateLimiter,
    AsyncRequestAdmission,
    LowPriorityRequestDeferred,
    UsedWeightAdmission,
)
from ohlryn.live.exchange.stream import MarketStreamBinding, OrderStreamBinding, _loads
from ohlryn.live.models import (
    AccountBalance,
    AccountCashFlow,
    AccountCashFlowKind,
    AccountOrderHistory,
    ExchangeExecution,
    ExchangeOrder,
    ExchangePosition,
    ExchangePositionDirection,
    ExchangePositionSide,
    FundingRate,
    MarginMode,
    ObservedCostEvent,
    OrderFill,
    OrderSide,
    OrderStatus,
    StreamType,
    TimeInForce,
)
from ohlryn.live.trace import (
    TraceStage,
    trace_current,
    trace_fold_into_parent,
    trace_span,
    traced,
)
from ohlryn.models.trade import OrderType

logger = logging.getLogger(__name__)

#: Binance rejects a query window of seven days or more, so windows stop just short.
#: One page of ``allAlgoOrders``, the most it returns.
_ALGO_HISTORY_LIMIT: Final = 1000

MAX_QUERY_WINDOW_MS: Final = int(
    (timedelta(days=7) - timedelta(milliseconds=1)).total_seconds() * 1000
)

# -1003 is an IP-level limit that must cool down without retrying. -1015 is
# too many new orders, and -1008 is server-side throttling; those can retry.
_RATE_LIMITED: Final = -1003
_IP_BAN_UNTIL: Final = re.compile(r"\bbanned until (\d{13})\b", re.IGNORECASE)
_TOO_MANY_ORDERS: Final = -1015
_THROTTLED: Final = -1008
_TIMESTAMP_OUTSIDE_WINDOW: Final = -1021
_SERVER_TIME_ENDPOINT: Final = "/fapi/v1/time"

# The IP's request weight per minute, as `exchangeInfo.rateLimits` published it
# on 2026-10-06; read from there at initialization, this is only the fallback.
# The minute is a fixed window that resets on the venue's clock.
_IP_WEIGHT_PER_MINUTE: Final = 2_400
_USED_WEIGHT_HEADER: Final = "x-mbx-used-weight-1m"
# A policy, not a venue fact: the share of that minute candle reads may use
# before they wait for the next one. The rest is left for this account's orders
# and account reads, which are never held back, and for other bots on the IP.
_CANDLE_WEIGHT_SHARE: Final = 0.8

_ORDER_NOT_FOUND: Final = -2013
_UNKNOWN_ERROR: Final = -1000
# Refusals that say the order was not created. Binance's general info puts a
# 4XX on the sender ("the issue is on the sender's side") and only a 5XX on its
# own side, where "execution may have succeeded"; each code here is a named
# request, account, or filter check from the error-code page, re-read
# 2026-10-04. A 4XX is not definitive wholesale: -4116, a duplicate client id,
# says an order with this label may already exist, and 408 is a timeout.
_DEFINITIVE_SUBMISSION_REJECTIONS: Final = frozenset(
    {
        # request: throttled, outside recvWindow, signature, malformed
        -1008, -1015, -1021, -1022, -1100, -1101, -1102, -1106,
        # request: precision, order type, side, symbol
        -1111, -1116, -1117, -1121,
        # Credential format, IP restriction, permissions
        -2014, -2015,
        # order rejected, margin, would trigger, reduce-only, leverage bracket
        -2010, -2019, -2021, -2022, -2027, -2028,
        # quantity and price filters, position side, PERCENT_PRICE, MIN_NOTIONAL
        -4003, -4005, -4013, -4014, -4023, -4024, -4061, -4131, -4164,
        # reduce-only-only and regional restrictions
        -4400, -4401, -4402,
        # account restrictions: reduce-only permission, no order permission,
        # reduce-only account
        -4087, -4088, -4189,
        # TradFi-Perps agreement not signed. Not on the error-code page (re-read
        # 2026-10-13); the code and its text -- "Please sign TradFi-Perps
        # agreement contract fapi." -- are from a refused entry on 2026-10-13,
        # and the agreement is what `POST /fapi/v1/stock/contract` signs
        # (changelog 2025-12-11). Until it is signed no order is taken.
        -4411,
    }
)  # fmt: skip
# A WAF refusal arrives as a bare 403 with no code of Binance's own.
_DEFINITIVE_SUBMISSION_STATUSES: Final = frozenset({403})
_DEFINITIVE_SUBMISSION_FAILURE_MESSAGES: Final = frozenset(
    {
        "Service Unavailable.",
        "Internal error; unable to process your request. Please try again.",
    }
)
_LEVERAGE_HAS_OPEN_ORDERS: Final = -4067
_MARGIN_TYPE_UNCHANGED: Final = -4046

_MAX_RETRIES: Final = 5

# What "you asked too often" arrives as. -1003 and -1008 are the codes; 429 and
# 418 are what a gateway answers with when the body carries no code at all, so
# both have to be read. -1015 is deliberately absent: it bounds *new orders*,
# not request weight, it is reachable only from a submission, and a caller
# skipping an observation because an order was refused would be reading one
# budget's exhaustion off the other's.
_RATE_LIMIT_STATUSES: Final = frozenset({418, 429})


# The venue's own default when a symbol publishes no MIN_NOTIONAL filter. It is
# a fallback for a missing field, not a rule this package asserts.
_DEFAULT_MIN_NOTIONAL: Final = "5.0"

_TRIGGER_PRICE_ALGO_ORDER_TYPES: Final = frozenset({"stop_market", "take_profit_market"})
# Trailing stops share the algo endpoint but use callbackRate and optional
# activatePrice from params rather than the triggerPrice contract above.
_ALGO_ORDER_TYPES: Final = _TRIGGER_PRICE_ALGO_ORDER_TYPES | {"trailing_stop_market"}
_CLIENT_ORDER_ID_PATTERN: Final = re.compile(r"^[.A-Za-z0-9_:/-]{1,36}$")
_KNOWN_ALGO_STATUSES: Final = frozenset(
    {
        "NEW",
        "WORKING",
        "TRIGGERING",
        "TRIGGERED",
        "FINISHED",
        "CANCELED",
        "CANCELLED",
        "EXPIRED",
        "REJECTED",
    }
)


def _refusal(
    code: Any,
    message: str,
    *,
    status: int | None = None,
    endpoint: str | None = None,
) -> BinanceAPIError:
    """Name a refusal by what it is about, not only by what it says.

    Deciding here rather than at each raise is what keeps the codes in one
    place: a caller upstream asks whether this was congestion by catching
    ``ExchangeRateLimited``, and never by comparing numbers.
    """

    throttled = code in (_RATE_LIMITED, _THROTTLED) or status in _RATE_LIMIT_STATUSES
    refusal = BinanceRateLimited if throttled else BinanceAPIError
    return refusal(code, message, status=status, endpoint=endpoint)


def _validate_client_order_id(value: object, field: str) -> None:
    if type(value) is not str or _CLIENT_ORDER_ID_PATTERN.fullmatch(value) is None:
        raise InvalidClientOrderIdentity(
            f"Binance {field} must be 1-36 characters using only letters, numbers, "
            "'.', ':', '/', '_', and '-'"
        )


def _algo_order_status(value: object, filled: float, original: float) -> OrderStatus | None:
    """Map algo lifecycle only as far as its execution evidence permits."""

    algo_status = str(value or "NEW")
    if algo_status not in _KNOWN_ALGO_STATUSES:
        return None
    if algo_status in {"CANCELED", "CANCELLED"}:
        return OrderStatus.CANCELED
    if algo_status == "EXPIRED":
        return OrderStatus.EXPIRED
    if algo_status == "REJECTED":
        return OrderStatus.REJECTED
    if algo_status == "FINISHED" and filled > 0:
        return (
            OrderStatus.FILLED
            if original > 0 and filled >= original - 1e-12
            else OrderStatus.PARTIALLY_FILLED
        )
    if algo_status == "TRIGGERED" and filled > 0:
        return (
            OrderStatus.FILLED
            if original > 0 and filled >= original - 1e-12
            else OrderStatus.PARTIALLY_FILLED
        )
    # Triggering creates the actual child order; it is not fill evidence.
    return OrderStatus.PENDING


def _optional_bool(value: object) -> bool | None:
    if value is True or value == "true":
        return True
    if value is False or value == "false":
        return False
    return None


def _parse_algo_order(row: Mapping[str, Any]) -> ExchangeOrder:
    """Read the conditional-order shape used by Binance's algo endpoints."""

    original = _float_field(row, "quantity", _float_field(row, "origQty"))
    filled = _float_field(row, "actualQty")
    status = _algo_order_status(row.get("algoStatus"), filled, original) or OrderStatus.PENDING
    updated = row.get("updateTime") or row.get("createTime")
    average = _float_field(row, "actualPrice") if filled > 0 else 0.0
    return ExchangeOrder(
        order_id=str(row.get("algoId", row.get("orderId", ""))),
        client_order_id=str(row.get("clientAlgoId", "")),
        symbol=str(row.get("symbol", "")),
        status=status,
        type=OrderType(str(row.get("orderType", "STOP_MARKET"))),
        side=OrderSide(str(row.get("side", "BUY"))),
        position_side=ExchangePositionSide(row.get("positionSide") or "BOTH"),
        position_side_known=row.get("positionSide") in {"BOTH", "LONG", "SHORT"},
        price=_float_field(row, "triggerPrice", _float_field(row, "price")),
        avg_price=average,
        orig_qty=original,
        exec_qty=filled,
        exec_quote=average * filled,
        time_in_force=_parse_time_in_force(row.get("timeInForce")),
        updated_at=(
            datetime.now(tz=UTC)
            if updated is None
            else datetime.fromtimestamp(int(updated) / 1000, tz=UTC)
        ),
        order_family="algo",
        actual_order_id=str(row.get("actualOrderId") or ""),
        close_position=row.get("closePosition") in (True, "true"),
        close_position_known=_optional_bool(row.get("closePosition")) is not None,
        reduce_only=_optional_bool(row.get("reduceOnly")),
        conditional_triggered=str(row.get("algoStatus")) in {"TRIGGERING", "TRIGGERED", "FINISHED"},
    )


def require_aiohttp() -> Any:
    """Return the ``aiohttp`` module, or say what to install."""

    try:
        import aiohttp
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise LiveDependencyError(
            "live exchange access needs the optional live dependency. "
            "Install it with: pip install 'ohlryn[live]'"
        ) from exc
    return aiohttp


def require_requests() -> Any:
    """Return the ``requests`` module, or say what to install."""

    try:
        import requests
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise LiveDependencyError(
            "live exchange access needs the optional live dependency. "
            "Install it with: pip install 'ohlryn[live]'"
        ) from exc
    return requests


def _float_field(data: Mapping[str, Any], key: str, default: float = 0.0) -> float:
    """Read a numeric field the venue sends as a string, tolerating absence."""

    value = data.get(key)
    if value in (None, ""):
        return default
    return float(str(value))


def _parse_time_in_force(value: Any) -> TimeInForce:
    """Normalize Binance's wire spelling into the venue-neutral contract."""

    wire_value = str(value or "GTC")
    if wire_value == "GTX":
        return TimeInForce.POST_ONLY
    return TimeInForce(wire_value)


def _time_in_force_wire(value: Any) -> str:
    """Translate the neutral post-only spelling to Binance's ``GTX``."""

    if value in (TimeInForce.POST_ONLY, "POST_ONLY", "GTX"):
        return "GTX"
    return value.value if isinstance(value, TimeInForce) else str(value)


class _VenueClock:
    """The venue's clock, as this client has synchronized to it.

    Binance resets an IP's weight on its own minute, not the host's, so the
    window a request falls in is read from the server-time offset.
    """

    def __init__(self, client: BinanceFuturesClient) -> None:
        self._client = client

    def time(self) -> float:
        # The same offset `_timestamp_ms` signs with, read without going
        # through it: that one is read once per signed attempt, and stamping
        # every request would add reads to a clock tests and callers count.
        return time.time() + self._client._time_offset_ms / 1000

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class BinanceFuturesClient(IExchange):
    """Binance USDⓈ-M futures account and order access.

    ``api_key`` and ``secret_key`` are values, injected by whoever resolved
    them. This class does not know the name of the environment variable they
    came from, which account profile selected them, or how a deployment stores
    them.

    Built without either, it reads the public market only: candles, prices and
    instrument rules. It sends no API key header and refuses every signed
    request before it leaves the process, which is what a paper run needs --
    it decides on the real market and keeps its account in its own book.
    """

    BASE_URL = "https://fapi.binance.com"
    TESTNET_URL = "https://testnet.binancefuture.com"
    REQUIRED_CREDENTIALS = ("api_key", "secret_key")
    INSTRUMENT_CATALOG_SUPPORTED = True

    def __init__(
        self,
        api_key: Secret | None = None,
        secret_key: Secret | None = None,
        testnet: bool = False,
        *,
        balance_currency: str = "USDT",
    ) -> None:
        if (api_key is None) != (secret_key is None):
            raise TypeError("api_key and secret_key are given together or not at all")
        if api_key is not None and (
            not isinstance(api_key, Secret) or not isinstance(secret_key, Secret)
        ):
            raise TypeError("api_key and secret_key must be Secret values")
        self.name = "binance"
        self.balance_currency = linear_balance_currency(balance_currency)
        self.api_key = api_key
        self.secret_key = secret_key
        self.testnet = testnet
        self.base_url = self.TESTNET_URL if testnet else self.BASE_URL

        self._session: Any = None
        self.async_session: Any = None
        self.exchange_info: dict[str, Any] = {}
        self.precisions: dict[str, dict[str, str]] = {}
        # Populated on the first get_max_leverage call. None means "never
        # fetched"; a failed fetch is not cached, so it is retried.
        self._max_leverage_cache: dict[str, int] | None = None
        self.rate_limiter: AsyncRateLimiter | None = None
        # Candle reads wait only when the venue's own count says the minute is
        # nearly spent, not at a fixed pace: a decision is waiting on them.
        self._candle_admission = UsedWeightAdmission(
            ceiling=int(_IP_WEIGHT_PER_MINUTE * _CANDLE_WEIGHT_SHARE),
            window=60.0,
            clock=_VenueClock(self),
        )
        self._rate_limit_until_ms = 0
        self._history_admission = UsedWeightAdmission(
            ceiling=int(_IP_WEIGHT_PER_MINUTE * 0.6), window=60.0, clock=_VenueClock(self)
        )
        self._history_budget = HistoryBudget(self._history_admission, _IP_WEIGHT_PER_MINUTE)
        self._history_lock = asyncio.Lock()
        self._request_admission = AsyncRequestAdmission()
        self._all_orders_fallback_alerted_symbols: set[str] = set()
        self.last_rate_limit_headers: dict[str, str] = {}
        self._time_offset_ms = 0
        self._time_sync_generation = 0
        self._last_time_sync_succeeded = False
        self._time_sync_lock = asyncio.Lock()

    # ---- transport -------------------------------------------------------

    @property
    def public_only(self) -> bool:
        """Whether this client was built without credentials."""

        return self.api_key is None

    def _headers(self) -> dict[str, str]:
        """What every request carries: the API key only when there is one."""

        headers = {"Content-Type": "application/json"}
        if self.api_key is not None:
            headers["X-MBX-APIKEY"] = self.api_key.reveal()
        return headers

    @property
    def session(self) -> Any:
        """The synchronous session, opened on first use."""

        if self._session is None:
            requests = require_requests()
            self._session = requests.Session()
            self._session.headers.update(self._headers())
        return self._session

    def _sign(self, params: dict[str, Any]) -> str:
        if self.secret_key is None:
            raise CredentialsNotGiven(
                "this Binance client was built without credentials and cannot sign a request"
            )
        query_string = urlencode(params)
        return hmac.new(
            self.secret_key.reveal().encode("utf-8"),
            query_string.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    @staticmethod
    def _local_time_ms() -> int:
        return int(time.time() * 1000)

    def _timestamp_ms(self) -> int:
        return self._local_time_ms() + self._time_offset_ms

    async def _sync_server_time(self, *, expected_generation: int | None = None) -> bool:
        """Refresh the clock offset once for concurrent timestamp refusals."""

        generation = (
            self._time_sync_generation if expected_generation is None else expected_generation
        )
        async with self._time_sync_lock:
            if generation != self._time_sync_generation:
                return self._last_time_sync_succeeded

            try:
                started_ms = self._local_time_ms()
                data = await self._request_async("GET", _SERVER_TIME_ENDPOINT)
                finished_ms = self._local_time_ms()
                midpoint_ms = (started_ms + finished_ms) // 2
                offset_ms = int(data["serverTime"]) - midpoint_ms
            except Exception:
                # A failed leader still completes this generation. Waiters must
                # share that result instead of immediately starting the same probe.
                self._last_time_sync_succeeded = False
                self._time_sync_generation += 1
                raise
            self._time_offset_ms = offset_ms
            self._last_time_sync_succeeded = True
            self._time_sync_generation += 1
            logger.info(
                "Binance server time synchronized: offset_ms=%d rtt_ms=%d generation=%d",
                self._time_offset_ms,
                finished_ms - started_ms,
                self._time_sync_generation,
            )
            return True

    def _signed_params(self, params: dict[str, Any]) -> dict[str, Any]:
        """Stamp and sign a request. Freshly timestamped for every attempt."""

        request_params = dict(params)
        request_params["timestamp"] = self._timestamp_ms()
        request_params["recvWindow"] = 5000
        request_params["signature"] = self._sign(request_params)
        return request_params

    def _record_rate_limit_headers(self, headers: Any, *, sent_at: float) -> None:
        """Remember the venue's own usage counters, and pace candle reads by them."""

        if not isinstance(headers, Mapping):
            return
        rate_headers = {
            str(key): str(value)
            for key, value in headers.items()
            if str(key).lower().startswith(("x-mbx-used-weight", "x-mbx-order-count"))
        }
        if rate_headers:
            self.last_rate_limit_headers = rate_headers
        for key, value in rate_headers.items():
            if key.lower() == _USED_WEIGHT_HEADER and value.isdigit():
                self._candle_admission.observe(int(value), sent_at=sent_at)
                self._history_admission.observe(int(value), sent_at=sent_at)

    @traced(TraceStage.EXCHANGE_REQUEST)
    async def _request_async(
        self,
        method: str,
        endpoint: str,
        params: dict[str, Any] | None = None,
        signed: bool = False,
        retry_rate_limit: bool = True,
        low_priority: bool = False,
    ) -> Any:
        """Send one request, retrying the refusals that are worth retrying.

        ``retry_rate_limit=False`` lets a caller fail fast instead of sleeping
        inside this transport. Background ledger reads additionally opt into
        the connector's explicit ``low_priority`` admission.
        """

        trace = trace_current(TraceStage.EXCHANGE_REQUEST)
        if trace is not None:
            trace["ohlryn.exchange.venue"] = "binance"
        aiohttp = require_aiohttp()
        if not self.async_session:
            self.async_session = aiohttp.ClientSession(headers=self._headers())

        url = f"{self.base_url}{endpoint}"
        params = params or {}
        history = self._history_budget.context.get() if method.upper() == "GET" else None
        if history is not None:
            cached = (
                None
                if endpoint == _SERVER_TIME_ENDPOINT
                else await history.cached(endpoint, params)
            )
            if cached is not None:
                return cached
            low_priority = True

        retry_delay_too_many_orders = 1.0
        timestamp_retry_used = False
        max_retries = 0 if endpoint == _SERVER_TIME_ENDPOINT and not signed else _MAX_RETRIES
        is_order_submission = method.upper() == "POST" and endpoint in {
            "/fapi/v1/order",
            "/fapi/v1/algoOrder",
        }

        for attempt in range(max_retries + 1):
            if int(time.time() * 1000) < self._rate_limit_until_ms:
                if trace is not None:
                    trace["error.type"] = "rate_limit"
                raise BinanceRateLimited(
                    _RATE_LIMITED,
                    f"Binance IP request limit active until {self._rate_limit_until_ms}",
                    status=429,
                    endpoint=endpoint,
                )
            if endpoint == "/fapi/v1/klines":
                await self._candle_admission.admit()
                if int(time.time() * 1000) < self._rate_limit_until_ms:
                    raise BinanceRateLimited(
                        _RATE_LIMITED,
                        f"Binance IP request limit active until {self._rate_limit_until_ms}",
                        status=429,
                        endpoint=endpoint,
                    )
            if history is not None:
                try:
                    await self._history_budget.reserve(
                        history.store, 1 if endpoint == _SERVER_TIME_ENDPOINT else 5
                    )
                except HistoryBudgetDeferred as deferral:
                    trace_fold_into_parent(
                        f"history.deferred.{deferral.reason}",
                        parent=TraceStage.SCHEDULED_WORK,
                        where=("ohlryn.scheduler.work", "account audit"),
                    )
                    raise
            # Capture the generation atomically with signing: an earlier attempt
            # may have waited while another caller completed a clock refresh.
            attempt_time_sync_generation = self._time_sync_generation
            request_params = self._signed_params(params) if signed else dict(params)
            request_url: Any = url
            transport_params: dict[str, Any] | None = request_params
            if signed:
                # aiohttp/yarl deliberately leaves some reserved characters
                # (including ``:``) unescaped when it serializes a params
                # mapping. Binance verifies the serialized query bytes, so the
                # query that was HMACed must be installed as an already-encoded
                # URL rather than independently rebuilt by the transport.
                signed_query = urlencode(request_params)
                request_url = aiohttp.client_reqrep.URL(f"{url}?{signed_query}", encoded=True)
                transport_params = None
            timestamp_error: BinanceAPIError | None = None
            request_started_at = time.monotonic()
            sent_at = self._candle_admission.now()
            try:
                async with (
                    self._history_budget.request_time(enabled=history is not None),
                    self._request_admission.slot(low_priority=low_priority),
                    exchange_response(
                        self.async_session.request(method, request_url, params=transport_params),
                        venue="binance",
                        attempt=attempt,
                    ) as (response, content),
                ):
                    self._record_rate_limit_headers(response.headers, sent_at=sent_at)
                    if response.ok:
                        try:
                            data = _loads(content)
                        except Exception as exc:
                            raise BinanceAPIError(
                                "INVALID_RESPONSE",
                                "successful response was not valid JSON",
                                status=response.status,
                                endpoint=endpoint,
                            ) from exc
                        if history is not None and endpoint != _SERVER_TIME_ENDPOINT:
                            await history.save(endpoint, params, data)
                        if trace is not None:
                            trace["ohlryn.exchange.response"] = "accepted"
                        return data

                    try:
                        data = _loads(content)
                        error_code = data.get("code", response.status)
                        error_msg = data.get("msg", "unknown error")
                    except Exception:
                        error_code = response.status
                        error_msg = content.decode("utf-8", errors="replace")

                    error = _refusal(
                        error_code,
                        error_msg,
                        status=response.status,
                        endpoint=endpoint,
                    )
                    if trace is not None:
                        trace["ohlryn.exchange.response"] = "refused"
                    if error_code == _RATE_LIMITED or response.status in _RATE_LIMIT_STATUSES:
                        if trace is not None:
                            trace["error.type"] = "rate_limit"
                        expiry = _IP_BAN_UNTIL.search(str(error_msg))
                        if expiry is not None:
                            self._rate_limit_until_ms = max(
                                self._rate_limit_until_ms, int(expiry.group(1))
                            )
                        else:
                            retry_after = response.headers.get("Retry-After", "")
                            seconds = int(retry_after) if str(retry_after).isdigit() else 60
                            self._rate_limit_until_ms = max(
                                self._rate_limit_until_ms,
                                int(time.time() * 1000) + seconds * 1000,
                            )
                        raise error

                    # The request immediately following timestamp recovery is the
                    # one bounded semantic replay. Never feed its result back into
                    # the connector's transport/application retry loop.
                    if timestamp_retry_used:
                        raise error

                    if (
                        error_code == _TIMESTAMP_OUTSIDE_WINDOW
                        and signed
                        # The approved Binance parity is read-only; signed writes surface
                        # the refusal instead of creating another semantic order attempt.
                        and method.upper() == "GET"
                        and attempt < max_retries
                    ):
                        timestamp_error = error

                    if (
                        timestamp_error is None
                        and not is_order_submission
                        and attempt < max_retries
                    ):
                        delay = None
                        if error_code == _TOO_MANY_ORDERS:
                            delay = retry_delay_too_many_orders
                            retry_delay_too_many_orders *= 2
                        elif error_code == _THROTTLED and retry_rate_limit:
                            delay = 2.0 * (2**attempt)
                        if delay is not None:
                            if history is not None:
                                raise error
                            logger.warning(
                                "binance %s refused %s, retrying in %.1fs (attempt %d/%d)",
                                error_code,
                                endpoint,
                                delay,
                                attempt + 1,
                                max_retries,
                            )
                            exchange_retry(attempt, "refused")
                            with trace_span(TraceStage.EXCHANGE_WAIT):
                                await asyncio.sleep(delay)
                            continue

                    if timestamp_error is None:
                        raise error

                # Leave the refused response context before opening the public
                # time request, including with a connector limit of one socket.
                assert timestamp_error is not None
                logger.warning(
                    "Binance timestamp rejected on %s; synchronizing and retrying the "
                    "signed read once (elapsed_ms=%.1f recv_window_ms=5000 offset_ms=%d)",
                    endpoint,
                    (time.monotonic() - request_started_at) * 1000,
                    self._time_offset_ms,
                )
                try:
                    synchronized = await self._sync_server_time(
                        expected_generation=attempt_time_sync_generation
                    )
                except HistoryReadDeferred:
                    raise
                except Exception:
                    logger.exception(
                        "failed to synchronize Binance server time after %s on %s",
                        timestamp_error.code,
                        endpoint,
                    )
                    raise timestamp_error from None
                if not synchronized:
                    raise timestamp_error
                exchange_retry(attempt, "clock_sync")
                timestamp_retry_used = True
                continue
            except (TimeoutError, aiohttp.ClientError) as exc:
                if history is not None:
                    raise HistoryReadDeferred("network_deferred") from exc
                if timestamp_retry_used or is_order_submission:
                    raise
                if attempt < max_retries:
                    retry_delay = 1.0 * (2**attempt)
                    logger.warning(
                        "connection error to %s: %s, retrying in %.1fs (attempt %d/%d)",
                        endpoint,
                        exc,
                        retry_delay,
                        attempt + 1,
                        max_retries,
                    )
                    exchange_retry(attempt, "transport")
                    with trace_span(TraceStage.EXCHANGE_WAIT):
                        await asyncio.sleep(retry_delay)
                    continue
                logger.error("connection error to %s after %d retries", endpoint, max_retries)
                raise

        raise AssertionError("unreachable: retry loop exhausted without raising")

    def _request_sync(
        self,
        method: str,
        endpoint: str,
        params: dict[str, Any] | None = None,
        signed: bool = False,
    ) -> Any:
        """A blocking request, used only to bootstrap instrument constraints."""

        url = f"{self.base_url}{endpoint}"
        request_params = self._signed_params(params or {}) if signed else dict(params or {})

        response = self.session.request(method, url, params=request_params)
        if not response.ok:
            try:
                data = _loads(response.content)
            except Exception:
                data = {"code": response.status_code, "msg": response.text}
            raise _refusal(
                data.get("code", response.status_code),
                data.get("msg", "unknown error"),
                status=response.status_code,
                endpoint=endpoint,
            )
        return _loads(response.content)

    # ---- lifecycle -------------------------------------------------------

    async def initialize(self) -> None:
        """Load instrument constraints and the account's order rate limit."""

        try:
            await self._sync_server_time()
        except Exception:
            logger.warning(
                "failed to synchronize Binance server time; using host clock",
                exc_info=True,
            )
        self._load_exchange_info()
        if self.public_only:
            # The order rate limit is the account's, read by a signed request,
            # and a client without credentials places no order to pace.
            return
        await self._init_rate_limiter()

    async def _init_rate_limiter(self) -> None:
        response = await self._request_async("GET", "/fapi/v1/rateLimit/order", signed=True)
        for resp in response:
            if resp["rateLimitType"] == "ORDERS" and resp["interval"] == "SECOND":
                interval = resp["intervalNum"]
                limit = resp["limit"]
                logger.info("rate limiter: %d orders per %ss", limit, interval)
                self.rate_limiter = AsyncRateLimiter(max_calls=limit, period=interval)
                break

        if not self.rate_limiter:
            logger.warning("no order rate limit in response, using 300/10s")
            self.rate_limiter = AsyncRateLimiter(max_calls=300, period=10.0)

    async def _order_acquire(self) -> None:
        """Take an order-rate slot, initializing the limiter if needed."""

        if self.public_only:
            raise CredentialsNotGiven(
                "this Binance client was built without credentials and places no order"
            )
        if self.rate_limiter is None:
            logger.warning("rate limiter not initialized, initializing now")
            await self.initialize()
        if self.rate_limiter:
            await self.rate_limiter.acquire()

    async def close(self) -> None:
        """Close both transports."""

        if self.async_session:
            await self.async_session.close()
            self.async_session = None
        if self._session is not None:
            self._session.close()
            self._session = None

    # ---- instrument constraints -----------------------------------------

    def _load_exchange_info(self) -> None:
        """Read every symbol's price tick, lot step and minimums.

        Values are kept as the strings the venue published. Casting a tick like
        ``0.00001`` to float and quantizing against it reintroduces the error
        the tick exists to avoid.
        """

        try:
            data = self._request_sync("GET", "/fapi/v1/exchangeInfo")
        except Exception:
            logger.exception("failed to load exchange info")
            return

        self.exchange_info = data
        for limit in data.get("rateLimits", ()):
            if (
                limit.get("rateLimitType") == "REQUEST_WEIGHT"
                and limit.get("interval") == "MINUTE"
                and limit.get("intervalNum") == 1
                and isinstance(limit.get("limit"), int)
                and limit["limit"] > 0
            ):
                self._candle_admission.ceiling = max(int(limit["limit"] * _CANDLE_WEIGHT_SHARE), 1)
                self._history_admission.ceiling = max(int(limit["limit"] * 0.6), 1)
                self._history_budget.minute_weight = max(limit["limit"] // 10, 1)
        for symbol_data in data["symbols"]:
            prec: dict[str, str] = {
                "quantity_step": "0",
                "price_tick": "0",
                "min_qty": "0",
                "min_notional": _DEFAULT_MIN_NOTIONAL,
            }
            for f in symbol_data["filters"]:
                if f["filterType"] == "LOT_SIZE":
                    prec["quantity_step"] = f["stepSize"]
                    prec["min_qty"] = f["minQty"]
                elif f["filterType"] == "PRICE_FILTER":
                    prec["price_tick"] = f["tickSize"]
                elif f["filterType"] == "MIN_NOTIONAL":
                    prec["min_notional"] = f["notional"]
            self.precisions[symbol_data["symbol"]] = prec

    def _get_precision(self, symbol: str) -> dict[str, str] | None:
        if not self.precisions:
            self._load_exchange_info()
        return self.precisions.get(self.clean_symbol(symbol))

    def get_min_order_quantity(self, symbol: str) -> float | None:
        """Smallest quantity the venue accepts, or ``None`` if unknown."""

        prec = self._get_precision(symbol)
        return float(prec["min_qty"]) if prec else None

    def get_min_notional_value(self, symbol: str) -> float | None:
        """Smallest order value the venue accepts, or ``None`` if unknown."""

        prec = self._get_precision(symbol)
        return float(prec["min_notional"]) if prec else None

    def get_price_precision(self, symbol: str) -> int | None:
        """Decimal places the price tick allows, or ``None`` if unknown."""

        precision = self._get_precision(symbol)
        if not precision:
            return None
        price_tick = str(precision["price_tick"])
        if "." in price_tick:
            return len(price_tick.split(".")[1].rstrip("0"))
        return 0

    @staticmethod
    def _round_value(value: float, tick_size: str) -> str:
        """Snap ``value`` to the nearest whole multiple of ``tick_size``."""

        tick_decimal = Decimal(tick_size)
        value_decimal = Decimal(str(value))
        ticks = (value_decimal / tick_decimal).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        rounded = ticks * tick_decimal
        # Plain decimal notation: the venue does not accept 1E-5.
        return f"{rounded:f}"

    def round_price(self, symbol: str, price: float) -> str:
        """Quantize a price to the symbol's tick."""

        precision = self._get_precision(symbol)
        if not precision:
            logger.warning("no precision for %s", symbol)
            return str(price)
        return self._round_value(price, precision["price_tick"])

    def round_amount(self, symbol: str, amount: float) -> str:
        """Floor a quantity to whole steps, reading float residue as the step it misses."""

        precision = self._get_precision(symbol)
        if not precision:
            logger.warning("no precision for %s", symbol)
            return str(amount)
        return self._floor_amount(symbol, amount, STEP_TOLERANCE)

    def round_amount_down(self, symbol: str, amount: float) -> str:
        return self._floor_amount(symbol, amount, Decimal(0))

    def _floor_amount(self, symbol: str, amount: float, tolerance: Decimal) -> str:
        precision = self._get_precision(symbol)
        if not precision or Decimal(precision["quantity_step"]) <= 0:
            raise UnsupportedOperation(f"quantity step unavailable for {symbol}")
        step = Decimal(precision["quantity_step"])
        return f"{floor_to_step(amount, step, tolerance=tolerance):f}"

    def get_all_futures_pairs(self) -> list[str]:
        """Every trading perpetual for this wallet, in Ohlryn pair spelling."""

        pairs = []
        currency = self.balance_currency
        for symbol_data in self.exchange_info.get("symbols", []):
            raw = symbol_data["symbol"]
            if not raw.endswith(currency) or symbol_data.get("marginAsset", currency) != currency:
                continue
            if symbol_data.get("status") != "TRADING":
                continue
            if symbol_data.get("contractType") != "PERPETUAL":
                continue
            pairs.append(instrument_id(raw.removesuffix(currency), currency))
        return pairs

    def get_instrument_catalog(self) -> InstrumentCatalogSnapshot:
        """Return the exchange-info snapshot loaded during initialization."""

        entries: list[InstrumentCatalogEntry] = []
        for row in self.exchange_info.get("symbols", []):
            symbol = str(row["symbol"])
            quote = str(row.get("quoteAsset") or "USDT")
            base = str(row.get("baseAsset") or symbol.removesuffix(quote))
            # Binance spells a dated contract as ``BTCUSDT_260925``; only the
            # suffix separates it from the perpetual on the same pair.
            _, _, expiry = symbol.partition("_")
            asset_class = binance_product_class(row)
            perpetual = asset_class in {"crypto", "equity", "commodity"}
            entries.append(
                InstrumentCatalogEntry(
                    instrument_id=instrument_id(base, quote, expiry),
                    venue_symbol=symbol,
                    quote=quote,
                    contract=(
                        "perpetual"
                        if perpetual
                        else "unclassified"
                        if row.get("contractType") == "PERPETUAL"
                        else str(row.get("contractType", "")).lower()
                    ),
                    asset_class=asset_class,
                    status=str(row.get("status", "unknown")).lower(),
                    currency=base,
                    settlement_currency=str(row.get("marginAsset") or quote),
                    instrument_type=("perpetual" if perpetual else None),
                    multiplier=1,
                    order_types=frozenset(
                        OrderType(value)
                        for value in row.get("orderTypes", [])
                        if value in OrderType._value2member_map_
                    ),
                    time_in_force=frozenset(
                        TimeInForce(value)
                        for value in row.get("timeInForce", [])
                        if value in TimeInForce._value2member_map_
                    ),
                )
            )
        return InstrumentCatalogSnapshot.from_entries(entries)

    def supported_time_in_force(self, order_type: OrderType) -> frozenset[TimeInForce]:
        if order_type is not OrderType.LIMIT:
            return frozenset()
        return frozenset(
            {
                TimeInForce.GTC,
                TimeInForce.IOC,
                TimeInForce.FOK,
                TimeInForce.POST_ONLY,
                TimeInForce.RPI,
            }
        )

    # ---- account ---------------------------------------------------------

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        """Set a symbol's leverage, tolerating open orders blocking it."""

        try:
            await self._request_async(
                "POST",
                "/fapi/v1/leverage",
                params={"symbol": self.clean_symbol(symbol), "leverage": leverage},
                signed=True,
            )
        except BinanceAPIError as exc:
            if exc.code == _LEVERAGE_HAS_OPEN_ORDERS:
                logger.warning("cannot change leverage for %s: open orders exist", symbol)
            else:
                raise

    async def set_leverage_strict(self, symbol: str, leverage: int) -> None:
        """Require the leverage endpoint to acknowledge the requested symbol and value."""

        response = await self._request_async(
            "POST",
            "/fapi/v1/leverage",
            params={"symbol": self.clean_symbol(symbol), "leverage": leverage},
            signed=True,
        )
        if (
            not isinstance(response, dict)
            or response.get("symbol") != self.clean_symbol(symbol)
            or type(response.get("leverage")) is not int
            or response["leverage"] != leverage
        ):
            raise ValueError("invalid Binance leverage acknowledgement")

    async def get_max_leverage(self, symbol: str) -> int | None:
        """The symbol's maximum leverage, or ``None`` when it is not known.

        The whole bracket table is fetched once and cached, because asking per
        symbol would spend IP weight the live account shares. A failed fetch is
        not cached: ``None`` means unknown, and the next call tries again.
        """

        if self.public_only:
            # The bracket table is an account read; without credentials the
            # answer is the one this method already gives for "not known".
            return None
        if self._max_leverage_cache is None:
            try:
                data = await self._request_async("GET", "/fapi/v1/leverageBracket", signed=True)
                if not isinstance(data, list):
                    raise ValueError(f"unexpected leverageBracket response: {str(data)[:200]}")
                cache: dict[str, int] = {}
                for entry in data:
                    brackets = entry.get("brackets") or []
                    if brackets:
                        cache[entry["symbol"]] = int(brackets[0]["initialLeverage"])
            except Exception as exc:
                logger.warning("failed to fetch leverageBracket: %s", exc)
                return None
            self._max_leverage_cache = cache
        return self._max_leverage_cache.get(self.clean_symbol(symbol))

    async def set_margin_mode(self, symbol: str, margin_mode: MarginMode) -> None:
        """Set a symbol's margin mode, tolerating it already being set."""

        margin_type = "ISOLATED" if margin_mode == MarginMode.ISOLATED else "CROSSED"
        try:
            await self._request_async(
                "POST",
                "/fapi/v1/marginType",
                params={"symbol": self.clean_symbol(symbol), "marginType": margin_type},
                signed=True,
            )
        except BinanceAPIError as exc:
            if exc.code in (_MARGIN_TYPE_UNCHANGED, _LEVERAGE_HAS_OPEN_ORDERS):
                logger.info("margin type %s already set for %s", margin_mode.value, symbol)
            else:
                raise

    async def get_balance(self, *, retry_rate_limit: bool = True) -> dict[str, AccountBalance]:
        """Every currency balance the account reports.

        ``used`` is derived rather than read: what Binance calls available
        already includes unrealized PnL, so committed margin is equity minus
        available.
        """

        data = await self._request_async(
            "GET", "/fapi/v2/balance", signed=True, retry_rate_limit=retry_rate_limit
        )
        balances = {}
        for b in data:
            asset = b["asset"]
            wallet_balance = Decimal(b["balance"])
            upnl = Decimal(b["crossUnPnl"])
            available_balance = Decimal(b["availableBalance"])
            total_equity = wallet_balance + upnl
            balances[asset] = AccountBalance(
                total_equity=float(total_equity),
                total=float(wallet_balance),
                free=float(available_balance),
                used=float(total_equity - available_balance),
                unrealized_pnl=float(upnl),
            )
        return balances

    @staticmethod
    def _entry_margin(avg_price: float, amount: float, leverage: float) -> float:
        """Margin committed at the entry average, not against the mark."""

        return avg_price * amount / leverage if leverage else avg_price * amount

    def _parse_position(self, p: Mapping[str, Any]) -> ExchangePosition:
        amt = float(p["positionAmt"])
        entry_price = float(p["entryPrice"])
        notional = float(p["notional"])
        margin = float(p["positionInitialMargin"])
        # The raw margin is mark-based, so it is used only to recover the
        # leverage the position was opened with.
        leverage = float(round(abs(notional / margin))) if margin > 0 else 1.0
        amount = abs(amt)
        return ExchangePosition(
            symbol=p["symbol"],
            leverage=leverage,
            mark_price=float(p["markPrice"]),
            avg_price=entry_price,
            position_side=ExchangePositionSide(p["positionSide"]),
            direction=(
                ExchangePositionDirection.LONG if amt > 0 else ExchangePositionDirection.SHORT
            ),
            position_amount=amount,
            initial_margin=self._entry_margin(entry_price, amount, leverage),
            maintenance_margin=float(p["maintMargin"]),
            unrealized_pnl=float(p["unRealizedProfit"]),
            # Cross buying power already includes PnL. Closing releases the
            # current requirement, not entry cost plus PnL. Unknown/isolated
            # collateral has no proven linear partial-close release contract.
            releasable_margin=(
                margin
                if float(p.get("isolatedWallet", "nan")) == 0
                and float(p.get("isolatedMargin", "nan")) == 0
                else None
            ),
        )

    async def get_positions(self, *, retry_rate_limit: bool = True) -> list[ExchangePosition]:
        """Every open position, in one call."""

        data = await self._request_async(
            "GET", "/fapi/v3/positionRisk", signed=True, retry_rate_limit=retry_rate_limit
        )
        return [self._parse_position(p) for p in data if float(p["positionAmt"]) != 0]

    async def get_position(self, symbol: str) -> ExchangePosition | None:
        """One symbol's position, or ``None`` when flat."""

        data = await self._request_async(
            "GET",
            "/fapi/v3/positionRisk",
            params={"symbol": self.clean_symbol(symbol)},
            signed=True,
        )
        for p in data or []:
            if float(p["positionAmt"]) != 0:
                return self._parse_position(p)
        return None

    # ---- market ----------------------------------------------------------

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        limit: int = 1000,
        since: datetime | None = None,
        *,
        adjusted: bool = True,
    ) -> pd.DataFrame:
        """Recent candles as ``date, open, high, low, close, volume``."""

        params: dict[str, Any] = {
            "symbol": self.clean_symbol(symbol),
            "interval": timeframe,
            "limit": limit,
        }
        if since:
            params["startTime"] = int(since.timestamp() * 1000)
            page_end = since + parse_timeframe(timeframe) * (limit - 1)
            params["endTime"] = int(page_end.timestamp() * 1000)

        data = await self._request_async("GET", "/fapi/v1/klines", params=params)
        df = pd.DataFrame(
            data,
            columns=[
                "open_time",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "close_time",
                "quote_asset_volume",
                "number_of_trades",
                "taker_buy_base_asset_volume",
                "taker_buy_quote_asset_volume",
                "ignore",
            ],
        )
        df["date"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
        for col in ("open", "high", "low", "close", "volume"):
            df[col] = df[col].astype(float)
        return df[["date", "open", "high", "low", "close", "volume"]]

    async def fetch_chart_candles(
        self, symbol: str, timeframe: str, *, limit: int, before: int | None
    ) -> dict:
        """One reverse chart page. Exclusive UTC-second cursor, no interval arithmetic."""
        params = {"symbol": self.clean_symbol(symbol), "interval": timeframe, "limit": limit}
        if before is not None:
            params["endTime"] = before * 1000 - 1
        raw = await self._request_async("GET", "/fapi/v1/klines", params=params)
        rows = [
            {
                "time": int(row[0]) // 1000,
                "open": float(row[1]),
                "high": float(row[2]),
                "low": float(row[3]),
                "close": float(row[4]),
                "volume": float(row[5]),
            }
            for row in raw
        ]
        # These reverse endpoints state an empty page before a cursor as a boundary.
        return {
            "candles": rows,
            "has_more": False if not rows and before is not None else None,
            "boundary_reason": "venue_history_boundary"
            if not rows and before is not None
            else "unconfirmed",
        }

    async def get_current_price(self, symbol: str) -> float:
        """Last traded price."""

        data = await self._request_async(
            "GET", "/fapi/v1/ticker/price", params={"symbol": self.clean_symbol(symbol)}
        )
        return float(data["price"])

    # ---- order parsing ---------------------------------------------------

    def _order_avg_price(self, order: Mapping[str, Any], exec_qty: float) -> float:
        avg_price = _float_field(order, "avgPrice")
        if avg_price > 0 or exec_qty <= 0:
            return avg_price
        exec_quote = _float_field(order, "cumQuote")
        return exec_quote / exec_qty if exec_quote > 0 else 0.0

    def _order_exec_quote(
        self, order: Mapping[str, Any], exec_qty: float, avg_price: float
    ) -> float:
        exec_quote = _float_field(order, "cumQuote")
        if exec_quote > 0:
            return exec_quote
        if exec_qty > 0 and avg_price > 0:
            return exec_qty * avg_price
        return 0.0

    def _parse_rest_order(self, order: Mapping[str, Any]) -> ExchangeOrder:
        exec_qty = _float_field(order, "executedQty", _float_field(order, "cumQty"))
        avg_price = self._order_avg_price(order, exec_qty)
        # A liquidation order is the venue's, typed LIQUIDATION; read as the
        # market order it is and marked, so one in a history does not fail it.
        liquidation = order["type"] == "LIQUIDATION"
        return ExchangeOrder(
            order_id=str(order["orderId"]),
            client_order_id=str(order["clientOrderId"]),
            symbol=order["symbol"],
            status=OrderStatus(order["status"]),
            type=OrderType.MARKET if liquidation else OrderType(order["type"]),
            created_by="LIQUIDATION" if liquidation else "",
            side=OrderSide(order["side"]),
            position_side=ExchangePositionSide(order.get("positionSide") or "BOTH"),
            position_side_known=order.get("positionSide") in {"BOTH", "LONG", "SHORT"},
            reduce_only=_optional_bool(order.get("reduceOnly")),
            close_position=order.get("closePosition") in (True, "true"),
            close_position_known=_optional_bool(order.get("closePosition")) is not None,
            price=_float_field(order, "price"),
            avg_price=avg_price,
            orig_qty=_float_field(order, "origQty"),
            exec_qty=exec_qty,
            exec_quote=self._order_exec_quote(order, exec_qty, avg_price),
            time_in_force=_parse_time_in_force(order.get("timeInForce")),
            updated_at=datetime.fromtimestamp(int(order["updateTime"]) / 1000, tz=UTC),
        )

    @staticmethod
    def _fills_from_trades(trades: list[Mapping[str, Any]]) -> dict[str, Any]:
        """Aggregate raw fill rows into the totals an order reports."""

        exec_quote = 0.0
        commission = 0.0
        commission_asset = ""
        fills: list[OrderFill] = []
        for trade in trades:
            qty = float(trade["qty"])
            price = float(trade["price"])
            quote_qty = _float_field(trade, "quoteQty", price * qty)
            trade_commission = _float_field(trade, "commission")
            exec_quote += quote_qty
            commission += trade_commission
            fills.append(OrderFill(qty=qty, price=price, commission=trade_commission))
            if not commission_asset:
                commission_asset = trade.get("commissionAsset", "")
        return {
            "exec_qty": quantity_total(fill.qty for fill in fills),
            "exec_quote": exec_quote,
            "commission": commission,
            "commission_asset": commission_asset,
            "fills": tuple(fills),
        }

    @staticmethod
    def _with_fills(order: ExchangeOrder, totals: Mapping[str, Any]) -> ExchangeOrder:
        """Replace an order's fill-derived figures with aggregated ones."""

        fills = totals["fills"]
        exec_qty = totals["exec_qty"]
        exec_quote = totals["exec_quote"]
        # Everything not derived from the fills -- who placed it, whether a
        # trigger fired -- is the order's own and stays.
        return replace(
            order,
            avg_price=exec_quote / exec_qty if exec_qty else 0.0,
            exec_qty=exec_qty,
            exec_quote=exec_quote,
            commission=totals["commission"],
            commission_asset=totals["commission_asset"],
            last_fill_qty=fills[-1].qty if fills else 0.0,
            last_fill_price=fills[-1].price if fills else 0.0,
            last_fill_commission=fills[-1].commission if fills else 0.0,
            fills=fills,
        )

    async def _enrich_from_user_trades(
        self,
        symbol: str,
        order: ExchangeOrder,
        *,
        raise_on_failure: bool = True,
        require_fills: bool = False,
    ) -> ExchangeOrder:
        """Fill in an order's execution figures from its actual trades.

        An acknowledgement can report a filled order with no average price, so
        an order that filled is asked about rather than believed.
        """

        if order.exec_qty <= 0:
            return order
        if order.avg_price > 0 and order.exec_quote > 0 and not require_fills:
            return order
        try:
            trades = await self._order_user_trades(symbol, order.order_id, low_priority=False)
        except Exception as exc:
            if raise_on_failure:
                raise
            logger.warning("could not enrich order %s from userTrades: %s", order.order_id, exc)
            return order

        if not trades:
            if raise_on_failure:
                raise BinanceAPIError(
                    _ORDER_NOT_FOUND,
                    f"userTrades returned no fills for order {order.order_id}",
                    endpoint="/fapi/v1/userTrades",
                )
            return order

        totals = self._fills_from_trades(trades)
        if totals["exec_qty"] <= 0:
            if raise_on_failure:
                raise BinanceAPIError(
                    _ORDER_NOT_FOUND,
                    f"userTrades returned zero-quantity fills for order {order.order_id}",
                    endpoint="/fapi/v1/userTrades",
                )
            return order
        if totals["exec_qty"] < order.exec_qty and not math.isclose(
            totals["exec_qty"], order.exec_qty, rel_tol=1e-9, abs_tol=1e-12
        ):
            if raise_on_failure:
                raise ValueError(f"incomplete Binance fills for order {order.order_id}")
            return order
        return self._with_fills(order, totals)

    # ---- orders ----------------------------------------------------------

    def _order_payload(
        self,
        symbol: str,
        side: str,
        order_type: str,
        amount: float,
        client_order_id: str | None,
        price: float | None,
        params: dict | None,
        reduce_only: bool,
    ) -> dict[str, Any]:
        """The create-order request, or the refusal that stops it before it is sent."""

        is_algo_order = order_type.lower() in _ALGO_ORDER_TYPES
        client_id_field = "clientAlgoId" if is_algo_order else "newClientOrderId"
        if params and ({"newClientOrderId", "clientAlgoId"} & params.keys()):
            raise ValueError(
                f"Binance {client_id_field} must be passed through client_order_id, not params"
            )
        if params and "reduceOnly" in params:
            raise ValueError("Binance reduceOnly must be passed through reduce_only, not params")
        if params and "quantity" in params:
            raise ValueError("Binance quantity must be passed through amount, not params")
        if client_order_id is not None:
            _validate_client_order_id(client_order_id, client_id_field)

        prec_amount = self.round_amount(symbol, amount)
        if float(prec_amount) <= 0:
            raise ValueError(
                f"order amount {amount} for {symbol} rounds to zero at the venue's step"
            )
        minimum = self.get_min_order_quantity(symbol)
        if minimum is not None and Decimal(prec_amount) < Decimal(str(minimum)):
            raise ValueError(f"order amount {prec_amount} is below minimum {minimum} for {symbol}")
        min_notional = self.get_min_notional_value(symbol)
        if (
            not reduce_only
            and price is not None
            and min_notional is not None
            and Decimal(prec_amount) * Decimal(str(price)) < Decimal(str(min_notional))
        ):
            raise ValueError(f"order value is below minimum {min_notional} for {symbol}")

        payload: dict[str, Any] = {
            "symbol": self.clean_symbol(symbol),
            "side": side.upper(),
            "type": order_type.upper(),
            "quantity": prec_amount,
        }
        if is_algo_order:
            payload["algoType"] = "CONDITIONAL"
        if reduce_only:
            payload["reduceOnly"] = "true"

        if order_type.lower() == "limit":
            if price is None:
                raise ValueError("price is required for limit orders")
            payload["price"] = self.round_price(symbol, price)
            payload["timeInForce"] = "GTC"
        elif order_type.lower() in _TRIGGER_PRICE_ALGO_ORDER_TYPES:
            if price is None:
                raise ValueError(
                    f"price (trigger price) is required for {order_type.lower()} orders"
                )
            payload["triggerPrice"] = self.round_price(symbol, price)
            if order_type.lower() == "stop_market":
                # The local SL watches the last traded price, not mark price.
                payload["workingType"] = "CONTRACT_PRICE"

        if params:
            payload.update(params)
        if client_order_id:
            payload[client_id_field] = client_order_id
        if "timeInForce" in payload:
            payload["timeInForce"] = _time_in_force_wire(payload["timeInForce"])
        return payload

    async def create_order(
        self,
        symbol: str,
        side: str,
        order_type: str,
        amount: float,
        client_order_id: str | None = None,
        price: float | None = None,
        params: dict | None = None,
        reduce_only: bool = False,
    ) -> ExchangeOrder:
        """Place an order and report it with whatever it has already filled."""

        # Nothing in `_order_payload` places an order, so whatever fails there
        # fails with nothing sent -- whichever check it was. Said as one type
        # for the whole stretch rather than message by message: a caller that
        # cannot tell this from a lost request keeps asking the venue about an
        # order it was never sent, and every order that caller owns waits
        # behind it. The client id refusal already has a type of its own.
        try:
            payload = self._order_payload(
                symbol, side, order_type, amount, client_order_id, price, params, reduce_only
            )
        except InvalidClientOrderIdentity:
            raise
        except Exception as exc:
            raise OrderNotSent(self.name, "not-sent", str(exc)) from exc
        is_algo_order = order_type.lower() in _ALGO_ORDER_TYPES
        endpoint = "/fapi/v1/algoOrder" if is_algo_order else "/fapi/v1/order"

        await self._order_acquire()
        try:
            response = await self._request_async("POST", endpoint, params=payload, signed=True)
        except BinanceAPIError as exc:
            error_type = (
                DefinitiveOrderRejection
                if exc.code in _DEFINITIVE_SUBMISSION_REJECTIONS
                or exc.message in _DEFINITIVE_SUBMISSION_FAILURE_MESSAGES
                or exc.status in _DEFINITIVE_SUBMISSION_STATUSES
                # Too many requests (-1003, 429) and an IP ban (418) are refused
                # at the gate, and so is a request this client holds back while
                # a ban it was told about is still running -- that one is never
                # sent at all.
                or isinstance(exc, ExchangeRateLimited)
                else AmbiguousOrderSubmission
            )
            raise error_type(exc.venue, exc.code, exc.message) from exc
        except Exception as exc:
            if not isinstance(exc, (TimeoutError, require_aiohttp().ClientError)):
                raise
            raise AmbiguousOrderSubmission(
                self.name,
                type(exc).__name__,
                str(exc) or "connection lost while submitting order",
            ) from exc

        try:
            if is_algo_order:
                # An algo acknowledgement has its own shape: an algoId rather than
                # an orderId, and no execution figures at all.
                algo_id = str(response.get("algoId", response.get("orderId", "")))
                acknowledged_client_id = str(response.get("clientAlgoId", ""))
                if (
                    not algo_id
                    or not acknowledged_client_id
                    or (client_order_id is not None and acknowledged_client_id != client_order_id)
                ):
                    raise ValueError(
                        "conditional order acknowledgement did not echo the submitted "
                        "clientAlgoId and a non-empty algoId"
                    )
                return ExchangeOrder(
                    order_id=algo_id,
                    client_order_id=acknowledged_client_id,
                    symbol=self.clean_symbol(symbol),
                    status=OrderStatus.PENDING,
                    type=OrderType(order_type.upper()),
                    side=OrderSide(side.upper()),
                    position_side=ExchangePositionSide.BOTH,
                    price=price or 0.0,
                    avg_price=0.0,
                    orig_qty=float(payload["quantity"]),
                    exec_qty=0.0,
                    exec_quote=0.0,
                    time_in_force=TimeInForce.GTC,
                    updated_at=datetime.now(tz=UTC),
                )

            order = self._parse_rest_order(response)
            if (
                not order.order_id
                or order.symbol != self.clean_symbol(symbol)
                or (client_order_id is not None and order.client_order_id != client_order_id)
            ):
                raise ValueError(
                    "order acknowledgement did not correlate the submitted symbol, "
                    "client order id, and a non-empty order id"
                )
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise AmbiguousOrderSubmission(
                self.name,
                "INVALID_ACK",
                f"unusable order acknowledgement: {exc}",
            ) from exc
        # A placement that succeeded is not failed by a follow-up read that
        # did not: the order exists either way.
        return await self._enrich_from_user_trades(symbol, order, raise_on_failure=False)

    async def cancel_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        """Cancel one order, identified by either id."""

        payload: dict[str, Any] = {"symbol": self.clean_symbol(symbol)}
        if order_id:
            payload["orderId"] = order_id
        elif client_order_id is not None:
            _validate_client_order_id(client_order_id, "origClientOrderId")
            payload["origClientOrderId"] = client_order_id
        else:
            raise ValueError("either order_id or client_order_id must be provided")

        response = await self._request_async(
            "DELETE", "/fapi/v1/order", params=payload, signed=True
        )
        return {"id": str(response["orderId"]), "status": "CANCELED"}

    async def cancel_algo_order(self, symbol: str, algo_id: str) -> dict[str, Any]:
        """Cancel a conditional order.

        Binance-only: conditional orders live on their own endpoint, and no
        equivalent is promised by the venue-neutral contract.
        """

        response = await self._request_async(
            "DELETE",
            "/fapi/v1/algoOrder",
            params={"algoId": algo_id},
            signed=True,
        )
        return {"id": str(response.get("algoId", algo_id)), "status": "CANCELED"}

    def market_stream(self, symbols: Sequence[str]) -> MarketStreamBinding:
        """The one-second mark-price stream name for each instrument."""

        from ohlryn.live.exchange.binance._stream import BinanceStreamManager

        return MarketStreamBinding(
            manager=BinanceStreamManager(stream_type=StreamType.FUTURES),
            mark_price_streams={
                symbol: f"{self.clean_symbol(symbol).lower()}@markPrice@1s" for symbol in symbols
            },
        )

    def order_stream(self) -> OrderStreamBinding:
        """A listen-key user data stream, which pushes without being asked.

        Refused on a rehearsal endpoint. This manager knows one websocket host
        and it is the production one, so a testnet run that opened a stream
        would be reading the live account's fills into a run trading a
        different one. Refusing costs that run its push feed and nothing else,
        because polling is what a fill is either way.
        """

        # Imported here: the stream manager needs this client to renew its
        # listen key, so a module-level import would close a circle.
        from ohlryn.live.exchange.binance._stream import BinanceStreamManager

        if self.testnet:
            raise UnsupportedOperation(
                "the Binance stream manager publishes only a production websocket host, "
                "so a testnet run reads its fills by polling"
            )
        if self.public_only:
            raise UnsupportedOperation(
                "a Binance client built without credentials has no account to stream"
            )
        return OrderStreamBinding(
            manager=BinanceStreamManager(
                stream_type=StreamType.PRIVATE,
                api_key=self.api_key,
                secret_key=self.secret_key,
            ),
            # An ordinary order and a conditional one live apart here, and
            # publish apart. A stop is the order whose lateness costs most.
            order_events=("ORDER_TRADE_UPDATE", "ALGO_UPDATE"),
        )

    async def cancel_all_open_orders(self, symbol: str) -> dict[str, Any]:
        """Cancel every open order on a symbol."""

        await self._request_async(
            "DELETE",
            "/fapi/v1/allOpenOrders",
            params={"symbol": self.clean_symbol(symbol)},
            signed=True,
        )
        return {"status": "CANCELED"}

    async def get_open_orders(
        self, symbol: str | None = None, *, retry_rate_limit: bool = True
    ) -> list[ExchangeOrder]:
        """Open orders, including conditional ones.

        Conditional orders are on a separate endpoint, so an account with a
        stop-loss resting on the exchange would otherwise report none. Both
        endpoints honour ``retry_rate_limit``: a caller that must not sleep
        cannot be made to sleep by whichever of the two is refused.
        """

        return await self._get_open_orders(symbol, strict=False, retry_rate_limit=retry_rate_limit)

    async def get_open_orders_strict(self, symbol: str | None = None) -> list[ExchangeOrder]:
        return await self._get_open_orders(symbol, strict=True)

    async def _get_open_orders(
        self, symbol: str | None, *, strict: bool, retry_rate_limit: bool = True
    ) -> list[ExchangeOrder]:
        params = {"symbol": self.clean_symbol(symbol)} if symbol else {}
        data = await self._request_async(
            "GET",
            "/fapi/v1/openOrders",
            params=params,
            signed=True,
            retry_rate_limit=retry_rate_limit,
        )
        if strict and not isinstance(data, list):
            raise ValueError("invalid Binance open order response")
        orders = [self._parse_rest_order(o) for o in data]

        try:
            algo_data = await self._request_async(
                "GET",
                "/fapi/v1/openAlgoOrders",
                params=params,
                signed=True,
                retry_rate_limit=retry_rate_limit,
            )
        except ExchangeRateLimited:
            # A book short of its conditional half because the venue was busy
            # is not a smaller book, it is an unanswered question. Reporting it
            # as an answer would say this run's own resting stops are gone.
            raise
        except Exception as exc:
            if strict:
                raise
            logger.warning("failed to fetch algo open orders: %s", exc)
            return orders

        algo_orders = (
            algo_data.get("orders", algo_data) if isinstance(algo_data, dict) else algo_data
        )
        if strict and not isinstance(algo_orders, list):
            raise ValueError("invalid Binance conditional open order response")
        for o in algo_orders:
            orders.append(_parse_algo_order(o))
        return orders

    async def get_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> ExchangeOrder | None:
        """One order with its fills, or ``None`` if the venue has no record."""

        clean_symbol = self.clean_symbol(symbol)
        params: dict[str, Any] = {"symbol": clean_symbol}
        if client_order_id is not None and _CLIENT_ORDER_ID_PATTERN.fullmatch(client_order_id):
            params["origClientOrderId"] = client_order_id
        elif order_id:
            params["orderId"] = order_id
        elif client_order_id is not None:
            _validate_client_order_id(client_order_id, "origClientOrderId")
        else:
            raise ValueError("either order_id or client_order_id must be provided")

        try:
            order = await self._request_async("GET", "/fapi/v1/order", params=params, signed=True)
        except BinanceAPIError as exc:
            if exc.code != _ORDER_NOT_FOUND:
                raise
            algo_params: dict[str, Any] = {}
            if client_order_id is not None and _CLIENT_ORDER_ID_PATTERN.fullmatch(client_order_id):
                algo_params["clientAlgoId"] = client_order_id
            elif order_id:
                algo_params["algoId"] = order_id
            else:
                return None
            try:
                algo = await self._request_async(
                    "GET", "/fapi/v1/algoOrder", params=algo_params, signed=True
                )
            except BinanceAPIError as algo_exc:
                if algo_exc.code == _ORDER_NOT_FOUND:
                    return None
                raise
            parsed_algo = _parse_algo_order(algo)
            actual_order_id = algo.get("actualOrderId")
            if actual_order_id:
                try:
                    actual = await self._request_async(
                        "GET",
                        "/fapi/v1/order",
                        params={"symbol": clean_symbol, "orderId": actual_order_id},
                        signed=True,
                    )
                except BinanceAPIError as actual_exc:
                    if actual_exc.code == _ORDER_NOT_FOUND:
                        return parsed_algo
                    raise
                parsed_actual = await self._enrich_from_user_trades(
                    symbol,
                    self._parse_rest_order(actual),
                    require_fills=True,
                )
                # Keep the algo identity for ownership and conditional cancel,
                # while taking lifecycle and cumulative fills from its child.
                return replace(
                    parsed_actual,
                    order_id=parsed_algo.order_id,
                    client_order_id=parsed_algo.client_order_id,
                    symbol=parsed_algo.symbol or parsed_actual.symbol,
                    type=parsed_algo.type,
                    side=parsed_algo.side,
                    position_side=parsed_algo.position_side,
                    price=parsed_algo.price,
                    orig_qty=parsed_algo.orig_qty,
                    conditional_triggered=parsed_algo.conditional_triggered,
                )
            return parsed_algo

        return await self._enrich_from_user_trades(
            symbol, self._parse_rest_order(order), require_fills=True
        )

    def _query_windows(
        self, start_date: datetime | None, end_date: datetime | None
    ) -> list[tuple[int | None, int | None]]:
        """Split a range into windows the venue will accept."""

        if start_date is None:
            return [(None, int(end_date.timestamp() * 1000) if end_date else None)]

        if end_date is None:
            end_date = datetime.now(tz=UTC)

        start_ms = int(start_date.timestamp() * 1000)
        end_ms = int(end_date.timestamp() * 1000)
        if end_ms <= start_ms:
            return [(start_ms, end_ms)]

        windows: list[tuple[int | None, int | None]] = []
        current_start = start_ms
        while current_start <= end_ms:
            current_end = min(end_ms, current_start + MAX_QUERY_WINDOW_MS)
            windows.append((current_start, current_end))
            current_start = current_end + 1
        return windows

    async def get_orders(
        self,
        symbol: str,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        limit: int = 500,
    ) -> list[ExchangeOrder]:
        """Historical orders, with fills recovered where the venue omits them."""

        clean_symbol = self.clean_symbol(symbol)
        result_by_id: dict[str, ExchangeOrder] = {}
        parents: dict[str, str] = {}
        parents_known = True

        for start_ms, end_ms in self._query_windows(start_date, end_date):
            window_start = _as_datetime(start_ms)
            window_end = _as_datetime(end_ms)
            params: dict[str, Any] = {"symbol": clean_symbol, "limit": limit}
            if start_ms is not None:
                params["startTime"] = start_ms
            if end_ms is not None:
                params["endTime"] = end_ms

            try:
                orders = await self._request_async(
                    "GET", "/fapi/v1/allOrders", params=params, signed=True
                )
            except BinanceAPIError as exc:
                if exc.code != _UNKNOWN_ERROR:
                    raise
                # allOrders answers -1000 for some symbols. The fills are still
                # readable, so the orders are rebuilt from them rather than lost.
                if clean_symbol not in self._all_orders_fallback_alerted_symbols:
                    self._all_orders_fallback_alerted_symbols.add(clean_symbol)
                    logger.error(
                        "binance allOrders returned -1000 for %s; using userTrades "
                        "fallback. This alert is emitted once per symbol per process.",
                        clean_symbol,
                    )
                logger.warning(
                    "binance allOrders returned -1000 for %s; falling back to userTrades",
                    clean_symbol,
                )
                # A fill row names no client id, so who placed these is unknown.
                for order in await self._orders_from_user_trades(
                    symbol, window_start, window_end, limit
                ):
                    result_by_id.setdefault(order.order_id, replace(order, authorship_known=False))
                continue

            parsed = [self._parse_rest_order(order) for order in orders]
            incomplete = [
                order
                for order in parsed
                if order.exec_qty > 0
                and order.status in (OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED)
                and (order.avg_price <= 0 or order.exec_quote <= 0)
            ]
            # One windowed read covers every incomplete order in this window;
            # asking per order would not scale to a long history.
            trade_orders_by_id: dict[str, ExchangeOrder] = {}
            if incomplete:
                trade_orders_by_id = {
                    order.order_id: order
                    for order in await self._orders_from_user_trades(
                        symbol, window_start, window_end, 1000
                    )
                }

            for order in parsed:
                merged = trade_orders_by_id.get(order.order_id)
                if merged is not None:
                    order = self._with_fills(
                        order,
                        {
                            "exec_qty": merged.exec_qty,
                            "exec_quote": merged.exec_quote,
                            "commission": merged.commission,
                            "commission_asset": merged.commission_asset,
                            "fills": merged.fills,
                        },
                    )
                result_by_id.setdefault(order.order_id, order)

            # A stop placed days before the window fires inside it: its parent
            # is looked for over the longest span the venue serves.
            window_parents = await self._fired_algo_parents(
                clean_symbol,
                None if end_ms is None else end_ms - MAX_QUERY_WINDOW_MS,
                end_ms,
            )
            if window_parents is None:
                parents_known = False
            else:
                parents.update(window_parents)

        return [
            replace(order, parent_client_order_id=parents[order.order_id])
            if order.order_id in parents
            else order
            if parents_known
            else replace(order, authorship_known=False)
            for order in result_by_id.values()
        ]

    async def _account_order_pages(
        self,
        endpoint: str,
        symbol: str,
        start: datetime,
        end: datetime,
        *,
        id_field: str,
    ) -> list[Mapping[str, Any]]:
        result: dict[str, Mapping[str, Any]] = {}
        windows = list(reversed(self._query_windows(start, end)))
        while windows:
            begin, finish = windows.pop()
            assert begin is not None and finish is not None
            rows = await self._request_async(
                "GET",
                endpoint,
                signed=True,
                retry_rate_limit=False,
                low_priority=True,
                params={"symbol": symbol, "startTime": begin, "endTime": finish, "limit": 1000},
            )
            if len(rows) >= 1000:
                # Time-filtered reads may return the newest capped set. An ID on
                # the same request is refused (-1106); subdivide instead of
                # quietly accepting a truncated history or skipping old rows.
                if begin >= finish:
                    if self._history_budget.context.get() is not None:
                        raise HistoryReadDeferred("window_saturated")
                    raise ValueError(f"binance {endpoint} history saturated at one millisecond")
                middle = (begin + finish) // 2
                windows.extend(((middle + 1, finish), (begin, middle)))
                continue
            for row in rows:
                result[str(row[id_field])] = row
        return list(result.values())

    def begin_account_order_history_batch(self) -> None:
        """Reset only the per-audit budget; all symbols share the minute budget."""

        self._history_budget.begin()

    async def get_account_order_history_resumable(
        self,
        symbol: str,
        start_date: datetime,
        end_date: datetime,
        store: HistoryStore,
        *,
        pending_order_ids: Sequence[str] = (),
    ) -> AccountOrderHistory:
        """Replay saved pages of one frozen window until all facts can be journaled."""

        async with self._history_lock:
            clean = self.clean_symbol(symbol)
            prefix = f"binance_history_v1:{clean}:"
            state = await store.get_kv(prefix + "state")
            parent_key = f"binance_history_parents_v1:{clean}"
            if state is None:
                state = {
                    "start": start_date.isoformat(),
                    "end": end_date.isoformat(),
                    "parents": await store.get_kv(parent_key),
                    "pending_order_ids": sorted(set(pending_order_ids)),
                }
                await store.set_kv(prefix + "state", state)
            if state.get("retry_after", 0) > self._history_admission.now():
                raise HistoryReadDeferred(state.get("retry_reason", "validation_cooldown"))
            # Freeze the parent baseline as well as time bounds: restarting in
            # the middle must traverse the same request graph and saved pages.
            parents = getattr(self, "_manual_algo_history", {})
            if state["parents"] is None:
                parents.pop(clean, None)
            else:
                parents[clean] = state["parents"]
            self._manual_algo_history = parents
            session = HistorySession(store, prefix)
            token = self._history_budget.context.set(session)
            try:
                end = datetime.fromisoformat(state["end"])
                result = await self.get_account_order_history(
                    symbol,
                    datetime.fromisoformat(state["start"]),
                    end,
                    pending_order_ids=state["pending_order_ids"],
                )
                return replace(result, collected_until=end)
            except BinanceAPIError as exc:
                if exc.code in {-1106, -1102, -1130}:
                    await store.set_kv(
                        prefix + "state",
                        {**state, "retry_after": self._history_admission.now() + 900},
                    )
                    raise HistoryReadDeferred(
                        f"validation_refused:{exc.code}", pages_saved=session.pages_saved
                    ) from exc
                raise
            except LowPriorityRequestDeferred as exc:
                raise HistoryReadDeferred(
                    "priority_yield", pages_saved=session.pages_saved
                ) from exc
            except HistoryReadDeferred as exc:
                exc.pages_saved = session.pages_saved
                if str(exc) == "window_saturated":
                    await store.set_kv(
                        prefix + "state",
                        {
                            **state,
                            "retry_after": self._history_admission.now() + 900,
                            "retry_reason": "window_saturated",
                        },
                    )
                raise
            except (ValueError, KeyError, TypeError) as exc:
                # A syntactically successful response may still be unusable.
                # It must be replaceable rather than replayed forever. Known
                # cumulative-fill gaps use narrower invalidation below.
                await store.delete_kv_prefix(prefix + "page:")
                await store.set_kv(
                    prefix + "state",
                    {
                        **state,
                        "retry_after": self._history_admission.now() + 60,
                        "retry_reason": "invalid_evidence",
                    },
                )
                raise HistoryReadDeferred("invalid_evidence") from exc
            finally:
                self._history_budget.context.reset(token)

    async def commit_account_order_history(self, symbol: str, store: HistoryStore) -> None:
        """Discard replay pages only after the application journals every fact."""

        await store.delete_kv_prefix(f"binance_history_v1:{self.clean_symbol(symbol)}:")

    async def get_account_order_history(
        self,
        symbol: str,
        start_date: datetime,
        end_date: datetime,
        *,
        pending_order_ids: Sequence[str] = (),
    ) -> AccountOrderHistory:
        """Complete ordinary/algo identities and actual executions in a window.

        Execution pages drive accounting, including fills of orders created
        before the window. Unknown identities remain unknown; they are never
        inferred from the net account position. Existing get_orders semantics
        stay available to connectors without this collector.
        """
        clean = self.clean_symbol(symbol)
        executions: dict[str, ExchangeExecution] = {}
        ordinary: dict[str, ExchangeOrder] = {}
        for begin, finish in self._query_windows(start_date, end_date):
            assert begin is not None and finish is not None
            for fill in await self.get_executions_window(
                symbol,
                datetime.fromtimestamp(begin / 1000, tz=UTC),
                datetime.fromtimestamp(finish / 1000, tz=UTC),
            ):
                executions[fill.execution_id] = fill
        try:
            rows = await self._account_order_pages(
                "/fapi/v1/allOrders",
                clean,
                start_date,
                end_date,
                id_field="orderId",
            )
        except BinanceAPIError as exc:
            if exc.code != _UNKNOWN_ERROR:
                raise
            rows = []
        ordinary.update((str(row["orderId"]), self._parse_rest_order(row)) for row in rows)
        touched = {fill.order_id for fill in executions.values()} | set(pending_order_ids)
        for order_id in sorted(touched - ordinary.keys()):
            # A long-resting LIMIT can fill today and be absent from allOrders'
            # creation-time window. Query its original author/type explicitly.
            raw = await self._request_async(
                "GET",
                "/fapi/v1/order",
                params={"symbol": clean, "orderId": order_id},
                signed=True,
                retry_rate_limit=False,
                low_priority=True,
            )
            ordinary[order_id] = self._parse_rest_order(raw)
        cache = getattr(self, "_manual_algo_history", {})
        known = cache.get(clean)
        algo_rows = await self._account_order_pages(
            "/fapi/v1/allAlgoOrders",
            clean,
            end_date - timedelta(days=90) if known is None else start_date,
            end_date,
            id_field="algoId",
        )
        algo_by_id = {} if known is None else dict(known)
        refreshed = {str(row["algoId"]) for row in algo_rows}
        if known is not None:
            for algo_id, row in known.items():
                if algo_id not in refreshed and row.get("algoStatus") in {
                    "NEW",
                    "WORKING",
                    "TRIGGERING",
                    "TRIGGERED",
                }:
                    current = await self._request_async(
                        "GET",
                        "/fapi/v1/algoOrder",
                        params={"symbol": clean, "algoId": algo_id},
                        signed=True,
                        retry_rate_limit=False,
                        low_priority=True,
                    )
                    algo_rows.append(current)
        algo_by_id.update((str(row["algoId"]), row) for row in algo_rows)
        cache[clean] = algo_by_id
        self._manual_algo_history = cache
        session = self._history_budget.context.get()
        if session is not None:
            await session.store.set_kv(f"binance_history_parents_v1:{clean}", algo_by_id)
        parents = {
            str(row["actualOrderId"]): row
            for row in algo_by_id.values()
            if row.get("actualOrderId") not in (None, "", 0, "0")
        }
        for order_id, parent in parents.items():
            if order_id in ordinary:
                ordinary[order_id] = replace(
                    ordinary[order_id],
                    parent_order_id=str(parent["algoId"]),
                    parent_client_order_id=str(parent.get("clientAlgoId") or ""),
                    authorship_known=bool(parent.get("clientAlgoId")),
                )
        # Full executions for each touched order establish a cumulative legacy
        # watermark even if its earliest partial predates this read window.
        for order_id in sorted(touched):
            full = await self.get_executions(symbol, order_id)
            if quantity_total(fill.amount for fill in full) + 1e-9 < ordinary[order_id].exec_qty:
                if session is not None:
                    await session.invalidate("/fapi/v1/userTrades", symbol=clean, orderId=order_id)
                    raise HistoryReadDeferred("execution_incomplete")
                raise ValueError(f"binance execution history incomplete for {clean}:{order_id}")
            for fill in full:
                if fill.executed_at is not None and fill.executed_at <= end_date:
                    executions[fill.execution_id] = fill
        return AccountOrderHistory(
            tuple(ordinary.values()) + tuple(_parse_algo_order(row) for row in algo_by_id.values()),
            tuple(executions.values()),
        )

    async def _fired_algo_parents(
        self, clean_symbol: str, start_ms: int | None, end_ms: int | None
    ) -> dict[str, str] | None:
        """The algo orders that fired in a window: the order each placed, to its client id.

        A conditional order is an algo order on Binance, and when it fires the
        venue places a separate order under its own client id (the algo
        order's ``actualOrderId``). Without this, a fired Ohlryn stop would
        read as an order someone else placed. None when the read fails, or
        when the window holds more than one page.
        """

        params: dict[str, Any] = {"symbol": clean_symbol, "limit": _ALGO_HISTORY_LIMIT}
        if start_ms is not None:
            params["startTime"] = start_ms
        if end_ms is not None:
            params["endTime"] = end_ms
        try:
            rows = await self._request_async(
                "GET", "/fapi/v1/allAlgoOrders", params=params, signed=True
            )
        except Exception:
            logger.warning(
                "binance allAlgoOrders failed for %s; fired conditional orders cannot be "
                "told apart from orders placed by hand",
                clean_symbol,
                exc_info=True,
            )
            return None
        if len(rows) >= _ALGO_HISTORY_LIMIT:
            logger.warning(
                "binance allAlgoOrders filled a page for %s; fired conditional orders in it "
                "cannot all be told apart from orders placed by hand",
                clean_symbol,
            )
            return None
        return {
            str(row["actualOrderId"]): str(row.get("clientAlgoId") or "")
            for row in rows
            if row.get("actualOrderId") not in (None, "", 0, "0")
        }

    async def _orders_from_user_trades(
        self,
        symbol: str,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        limit: int = 500,
    ) -> list[ExchangeOrder]:
        """Rebuild orders by grouping their fills, when the order read fails."""

        params: dict[str, Any] = {
            "symbol": self.clean_symbol(symbol),
            "limit": min(limit, 1000),
        }
        if start_date:
            params["startTime"] = int(start_date.timestamp() * 1000)
        if end_date:
            params["endTime"] = int(end_date.timestamp() * 1000)

        trades = await self._request_async("GET", "/fapi/v1/userTrades", params=params, signed=True)

        grouped: dict[str, list[Mapping[str, Any]]] = {}
        for trade in trades:
            grouped.setdefault(str(trade["orderId"]), []).append(trade)

        result = []
        for order_id, rows in grouped.items():
            totals = self._fills_from_trades(rows)
            first = rows[0]
            updated_at = datetime.fromtimestamp(
                max(int(row["time"]) for row in rows) / 1000, tz=UTC
            )
            result.append(
                self._with_fills(
                    ExchangeOrder(
                        order_id=order_id,
                        # No client id is recoverable from a fill row.
                        client_order_id=order_id,
                        symbol=first["symbol"],
                        status=OrderStatus.FILLED,
                        type=OrderType.MARKET,
                        side=OrderSide(first["side"]),
                        position_side=ExchangePositionSide(first.get("positionSide") or "BOTH"),
                        price=0.0,
                        avg_price=0.0,
                        orig_qty=totals["exec_qty"],
                        exec_qty=0.0,
                        exec_quote=0.0,
                        time_in_force=TimeInForce.GTC,
                        updated_at=updated_at,
                    ),
                    totals,
                )
            )
        return result

    # ---- fills and ledger ------------------------------------------------

    @staticmethod
    def _parse_user_trade(t: Mapping[str, Any]) -> ExchangeExecution:
        return ExchangeExecution(
            symbol=t["symbol"],
            order_id=str(t["orderId"]),
            # Binance documents order/trade identifiers in a symbol-scoped
            # query contract. Prefixing the symbol makes the ledger event id
            # safe for its account-runtime-wide primary key.
            execution_id=f"{t['symbol']}:{t['id']}",
            price=float(t["price"]),
            amount=float(t["qty"]),
            quote_amount=float(t["quoteQty"]),
            commission=float(t["commission"]),
            commission_asset=t["commissionAsset"],
            realized_pnl=float(t["realizedPnl"]),
            side=OrderSide(t["side"]),
            is_maker=t["maker"],
            executed_at=datetime.fromtimestamp(int(t["time"]) / 1000, tz=UTC),
        )

    async def _order_user_trades(
        self, symbol: str, order_id: str, *, low_priority: bool
    ) -> list[Mapping[str, Any]]:
        """Collect every raw fill for one order, retaining the venue cursor."""

        trades: list[Mapping[str, Any]] = []
        # Omitting fromId asks for recent trades, which could hide older fills
        # of an order whose history spans more than one page.
        from_id = 1
        first_page = True
        limit = 1000
        while True:
            params: dict[str, Any] = {
                "symbol": self.clean_symbol(symbol),
                "orderId": order_id,
                "limit": limit,
                "fromId": from_id,
            }
            rows = await self._request_async(
                "GET",
                "/fapi/v1/userTrades",
                params=params,
                signed=True,
                retry_rate_limit=not low_priority,
                low_priority=low_priority,
            )
            if not isinstance(rows, list):
                raise ValueError("incomplete Binance order execution response")
            new_rows = rows if first_page else [row for row in rows if int(row["id"]) > from_id]
            trades.extend(new_rows)
            if len(rows) < limit:
                return trades
            if not new_rows:
                raise ValueError(f"binance order executions cannot advance past id {from_id}")
            from_id = max(int(row["id"]) for row in rows)
            first_page = False

    async def get_executions(self, symbol: str, order_id: str) -> list[ExchangeExecution]:
        """Every fill against one order."""

        trades = await self._order_user_trades(symbol, order_id, low_priority=True)
        return [self._parse_user_trade(row) for row in trades]

    async def get_executions_window(
        self,
        symbol: str,
        start_date: datetime,
        end_date: datetime,
    ) -> list[ExchangeExecution]:
        """Every fill on a symbol over a window, paging by trade id.

        The documentation states ``fromId`` cannot be sent with ``startTime``
        or ``endTime``, so the first page is asked by time and every page after
        it by id. Callers keep the window within seven days.
        """

        limit = 1000
        clean_symbol = self.clean_symbol(symbol)
        end_ms = int(end_date.timestamp() * 1000)
        result: list[ExchangeExecution] = []
        from_id: int | None = None
        while True:
            if from_id is None:
                page_params: dict[str, Any] = {
                    "symbol": clean_symbol,
                    "startTime": int(start_date.timestamp() * 1000),
                    "endTime": end_ms,
                    "limit": limit,
                }
            else:
                page_params = {"symbol": clean_symbol, "fromId": from_id, "limit": limit}

            rows = await self._request_async(
                "GET",
                "/fapi/v1/userTrades",
                params=page_params,
                signed=True,
                retry_rate_limit=False,
                low_priority=True,
            )
            # ``fromId`` is inclusive, so a page after the first repeats the
            # trade the cursor names.
            new_rows = [r for r in rows if from_id is None or int(r["id"]) > from_id]
            # Later pages cannot carry ``endTime`` — the venue refuses it
            # alongside ``fromId`` — so the window's far edge is enforced here.
            # Without this, a symbol with more than one page of fills keeps
            # walking forward and returns fills from after the window.
            in_window = [r for r in new_rows if int(r["time"]) <= end_ms]
            result.extend(self._parse_user_trade(r) for r in in_window)
            if len(in_window) < len(new_rows):
                break
            if len(rows) < limit:
                break
            if not new_rows:
                # A full page holding nothing past the cursor cannot advance
                # it. Returning the pages so far would misreport an incomplete
                # venue history as a completed reconciliation.
                raise ValueError(f"binance userTrades cannot advance past id {from_id}")
            from_id = max(int(r["id"]) for r in rows)
        return result

    def _parse_funding_income(
        self, row: Mapping[str, Any], fallback_symbol: str | None
    ) -> ObservedCostEvent:
        """Normalize one income row into a signed cost.

        Binance signs funding from the account's point of view — positive when
        received. A cost ledger reads the other way, so the sign is flipped.
        """

        income = _float_field(row, "income")
        event_time_ms = int(row["time"])
        row_symbol = row.get("symbol") or fallback_symbol or ""
        event_id = str(
            row.get("tranId") or f"{row_symbol}:{event_time_ms}:{row.get('income', '0')}"
        )
        return ObservedCostEvent(
            exchange=self.name,
            symbol=row_symbol,
            event_type="funding_fee",
            event_id=event_id,
            amount=-income,
            asset=row.get("asset", self.balance_currency),
            event_time=datetime.fromtimestamp(event_time_ms / 1000, tz=UTC),
        )

    async def _funding_fee_events(
        self,
        start_date: datetime,
        end_date: datetime,
        symbol: str | None,
    ) -> list[ObservedCostEvent]:
        """Page the income ledger using the venue's current explicit page contract."""

        limit = 1000
        events: list[ObservedCostEvent] = []
        seen_ids: set[str] = set()
        page_number = 1

        while True:
            params: dict[str, Any] = {
                "incomeType": "FUNDING_FEE",
                "startTime": int(start_date.timestamp() * 1000),
                "endTime": int(end_date.timestamp() * 1000),
                "page": page_number,
                "limit": limit,
            }
            if symbol is not None:
                params["symbol"] = symbol
            rows = await self._request_async(
                "GET",
                "/fapi/v1/income",
                params=params,
                signed=True,
                retry_rate_limit=False,
                low_priority=True,
            )
            page = [self._parse_funding_income(row, symbol) for row in rows]
            fresh = [event for event in page if event.event_id not in seen_ids]
            events.extend(fresh)
            seen_ids.update(event.event_id for event in fresh)

            if len(rows) < limit or not fresh:
                break
            page_number += 1
        return events

    async def get_funding_rates(
        self, symbol: str, start_date: datetime, end_date: datetime
    ) -> list[FundingRate]:
        """Settled rates from the public ``fundingRate`` history, oldest first.

        Unsigned: the history is the market's, readable without an account.
        ``markPrice`` is the price each rate settled against; an older row
        that predates the field reports none.
        """

        venue_symbol = self.clean_symbol(symbol)
        rates: list[FundingRate] = []
        cursor = int(start_date.timestamp() * 1000)
        end_ms = int(end_date.timestamp() * 1000)
        while cursor <= end_ms:
            rows = await self._request_async(
                "GET",
                "/fapi/v1/fundingRate",
                params={
                    "symbol": venue_symbol,
                    "startTime": cursor,
                    "endTime": end_ms,
                    "limit": 1000,
                },
                retry_rate_limit=False,
                low_priority=True,
            )
            if not isinstance(rows, list):
                raise ValueError(f"unexpected fundingRate response: {str(rows)[:200]}")
            for row in rows:
                mark = row.get("markPrice")
                rates.append(
                    FundingRate(
                        symbol=venue_symbol,
                        rate=float(row["fundingRate"]),
                        funding_time=datetime.fromtimestamp(int(row["fundingTime"]) / 1000, tz=UTC),
                        mark_price=float(mark) if mark not in (None, "") else None,
                    )
                )
            if len(rows) < 1000:
                break
            cursor = int(rows[-1]["fundingTime"]) + 1
        return rates

    async def get_funding_fee_events(
        self,
        symbol: str,
        start_date: datetime,
        end_date: datetime,
    ) -> list[ObservedCostEvent]:
        """One symbol's funding ledger, signed as costs."""

        return await self._funding_fee_events(start_date, end_date, self.clean_symbol(symbol))

    async def get_account_funding_fee_events(
        self,
        start_date: datetime,
        end_date: datetime,
    ) -> list[ObservedCostEvent]:
        """The whole account's funding ledger, signed as costs.

        ``symbol`` is optional on this endpoint and it costs weight 30, so a
        reconcile covering many pairs asks once and distributes by row symbol
        rather than paying that weight per pair.
        """

        return await self._funding_fee_events(start_date, end_date, None)

    async def get_account_cash_flows(
        self,
        start_date: datetime,
        end_date: datetime,
    ) -> list[AccountCashFlow]:
        """Futures-wallet transfers, signed by direction and stripped of raw rows."""

        limit = 1000
        flows: list[AccountCashFlow] = []
        seen: set[str] = set()
        page_number = 1
        while True:
            rows = await self._request_async(
                "GET",
                "/fapi/v1/income",
                params={
                    "incomeType": "TRANSFER",
                    "startTime": int(start_date.timestamp() * 1000),
                    "endTime": int(end_date.timestamp() * 1000),
                    "page": page_number,
                    "limit": limit,
                },
                signed=True,
                retry_rate_limit=False,
                low_priority=True,
            )
            fresh = 0
            for row in rows:
                amount = _float_field(row, "income")
                if amount == 0:
                    continue
                event_time_ms = int(row["time"])
                event_id = str(
                    row.get("tranId") or f"transfer:{event_time_ms}:{row.get('asset', '')}:{amount}"
                )
                if event_id in seen:
                    continue
                seen.add(event_id)
                fresh += 1
                flows.append(
                    AccountCashFlow(
                        exchange=self.name,
                        event_id=event_id,
                        kind=(
                            AccountCashFlowKind.DEPOSIT
                            if amount > 0
                            else AccountCashFlowKind.WITHDRAWAL
                        ),
                        amount=abs(amount),
                        asset=str(row.get("asset") or self.balance_currency),
                        event_time=datetime.fromtimestamp(event_time_ms / 1000, tz=UTC),
                    )
                )
            if len(rows) < limit or fresh == 0:
                break
            page_number += 1
        return flows


def _as_datetime(ms: int | None) -> datetime | None:
    """A millisecond timestamp as an aware datetime, passing ``None`` through."""

    return None if ms is None else datetime.fromtimestamp(ms / 1000, tz=UTC)


__all__ = [
    "MAX_QUERY_WINDOW_MS",
    "BinanceFuturesClient",
    "require_aiohttp",
    "require_requests",
]
