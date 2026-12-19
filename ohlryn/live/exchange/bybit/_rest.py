"""Bybit V5 linear futures over REST.

Checked against the official V5 documentation and client on 2026-08-28.
Bybit reports application errors in a successful HTTP response, signs GET
query strings differently from POST JSON bodies, and paginates with opaque
cursor tokens. An explicit ``10002`` is an authentication-window refusal, so
the same signed payload may be retried once with synchronized server time and
a fresh signature. Those are protocol rules here, not incidental
implementation details.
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
from ohlryn.linear_perpetuals import bybit_symbol, linear_balance_currency
from ohlryn.live._quantity import quantity_total
from ohlryn.live.catalog import (
    InstrumentCatalogEntry,
    InstrumentCatalogSnapshot,
    instrument_id,
)
from ohlryn.live.credentials import Secret
from ohlryn.live.errors import (
    AmbiguousOrderSubmission,
    BybitAPIError,
    BybitRateLimited,
    CredentialsNotGiven,
    DefinitiveOrderRejection,
    InvalidClientOrderIdentity,
    LiveDependencyError,
    LiveError,
    OrderNotSent,
)
from ohlryn.live.exchange._trace import exchange_response, exchange_retry
from ohlryn.live.exchange.base import (
    STEP_TOLERANCE,
    IExchange,
    UnsupportedOperation,
    floor_to_step,
)
from ohlryn.live.exchange.rate_limit import (
    SYSTEM_PACING_CLOCK,
    AsyncRateLimiter,
    AsyncRequestAdmission,
    PacingClock,
)
from ohlryn.live.exchange.stream import MarketStreamBinding, OrderStreamBinding, _dumps, _loads
from ohlryn.live.models import (
    AccountBalance,
    AccountCashFlow,
    AccountCashFlowKind,
    ExchangeExecution,
    ExchangeOrder,
    ExchangePosition,
    ExchangePositionDirection,
    ExchangePositionSide,
    FundingRate,
    MarginMode,
    ObservedCostEvent,
    OrderSide,
    OrderStatus,
    StreamType,
    TimeInForce,
)
from ohlryn.live.trace import TraceStage, trace_current, trace_span, traced
from ohlryn.models.trade import OrderType

logger = logging.getLogger(__name__)

_MAX_RETRIES: Final = 5
_RATE_LIMITED: Final = 10006
# Bybit says "too often" twice: once as a code in an answered request, and once
# as an HTTP refusal that never reaches the body. 429 means only that, so it
# needs no corroboration -- and it must not ask for any, because a gateway
# answering it writes prose rather than Bybit's error envelope, leaving nothing
# for a message test to match. 403 is different: Bybit uses it for an IP asking
# too fast *and* for a genuinely forbidden request, so there the message is
# what separates them.
_TOO_MANY_REQUESTS: Final = 429
_FORBIDDEN: Final = 403
_RATE_LIMIT_MESSAGES: Final = ("access too frequent", "too many visits")
_SERVER_ERRORS: Final = frozenset({10016})
_TIMESTAMP_OUTSIDE_WINDOW: Final = 10002
_SERVER_TIME_ENDPOINT: Final = "/v5/market/time"
_CANDLE_ENDPOINT: Final = "/v5/market/kline"
_ORDER_NOT_FOUND: Final = 110001
_LEVERAGE_UNCHANGED: Final = 110043
# Refusals that say the order was not created, from the V5 error-code page
# re-read 2026-10-04: request, key, permission, region and IP checks, then
# balance, quantity, trigger and notional checks on the order itself. Left out
# on purpose: 10000 and 10016 (server timeout and error), 10014 and 110072 (a
# duplicate request or label, so one may already exist), 110079 (still
# processing).
_DEFINITIVE_SUBMISSION_REJECTIONS: Final = frozenset(
    {
        10001, 10002, 10003, 10004, 10005, 10006, 10007, 10009, 10010,
        10018, 10024, 10027, 10029,
        110003, 110004, 110006, 110007, 110009, 110012, 110017, 110020,
        110023, 110040, 110057, 110092, 110093, 110094, 110095, 110096,
        # Account and product restrictions, re-read 2026-10-13: trading terms
        # not agreed (110123, 110125), a cooling-off period (110124), and a
        # product not offered in the account's region (110132).
        110123, 110124, 110125, 110132,
        # An agreement not signed. Not on the error-code page (re-read
        # 2026-10-13); seen refusing an entry on 2026-10-13 with "You must sign
        # the required agreement", which `POST /v5/user/agreement` signs.
        110126,
    }
)  # fmt: skip
_CLIENT_ORDER_ID_PATTERN: Final = re.compile(r"^[A-Za-z0-9_-]{1,36}$")
_CONDITIONAL_MARKET_TRIGGER_DIRECTIONS: Final = {
    ("stop_market", "buy"): 1,
    ("stop_market", "sell"): 2,
    ("take_profit_market", "buy"): 2,
    ("take_profit_market", "sell"): 1,
}
_CONDITIONAL_MARKET_ORDER_TYPES: Final = frozenset(
    order_type for order_type, _side in _CONDITIONAL_MARKET_TRIGGER_DIRECTIONS
)


def _validate_client_order_id(value: object) -> None:
    if type(value) is not str or _CLIENT_ORDER_ID_PATTERN.fullmatch(value) is None:
        raise InvalidClientOrderIdentity(
            "Bybit orderLinkId must be 1-36 characters using only letters, numbers, '_', and '-'"
        )


def require_aiohttp() -> Any:
    """Return aiohttp, or name the optional extra that provides it."""

    try:
        import aiohttp
    except ImportError as exc:  # pragma: no cover - only without the live extra
        raise LiveDependencyError(
            "live exchange access needs the optional live dependency. "
            "Install it with: pip install 'ohlryn[live]'"
        ) from exc
    return aiohttp


def require_requests() -> Any:
    """Return requests, or name the optional extra that provides it."""

    try:
        import requests
    except ImportError as exc:  # pragma: no cover - only without the live extra
        raise LiveDependencyError(
            "live exchange access needs the optional live dependency. "
            "Install it with: pip install 'ohlryn[live]'"
        ) from exc
    return requests


def _float(value: Any, default: float = 0.0) -> float:
    return default if value in (None, "") else float(value)


def _order_status(value: str) -> OrderStatus:
    """Normalize documented Bybit order states without a misleading catch-all."""

    mapping = {
        "New": OrderStatus.PENDING,
        "Untriggered": OrderStatus.PENDING,
        "PartiallyFilled": OrderStatus.PARTIALLY_FILLED,
        "Filled": OrderStatus.FILLED,
        "Cancelled": OrderStatus.CANCELED,
        "Rejected": OrderStatus.REJECTED,
        "Deactivated": OrderStatus.CANCELED,
        # Bybit documents this as the instantaneous transition from an
        # untriggered conditional order to New, not as evidence of a fill.
        "Triggered": OrderStatus.PENDING,
    }
    try:
        return mapping[value]
    except KeyError as exc:
        raise ValueError(f"unknown Bybit order status: {value}") from exc


def _time_in_force(value: str | None) -> TimeInForce:
    if value == "PostOnly":
        return TimeInForce.POST_ONLY
    return TimeInForce((value or "GTC").upper())


def _time_in_force_wire(value: Any) -> str:
    """Translate the neutral spelling to Bybit's create-order wire value."""

    if value == "PostOnly":
        return "PostOnly"
    normalized = value if isinstance(value, TimeInForce) else TimeInForce(str(value).upper())
    if normalized is TimeInForce.GTE_GTC:
        raise ValueError("GTE_GTC is a Binance observation value, unsupported for Bybit orders")
    if normalized is TimeInForce.POST_ONLY:
        return "PostOnly"
    return normalized.value


def _position_side(position_idx: Any) -> ExchangePositionSide:
    """Read Bybit's position slot rather than deriving it from order direction."""

    index = int(position_idx or 0)
    if index == 0:
        return ExchangePositionSide.BOTH
    if index == 1:
        return ExchangePositionSide.LONG
    if index == 2:
        return ExchangePositionSide.SHORT
    raise ValueError(f"unknown Bybit positionIdx: {position_idx}")


def _position_direction(side: Any) -> ExchangePositionDirection:
    """Read the position direction independently of its position-mode slot."""

    if side == "Buy":
        return ExchangePositionDirection.LONG
    if side == "Sell":
        return ExchangePositionDirection.SHORT
    raise ValueError(f"unknown Bybit position side: {side}")


def _fee_detail(value: Any) -> tuple[float, str]:
    if not isinstance(value, Mapping) or not value:
        return 0.0, ""
    asset, amount = next(iter(value.items()))
    if len(value) > 1:
        logger.warning("multiple commission assets reported; using %s", asset)
    return float(amount), str(asset)


class BybitFuturesClient(IExchange):
    """Bybit V5 linear futures account and order access.

    Built without credentials, it reads the public market only and refuses
    every signed request before it leaves the process.
    """

    BASE_URL = "https://api.bybit.com"
    REQUIRED_CREDENTIALS = ("api_key", "secret_key")
    INSTRUMENT_CATALOG_SUPPORTED = True

    def clean_symbol(self, symbol: str) -> str:
        return bybit_symbol(symbol)

    def __init__(
        self,
        api_key: Secret | None = None,
        secret_key: Secret | None = None,
        *,
        balance_currency: str = "USDT",
    ) -> None:
        if (api_key is None) != (secret_key is None):
            raise TypeError("api_key and secret_key are given together or not at all")
        if api_key is not None and (
            not isinstance(api_key, Secret) or not isinstance(secret_key, Secret)
        ):
            raise TypeError("api_key and secret_key must be Secret values")
        self.name = "bybit"
        self.balance_currency = linear_balance_currency(balance_currency)
        self.api_key = api_key
        self.secret_key = secret_key
        self._session: Any = None
        self.async_session: Any = None
        self.price_filters: dict[str, dict[str, str]] = {}
        self.lot_size_filters: dict[str, dict[str, str]] = {}
        self.instrument_info: dict[str, dict[str, Any]] = {}
        self.last_rate_limit_headers: dict[str, str] = {}
        self.rate_limiter = AsyncRateLimiter(max_calls=10, period=1.0)
        self._request_admission = AsyncRequestAdmission()
        # Candle reads are not paced ahead of time: the public endpoint carries
        # no usage header to pace by, and a fixed pace delays the decision the
        # reads are for. A refusal is the signal instead, and it holds every
        # candle read -- not only the refused one -- until its back-off ends,
        # so reads side by side do not keep walking into the same refusal.
        self._candle_pacing: PacingClock = SYSTEM_PACING_CLOCK
        self._candle_cooldown_until = 0.0
        self._time_offset_ms = 0
        self._time_sync_generation = 0
        self._last_time_sync_succeeded = False
        self._time_sync_lock = asyncio.Lock()

    @property
    def session(self) -> Any:
        if self._session is None:
            self._session = require_requests().Session()
        return self._session

    @property
    def public_only(self) -> bool:
        """Whether this client was built without credentials."""

        return self.api_key is None

    def _sign(self, payload: str, timestamp: str, recv_window: str) -> str:
        if self.api_key is None or self.secret_key is None:
            raise CredentialsNotGiven(
                "this Bybit client was built without credentials and cannot sign a request"
            )
        origin = f"{timestamp}{self.api_key.reveal()}{recv_window}{payload}"
        return hmac.new(
            self.secret_key.reveal().encode(), origin.encode(), hashlib.sha256
        ).hexdigest()

    @staticmethod
    def _local_time_ms() -> int:
        return int(time.time() * 1000)

    def _timestamp_ms(self) -> int:
        return self._local_time_ms() + self._time_offset_ms

    @staticmethod
    def _server_time_ms(data: Mapping[str, Any]) -> int:
        if "time" in data:
            return int(data["time"])
        result = data.get("result", {})
        if isinstance(result, Mapping):
            if "timeNano" in result:
                return int(result["timeNano"]) // 1_000_000
            if "timeSecond" in result:
                return int(result["timeSecond"]) * 1000
        raise ValueError("Bybit server time response is missing a timestamp")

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
                offset_ms = self._server_time_ms(data) - midpoint_ms
            except Exception:
                self._last_time_sync_succeeded = False
                self._time_sync_generation += 1
                raise
            self._time_offset_ms = offset_ms
            self._last_time_sync_succeeded = True
            self._time_sync_generation += 1
            logger.info(
                "Bybit server time synchronized: offset_ms=%d rtt_ms=%d generation=%d",
                self._time_offset_ms,
                finished_ms - started_ms,
                self._time_sync_generation,
            )
            return True

    def _record_rate_limit_headers(self, headers: Any) -> None:
        if not isinstance(headers, Mapping):
            return
        values = {
            str(key): str(value)
            for key, value in headers.items()
            if str(key).lower().startswith("x-bapi-limit")
        }
        if values:
            self.last_rate_limit_headers = values

    def _request_parts(
        self,
        method: str,
        params: dict[str, Any],
        signed: bool,
        *,
        query_payload: str | None = None,
    ) -> tuple[dict[str, str], dict[str, Any] | None, str | None]:
        timestamp = str(self._timestamp_ms()) if signed else ""
        recv_window = "5000"
        headers = {"Content-Type": "application/json"}
        query: dict[str, Any] | None = None
        body: str | None = None
        if method == "GET":
            query = dict(sorted(params.items())) if signed else params
            payload = query_payload if query_payload is not None else urlencode(query)
        else:
            body = _dumps(params)
            payload = body
        if signed:
            signature = self._sign(payload, timestamp, recv_window)
            assert self.api_key is not None  # `_sign` refuses a client without one
            headers.update(
                {
                    "X-BAPI-API-KEY": self.api_key.reveal(),
                    "X-BAPI-TIMESTAMP": timestamp,
                    "X-BAPI-RECV-WINDOW": recv_window,
                    "X-BAPI-SIGN": signature,
                }
            )
        return headers, query, body

    @staticmethod
    def _error(data: Mapping[str, Any], status: int, endpoint: str) -> BybitAPIError:
        """Name a refusal by what it is about, not only by what it says.

        Deciding here rather than at each raise is what keeps the codes in one
        place: a caller upstream asks whether this was congestion by catching
        ``ExchangeRateLimited``, and never by comparing numbers.
        """

        code = data.get("retCode", status)
        message = str(data.get("retMsg", "Unknown error"))
        lowered = message.lower()
        throttled = (
            code == _RATE_LIMITED
            or status == _TOO_MANY_REQUESTS
            or (status == _FORBIDDEN and any(phrase in lowered for phrase in _RATE_LIMIT_MESSAGES))
        )
        refusal = BybitRateLimited if throttled else BybitAPIError
        return refusal(code, message, status=status, endpoint=endpoint)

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
        trace = trace_current(TraceStage.EXCHANGE_REQUEST)
        if trace is not None:
            trace["ohlryn.exchange.venue"] = "bybit"
        aiohttp = require_aiohttp()
        if self.async_session is None:
            self.async_session = aiohttp.ClientSession()
        request_params = params or {}
        rate_delay = 1.0
        timestamp_retry_used = False
        max_retries = 0 if endpoint == _SERVER_TIME_ENDPOINT and not signed else _MAX_RETRIES
        is_order_submission = method.upper() == "POST" and endpoint == "/v5/order/create"
        is_candle_read = endpoint == _CANDLE_ENDPOINT
        for attempt in range(max_retries + 1):
            if is_candle_read:
                await self._wait_out_candle_cooldown()
            attempt_time_sync_generation = self._time_sync_generation
            query_params = dict(sorted(request_params.items())) if signed else request_params
            query_payload = None
            if method == "GET" and signed:
                query_payload = (
                    aiohttp.client_reqrep.URL(self.BASE_URL)
                    .with_query(query_params)
                    .raw_query_string
                )
            headers, query, body = self._request_parts(
                method,
                request_params,
                signed,
                query_payload=query_payload,
            )
            timestamp_error: BybitAPIError | None = None
            request_started_at = time.monotonic()
            try:
                async with (
                    self._request_admission.slot(low_priority=low_priority),
                    exchange_response(
                        self.async_session.request(
                            method,
                            f"{self.BASE_URL}{endpoint}",
                            params=query,
                            data=body,
                            headers=headers,
                        ),
                        venue="bybit",
                        attempt=attempt,
                    ) as (response, content),
                ):
                    self._record_rate_limit_headers(response.headers)
                    try:
                        data = _loads(content)
                    except Exception:
                        data = {
                            "retCode": response.status,
                            "retMsg": content.decode(errors="replace"),
                        }
                    code = int(data.get("retCode", 0))
                    if trace is not None:
                        trace["ohlryn.exchange.response"] = (
                            "accepted" if response.ok and code == 0 else "refused"
                        )
                    if response.ok and code == 0:
                        return data
                    error = self._error(data, response.status, endpoint)
                    if response.status == 403:
                        raise error
                    if timestamp_retry_used:
                        raise error
                    if code == _TIMESTAMP_OUTSIDE_WINDOW and signed and attempt < max_retries:
                        timestamp_error = error
                    retryable = code == _RATE_LIMITED or code in _SERVER_ERRORS
                    candle_refused = is_candle_read and code == _RATE_LIMITED
                    if candle_refused:
                        # Every candle read waits this out at the top of its
                        # next attempt -- this one, and any other, including
                        # after this one has given up.
                        self._candle_cooldown_until = max(
                            self._candle_cooldown_until, self._candle_pacing.time() + rate_delay
                        )
                    if code == _RATE_LIMITED and not retry_rate_limit:
                        if trace is not None:
                            trace["error.type"] = "rate_limit"
                        raise error
                    if (
                        timestamp_error is None
                        and retryable
                        and not is_order_submission
                        and attempt < max_retries
                    ):
                        delay = rate_delay if code == _RATE_LIMITED else float(2**attempt)
                        logger.warning(
                            "Bybit API error %s on %s; retrying in %.1fs (%d/%d)",
                            code,
                            endpoint,
                            delay,
                            attempt + 1,
                            max_retries,
                        )
                        exchange_retry(
                            attempt, "rate_limit" if code == _RATE_LIMITED else "refused"
                        )
                        if not candle_refused:
                            with trace_span(TraceStage.EXCHANGE_WAIT):
                                await asyncio.sleep(delay)
                        if code == _RATE_LIMITED:
                            rate_delay *= 2
                        continue
                    if timestamp_error is None:
                        raise error

                assert timestamp_error is not None
                logger.warning(
                    "Bybit timestamp rejected on %s %s; synchronizing and retrying once "
                    "(elapsed_ms=%.1f recv_window_ms=5000 offset_ms=%d)",
                    method.upper(),
                    endpoint,
                    (time.monotonic() - request_started_at) * 1000,
                    self._time_offset_ms,
                )
                try:
                    synchronized = await self._sync_server_time(
                        expected_generation=attempt_time_sync_generation
                    )
                except Exception:
                    logger.exception(
                        "failed to synchronize Bybit server time after %s on %s",
                        timestamp_error.code,
                        endpoint,
                    )
                    raise timestamp_error from None
                if not synchronized:
                    raise timestamp_error
                # Existing write callers acquire before their first attempt; the
                # bounded semantic replay is another venue request and needs a slot.
                if method.upper() != "GET":
                    await self.rate_limiter.acquire()
                exchange_retry(attempt, "clock_sync")
                timestamp_retry_used = True
                continue
            except (aiohttp.ClientError, TimeoutError):
                if timestamp_retry_used or is_order_submission or attempt >= max_retries:
                    raise
                exchange_retry(attempt, "transport")
                with trace_span(TraceStage.EXCHANGE_WAIT):
                    await asyncio.sleep(float(2**attempt))
        raise AssertionError("unreachable")

    async def _wait_out_candle_cooldown(self) -> None:
        while (remaining := self._candle_cooldown_until - self._candle_pacing.time()) > 0:
            with trace_span(TraceStage.EXCHANGE_WAIT):
                await self._candle_pacing.sleep(remaining)

    def _request_sync(
        self,
        method: str,
        endpoint: str,
        params: dict[str, Any] | None = None,
        signed: bool = False,
    ) -> Any:
        headers, query, body = self._request_parts(method, params or {}, signed)
        response = self.session.request(
            method,
            f"{self.BASE_URL}{endpoint}",
            params=query,
            data=body,
            headers=headers,
        )
        try:
            data = _loads(response.content)
        except Exception:
            data = {"retCode": response.status_code, "retMsg": response.text}
        if not response.ok or int(data.get("retCode", 0)) != 0:
            raise self._error(data, response.status_code, endpoint)
        return data

    async def initialize(self) -> None:
        try:
            await self._sync_server_time()
        except Exception:
            logger.warning(
                "failed to synchronize Bybit server time; using host clock",
                exc_info=True,
            )
        self._load_exchange_info()

    async def close(self) -> None:
        if self.async_session is not None:
            await self.async_session.close()
            self.async_session = None
        if self._session is not None:
            self._session.close()
            self._session = None

    def _load_exchange_info(self) -> None:
        params: dict[str, Any] = {"category": "linear", "limit": 1000}
        cursor: str | None = None
        try:
            while True:
                page_params = dict(params)
                if cursor:
                    page_params["cursor"] = cursor
                response = self._request_sync(
                    "GET", "/v5/market/instruments-info", params=page_params
                )
                result = response["result"]
                for item in result.get("list", []):
                    self.price_filters[item["symbol"]] = item["priceFilter"]
                    self.lot_size_filters[item["symbol"]] = item["lotSizeFilter"]
                    self.instrument_info[item["symbol"]] = dict(item)
                cursor = result.get("nextPageCursor") or None
                if not cursor:
                    return
        except Exception:
            logger.exception("failed to load Bybit instrument info")

    def _price_filter(self, symbol: str) -> dict[str, str] | None:
        if not self.price_filters:
            self._load_exchange_info()
        return self.price_filters.get(self.clean_symbol(symbol))

    def _lot_filter(self, symbol: str) -> dict[str, str] | None:
        if not self.lot_size_filters:
            self._load_exchange_info()
        return self.lot_size_filters.get(self.clean_symbol(symbol))

    def get_price_precision(self, symbol: str) -> int | None:
        price_filter = self._price_filter(symbol)
        if not price_filter:
            return None
        tick = str(price_filter["tickSize"])
        return len(tick.split(".")[1]) if "." in tick else 0

    def get_min_order_quantity(self, symbol: str) -> float | None:
        lot_filter = self._lot_filter(symbol)
        return float(lot_filter["minOrderQty"]) if lot_filter else None

    def get_min_notional_value(self, symbol: str) -> float | None:
        lot_filter = self._lot_filter(symbol)
        return float(lot_filter.get("minNotionalValue", 0)) if lot_filter else None

    def get_instrument_catalog(self) -> InstrumentCatalogSnapshot:
        """Return the paginated instrument snapshot loaded during initialization."""

        entries: list[InstrumentCatalogEntry] = []
        for symbol, row in self.instrument_info.items():
            quote = str(row.get("quoteCoin") or "USDT")
            base = str(row.get("baseCoin") or symbol.removesuffix(quote))
            contract_type = str(row.get("contractType", ""))
            # Bybit spells a dated contract as ``BTCUSDT-25SEP26``; only the
            # suffix separates it from the perpetual on the same pair.
            _, _, expiry = symbol.partition("-")
            entries.append(
                InstrumentCatalogEntry(
                    instrument_id=instrument_id(base, quote, expiry),
                    venue_symbol=symbol,
                    quote=quote,
                    contract=(
                        "perpetual"
                        if contract_type in {"LinearPerpetual", "InversePerpetual"}
                        else contract_type.lower()
                    ),
                    status=str(row.get("status", "unknown")).lower(),
                    currency=base,
                    settlement_currency=str(row.get("settleCoin") or quote),
                    instrument_type=(
                        "perpetual"
                        if contract_type in {"LinearPerpetual", "InversePerpetual"}
                        else None
                    ),
                    multiplier=1,
                    order_types=frozenset({OrderType.MARKET, OrderType.LIMIT}),
                    time_in_force=frozenset(
                        {
                            TimeInForce.GTC,
                            TimeInForce.IOC,
                            TimeInForce.FOK,
                            TimeInForce.POST_ONLY,
                            TimeInForce.RPI,
                        }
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

    @staticmethod
    def _round_value(value: float, tick: str) -> str:
        tick_decimal = Decimal(tick)
        ticks = (Decimal(str(value)) / tick_decimal).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        return str(ticks * tick_decimal)

    def round_price(self, symbol: str, price: float) -> str:
        price_filter = self._price_filter(symbol)
        if not price_filter:
            raise ValueError(f"price filter not found for symbol: {symbol}")
        return self._round_value(price, price_filter["tickSize"])

    def round_amount(self, symbol: str, amount: float) -> str:
        """Floor a quantity to whole steps, reading float residue as the step it misses."""

        lot_filter = self._lot_filter(symbol)
        if not lot_filter:
            raise ValueError(f"lot size filter not found for symbol: {symbol}")
        return self._floor_amount(symbol, amount, STEP_TOLERANCE)

    def round_amount_down(self, symbol: str, amount: float) -> str:
        return self._floor_amount(symbol, amount, Decimal(0))

    def _floor_amount(self, symbol: str, amount: float, tolerance: Decimal) -> str:
        lot_filter = self._lot_filter(symbol)
        if not lot_filter or Decimal(lot_filter["qtyStep"]) <= 0:
            raise UnsupportedOperation(f"quantity step unavailable for {symbol}")
        step = Decimal(lot_filter["qtyStep"])
        return f"{floor_to_step(amount, step, tolerance=tolerance):f}"

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        try:
            await self._request_async(
                "POST",
                "/v5/position/set-leverage",
                params={
                    "category": "linear",
                    "symbol": self.clean_symbol(symbol),
                    "buyLeverage": str(leverage),
                    "sellLeverage": str(leverage),
                },
                signed=True,
            )
        except BybitAPIError as exc:
            if exc.code != _LEVERAGE_UNCHANGED:
                raise

    async def set_leverage_strict(self, symbol: str, leverage: int) -> None:
        """V5 confirms both sides, with 110043 meaning this value is already set."""

        try:
            response = await self._request_async(
                "POST",
                "/v5/position/set-leverage",
                params={
                    "category": "linear",
                    "symbol": self.clean_symbol(symbol),
                    "buyLeverage": str(leverage),
                    "sellLeverage": str(leverage),
                },
                signed=True,
            )
        except BybitAPIError as exc:
            if exc.code == _LEVERAGE_UNCHANGED:
                return
            raise
        if (
            not isinstance(response, Mapping)
            or type(response.get("retCode")) is not int
            or response["retCode"] != 0
        ):
            raise ValueError("invalid Bybit leverage acknowledgement")

    async def set_margin_mode(self, symbol: str, margin_mode: MarginMode) -> None:
        """Refuse a symbol-scoped operation Bybit UTA cannot truthfully perform.

        The old symbol endpoint is abandoned for UTA 2.0. The current endpoint
        changes the account dimension, so calling it from this symbol-scoped
        interface would silently affect unrelated positions.
        """

        raise UnsupportedOperation(
            "bybit does not support symbol-scoped margin mode; UTA margin mode is account-wide"
        )

    async def ensure_margin_mode(self, symbols: Sequence[str], margin_mode: MarginMode) -> None:
        """Read UTA margin mode once for the batch, without changing the account."""

        if not symbols:
            return
        response = await self._request_async("GET", "/v5/account/info", signed=True)
        if (
            not isinstance(response, Mapping)
            or type(response.get("retCode")) is not int
            or response["retCode"] != 0
        ):
            raise LiveError("bybit account margin mode unavailable: invalid account info response")
        result = response.get("result")
        if not isinstance(result, Mapping):
            raise LiveError("bybit account margin mode unavailable: invalid account info result")
        status = result.get("unifiedMarginStatus")
        if type(status) is not int or status not in {3, 4, 5, 6}:
            raise UnsupportedOperation(
                "bybit account margin assurance requires a known UTA account"
            )
        observed = result.get("marginMode")
        if not isinstance(observed, str) or observed not in {
            "REGULAR_MARGIN",
            "ISOLATED_MARGIN",
            "PORTFOLIO_MARGIN",
        }:
            raise LiveError("bybit account margin mode unavailable: missing or unknown marginMode")
        expected = {
            MarginMode.CROSS: "REGULAR_MARGIN",
            MarginMode.ISOLATED: "ISOLATED_MARGIN",
        }[margin_mode]
        if observed != expected:
            raise LiveError(
                f"bybit account margin mode mismatch: requested {margin_mode.value}; "
                "account-wide changes require separate operator action"
            )

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        limit: int = 1000,
        since: datetime | None = None,
        *,
        adjusted: bool = True,
    ) -> pd.DataFrame:
        intervals = {
            "1m": "1",
            "3m": "3",
            "5m": "5",
            "15m": "15",
            "30m": "30",
            "1h": "60",
            "2h": "120",
            "4h": "240",
            "6h": "360",
            "12h": "720",
            "1d": "D",
            "1w": "W",
            "1M": "M",
        }
        params: dict[str, Any] = {
            "category": "linear",
            "symbol": self.clean_symbol(symbol),
            "interval": intervals.get(timeframe, timeframe),
            "limit": limit,
        }
        if since:
            params["start"] = int(since.timestamp() * 1000)
            page_end = since + parse_timeframe(timeframe) * (limit - 1)
            params["end"] = int(page_end.timestamp() * 1000)
        response = await self._request_async("GET", "/v5/market/kline", params=params)
        rows = list(reversed(response["result"]["list"]))
        return pd.DataFrame(
            [
                {
                    "date": pd.to_datetime(int(row[0]), unit="ms", utc=True),
                    "open": float(row[1]),
                    "high": float(row[2]),
                    "low": float(row[3]),
                    "close": float(row[4]),
                    "volume": float(row[5]),
                }
                for row in rows
            ]
        )

    async def fetch_chart_candles(
        self, symbol: str, timeframe: str, *, limit: int, before: int | None
    ) -> dict:
        """One reverse chart page. Exclusive UTC-second cursor, no interval arithmetic."""
        intervals = {
            "1m": "1",
            "3m": "3",
            "5m": "5",
            "15m": "15",
            "30m": "30",
            "1h": "60",
            "2h": "120",
            "4h": "240",
            "6h": "360",
            "12h": "720",
            "1d": "D",
            "1w": "W",
            "1M": "M",
        }
        params = {
            "category": "linear",
            "symbol": self.clean_symbol(symbol),
            "interval": intervals[timeframe],
            "limit": limit,
        }
        if before is not None:
            params["end"] = before * 1000 - 1
        response = await self._request_async("GET", "/v5/market/kline", params=params)
        raw = response["result"]["list"]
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
        response = await self._request_async(
            "GET",
            "/v5/market/tickers",
            params={"category": "linear", "symbol": self.clean_symbol(symbol)},
        )
        return float(response["result"]["list"][0]["lastPrice"])

    @staticmethod
    def _parse_position(row: Mapping[str, Any]) -> ExchangePosition:
        leverage = _float(row.get("leverage"), 0)
        average = _float(row.get("avgPrice"))
        size = _float(row.get("size"))
        return ExchangePosition(
            symbol=str(row["symbol"]),
            leverage=leverage,
            mark_price=_float(row.get("markPrice")),
            avg_price=average,
            position_side=_position_side(row.get("positionIdx")),
            direction=_position_direction(row.get("side")),
            position_amount=size,
            initial_margin=average * size / leverage if leverage else average * size,
            maintenance_margin=_float(row.get("positionMM")),
            unrealized_pnl=_float(row.get("unrealisedPnl")),
        )

    async def get_positions(self, *, retry_rate_limit: bool = True) -> list[ExchangePosition]:
        positions: list[ExchangePosition] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {
                "category": "linear",
                "settleCoin": self.balance_currency,
                "limit": 200,
            }
            if cursor:
                params["cursor"] = cursor
            response = await self._request_async(
                "GET",
                "/v5/position/list",
                params=params,
                signed=True,
                retry_rate_limit=retry_rate_limit,
            )
            result = response["result"]
            positions.extend(
                self._parse_position(row)
                for row in result.get("list", [])
                if _float(row.get("size")) != 0
            )
            cursor = result.get("nextPageCursor") or None
            if not cursor:
                return positions

    async def get_position(self, symbol: str) -> ExchangePosition | None:
        clean = self.clean_symbol(symbol)
        return next(
            (position for position in await self.get_positions() if position.symbol == clean),
            None,
        )

    async def get_balance(self, *, retry_rate_limit: bool = True) -> dict[str, AccountBalance]:
        response = await self._request_async(
            "GET",
            "/v5/account/wallet-balance",
            params={"accountType": "UNIFIED"},
            signed=True,
            retry_rate_limit=retry_rate_limit,
        )
        balances: dict[str, AccountBalance] = {}
        accounts = response["result"].get("list", [])
        if not accounts:
            return balances
        for row in accounts[0].get("coin", []):
            equity = _float(row.get("equity"))
            position_margin = _float(row.get("totalPositionIM"))
            order_margin = _float(row.get("totalOrderIM"))
            balances[str(row["coin"])] = AccountBalance(
                total_equity=equity,
                total=_float(row.get("walletBalance")),
                free=equity - position_margin - order_margin,
                used=position_margin + order_margin,
                unrealized_pnl=_float(row.get("unrealisedPnl")),
            )
        return balances

    @staticmethod
    def _parse_order(row: Mapping[str, Any]) -> ExchangeOrder:
        commission, commission_asset = _fee_detail(row.get("cumFeeDetail"))
        side = OrderSide(str(row["side"]).upper())
        order_type = OrderType(str(row["orderType"]).upper())
        venue_status = str(row["orderStatus"])
        executed_quantity = _float(row.get("cumExecQty"))
        price = _float(row.get("price"))
        trigger_price = _float(row.get("triggerPrice"))
        if order_type is OrderType.MARKET and trigger_price > 0:
            direction = int(row.get("triggerDirection") or 0)
            if direction in (1, 2):
                stop_direction = _CONDITIONAL_MARKET_TRIGGER_DIRECTIONS[
                    ("stop_market", side.value.lower())
                ]
                order_type = (
                    OrderType.STOP_MARKET
                    if direction == stop_direction
                    else OrderType.TAKE_PROFIT_MARKET
                )
            else:
                stop_order_type = str(row.get("stopOrderType") or "")
                if stop_order_type in ("StopLoss", "PartialStopLoss"):
                    order_type = OrderType.STOP_MARKET
                elif stop_order_type in ("TakeProfit", "PartialTakeProfit"):
                    order_type = OrderType.TAKE_PROFIT_MARKET
                else:
                    raise LiveError(
                        "Bybit conditional market order lacks a known trigger direction"
                    )
            price = trigger_price
        return ExchangeOrder(
            order_id=str(row["orderId"]),
            client_order_id=str(row.get("orderLinkId") or ""),
            symbol=str(row["symbol"]),
            status=_order_status(venue_status),
            type=order_type,
            side=side,
            position_side=_position_side(row.get("positionIdx")),
            price=price,
            avg_price=_float(row.get("avgPrice")),
            orig_qty=_float(row.get("qty")),
            exec_qty=executed_quantity,
            exec_quote=_float(row.get("cumExecValue")),
            time_in_force=_time_in_force(row.get("timeInForce")),
            updated_at=datetime.fromtimestamp(int(row["updatedTime"]) / 1000, tz=UTC),
            commission=commission,
            commission_asset=commission_asset,
            created_by=str(row.get("createType") or ""),
            conditional_triggered=(
                order_type in {OrderType.STOP_MARKET, OrderType.TAKE_PROFIT_MARKET}
                and (
                    venue_status in {"Triggered", "New", "PartiallyFilled", "Filled"}
                    or executed_quantity > 0
                )
            ),
        )

    async def get_open_orders(
        self, symbol: str | None = None, *, retry_rate_limit: bool = True
    ) -> list[ExchangeOrder]:
        return await self._get_open_orders(symbol, strict=False, retry_rate_limit=retry_rate_limit)

    async def get_open_orders_strict(self, symbol: str | None = None) -> list[ExchangeOrder]:
        return await self._get_open_orders(symbol, strict=True)

    async def _get_open_orders(
        self, symbol: str | None, *, strict: bool, retry_rate_limit: bool = True
    ) -> list[ExchangeOrder]:
        params: dict[str, Any] = {"category": "linear", "openOnly": 0, "limit": 50}
        if symbol:
            params["symbol"] = self.clean_symbol(symbol)
        else:
            params["settleCoin"] = self.balance_currency
        orders: list[ExchangeOrder] = []
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            page_params = dict(params)
            if cursor:
                page_params["cursor"] = cursor
            response = await self._request_async(
                "GET",
                "/v5/order/realtime",
                params=page_params,
                signed=True,
                retry_rate_limit=retry_rate_limit,
            )
            if strict and (
                not isinstance(response, Mapping)
                or type(response.get("retCode")) is not int
                or response["retCode"] != 0
                or not isinstance(response.get("result"), Mapping)
                or not isinstance(response["result"].get("list"), list)
                or not isinstance(response["result"].get("nextPageCursor"), str)
            ):
                raise ValueError("incomplete Bybit open order response")
            result = response["result"]
            orders.extend(self._parse_order(row) for row in result.get("list", []))
            cursor = result.get("nextPageCursor") or None
            if not cursor:
                return orders
            if strict and cursor in seen:
                raise ValueError("repeated Bybit open order cursor")
            seen.add(cursor)

    def validate_order(self, symbol: str, amount: float, price: float | None = None) -> None:
        lot_filter = self._lot_filter(symbol)
        if not lot_filter:
            raise ValueError(f"lot size filter not found for symbol: {symbol}")
        minimum = float(lot_filter.get("minOrderQty", 0))
        if amount < minimum:
            raise ValueError(f"order amount {amount} is below minimum {minimum} for {symbol}")
        min_notional = float(lot_filter.get("minNotionalValue", 0))
        if price is not None and amount * price < min_notional:
            raise ValueError(
                f"order value {amount * price} is below minimum {min_notional} for {symbol}"
            )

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
    ) -> tuple[dict[str, Any], TimeInForce]:
        """The create-order request, or the refusal that stops it before it is sent."""

        order_type_key = order_type.lower()
        side_key = side.lower()
        if params and "orderLinkId" in params:
            raise ValueError("Bybit orderLinkId must be passed through client_order_id, not params")
        if params and "reduceOnly" in params:
            raise ValueError("Bybit reduceOnly must be passed through reduce_only, not params")
        if params and "qty" in params:
            raise ValueError("Bybit qty must be passed through amount, not params")
        if client_order_id is not None:
            _validate_client_order_id(client_order_id)
        quantity = self.round_amount(symbol, amount)
        if float(quantity) <= 0:
            raise ValueError(
                f"order amount {amount} for {symbol} rounds to zero at the venue's step"
            )
        # A closing order is not held to the minimum notional value, only to the
        # minimum quantity (Bybit's futures trading rules), as on Binance.
        self.validate_order(symbol, float(quantity), None if reduce_only else price)
        payload: dict[str, Any] = {
            "category": "linear",
            "symbol": self.clean_symbol(symbol),
            "side": side_key.capitalize(),
            "orderType": order_type_key.capitalize(),
            "qty": quantity,
        }
        if reduce_only:
            payload["reduceOnly"] = True
        if order_type_key == "limit":
            if price is None:
                raise ValueError("price is required for limit orders")
            payload.update({"price": self.round_price(symbol, price), "timeInForce": "GTC"})
        elif order_type_key in _CONDITIONAL_MARKET_ORDER_TYPES:
            if side_key not in {"buy", "sell"}:
                raise ValueError("Bybit conditional order side must be buy or sell")
            if price is None:
                raise ValueError(f"price is required for {order_type_key} orders")
            payload.update(
                {
                    "orderType": "Market",
                    "triggerPrice": self.round_price(symbol, price),
                    "triggerDirection": _CONDITIONAL_MARKET_TRIGGER_DIRECTIONS[
                        (order_type_key, side_key)
                    ],
                }
            )
            if order_type_key == "stop_market":
                # Match the local stop's last-traded-price trigger.
                payload["triggerBy"] = "LastPrice"
        if params:
            payload.update(params)
        if client_order_id:
            payload["orderLinkId"] = client_order_id
        if "timeInForce" in payload:
            payload["timeInForce"] = _time_in_force_wire(payload["timeInForce"])
            tif = _time_in_force(payload["timeInForce"])
        else:
            tif = TimeInForce.IOC
        return payload, tif

    @traced(TraceStage.EXCHANGE_OPERATION)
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
        # Nothing in `_order_payload` places an order, so whatever fails there
        # fails with nothing sent. See the Binance connector's `create_order`.
        try:
            payload, tif = self._order_payload(
                symbol, side, order_type, amount, client_order_id, price, params, reduce_only
            )
        except InvalidClientOrderIdentity:
            raise
        except Exception as exc:
            raise OrderNotSent(self.name, "not-sent", str(exc)) from exc
        await self.rate_limiter.acquire()
        try:
            response = await self._request_async(
                "POST", "/v5/order/create", params=payload, signed=True
            )
        except BybitAPIError as exc:
            error_type = (
                DefinitiveOrderRejection
                if exc.code in _DEFINITIVE_SUBMISSION_REJECTIONS
                # 403 is "forbidden request" and 429 "system level frequency
                # protection": both turned away before the order was taken.
                or exc.status in {_FORBIDDEN, _TOO_MANY_REQUESTS}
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
            result = response["result"]
            order_id = result["orderId"]
            acknowledged_client_id = str(result.get("orderLinkId") or "")
            if order_id in {None, ""} or (
                client_order_id is not None and acknowledged_client_id != client_order_id
            ):
                raise ValueError(
                    "order acknowledgement did not echo the submitted orderLinkId and a "
                    "non-empty orderId"
                )
            return ExchangeOrder(
                order_id=str(order_id),
                client_order_id=acknowledged_client_id,
                symbol=self.clean_symbol(symbol),
                status=OrderStatus.PENDING,
                type=OrderType(order_type.upper()),
                side=OrderSide(side.upper()),
                position_side=_position_side(payload.get("positionIdx")),
                price=price or 0.0,
                avg_price=0.0,
                orig_qty=float(payload["qty"]),
                exec_qty=0.0,
                exec_quote=0.0,
                time_in_force=tif,
                updated_at=datetime.fromtimestamp(int(response["time"]) / 1000, tz=UTC),
            )
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise AmbiguousOrderSubmission(
                self.name,
                "INVALID_ACK",
                f"unusable order acknowledgement: {exc}",
            ) from exc

    @traced(TraceStage.EXCHANGE_OPERATION)
    async def cancel_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"category": "linear", "symbol": self.clean_symbol(symbol)}
        if order_id:
            payload["orderId"] = order_id
        elif client_order_id is not None:
            _validate_client_order_id(client_order_id)
            payload["orderLinkId"] = client_order_id
        else:
            raise ValueError("either order_id or client_order_id must be provided")
        await self.rate_limiter.acquire()
        response = await self._request_async(
            "POST", "/v5/order/cancel", params=payload, signed=True
        )
        return {
            "id": str(response["result"].get("orderId") or order_id or ""),
            "status": "CANCELED",
        }

    def market_stream(self, symbols: Sequence[str]) -> MarketStreamBinding:
        """The public linear ticker topic, one per instrument."""

        from ohlryn.live.exchange.bybit._stream import BybitStreamManager

        return MarketStreamBinding(
            manager=BybitStreamManager(stream_type=StreamType.FUTURES),
            mark_price_streams={
                symbol: f"tickers.{self.clean_symbol(symbol).upper()}" for symbol in symbols
            },
        )

    def order_stream(self) -> OrderStreamBinding:
        """The V5 private stream, which sends a topic only once it is asked for."""

        from ohlryn.live.exchange.bybit._stream import BybitStreamManager

        if self.public_only:
            raise UnsupportedOperation(
                "a Bybit client built without credentials has no account to stream"
            )
        return OrderStreamBinding(
            manager=BybitStreamManager(
                stream_type=StreamType.PRIVATE,
                api_key=self.api_key,
                secret_key=self.secret_key,
            ),
            order_events=("order",),
            subscriptions=("order",),
        )

    @traced(TraceStage.EXCHANGE_OPERATION)
    async def cancel_all_open_orders(self, symbol: str) -> dict[str, Any]:
        await self.rate_limiter.acquire()
        await self._request_async(
            "POST",
            "/v5/order/cancel-all",
            params={"category": "linear", "symbol": self.clean_symbol(symbol)},
            signed=True,
        )
        return {"status": "CANCELED"}

    async def get_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> ExchangeOrder | None:
        params: dict[str, Any] = {"category": "linear", "symbol": self.clean_symbol(symbol)}
        if order_id:
            params["orderId"] = order_id
        elif client_order_id is not None:
            _validate_client_order_id(client_order_id)
            params["orderLinkId"] = client_order_id
        else:
            raise ValueError("either order_id or client_order_id must be provided")
        rows: list[Mapping[str, Any]] = []
        for endpoint in ("/v5/order/history", "/v5/order/realtime"):
            try:
                response = await self._request_async("GET", endpoint, params=params, signed=True)
            except BybitAPIError as exc:
                if exc.code == _ORDER_NOT_FOUND:
                    continue
                raise
            # A lookup names one order, and the venue sends a cursor alongside
            # that one row anyway (captured from /v5/order/realtime). Only a
            # cursor beside more than one row can mean a page was left unread.
            if (
                not isinstance(response, Mapping)
                or not isinstance(response.get("result"), Mapping)
                or not isinstance(response["result"].get("list"), list)
                or (
                    response["result"].get("nextPageCursor") and len(response["result"]["list"]) > 1
                )
            ):
                raise ValueError("incomplete Bybit order lookup response")
            for row in response["result"]["list"]:
                if (order_id and str(row.get("orderId")) != str(order_id)) or (
                    not order_id
                    and client_order_id is not None
                    and row.get("orderLinkId") != client_order_id
                ):
                    raise ValueError("Bybit order lookup identity disagrees with the request")
            rows.extend(response["result"]["list"])
        if not rows:
            return None
        candidates = [self._parse_order(row) for row in rows]
        terminal = {
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.EXPIRED,
            OrderStatus.EXPIRED_IN_MATCH,
            OrderStatus.REJECTED,
        }
        order = max(
            candidates,
            key=lambda order: (
                order.exec_qty,
                order.status in terminal,
                order.updated_at,
            ),
        )
        if order.exec_qty <= 0:
            return order
        if order.exec_quote > 0 and order.avg_price > 0:
            return order
        if order.exec_quote > 0:
            return replace(order, avg_price=order.exec_quote / order.exec_qty)
        if order.avg_price > 0:
            return replace(order, exec_quote=order.avg_price * order.exec_qty)
        executions = await self._execution_list(
            {
                "category": "linear",
                "symbol": self.clean_symbol(symbol),
                "orderId": order.order_id,
                "limit": 100,
            },
            low_priority=False,
        )
        if any(execution.order_id != order.order_id for execution in executions):
            raise ValueError("Bybit execution lookup identity disagrees with the order")
        quantity = quantity_total(execution.amount for execution in executions)
        quote = sum(execution.quote_amount for execution in executions)
        if (
            quantity < order.exec_qty
            and not math.isclose(quantity, order.exec_qty, rel_tol=1e-9, abs_tol=1e-12)
        ) or quote <= 0:
            raise ValueError(f"incomplete Bybit fills for order {order.order_id}")
        return replace(
            order,
            exec_qty=quantity,
            exec_quote=quote,
            avg_price=quote / quantity,
            commission=sum(execution.commission for execution in executions),
            commission_asset=next(
                (
                    execution.commission_asset
                    for execution in executions
                    if execution.commission_asset
                ),
                "",
            ),
        )

    async def get_orders(
        self,
        symbol: str,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        limit: int = 500,
    ) -> list[ExchangeOrder]:
        if limit <= 0:
            return []

        windows: list[tuple[int | None, int | None]] = []
        if start_date is None:
            windows.append((None, int(end_date.timestamp() * 1000) if end_date else None))
        else:
            start_ms = int(start_date.timestamp() * 1000)
            end_ms = int((end_date or datetime.now(tz=UTC)).timestamp() * 1000)
            if end_ms <= start_ms:
                windows.append((start_ms, end_ms))
            else:
                seven_days_ms = int(timedelta(days=7).total_seconds() * 1000)
                while start_ms <= end_ms:
                    window_end = min(end_ms, start_ms + seven_days_ms)
                    windows.append((start_ms, window_end))
                    start_ms = window_end + 1

        orders: list[ExchangeOrder] = []
        for window_start_ms, window_end_ms in windows:
            cursor: str | None = None
            seen: set[str] = set()
            while len(orders) < limit:
                params: dict[str, Any] = {
                    "category": "linear",
                    "symbol": self.clean_symbol(symbol),
                    "limit": min(50, limit - len(orders)),
                }
                if window_start_ms is not None:
                    params["startTime"] = window_start_ms
                if window_end_ms is not None:
                    params["endTime"] = window_end_ms
                if cursor:
                    params["cursor"] = cursor
                response = await self._request_async(
                    "GET", "/v5/order/history", params=params, signed=True
                )
                if (
                    not isinstance(response, Mapping)
                    or not isinstance(response.get("result"), Mapping)
                    or not isinstance(response["result"].get("list"), list)
                    or not isinstance(response["result"].get("nextPageCursor"), str)
                ):
                    raise ValueError("incomplete Bybit order history response")
                result = response["result"]
                orders.extend(self._parse_order(row) for row in result["list"])
                cursor = result["nextPageCursor"] or None
                if not cursor:
                    break
                if cursor in seen:
                    raise ValueError("repeated Bybit order history cursor")
                seen.add(cursor)
            if len(orders) >= limit:
                break
        return orders[:limit]

    @staticmethod
    def _parse_execution(row: Mapping[str, Any]) -> ExchangeExecution:
        return ExchangeExecution(
            symbol=str(row["symbol"]),
            order_id=str(row["orderId"]),
            execution_id=str(row["execId"]),
            price=float(row["execPrice"]),
            amount=float(row["execQty"]),
            quote_amount=float(row["execValue"]),
            commission=float(row["execFee"]),
            commission_asset=str(row.get("feeCurrency") or ""),
            realized_pnl=None,
            side=OrderSide(str(row["side"]).upper()),
            is_maker=bool(row["isMaker"]),
        )

    async def _execution_list(
        self, base_params: dict[str, Any], *, low_priority: bool = True
    ) -> list[ExchangeExecution]:
        executions: dict[str, ExchangeExecution] = {}
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            params = dict(base_params)
            if cursor:
                params["cursor"] = cursor
            response = await self._request_async(
                "GET",
                "/v5/execution/list",
                params=params,
                signed=True,
                retry_rate_limit=not low_priority,
                low_priority=low_priority,
            )
            if (
                not isinstance(response, Mapping)
                or not isinstance(response.get("result"), Mapping)
                or not isinstance(response["result"].get("list"), list)
                or not isinstance(response["result"].get("nextPageCursor"), str)
            ):
                raise ValueError("incomplete Bybit execution response")
            result = response["result"]
            for row in result["list"]:
                execution = self._parse_execution(row)
                earlier = executions.get(execution.execution_id)
                if earlier is not None and earlier != execution:
                    raise ValueError("conflicting Bybit execution ID across pages")
                executions.setdefault(execution.execution_id, execution)
            cursor = result["nextPageCursor"] or None
            if not cursor:
                return list(executions.values())
            if cursor in seen:
                raise ValueError("repeated Bybit execution cursor")
            seen.add(cursor)

    async def get_executions(self, symbol: str, order_id: str) -> list[ExchangeExecution]:
        return await self._execution_list(
            {
                "category": "linear",
                "symbol": self.clean_symbol(symbol),
                "orderId": order_id,
                "limit": 100,
            }
        )

    async def get_executions_window(
        self, symbol: str, start_date: datetime, end_date: datetime
    ) -> list[ExchangeExecution]:
        return await self._execution_list(
            {
                "category": "linear",
                "symbol": self.clean_symbol(symbol),
                "startTime": int(start_date.timestamp() * 1000),
                "endTime": int(end_date.timestamp() * 1000),
                "execType": "Trade",
                "limit": 100,
            }
        )

    async def _funding_events(
        self, start_date: datetime, end_date: datetime, symbol: str | None
    ) -> list[ObservedCostEvent]:
        events: list[ObservedCostEvent] = []
        window_start = start_date
        while window_start < end_date:
            window_end = min(window_start + timedelta(days=7), end_date)
            cursor: str | None = None
            while True:
                params: dict[str, Any] = {
                    "accountType": "UNIFIED",
                    "category": "linear",
                    "currency": self.balance_currency,
                    "type": "SETTLEMENT",
                    "startTime": int(window_start.timestamp() * 1000),
                    "endTime": int(window_end.timestamp() * 1000),
                    "limit": 50,
                }
                if cursor:
                    params["cursor"] = cursor
                response = await self._request_async(
                    "GET",
                    "/v5/account/transaction-log",
                    params=params,
                    signed=True,
                    retry_rate_limit=False,
                    low_priority=True,
                )
                result = response.get("result", {})
                for row in result.get("list", []):
                    row_symbol = str(row.get("symbol") or symbol or "")
                    if symbol is not None and row_symbol != symbol:
                        continue
                    raw_amount = _float(row.get("funding"))
                    if raw_amount == 0:
                        continue
                    event_ms = int(
                        row.get("transactionTime") or row.get("execTime") or row.get("createdTime")
                    )
                    event_id = str(
                        row.get("id")
                        or row.get("transactionId")
                        or f"{row_symbol}:{event_ms}:{raw_amount}"
                    )
                    events.append(
                        ObservedCostEvent(
                            exchange=self.name,
                            symbol=row_symbol,
                            event_type="funding_fee",
                            event_id=event_id,
                            amount=-raw_amount,
                            asset=str(row.get("currency") or self.balance_currency),
                            event_time=datetime.fromtimestamp(event_ms / 1000, tz=UTC),
                        )
                    )
                cursor = result.get("nextPageCursor") or None
                if not cursor:
                    break
            # Both ends are inclusive. Cursor pagination has already drained
            # every row at ``window_end``, so the next window starts one
            # millisecond later and cannot duplicate a settlement.
            window_start = window_end + timedelta(milliseconds=1)
        return events

    async def get_funding_rates(
        self, symbol: str, start_date: datetime, end_date: datetime
    ) -> list[FundingRate]:
        """Settled rates from the public funding history, oldest first.

        The venue pages newest first and publishes no mark price beside the
        rate, so each row carries none.
        """

        venue_symbol = self.clean_symbol(symbol)
        found: dict[int, FundingRate] = {}
        end_ms = int(end_date.timestamp() * 1000)
        start_ms = int(start_date.timestamp() * 1000)
        while end_ms >= start_ms:
            response = await self._request_async(
                "GET",
                "/v5/market/funding/history",
                params={
                    "category": "linear",
                    "symbol": venue_symbol,
                    "startTime": start_ms,
                    "endTime": end_ms,
                    "limit": 200,
                },
                retry_rate_limit=False,
                low_priority=True,
            )
            rows = response.get("result", {}).get("list", [])
            for row in rows:
                stamp = int(row["fundingRateTimestamp"])
                found[stamp] = FundingRate(
                    symbol=venue_symbol,
                    rate=float(row["fundingRate"]),
                    funding_time=datetime.fromtimestamp(stamp / 1000, tz=UTC),
                )
            if len(rows) < 200:
                break
            end_ms = min(int(row["fundingRateTimestamp"]) for row in rows) - 1
        return [found[stamp] for stamp in sorted(found)]

    async def get_funding_fee_events(
        self, symbol: str, start_date: datetime, end_date: datetime
    ) -> list[ObservedCostEvent]:
        return await self._funding_events(start_date, end_date, self.clean_symbol(symbol))

    async def get_account_funding_fee_events(
        self, start_date: datetime, end_date: datetime
    ) -> list[ObservedCostEvent]:
        return await self._funding_events(start_date, end_date, None)

    async def get_account_cash_flows(
        self,
        start_date: datetime,
        end_date: datetime,
    ) -> list[AccountCashFlow]:
        """Unified-account transfer rows, without wallet or raw account identity."""

        flows: list[AccountCashFlow] = []
        window_start = start_date
        while window_start < end_date:
            window_end = min(window_start + timedelta(days=7), end_date)
            for venue_type, kind in (
                ("TRANSFER_IN", AccountCashFlowKind.DEPOSIT),
                ("TRANSFER_OUT", AccountCashFlowKind.WITHDRAWAL),
            ):
                cursor: str | None = None
                while True:
                    params: dict[str, Any] = {
                        "accountType": "UNIFIED",
                        "currency": self.balance_currency,
                        "type": venue_type,
                        "startTime": int(window_start.timestamp() * 1000),
                        "endTime": int(window_end.timestamp() * 1000),
                        "limit": 50,
                    }
                    if cursor:
                        params["cursor"] = cursor
                    response = await self._request_async(
                        "GET",
                        "/v5/account/transaction-log",
                        params=params,
                        signed=True,
                        retry_rate_limit=False,
                        low_priority=True,
                    )
                    result = response.get("result", {})
                    for row in result.get("list", []):
                        amount = abs(_float(row.get("cashFlow") or row.get("change")))
                        if amount == 0:
                            continue
                        event_ms = int(
                            row.get("transactionTime")
                            or row.get("execTime")
                            or row.get("createdTime")
                        )
                        flows.append(
                            AccountCashFlow(
                                exchange=self.name,
                                event_id=str(
                                    row.get("id")
                                    or row.get("transactionId")
                                    or f"{venue_type}:{event_ms}:{amount}"
                                ),
                                kind=kind,
                                amount=amount,
                                asset=str(row.get("currency") or self.balance_currency),
                                event_time=datetime.fromtimestamp(event_ms / 1000, tz=UTC),
                            )
                        )
                    cursor = result.get("nextPageCursor") or None
                    if not cursor:
                        break
            window_start = window_end + timedelta(milliseconds=1)
        return flows


__all__ = ["BybitFuturesClient", "require_aiohttp", "require_requests"]
