"""Korea Investment & Securities US stock accounts over REST.

Checked against the vendor's own ``open-trading-api`` samples on 2026-09-17:
transaction ids, request parameters and every response field read here come
from ``examples_llm/overseas_stock`` and ``stocks_info/overseas_stock_code.py``
rather than from an older port.

Four venue facts shape this connector, and each one is a place where answering
the way a futures venue would answer would be wrong:

- **KIS answers a refusal with HTTP 200.** The body's ``rt_cd`` carries the
  outcome and ``msg_cd`` carries the code, so the status line says nothing.
- **Continuation is a header, not an empty cursor.** A response whose
  ``tr_cont`` is ``F`` or ``M`` has more pages; ``D`` or ``E`` is the last one.
  Reading continuation off an empty ``CTX_AREA`` instead silently truncates an
  account at whatever the first page held.
- **This is a cash account.** There is no leverage to set and no margin mode to
  be in, so those two operations refuse rather than returning quietly. A
  connector that logged and returned would turn "this venue cannot do that"
  into "this venue did that", which is the failure the live runner's margin
  binding exists to prevent.
- **Minute history is a rolling window**, measured at about 34 days against a
  live account on 2026-09-17 and at about five weeks on 2026-03-06. Asking for a
  cursor older than that returns a short frame rather than a refusal, so this
  connector raises instead of handing back a window the caller did not ask for.
  The daily series has no such limit — five years came back on the same account.

Orders are limit-only and rest for the session; submission and cancellation
are implemented. The per-fill ledger is a refusal: the venue publishes an
order's cumulative fill and average price, not the individual executions.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import threading
import weakref
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Final
from zoneinfo import ZoneInfo

import pandas as pd

from ohlryn.backtest.spec import InstrumentType
from ohlryn.live.catalog import InstrumentCatalogEntry, InstrumentCatalogSnapshot
from ohlryn.live.credentials import Secret
from ohlryn.live.errors import (
    AmbiguousOrderSubmission,
    CredentialsNotGiven,
    DefinitiveOrderRejection,
    KisAPIError,
    KisAuthError,
    KisHistoryUnavailable,
    KisRateLimited,
    KisUnanswered,
    KisUnreachable,
    LiveDependencyError,
    LiveError,
)
from ohlryn.live.exchange._trace import exchange_response, exchange_retry
from ohlryn.live.exchange.base import IExchange, UnsupportedOperation
from ohlryn.live.exchange.kis._auth import KisAuth
from ohlryn.live.exchange.kis._master import (
    EXCHANGE_LONG_CODES,
    KisInstrument,
    KisSymbolMaster,
)
from ohlryn.live.exchange.kis._stream import (
    NOTICE_TR_ID,
    PRICE_TR_ID,
    KisStreamManager,
    price_stream_name,
)
from ohlryn.live.exchange.rate_limit import (
    SYSTEM_PACING_CLOCK,
    AsyncRateLimiter,
    CallRecord,
    PacingClock,
)
from ohlryn.live.exchange.stream import MarketStreamBinding, OrderStreamBinding
from ohlryn.live.instruments import STOCK_TICKER_ID
from ohlryn.live.models import (
    AccountBalance,
    ExchangeExecution,
    ExchangeOrder,
    ExchangePosition,
    ExchangePositionDirection,
    ExchangePositionSide,
    MarginMode,
    OrderSide,
    OrderStatus,
    TimeInForce,
)
from ohlryn.live.redaction import redact
from ohlryn.live.trace import TraceStage, trace_current, trace_span, traced
from ohlryn.models.trade import OrderType

logger = logging.getLogger(__name__)

#: Every candle timestamp KIS reports for a US instrument is local exchange
#: time, and every window this connector sends is converted into it.
ET = ZoneInfo("America/New_York")
#: The clock KIS states an order's ``ord_tmd`` in; ``ord_dt`` is the New York
#: date. See `_order_time`.
KST = ZoneInfo("Asia/Seoul")

_REAL_URL: Final = "https://openapi.koreainvestment.com:9443"
_DEMO_URL: Final = "https://openapivts.koreainvestment.com:29443"

#: KIS meters per account per second: 20 on a live account, 2 on a paper one.
#: The live figure is shaded by one so a burst that races the window boundary
#: is refused here rather than by the venue. Confirmed 2026-09-17.
_REAL_CALLS_PER_SECOND: Final = 19
_DEMO_CALLS_PER_SECOND: Final = 2
#: Of that, what is set aside for a second process on the same key -- a
#: reference refresh reading history and checking an adjustment. The bot's own
#: connector takes only the rest, so the two together never ask the account for
#: more than it meters, whenever the refresh happens to run.
_REAL_SHARED_CALLS_PER_SECOND: Final = 2
_DEMO_SHARED_CALLS_PER_SECOND: Final = 1
#: When the slice's calls went out, one record per key in this process. A
#: refresh builds a client per read (a KIS check, then the history), and a
#: record kept on each client would start every one of them with an empty
#: window -- back to back they would spend the slice several times over in one
#: second. Times are kept per clock, since only times from one clock compare.
_SHARED_SLICE_CALLS: weakref.WeakKeyDictionary[PacingClock, dict[tuple[str, str], CallRecord]] = (
    weakref.WeakKeyDictionary()
)
#: Guards the registry itself, so clients built at once in two threads on one
#: key are handed the same record rather than one each.
_SHARED_SLICE_CALLS_LOCK: Final = threading.Lock()


def _shared_slice_calls(clock: PacingClock, environment: str, app_key: Secret) -> CallRecord:
    """The one record of the shared slice's calls for this key, on this clock."""

    key = hashlib.sha256(f"ohlryn-kis-app-key:{app_key.reveal()}".encode()).hexdigest()
    with _SHARED_SLICE_CALLS_LOCK:
        by_key = _SHARED_SLICE_CALLS.setdefault(clock, {})
        return by_key.setdefault((environment, key), CallRecord())


_TOKEN_EXPIRED: Final = "EGW00123"
_RATE_LIMITED: Final = "EGW00201"

#: ``tr_cont`` values a response uses to say another page exists.
_CONTINUES: Final = frozenset({"F", "M"})

_BALANCE_TR_ID: Final = {"real": "TTTS3012R", "demo": "VTTS3012R"}
_BUYABLE_TR_ID: Final = {"real": "TTTS3007R", "demo": "VTTS3007R"}
# The unfilled-order read is the one account endpoint the vendor's own sample
# does not give a paper variant: it selects ``TTTS3018R`` unconditionally while
# branching on every other transaction here (checked 2026-09-17). Following the
# sample either works on a paper account or draws a refusal naming the id;
# inventing ``VTTS3018R`` to match the pattern would fail the same way while
# looking verified.
_OPEN_ORDERS_TR_ID: Final = {"real": "TTTS3018R", "demo": "TTTS3018R"}
_ORDER_HISTORY_TR_ID: Final = {"real": "TTTS3035R", "demo": "VTTS3035R"}
#: US stock orders share one transaction id across NASDAQ, NYSE and AMEX --
#: the venue is a body field, not a different endpoint.
_BUY_TR_ID: Final = {"real": "TTTT1002U", "demo": "VTTT1002U"}
_SELL_TR_ID: Final = {"real": "TTTT1006U", "demo": "VTTT1006U"}
_CANCEL_TR_ID: Final = {"real": "TTTT1004U", "demo": "VTTT1004U"}
_CURRENT_PRICE_TR_ID: Final = "HHDFS00000300"
_DAILY_PRICE_TR_ID: Final = "HHDFS76240000"
_MINUTE_PRICE_TR_ID: Final = "HHDFS76950200"

_BALANCE_PATH: Final = "/uapi/overseas-stock/v1/trading/inquire-balance"
_BUYABLE_PATH: Final = "/uapi/overseas-stock/v1/trading/inquire-psamount"
_OPEN_ORDERS_PATH: Final = "/uapi/overseas-stock/v1/trading/inquire-nccs"
_ORDER_HISTORY_PATH: Final = "/uapi/overseas-stock/v1/trading/inquire-ccnl"
_ORDER_PATH: Final = "/uapi/overseas-stock/v1/trading/order"
_CANCEL_PATH: Final = "/uapi/overseas-stock/v1/trading/order-rvsecncl"
#: ``ORD_DVSN`` for a plain limit order, and ``RVSE_CNCL_DVSN_CD`` for a cancel
#: rather than an amendment. Both are the venue's wire spelling.
_LIMIT_ORDER_DIVISION: Final = "00"
_CANCEL_DIVISION: Final = "02"
_CURRENT_PRICE_PATH: Final = "/uapi/overseas-price/v1/quotations/price"
_DAILY_PRICE_PATH: Final = "/uapi/overseas-price/v1/quotations/dailyprice"
_PERIOD_RIGHTS_PATH: Final = "/uapi/overseas-price/v1/quotations/period-rights"
_PERIOD_RIGHTS_TR_ID: Final = "CTRGT011R"
_RIGHTS_SUMMARY_PATH: Final = "/uapi/overseas-price/v1/quotations/rights-by-ice"
_RIGHTS_SUMMARY_TR_ID: Final = "HHDFS78330900"
#: The rights-summary title of a cash dividend, as the venue spells it.
_CASH_DIVIDEND_TITLE: Final = "현금배당"
#: The rights types that pay cash per share: an ordinary dividend and a
#: special one. The venue's other rights -- splits, mergers, subscriptions --
#: are not read here.
_DIVIDEND_RIGHTS: Final = {"03": "regular", "75": "special"}
#: US settlement moved to T+1 on this day, and from it an ordinary dividend's
#: ex-date is its record date -- the only date the period-rights read states.
#: Before it the ex-date was a business day earlier, which this read cannot say.
_T_PLUS_ONE: Final = date(2024, 5, 28)
_MINUTE_PRICE_PATH: Final = "/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice"

#: KIS spells a minute timeframe as a count of minutes.
_MINUTE_TIMEFRAMES: Final[dict[str, str]] = {
    "1m": "1",
    "3m": "3",
    "5m": "5",
    "10m": "10",
    "15m": "15",
    "30m": "30",
    "1h": "60",
    "2h": "120",
    "4h": "240",
}
_DAILY_TIMEFRAME: Final = "1d"

#: Largest page each history endpoint serves.
_MINUTE_PAGE_SIZE: Final = 120

#: A ceiling on paging, not a window: reaching it means the request asked for
#: more history than a live read should be walking back through, and it is
#: reported rather than silently truncated.
_MAX_HISTORY_PAGES: Final = 240
_MAX_ACCOUNT_PAGES: Final = 50

#: Attempts a read gets when the caller is willing to wait: the first, one
#: after a token is reminted, and one after a throttled second passes.
_MAX_REQUEST_ATTEMPTS: Final = 3

#: A US cash account has no borrowing, so this is a venue fact rather than an
#: unknown. Ohlryn's ``None`` means "this venue publishes no ceiling"; KIS
#: publishes one by being what it is.
_CASH_ACCOUNT_MAX_LEVERAGE: Final = 1

_BUY_CODE: Final = "02"
_SELL_BUY_CODES: Final = {"01": OrderSide.SELL, _BUY_CODE: OrderSide.BUY}

#: The buying-power endpoint answers "how much of *this* could I buy", so it
#: needs a symbol even when the caller only wants the account's cash. The cash
#: field it returns is account-scoped and the same whichever symbol is named;
#: only the quantity fields this connector ignores depend on it. A liquid,
#: long-listed name keeps the probe from being the thing that breaks, and a
#: master that no longer lists it falls back to one that exists.
_BUYING_POWER_PROBE: Final = "AAPL"


@dataclass(frozen=True, slots=True)
class KisDividend:
    """One confirmed cash distribution per share, as the venue's rights read states it.

    ``ex_date`` is the record date the venue reports, which is the ex-date
    under T+1 settlement -- the only regime this is read for (see
    `KisUsStockClient.fetch_dividends`).
    """

    symbol: str
    kind: str
    ex_date: date
    amount: Decimal
    currency: str


@dataclass(frozen=True, slots=True)
class KisDividendAnnouncement:
    """A cash dividend as announced: its dates, before the venue states an amount.

    The period-rights read that carries the amount lists a dividend only around
    its payment, weeks after it went ex. This is how a reader knows, in that
    gap, that a dividend exists whose amount it does not have yet.
    """

    symbol: str
    ex_date: date
    record_date: date | None
    pay_date: date | None
    announced_date: date | None


class KisEnvironment(StrEnum):
    """Which KIS gateway an account lives on, spelled as KIS spells it."""

    REAL = "real"
    DEMO = "demo"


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


#: A query string, wherever one follows a URL or a path in text: from the
#: ``?`` to the next space or double quote. Not to a single quote -- a venue's
#: page cursor goes back in the query as it came, and a quote inside it would
#: end the match with the rest of the query still there. A URL holds neither
#: a raw space nor a raw double quote, so either one is where it ends.
_QUERY = re.compile(r"(?<=\S)\?[^\s\"]*")


def _float(value: Any, default: float = 0.0) -> float:
    if value in (None, ""):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _optional_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _rows(payload: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    """A KIS output block as a list, whether it arrived as one or as an object."""

    value = payload.get(key)
    if value in (None, ""):
        return []
    if isinstance(value, list):
        return [dict(row) for row in value]
    if isinstance(value, Mapping):
        return [dict(value)]
    raise KisAPIError("output", f"kis {key} was neither an object nor a list")


def _order_side(row: Mapping[str, Any]) -> OrderSide:
    """Read the venue's buy/sell code without a silent default.

    Defaulting an unrecognized code to one side reports a sell as a buy, and a
    planner reconciling against it would size the opposite trade.
    """

    code = str(row.get("sll_buy_dvsn_cd") or "").strip()
    try:
        return _SELL_BUY_CODES[code]
    except KeyError as exc:
        raise ValueError(f"unknown KIS buy/sell code: {code!r}") from exc


def _order_time(row: Mapping[str, Any], *, order_id: str) -> datetime:
    """When KIS says an order was placed, as an aware UTC instant.

    ``ord_tmd`` is Korean time, but ``ord_dt`` is the New York date the order
    was placed on. Measured on a live account: a fill at 09:35:39 in New York
    on 2026-10-15 came back as ``ord_dt`` 20261015, ``ord_tmd`` 223539, and one
    at 13:48:24 on 2026-10-16 as ``ord_dt`` 20261016, ``ord_tmd`` 024824. Read
    together as Korean time, every order placed after Korean midnight -- 11:00
    in an EDT New York session -- landed a day early.

    The fill history also states the Korean date and time (``dmst_ord_dt``,
    ``thco_ord_tmd``; 20261017 and 024824 for the second fill), which name the
    instant outright and are read first. A row without them -- the open-order
    inquiry documents neither -- is placed from ``ord_dt``: the Korean time
    names one instant on each of two Korean dates, and the one on the New York
    date ``ord_dt`` states is taken. On the Sunday New York leaves daylight
    time, its 00:00 and 23:00 hours both read as 13:xx on that date, and the
    earlier is taken.

    A row that carries no timestamp raises. Substituting the host clock would
    report the moment this process looked as the moment the venue acted, and
    the two are only ever compared when they differ.
    """

    korean = (
        f"{str(row.get('dmst_ord_dt') or '').strip()}{str(row.get('thco_ord_tmd') or '').strip()}"
    )
    # A blank or zero-filled Korean date is no date, so the row is placed from
    # ``ord_dt`` like one that never carried it.
    if len(korean) == 14 and korean.isdigit() and int(korean[:8]) > 0:
        return datetime.strptime(korean, "%Y%m%d%H%M%S").replace(tzinfo=KST).astimezone(UTC)
    stamp = f"{str(row.get('ord_dt') or '').strip()}{str(row.get('ord_tmd') or '').strip()}"
    if len(stamp) != 14 or not stamp.isdigit():
        raise ValueError(f"KIS order {order_id} carries no usable order timestamp")
    local = datetime.strptime(stamp, "%Y%m%d%H%M%S")
    for korean_day in (local, local + timedelta(days=1)):
        instant = korean_day.replace(tzinfo=KST)
        if instant.astimezone(ET).date() == local.date():
            return instant.astimezone(UTC)
    # Only 13:xx on the Sunday New York enters daylight time reaches here: that
    # New York date is 23 hours long and holds no instant at 13:xx in Seoul, so
    # no order placed on it can state one.
    raise ValueError(f"KIS order {order_id} states a time its New York date never had")


class KisUsStockClient(IExchange):
    """A KIS US stock cash account behind Ohlryn's venue contract.

    Read-only by construction at this stage: the account, instrument and market
    reads are implemented, and every operation that would place, change or
    settle an order refuses with :class:`UnsupportedOperation`.

    **US, not "overseas".** KIS files NASDAQ, NYSE and AMEX under the same
    overseas-stock endpoints as Hong Kong, Tokyo, Shanghai and Vietnam, and
    those endpoints would answer for any of them — the account transactions
    take the market as a parameter, and the per-instrument constraints this
    connector reads come from the instrument master, which covers every market
    KIS lists. What stops here at the US is not the transport.

    It is the currency. This class reports one account balance and sums cash,
    holdings and reserved cash into one equity, which is only arithmetic while
    every market settles in the same currency — and the three US markets do,
    which is why KIS itself lets a live account read all three as ``NASD``.
    Adding Hong Kong would add HKD to that sum. Whether a second currency
    becomes a second balance entry or is converted into one is a policy about
    net asset value, and it belongs to whatever consumes the account, not to a
    connector: ``ohlryn.allocation`` currently spells its cash ``cash_usd``.
    Opening another market therefore waits on that decision rather than on
    widening a list of market codes here.
    """

    #: ``hts_id`` is not here: it is only needed for the execution-notice
    #: stream, which is an accelerator, and requiring it would refuse to
    #: build a connector that reads the account perfectly well without one.
    REQUIRED_CREDENTIALS = ("app_key", "app_secret", "account_no")
    #: What reading the public market takes: KIS signs every quote, candle and
    #: stream with a token minted from the app key, so a connector built for
    #: the market alone still needs these two -- and no account number.
    MARKET_DATA_CREDENTIALS = ("app_key", "app_secret")
    INSTRUMENT_CATALOG_SUPPORTED = False

    #: A cash account holds no borrowed money, has no margin mode to be in, and
    #: cannot sell what it does not hold. All three are the venue's rules
    #: rather than this connector's policy, which is why they are declared here
    #: and enforced by Ohlryn rather than absorbed in the methods below.
    MAX_ACCOUNT_LEVERAGE = _CASH_ACCOUNT_MAX_LEVERAGE
    MARGIN_SUPPORTED = False
    SHORT_SELLING_SUPPORTED = False
    #: A share is configured by its ticker; it has no quote or settlement leg.
    INSTRUMENT_ID_GRAMMAR = STOCK_TICKER_ID

    #: KIS carries no client order id. The order body names the account, the
    #: venue, the ticker, a quantity and a price, and the only identifier that
    #: comes back out is the venue's own ``ODNO``.
    CLIENT_ORDER_ID_SUPPORTED = False
    #: KIS takes limit orders only; a stop or a target is watched by the engine.
    CONDITIONAL_ORDERS_SUPPORTED = False
    #: And a plain order is a limit too: ``ORD_DVSN`` ``00`` is the only
    #: division this connector sends, so `create_order` refuses a market one.
    MARKET_ORDERS_SUPPORTED = False

    #: Every market this connector reads settles in this one currency, which
    #: is what lets the balance sum rather than merely list.
    balance_currency: str = "USD"

    def __init__(
        self,
        app_key: Secret,
        app_secret: Secret,
        account_no: Secret | None = None,
        *,
        hts_id: Secret | None = None,
        environment: KisEnvironment | None = None,
        testnet: bool = False,
        token_cache_path: Path | None = None,
        clock: PacingClock | None = None,
        calls_per_second: int | None = None,
    ) -> None:
        for name, value in (("app_key", app_key), ("app_secret", app_secret)):
            if not isinstance(value, Secret):
                raise TypeError(f"{name} must be a Secret value")
        if account_no is not None and not isinstance(account_no, Secret):
            raise TypeError("account_no must be a Secret value")
        if environment is not None and testnet:
            raise ValueError("state either environment or testnet, not both")
        if hts_id is not None and not isinstance(hts_id, Secret):
            raise TypeError("hts_id must be a Secret value")
        self._hts_id = hts_id
        self.name = "kis"
        # ``testnet`` is the word the live wiring uses for "a rehearsal
        # endpoint", and KIS has one: the paper gateway. ``environment`` stays
        # for a caller assembling this connector directly, which is the only
        # place the venue's own vocabulary is worth keeping.
        self.environment = environment or (KisEnvironment.DEMO if testnet else KisEnvironment.REAL)
        self.testnet = self.environment is KisEnvironment.DEMO
        # Without an account number the connector reads the market and nothing
        # else: every account read and every order is built from these two,
        # so none of them can be sent.
        self._account_ids = None if account_no is None else _split_account_no(account_no.reveal())
        self._account_no = account_no
        self._base_url = _REAL_URL if self.environment is KisEnvironment.REAL else _DEMO_URL
        self._auth = KisAuth(
            app_key,
            app_secret,
            base_url=self._base_url,
            token_cache_path=token_cache_path,
        )
        self._master = KisSymbolMaster()
        # Built once from the master, which is loaded once: a search on the
        # operator screen would otherwise rebuild twelve thousand rows per key.
        self._catalog: InstrumentCatalogSnapshot | None = None
        self._shared_stream: KisStreamManager | None = None
        self._stream_approval_key: str | None = None
        self._stream_approval_lock = asyncio.Lock()
        self.async_session: Any = None
        # The per-second budget and the backoff after a rate refusal both wait
        # on this clock, so a test can let a second pass without spending one.
        self._clock = clock or SYSTEM_PACING_CLOCK
        real = self.environment is KisEnvironment.REAL
        account = _REAL_CALLS_PER_SECOND if real else _DEMO_CALLS_PER_SECOND
        shared = _REAL_SHARED_CALLS_PER_SECOND if real else _DEMO_SHARED_CALLS_PER_SECOND
        if calls_per_second is not None and (
            type(calls_per_second) is not int or calls_per_second < 1
        ):
            raise ValueError("calls_per_second must be a positive integer")
        # One account budget, split: the bot's connector (no figure asked)
        # takes what the slice set aside for a process sharing its key leaves,
        # and that process (a reference refresh) takes at most the slice --
        # across every client it builds on the key, not per client.
        if calls_per_second is None:
            self.rate_limiter = AsyncRateLimiter(
                max_calls=account - shared, period=1.0, clock=self._clock
            )
        else:
            self.rate_limiter = AsyncRateLimiter(
                max_calls=min(shared, calls_per_second),
                period=1.0,
                clock=self._clock,
                record=_shared_slice_calls(self._clock, self.environment.value, app_key),
            )

    # ---- identity --------------------------------------------------------

    @property
    def public_only(self) -> bool:
        """Whether this client was built for the market alone, with no account."""

        return self._account_ids is None

    def _account(self) -> tuple[str, str]:
        """``CANO`` and ``ACNT_PRDT_CD``, which every account read and order carries."""

        if self._account_ids is None:
            raise CredentialsNotGiven(
                "this KIS client was built without an account number and reads the market only"
            )
        return self._account_ids

    def _account_fields(self) -> dict[str, str]:
        cano, product_code = self._account()
        return {"CANO": cano, "ACNT_PRDT_CD": product_code}

    def _transport_failure(self, exc: BaseException, sent: Mapping[str, str]) -> str:
        """What went wrong in transport, without the request it went wrong for.

        The failure's own words stay, because they are what says why a request
        failed. Two things go. The query string of any URL in them -- every
        account read names the account in its query, and a timeout names the
        URL it was connecting to. And every credential and account value the
        request was sent with, matched by value: a parser error quotes what the
        other end sent, which from a gateway echoing the request is the account
        number, the app secret and the token, in no shape a rule could find.
        ``sent`` is the headers that request carried, so the token it was signed
        with is taken out even if another request has since reminted it. Only
        the text is taken -- a response error's request record and redirect
        history, which hold the headers, never enter the message.
        """

        held = list(self._auth.credentials_for(sent))
        if self._account_ids is not None:
            held.extend(self._account_ids)
        detail = _QUERY.sub("", redact(" ".join(str(exc).split()), held))
        return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__

    @property
    def masked_account(self) -> str:
        """``****5678-01`` — the only spelling of the account this class prints."""

        if self._account_ids is None:
            return "no account"
        cano, product_code = self._account_ids
        return f"****{cano[-4:]}-{product_code}"

    @property
    def account_fingerprint(self) -> str:
        """A stable, non-reversible identifier for "is this the intended account".

        A deployment records this once and compares it before acting, which
        answers the question without a plaintext account number ever being
        written down beside the run.
        """

        self._account()
        assert self._account_no is not None
        return hashlib.sha256(
            f"ohlryn-kis-account:{self._account_no.reveal().strip()}".encode()
        ).hexdigest()

    def __repr__(self) -> str:
        return f"KisUsStockClient({self.environment.value}, {self.masked_account})"

    # ---- lifecycle -------------------------------------------------------

    async def initialize(self) -> None:
        """Open the session, mint a token, and load the instrument master."""

        aiohttp = require_aiohttp()
        if self.async_session is None:
            self.async_session = aiohttp.ClientSession()
        try:
            # Metered like any other venue call. The instrument master is not,
            # because it is a plain download from a different host that this
            # budget does not cover.
            await self._claim_budget("/oauth2/tokenP", wait=True)
            await self._auth.access_token(self.async_session)
            await self._master.load(self.async_session)
            # The socket's credential, minted here so a caller that opens a
            # stream does not pay for a round trip mid-run.
            await self._claim_budget("/oauth2/Approval", wait=True)
            self._stream_approval_key = await self._auth.approval_key(self.async_session)
            if self.environment is KisEnvironment.DEMO and not self.public_only:
                # The unfilled-order read is the one account endpoint whose
                # paper transaction id the vendor does not document, and the
                # account's equity now depends on it. Asking once here turns a
                # wrong id into a startup failure rather than into a refusal
                # somewhere inside a tick, while waiting still costs nothing.
                # One market is enough: what is in doubt is the transaction id,
                # which is the same for all three.
                await self._open_order_rows(markets=self._account_markets[:1])
        except Exception:
            await self.close()
            raise
        logger.info(
            "kis connector initialized for %s on %s with %d instruments",
            self.masked_account,
            self.environment.value,
            len(self._master),
        )

    async def close(self) -> None:
        if self._shared_stream is not None:
            await self._shared_stream.stop()
        if self.async_session is not None:
            await self.async_session.close()
            self.async_session = None

    def clean_symbol(self, symbol: str) -> str:
        """``AAPL/USD:USD`` -> ``AAPL``, and ``BRK/B`` stays ``BRK/B``.

        The inherited normalization concatenates base and quote, which is the
        right answer for a perpetual and the wrong one for a share. A US share
        has no quote leg of its own, so only a settlement leg and a ``/USD``
        quote are dropped. Anything else after a slash is a share class, which
        the venue lists with the slash (``BRK/B``), and is kept: cutting it
        would name ``BRK/A`` and ``BRK/B`` the same.
        """

        ticker = (symbol.split(":")[0] if ":" in symbol else symbol).strip().upper()
        base, slash, quote = ticker.rpartition("/")
        return base if slash and quote == self.balance_currency else ticker

    def _find(self, symbol: str) -> KisInstrument | None:
        return self._master.get(self.clean_symbol(symbol))

    def _instrument(self, symbol: str) -> KisInstrument:
        instrument = self._find(symbol)
        if instrument is None:
            return self._master.require(self.clean_symbol(symbol))
        return instrument

    # ---- instrument constraints -----------------------------------------

    def get_min_order_quantity(self, symbol: str) -> float | None:
        """The order-size unit the instrument master publishes for this symbol."""

        instrument = self._find(symbol)
        return instrument.order_quantity_unit if instrument else None

    def get_instrument_catalog(self) -> InstrumentCatalogSnapshot:
        """Every share the loaded master lists, as the operator's screen offers them.

        The master is the venue's own list of what it trades and states no halt
        or suspension, so a listed share is ``trading``. A share is a cash
        instrument -- ``spot`` in this framework's vocabulary -- priced and
        settled in the account's currency, and only a limit order reaches it.
        """

        if self._catalog is not None:
            return self._catalog
        currency = self.balance_currency
        self._catalog = InstrumentCatalogSnapshot.from_entries(
            [
                InstrumentCatalogEntry(
                    instrument_id=instrument.symbol,
                    venue_symbol=instrument.symbol,
                    quote=currency,
                    contract="spot",
                    status="trading",
                    order_types=frozenset({OrderType.LIMIT}),
                    currency=instrument.symbol,
                    settlement_currency=currency,
                    instrument_type=InstrumentType.SPOT,
                    multiplier=1,
                    asset_class="equity",
                )
                for instrument in self._master.listed()
            ]
        )
        return self._catalog

    def get_min_notional_value(self, symbol: str) -> float | None:
        """``None``: KIS publishes no minimum order value for US shares."""

        return None

    def get_price_precision(self, symbol: str) -> int | None:
        """The decimals the master quotes this instrument's price in.

        This is what the venue publishes, not a US-wide constant. Not every US
        share is quoted to two places — SEC Rule 612 prices a sub-dollar share
        in ten-thousandths — so a connector that answered ``2`` would round a
        penny stock's price into a different order.
        """

        instrument = self._find(symbol)
        return instrument.price_decimals if instrument else None

    def round_price(self, symbol: str, price: float) -> str:
        """The order price as KIS accepts it: cents from a dollar up.

        The master's precision is four places for nearly every listing, which
        is how it quotes, not what it takes: an order at a dollar or more with
        more than two places is refused (APTR0057). Below a dollar the
        published places stand.
        """

        decimals = self.get_price_precision(symbol)
        if decimals is None:
            raise ValueError(f"kis publishes no price precision for {symbol}")
        if price >= 1:
            decimals = min(decimals, 2)
        exponent = Decimal(1).scaleb(-decimals)
        return str(Decimal(str(price)).quantize(exponent, rounding=ROUND_HALF_UP))

    def round_amount(self, symbol: str, amount: float) -> str:
        """Quantize down to the venue's order-size unit.

        Down, not to nearest: rounding a quantity up crosses the size the
        caller sized against its own cash.
        """

        unit = self.get_min_order_quantity(symbol)
        if unit is None:
            raise ValueError(f"kis publishes no order size unit for {symbol}")
        step = Decimal(str(unit))
        steps = (Decimal(str(amount)) / step).to_integral_value(rounding=ROUND_DOWN)
        quantity = steps * step
        # A whole-share unit is spelled ``1.0`` as a float and would otherwise
        # send ``3.0`` shares where the venue expects ``3``.
        if quantity == quantity.to_integral_value():
            return str(quantity.to_integral_value())
        return str(quantity)

    # ---- account settings a cash account does not have -------------------

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        """Refuse: a cash account has no leverage to set.

        Logging and returning would be the same call signature and a different
        meaning. The live runner binds margin before it enables orders and
        treats a venue that refuses as a run that stops, which is the correct
        outcome here — the alternative is a run that believes it bound leverage
        it never bound.
        """

        raise UnsupportedOperation(
            "kis overseas stock is a cash account and has no leverage to set"
        )

    async def set_margin_mode(self, symbol: str, margin_mode: MarginMode) -> None:
        """Refuse: a cash account is in no margin mode."""

        raise UnsupportedOperation("kis overseas stock is a cash account and has no margin mode")

    async def ensure_margin_mode(self, symbols: Sequence[str], margin_mode: MarginMode) -> None:
        """Refuse for the same reason, and for the batch the runner actually calls."""

        raise UnsupportedOperation("kis overseas stock is a cash account and has no margin mode")

    async def get_max_leverage(self, symbol: str) -> int | None:
        """``1``: the ceiling a cash account enforces, stated rather than unknown."""

        return _CASH_ACCOUNT_MAX_LEVERAGE

    # ---- transport -------------------------------------------------------

    async def _claim_budget(self, path: str, *, wait: bool) -> None:
        """Take a slot from the per-second budget, or refuse for a caller on a clock."""

        if wait:
            await self.rate_limiter.acquire()
            return
        if not await self.rate_limiter.try_acquire():
            raise KisRateLimited(
                _RATE_LIMITED,
                "kis per-second budget is spent for this window",
                endpoint=path,
            )

    def _refusal_action(self, data: Mapping[str, Any]) -> str:
        """What a KIS envelope that is not ``rt_cd == "0"`` asks the caller to do.

        One copy because the read and the write loop were carrying identical
        classifications -- the ``rt_cd`` check, the ``msg_cd`` fallback, the
        expired-token remint and the per-second backoff. The loops are
        deliberately separate; this is the part that must never differ, because
        a refusal code that teaches one path to remint and not the other is a
        silent divergence in the path that places orders.

        Answers ``"ok"``, ``"remint"``, ``"throttle"`` or ``"refuse"``.
        """

        if str(data.get("rt_cd", "")) == "0":
            return "ok"
        code = str(data.get("msg_cd") or data.get("rt_cd") or "")
        if code == _TOKEN_EXPIRED:
            return "remint"
        if code == _RATE_LIMITED:
            return "throttle"
        return "refuse"

    @staticmethod
    def _refusal(data: Mapping[str, Any], *, status: int, path: str) -> KisAPIError:
        """The exception one refused envelope stands for."""

        code = str(data.get("msg_cd") or data.get("rt_cd") or "")
        message = str(data.get("msg1") or "kis refused the request")
        refusal = KisRateLimited if code == _RATE_LIMITED else KisAPIError
        return refusal(code, message, status=status, endpoint=path)

    async def _ensure_token(self, path: str, *, wait: bool) -> None:
        """Hold a usable token, turning a failure to get one into an auth error.

        A socket that dies while minting a token never reached the order
        endpoint. Left as a transport error it would be read as an unanswered
        *order* and open a recovery for something that does not exist, so it is
        converted here -- **this conversion is what carries the guarantee**,
        not where the call sits. Calling it before the request rather than
        inside it is for reading, and does nothing on its own.
        """

        aiohttp = require_aiohttp()
        if self._auth.has_valid_token():
            return
        await self._claim_budget(path, wait=wait)
        try:
            await self._auth.access_token(self.async_session)
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise KisAuthError(f"kis could not mint a token for {path}") from exc

    @traced(TraceStage.EXCHANGE_REQUEST)
    async def _request(
        self,
        path: str,
        tr_id: str,
        *,
        params: Mapping[str, Any] | None = None,
        tr_cont: str = "",
        retry_rate_limit: bool = True,
    ) -> tuple[dict[str, Any], str]:
        """One authenticated read, returning the body and the continuation flag.

        There is no method argument because every KIS read is a ``GET`` and
        this connector makes no other kind of call. The read-only property
        then holds by construction rather than by every caller agreeing.

        ``retry_rate_limit=False`` is the trading loop asking for a refusal
        instead of a wait, and it has to hold on both sides of the budget: the
        venue's refusal is not slept off, and neither is this connector's own
        meter. Waiting out either one inside a tick spends the candle the tick
        was awake for.

        One consequence is worth stating rather than discovering: a no-wait
        read that has to mint a token costs two slots, and a paper account's
        budget is two a second. So on paper, the first tick after a token
        expiry is refused even though the mint itself succeeded — the tick
        goes without that one reading and the next one has a token. That is
        the accounting working, not failing.
        """

        trace = trace_current(TraceStage.EXCHANGE_REQUEST)
        if trace is not None:
            trace["ohlryn.exchange.venue"] = "kis"
        aiohttp = require_aiohttp()
        if self.async_session is None:
            raise LiveError("kis connector is not initialized; call initialize() first")

        # Two attempts even for a caller that will not wait, because the one
        # thing worth a second attempt costs no wait: reminting a token is a
        # round trip, not a sleep. Without it the first tick after an expiry
        # fails and every tick after it fails the same way, until some other
        # caller that was willing to wait happens to mint one.
        attempts = _MAX_REQUEST_ATTEMPTS if retry_rate_limit else 2
        throttle_delay = 1.0
        for attempt in range(attempts):
            # A mint is its own request against the same budget, so it claims
            # its own slot rather than riding in on the read's.
            await self._ensure_token(path, wait=retry_rate_limit)
            await self._claim_budget(path, wait=retry_rate_limit)

            headers = self._auth.headers(tr_id)
            if tr_cont:
                headers["tr_cont"] = tr_cont
            unreachable: KisUnreachable | None = None
            try:
                async with exchange_response(
                    self.async_session.get(
                        f"{self._base_url}{path}", headers=headers, params=params
                    ),
                    venue="kis",
                    attempt=attempt,
                ) as (response, content):
                    status = int(response.status)
                    data = _decode(content, status, path)
                    continuation = str(response.headers.get("tr_cont", "")).strip().upper()
            except (aiohttp.ClientError, TimeoutError) as exc:
                # A caller on a clock goes without the reading rather than
                # spending the rest of its tick on a second round trip.
                if retry_rate_limit and attempt < attempts - 1:
                    exchange_retry(attempt, "transport")
                    continue
                unreachable = KisUnreachable(
                    f"kis did not answer GET {path}: {self._transport_failure(exc, headers)}"
                )
            if unreachable is not None:
                # Raised outside the handler so aiohttp's exception, and the
                # request it carries, is not chained beneath this one.
                raise unreachable

            # KIS answers a refusal with HTTP 200, so the body decides.
            action = self._refusal_action(data)
            if trace is not None:
                trace["ohlryn.exchange.response"] = action
            if action == "ok":
                return data, continuation
            if attempt < attempts - 1:
                if action == "remint":
                    logger.info("kis rejected the token as expired; minting a new one")
                    exchange_retry(attempt, "token_refresh")
                    self._auth.invalidate_access_token()
                    continue
                # Unlike a remint, this one is a wait, so it is the caller's
                # to refuse.
                if action == "throttle" and retry_rate_limit:
                    logger.warning(
                        "kis refused %s for per-second rate; retrying in %.1fs",
                        path,
                        throttle_delay,
                    )
                    exchange_retry(attempt, "rate_limit")
                    with trace_span(TraceStage.EXCHANGE_WAIT):
                        await self._clock.sleep(throttle_delay)
                    throttle_delay *= 2
                    continue
            raise self._refusal(data, status=status, path=path)

        raise AssertionError("unreachable")

    @traced(TraceStage.EXCHANGE_REQUEST)
    async def _submit(
        self,
        path: str,
        tr_id: str,
        body: Mapping[str, Any],
    ) -> dict[str, Any]:
        """One authenticated write. Separate from :meth:`_request` on purpose.

        Not a ``method`` argument on the read path. That path says every KIS
        read is a ``GET`` and that its read-only property therefore holds *by
        construction*; adding a verb to it would make the property depend on
        every caller passing the right one. Writes are a second, small surface
        that can be audited on its own, and this is all of it.

        **A failed write is never retried on the network.** That is the whole
        difference from a read. A read that times out can be asked again for
        nothing; an order that times out may already be resting on the book,
        and asking again places a second one. The transport error is raised for
        the caller to classify.

        A refusal the venue *answered* is different: KIS spells a refusal in
        the body of an HTTP 200, so a body that says ``rt_cd != 0`` is the
        venue having read the request and declined it. No order exists, and the
        two refusals worth repeating -- an expired token and the per-second
        budget -- are repeated here.
        """

        trace = trace_current(TraceStage.EXCHANGE_REQUEST)
        if trace is not None:
            trace["ohlryn.exchange.venue"] = "kis"
        aiohttp = require_aiohttp()
        if self.async_session is None:
            raise LiveError("kis connector is not initialized; call initialize() first")

        throttle_delay = 1.0
        for attempt in range(_MAX_REQUEST_ATTEMPTS):
            # Outside the try below: a token this could not mint means nothing
            # was sent, and the caller must not read that as an order outcome.
            await self._ensure_token(path, wait=True)
            await self._claim_budget(path, wait=True)

            headers = self._auth.headers(tr_id)
            unanswered: KisUnanswered | None = None
            try:
                async with exchange_response(
                    self.async_session.post(
                        f"{self._base_url}{path}",
                        headers=headers,
                        json=dict(body),
                    ),
                    venue="kis",
                    attempt=attempt,
                ) as (response, content):
                    status = int(response.status)
                    data = _decode(content, status, path)
            except (aiohttp.ClientError, TimeoutError) as exc:
                # Deliberately not retried. The caller classifies it: an
                # unanswered order and an unanswered cancellation are not the
                # same thing to recover from.
                unanswered = KisUnanswered(
                    f"kis did not answer POST {path}: {self._transport_failure(exc, headers)}"
                )
            except KisAPIError as exc:
                # `_decode` refuses a body that is not JSON at all -- a
                # gateway's HTML 502 is the case worth naming. That is not the
                # venue declining, so it must not be reported as one.
                raise KisUnanswered(f"kis answered {path} with no usable body") from exc
            if unanswered is not None:
                # Outside the handler, for the same reason as a read's.
                raise unanswered

            if "rt_cd" not in data:
                # A JSON object without `rt_cd` is not a KIS envelope either.
                # KIS's own 5xx bodies carry `error_description`, and reading
                # one as a refusal would claim the venue declined a request it
                # may well have executed.
                raise KisUnanswered(f"kis answered {path} without an rt_cd")

            action = self._refusal_action(data)
            if trace is not None:
                trace["ohlryn.exchange.response"] = action
            if action == "ok":
                return data
            if attempt < _MAX_REQUEST_ATTEMPTS - 1:
                # Both of these are repeated only because the venue *answered*.
                # It read the request and declined it, so nothing is resting
                # and a second attempt cannot duplicate anything.
                if action == "remint":
                    logger.info("kis rejected the token as expired; minting a new one")
                    exchange_retry(attempt, "token_refresh")
                    self._auth.invalidate_access_token()
                    continue
                if action == "throttle":
                    logger.warning(
                        "kis refused %s for per-second rate; retrying in %.1fs",
                        path,
                        throttle_delay,
                    )
                    exchange_retry(attempt, "rate_limit")
                    with trace_span(TraceStage.EXCHANGE_WAIT):
                        await self._clock.sleep(throttle_delay)
                    throttle_delay *= 2
                    continue
            raise self._refusal(data, status=status, path=path)

        raise AssertionError("unreachable")

    async def _paginate(
        self,
        path: str,
        tr_id: str,
        params: Mapping[str, Any],
        *,
        output_key: str,
        retry_rate_limit: bool = True,
    ) -> list[dict[str, Any]]:
        """Walk KIS continuation pages, which the response header announces.

        The cursor fields are carried forward because the venue requires it,
        but they are not what ends the walk: a last page may still echo a
        cursor, and treating that as "one more page" loops while treating an
        empty one as "no more pages" stops early on a full account.
        """

        page_params = dict(params)
        collected: list[dict[str, Any]] = []
        tr_cont = ""
        for _ in range(_MAX_ACCOUNT_PAGES):
            data, continuation = await self._request(
                path,
                tr_id,
                params=page_params,
                tr_cont=tr_cont,
                retry_rate_limit=retry_rate_limit,
            )
            collected.extend(_rows(data, output_key))
            if continuation not in _CONTINUES:
                return collected
            page_params["CTX_AREA_FK200"] = str(data.get("ctx_area_fk200", "")).strip()
            page_params["CTX_AREA_NK200"] = str(data.get("ctx_area_nk200", "")).strip()
            tr_cont = "N"
        raise LiveError(
            f"kis kept offering more pages of {output_key} than {_MAX_ACCOUNT_PAGES} allows"
        )

    def _account_params(self, market: str) -> dict[str, Any]:
        return {
            **self._account_fields(),
            "OVRS_EXCG_CD": market,
            "CTX_AREA_FK200": "",
            "CTX_AREA_NK200": "",
        }

    @property
    def _account_markets(self) -> tuple[str, ...]:
        """Which market codes one account-scoped read has to cover.

        On a live account ``NASD`` means every US market, so one call is the
        whole account. On a paper account it means NASDAQ alone, and reading
        only that would report a NYSE holding as sold.
        """

        if self.environment is KisEnvironment.REAL:
            return ("NASD",)
        return tuple(EXCHANGE_LONG_CODES.values())

    async def _balance_rows(self, *, retry_rate_limit: bool = True) -> list[dict[str, Any]]:
        tr_id = _BALANCE_TR_ID[self.environment.value]
        rows: list[dict[str, Any]] = []
        for market in self._account_markets:
            params = self._account_params(market) | {"TR_CRCY_CD": self.balance_currency}
            rows.extend(
                await self._paginate(
                    _BALANCE_PATH,
                    tr_id,
                    params,
                    output_key="output1",
                    retry_rate_limit=retry_rate_limit,
                )
            )
        return rows

    # ---- account ---------------------------------------------------------

    async def get_positions(self, *, retry_rate_limit: bool = True) -> list[ExchangePosition]:
        positions: list[ExchangePosition] = []
        for row in await self._balance_rows(retry_rate_limit=retry_rate_limit):
            quantity = _held_quantity(row)
            if quantity <= 0:
                continue
            average = _float(row.get("pchs_avg_pric"))
            positions.append(
                ExchangePosition(
                    symbol=str(row.get("ovrs_pdno") or "").strip().upper(),
                    leverage=float(_CASH_ACCOUNT_MAX_LEVERAGE),
                    mark_price=_float(row.get("now_pric2")),
                    avg_price=average,
                    # A cash stock account has one net holding per symbol and
                    # cannot be short, so the slot is one-way and the direction
                    # is not inferred from anything.
                    position_side=ExchangePositionSide.BOTH,
                    direction=ExchangePositionDirection.LONG,
                    position_amount=quantity,
                    initial_margin=average * quantity,
                    # Fully paid shares carry no maintenance requirement. This
                    # is the value, not a placeholder for one.
                    maintenance_margin=0.0,
                    unrealized_pnl=_float(row.get("frcr_evlu_pfls_amt")),
                )
            )
        return positions

    async def get_position(self, symbol: str) -> ExchangePosition | None:
        clean = self.clean_symbol(symbol)
        return next(
            (position for position in await self.get_positions() if position.symbol == clean),
            None,
        )

    async def get_balance(self, *, retry_rate_limit: bool = True) -> dict[str, AccountBalance]:
        """The account's USD equity, in the three parts KIS reports separately.

        The holdings total is built from the per-holding rows rather than from
        the summary block beside them, because that block states the purchase
        amount rather than the valuation and is not paged.

        The third part is the reason this read is not simply cash plus
        holdings. KIS publishes no plain deposit figure here — it publishes
        *orderable* currency, which already has the money behind every resting
        buy order taken out of it, while the shares that money is buying are
        not in the holdings yet. Adding the two alone therefore reports an
        account as smaller than it is for exactly as long as a buy is working,
        and a planner sizing against that denominator under-buys. The working
        notional is read back from the open orders and counted as committed.
        """

        holdings = await self._balance_rows(retry_rate_limit=retry_rate_limit)
        holdings_value = sum(_position_value(row) for row in holdings)
        unrealized = sum(_float(row.get("frcr_evlu_pfls_amt")) for row in holdings)
        reserved = _reserved_cash(await self._open_order_rows(retry_rate_limit=retry_rate_limit))

        probe = self._buying_power_probe()
        data, _ = await self._request(
            _BUYABLE_PATH,
            _BUYABLE_TR_ID[self.environment.value],
            params={
                **self._account_fields(),
                "OVRS_EXCG_CD": probe.long_market,
                "OVRS_ORD_UNPR": "0",
                "ITEM_CD": probe.symbol,
            },
            retry_rate_limit=retry_rate_limit,
        )
        buying_power = _rows(data, "output")
        # KIS's final overseas buying power includes reusable sale proceeds.
        # ord_psbl_frcr_amt alone omits them; adding sll_ruse_psbl_amt ourselves
        # need not equal the venue's final amount. The post-conversion amount
        # (echm_af_ord_psbl_amt) would also include unconverted currency.
        cash = _optional_float(buying_power[0].get("ovrs_ord_psbl_amt")) if buying_power else None
        if cash is None or not math.isfinite(cash) or cash < 0:
            raise ValueError("KIS buying power carries no usable ovrs_ord_psbl_amt")

        committed = holdings_value + reserved
        return {
            self.balance_currency: AccountBalance(
                total_equity=cash + committed,
                # Wallet balance excluding unrealized PnL: the holdings are
                # carried at what they cost rather than at what they are worth,
                # which is the same subtraction every other venue reports.
                total=cash + committed - unrealized,
                # What is available to open with, which is the venue's own
                # answer and already net of the reserve counted above.
                free=cash,
                used=committed,
                unrealized_pnl=unrealized,
            )
        }

    def _buying_power_probe(self) -> KisInstrument:
        """A real listed instrument to name in the buying-power request."""

        instrument = self._master.get(_BUYING_POWER_PROBE)
        return instrument if instrument is not None else self._master.first()

    # ---- market ----------------------------------------------------------

    async def get_current_price(self, symbol: str) -> float:
        instrument = self._instrument(symbol)
        data, _ = await self._request(
            _CURRENT_PRICE_PATH,
            _CURRENT_PRICE_TR_ID,
            params={"AUTH": "", "EXCD": instrument.market, "SYMB": instrument.symbol},
        )
        rows = _rows(data, "output")
        last = _optional_float(rows[0].get("last")) if rows else None
        if last is None or last <= 0:
            raise KisAPIError(
                "price",
                f"kis published no last price for {instrument.symbol}",
                endpoint=_CURRENT_PRICE_PATH,
            )
        return last

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        limit: int = 1000,
        since: datetime | None = None,
        *,
        adjusted: bool = True,
    ) -> pd.DataFrame:
        """Candles as ``date, open, high, low, close, volume``, ascending in UTC.

        KIS serves both history endpoints newest-first from a cursor, so a
        window is assembled by walking backwards until it is covered and then
        read forwards. Two things a caller should know about what comes back:

        - **Extended hours are included.** KIS publishes 04:00-19:00 ET minute
          candles, so roughly half of a session's bars are outside regular
          hours. Selecting a session belongs to the calendar, not here, and
          dropping them silently would make this connector disagree with the
          same instrument's stored history.
        - **The window is asserted, not approximated.** If ``since`` reaches
          past what KIS retains, this raises :class:`KisHistoryUnavailable`
          rather than returning the shorter frame the venue was willing to give.
          For minute timeframes that boundary sits about 34 days back; the daily
          series reaches years. The limit is read from what the venue answers
          rather than held as a constant here, because a number hardcoded to
          today's window would be wrong the day KIS changes it — and wrong in
          the direction that refuses history the venue would have served.
        """

        if limit <= 0:
            raise ValueError("candle limit must be positive")
        if since is not None and (since.tzinfo is None or since.utcoffset() is None):
            raise ValueError("since must be timezone-aware")

        instrument = self._instrument(symbol)
        if timeframe == _DAILY_TIMEFRAME:
            candles = await self._collect_daily(
                instrument, limit=limit, since=since, adjusted=adjusted
            )
        elif timeframe in _MINUTE_TIMEFRAMES:
            candles = await self._collect_minute(instrument, timeframe, limit=limit, since=since)
        else:
            raise ValueError(f"kis does not serve the {timeframe} timeframe")

        columns = ["date", "open", "high", "low", "close", "volume"]
        if not candles:
            if since is not None:
                raise KisHistoryUnavailable(instrument.symbol, timeframe, since)
            return pd.DataFrame(columns=columns)

        ordered = sorted(candles.values(), key=lambda candle: candle["date"])
        if since is None:
            return pd.DataFrame(ordered[-limit:], columns=columns)
        if ordered[0]["date"] > since:
            raise KisHistoryUnavailable(instrument.symbol, timeframe, since, ordered[0]["date"])
        window = [candle for candle in ordered if candle["date"] >= since][:limit]
        return pd.DataFrame(window, columns=columns)

    async def fetch_chart_candles(
        self, symbol: str, timeframe: str, *, limit: int, before: int | None
    ) -> dict:
        """A single bounded KIS cursor page; a session gap is not global EOF."""
        instrument = self._instrument(symbol)
        cursor = datetime.fromtimestamp(before, UTC) if before is not None else None
        if timeframe == _DAILY_TIMEFRAME:
            data, _ = await self._request(
                _DAILY_PRICE_PATH,
                _DAILY_PRICE_TR_ID,
                params={
                    "AUTH": "",
                    "EXCD": instrument.market,
                    "SYMB": instrument.symbol,
                    "GUBN": "0",
                    "BYMD": cursor.strftime("%Y%m%d") if cursor else "",
                    "MODP": "1",
                    "KEYB": "",
                },
            )
            parser = _daily_candle
        elif timeframe in _MINUTE_TIMEFRAMES:
            data, _ = await self._request(
                _MINUTE_PRICE_PATH,
                _MINUTE_PRICE_TR_ID,
                params={
                    "AUTH": "",
                    "EXCD": instrument.market,
                    "SYMB": instrument.symbol,
                    "NMIN": _MINUTE_TIMEFRAMES[timeframe],
                    "PINC": "1",
                    "NEXT": "1" if cursor else "",
                    "NREC": str(_MINUTE_PAGE_SIZE),
                    "FILL": "",
                    "KEYB": cursor.astimezone(ET).strftime("%Y%m%d%H%M%S") if cursor else "",
                },
            )
            parser = _minute_candle
        else:
            raise ValueError("unsupported KIS chart timeframe")
        rows = []
        for raw in _rows(data, "output2"):
            candle = parser(raw)
            if candle is not None:
                stamp = int(candle["date"].timestamp())
                if before is None or stamp < before:
                    rows.append(
                        {
                            "time": stamp,
                            **{
                                key: float(candle[key])
                                for key in ("open", "high", "low", "close", "volume")
                            },
                        }
                    )
        rows.sort(key=lambda row: row["time"])
        meta = _rows(data, "output1")
        confirmed = (
            timeframe != _DAILY_TIMEFRAME
            and bool(meta)
            and str(meta[0].get("next", "")).strip() == "0"
        )
        # Daily empty windows and cursor stalls don't certify retention. Let the
        # caller try an earlier window, bounded to three automatic attempts.
        gap_cursor = int((cursor - timedelta(days=1)).timestamp()) if cursor and not rows else None
        return {
            "candles": rows[-limit:],
            "has_more": False if confirmed else None,
            "next_before": gap_cursor,
            "boundary_reason": "venue_history_boundary"
            if confirmed
            else "empty_window"
            if not rows
            else "unconfirmed",
        }

    async def fetch_daily_history(
        self, symbol: str, *, since: datetime, adjusted: bool
    ) -> list[dict[str, Any]]:
        """Every daily bar from the session ``since`` falls in, oldest first.

        ``adjusted=False`` is the price that traded that day; ``True`` is the
        same bar split- and dividend-adjusted as of today, the series
        `fetch_ohlcv` serves. A caller that keeps history keeps the first and
        derives the second from the two together, because the adjusted series
        moves backwards every time a dividend is paid.

        Empty when the venue holds nothing from ``since``.
        """

        if since.tzinfo is None or since.utcoffset() is None:
            raise ValueError("since must be timezone-aware")
        instrument = self._instrument(symbol)
        candles = await self._collect_daily(instrument, limit=1, since=since, adjusted=adjusted)
        return [candles[key] for key in sorted(candles) if key >= since]

    async def fetch_dividends(self, symbol: str, *, start: date, end: date) -> list[KisDividend]:
        """The confirmed cash dividends whose ex-date falls in ``[start, end]``.

        Read from the period-rights inquiry, which matches its product number
        as a prefix -- ``SPY`` answers ``SPYI`` and ``SPYD`` too -- so rows are
        kept by exact symbol. A dividend the venue still marks as expected
        (``dfnt_yn`` not ``Y``) may change and is left out.

        ``start`` may not precede T+1 settlement (2024-05-28): before it the
        ex-date was a business day earlier than the record date this read
        states, and a dividend placed on the wrong side of an ex-date is worse
        than one not read.
        """

        if start < _T_PLUS_ONE:
            raise ValueError(
                f"kis dividends are read from {_T_PLUS_ONE.isoformat()}, when the record date "
                "it states became the ex-date"
            )
        if end < start:
            raise ValueError("dividend window ends before it starts")
        instrument = self._instrument(symbol)
        dividends: dict[tuple[str, date], KisDividend] = {}
        for code, kind in _DIVIDEND_RIGHTS.items():
            params = {
                "RGHT_TYPE_CD": code,
                # Local record date: the date a US dividend is stated against.
                "INQR_DVSN_CD": "02",
                "INQR_STRT_DT": start.strftime("%Y%m%d"),
                "INQR_END_DT": end.strftime("%Y%m%d"),
                "PDNO": instrument.symbol,
                "PRDT_TYPE_CD": "",
                "CTX_AREA_NK50": "",
                "CTX_AREA_FK50": "",
            }
            tr_cont = ""
            for _ in range(_MAX_ACCOUNT_PAGES):
                data, continuation = await self._request(
                    _PERIOD_RIGHTS_PATH, _PERIOD_RIGHTS_TR_ID, params=params, tr_cont=tr_cont
                )
                for row in _rows(data, "output"):
                    dividend = _dividend(row, instrument.symbol, kind)
                    if dividend is not None and start <= dividend.ex_date <= end:
                        dividends[(kind, dividend.ex_date)] = dividend
                if continuation not in _CONTINUES:
                    break
                params["CTX_AREA_NK50"] = str(data.get("ctx_area_nk50", "")).strip()
                params["CTX_AREA_FK50"] = str(data.get("ctx_area_fk50", "")).strip()
                tr_cont = "N"
            else:
                raise LiveError(
                    f"kis kept offering more pages of rights than {_MAX_ACCOUNT_PAGES} allows"
                )
        return sorted(dividends.values(), key=lambda item: (item.ex_date, item.kind))

    async def fetch_dividend_announcements(
        self, symbol: str, *, start: date, end: date
    ) -> list[KisDividendAnnouncement]:
        """The cash dividends announced for ``symbol`` whose ex-date falls in ``[start, end]``.

        From the rights summary, which states the dates and no amount. One
        request: the summary is not paged.
        """

        if end < start:
            raise ValueError("dividend window ends before it starts")
        instrument = self._instrument(symbol)
        data, _continuation = await self._request(
            _RIGHTS_SUMMARY_PATH,
            _RIGHTS_SUMMARY_TR_ID,
            params={
                "NCOD": "US",
                "SYMB": instrument.symbol,
                "ST_YMD": start.strftime("%Y%m%d"),
                "ED_YMD": end.strftime("%Y%m%d"),
            },
        )
        announced: dict[date, KisDividendAnnouncement] = {}
        for row in _rows(data, "output1"):
            if str(row.get("ca_title", "")).strip() != _CASH_DIVIDEND_TITLE:
                continue
            ex_date = _venue_date(row.get("div_lock_dt"))
            if ex_date is None or not start <= ex_date <= end:
                continue
            announced[ex_date] = KisDividendAnnouncement(
                symbol=instrument.symbol,
                ex_date=ex_date,
                record_date=_venue_date(row.get("record_dt")),
                pay_date=_venue_date(row.get("pay_dt")),
                announced_date=_venue_date(row.get("anno_dt")),
            )
        return [announced[key] for key in sorted(announced)]

    async def _collect_daily(
        self,
        instrument: KisInstrument,
        *,
        limit: int,
        since: datetime | None,
        adjusted: bool = True,
    ) -> dict[datetime, dict[str, Any]]:
        """Walk daily pages backwards from the latest, oldest cursor first."""

        collected: dict[datetime, dict[str, Any]] = {}
        cursor: date | None = None
        for _ in range(_MAX_HISTORY_PAGES):
            data, _continuation = await self._request(
                _DAILY_PRICE_PATH,
                _DAILY_PRICE_TR_ID,
                params={
                    "AUTH": "",
                    "EXCD": instrument.market,
                    "SYMB": instrument.symbol,
                    # ``0`` is the daily series. Weekly and monthly exist here
                    # too but are not timeframes Ohlryn spells.
                    "GUBN": "0",
                    "BYMD": cursor.strftime("%Y%m%d") if cursor else "",
                    # Split- and dividend-adjusted by default, so a live read
                    # and a stored history describe the same instrument across
                    # a corporate action instead of disagreeing by the split
                    # factor. ``0`` is the price that traded.
                    "MODP": "1" if adjusted else "0",
                    "KEYB": "",
                },
            )
            page = {
                candle["date"]: candle
                for row in _rows(data, "output2")
                if (candle := _daily_candle(row)) is not None
            }
            if not page:
                return collected
            collected.update(page)
            if _window_is_covered(collected, since=since, limit=limit):
                return collected
            # The next page is asked for from the oldest bar this one carried,
            # not from the day before it. Stepping past the boundary would
            # skip whatever sits between the two cursors whenever the venue
            # treats its own cursor as exclusive, and a hole in the middle of
            # a window is invisible to a check on the window's oldest bar.
            # Re-asking from the boundary costs one repeated bar, which the
            # timestamp-keyed collection drops.
            next_cursor = min(page).date()
            if cursor is not None and next_cursor >= cursor:
                # The venue answered the same window again; another identical
                # request would loop rather than reach further back.
                return collected
            cursor = next_cursor
        raise LiveError(
            f"kis daily history for {instrument.symbol} needed more than "
            f"{_MAX_HISTORY_PAGES} pages; ask for a shorter window"
        )

    async def _collect_minute(
        self,
        instrument: KisInstrument,
        timeframe: str,
        *,
        limit: int,
        since: datetime | None,
    ) -> dict[datetime, dict[str, Any]]:
        """Walk minute pages backwards, advancing KIS's own ``KEYB`` cursor."""

        minutes = _MINUTE_TIMEFRAMES[timeframe]
        collected: dict[datetime, dict[str, Any]] = {}
        keyb = ""
        following = ""
        for _ in range(_MAX_HISTORY_PAGES):
            data, _continuation = await self._request(
                _MINUTE_PRICE_PATH,
                _MINUTE_PRICE_TR_ID,
                params={
                    "AUTH": "",
                    "EXCD": instrument.market,
                    "SYMB": instrument.symbol,
                    "NMIN": minutes,
                    # Include the previous session, so a page that starts just
                    # after an open still reaches the session before it.
                    "PINC": "1",
                    "NEXT": following,
                    "NREC": str(_MINUTE_PAGE_SIZE),
                    "FILL": "",
                    "KEYB": keyb,
                },
            )
            page = {
                candle["date"]: candle
                for row in _rows(data, "output2")
                if (candle := _minute_candle(row)) is not None
            }
            if not page:
                return collected
            collected.update(page)
            if _window_is_covered(collected, since=since, limit=limit):
                return collected
            meta = _rows(data, "output1")
            if meta and str(meta[0].get("next", "")).strip() == "0":
                return collected
            # Asked for from the oldest bar itself rather than one step before
            # it, for the reason in ``_collect_daily``: a cursor that steps
            # past the boundary drops whatever lies between the pages, and
            # nothing downstream would see the hole. The repeated boundary bar
            # is dropped by the timestamp-keyed collection.
            next_keyb = min(page).astimezone(ET).strftime("%Y%m%d%H%M%S")
            if keyb and next_keyb >= keyb:
                return collected
            keyb = next_keyb
            following = "1"
        raise LiveError(
            f"kis {timeframe} history for {instrument.symbol} needed more than "
            f"{_MAX_HISTORY_PAGES} pages; ask for a shorter window"
        )

    # ---- orders ----------------------------------------------------------

    def _parse_open_order(self, row: Mapping[str, Any]) -> ExchangeOrder:
        order_id = str(row.get("odno") or "").strip()
        ordered = _float(row.get("ft_ord_qty"))
        executed = _float(row.get("ft_ccld_qty"))
        price = _float(row.get("ft_ord_unpr3"))
        return ExchangeOrder(
            order_id=order_id,
            client_order_id="",
            symbol=str(row.get("pdno") or "").strip().upper(),
            # An order in the unfilled book is working; whether any of it has
            # traded is what separates the two open states, and reporting both
            # as PENDING hides a partial fill from anything sizing against it.
            status=(
                OrderStatus.PARTIALLY_FILLED if 0 < executed < ordered else OrderStatus.PENDING
            ),
            # The unfilled-order response publishes no order-division field, so
            # the resting price is the only evidence of the order's kind.
            type=OrderType.LIMIT if price > 0 else OrderType.MARKET,
            side=_order_side(row),
            position_side=ExchangePositionSide.BOTH,
            price=price,
            avg_price=_float(row.get("ft_ccld_unpr3")),
            orig_qty=ordered,
            exec_qty=executed,
            exec_quote=_float(row.get("ft_ccld_amt3")),
            # KIS overseas orders are day orders, and this enum has no member
            # for one. GTC is the nearest value and it overstates the order's
            # life; nothing in this read-only stage consumes it.
            time_in_force=TimeInForce.GTC,
            updated_at=_order_time(row, order_id=order_id),
        )

    async def _open_order_rows(
        self, *, markets: tuple[str, ...] | None = None, retry_rate_limit: bool = True
    ) -> list[dict[str, Any]]:
        tr_id = _OPEN_ORDERS_TR_ID[self.environment.value]
        rows: list[dict[str, Any]] = []
        for market in markets if markets is not None else self._account_markets:
            # Blank on both environments, which is deliberately not what
            # ``_order_history`` does. The two endpoints document this
            # parameter differently: the fill history says a paper account
            # cannot use a sort order at all, so that one splits on
            # environment; this one is documented as ``""`` against
            # ``TTTS3018R``, the only transaction id it has, so blank is the
            # answer for every account. Nothing here depends on the order rows
            # arrive in either way.
            params = self._account_params(market) | {"SORT_SQN": ""}
            rows.extend(
                await self._paginate(
                    _OPEN_ORDERS_PATH,
                    tr_id,
                    params,
                    output_key="output",
                    retry_rate_limit=retry_rate_limit,
                )
            )
        return rows

    async def get_open_orders(
        self, symbol: str | None = None, *, retry_rate_limit: bool = True
    ) -> list[ExchangeOrder]:
        rows = await self._open_order_rows(retry_rate_limit=retry_rate_limit)
        wanted = self.clean_symbol(symbol) if symbol else None
        orders = [self._parse_open_order(row) for row in rows]
        return [order for order in orders if wanted is None or order.symbol == wanted]

    async def get_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> ExchangeOrder | None:
        if not order_id:
            raise ValueError("kis identifies an order by its venue order id")
        now = datetime.now(ET)
        history = await self._order_history(
            start=(now - timedelta(days=7)).date(),
            end=now.date(),
            order_id=order_id,
        )
        return history[0] if history else None

    async def get_orders(
        self,
        symbol: str,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        limit: int = 500,
    ) -> list[ExchangeOrder]:
        now = datetime.now(ET)
        start = (start_date.astimezone(ET) if start_date else now - timedelta(days=30)).date()
        end = (end_date.astimezone(ET) if end_date else now).date()
        history = await self._order_history(start=start, end=end)
        clean = self.clean_symbol(symbol)
        return [order for order in history if order.symbol == clean][:limit]

    async def _order_history(
        self,
        *,
        start: date,
        end: date,
        order_id: str | None = None,
    ) -> list[ExchangeOrder]:
        # A paper account accepts only the blank "everything" spellings of the
        # product, market and sort parameters; a live one wants ``%`` for the
        # first two. Sending the live spelling to a paper account is refused
        # rather than narrowed, so the two are not interchangeable.
        everything = "%" if self.environment is KisEnvironment.REAL else ""
        params = {
            **self._account_fields(),
            "PDNO": everything,
            # Both dates are the exchange's own, as is each row's ``ord_dt``.
            # The rows' clock times are not: they come back in Korean time
            # (see `_order_time`).
            "ORD_STRT_DT": start.strftime("%Y%m%d"),
            "ORD_END_DT": end.strftime("%Y%m%d"),
            "SLL_BUY_DVSN": "00",
            "CCLD_NCCS_DVSN": "00",
            "OVRS_EXCG_CD": everything,
            "SORT_SQN": "DS" if self.environment is KisEnvironment.REAL else "",
            "ORD_DT": "",
            "ORD_GNO_BRNO": "",
            "ODNO": order_id or "",
            "CTX_AREA_FK200": "",
            "CTX_AREA_NK200": "",
        }
        rows = await self._paginate(
            _ORDER_HISTORY_PATH,
            _ORDER_HISTORY_TR_ID[self.environment.value],
            params,
            output_key="output",
        )
        if order_id:
            rows = [row for row in rows if str(row.get("odno") or "").strip() == order_id]
        return [self._parse_historical_order(row) for row in rows]

    def _parse_historical_order(self, row: Mapping[str, Any]) -> ExchangeOrder:
        order_id = str(row.get("odno") or "").strip()
        ordered = _float(row.get("ft_ord_qty"))
        executed = _float(row.get("ft_ccld_qty"))
        remaining = _float(row.get("nccs_qty"))
        return ExchangeOrder(
            order_id=order_id,
            client_order_id="",
            symbol=str(row.get("pdno") or "").strip().upper(),
            status=_history_status(row, ordered=ordered, executed=executed, remaining=remaining),
            type=OrderType.LIMIT if _float(row.get("ft_ord_unpr3")) > 0 else OrderType.MARKET,
            side=_order_side(row),
            position_side=ExchangePositionSide.BOTH,
            price=_float(row.get("ft_ord_unpr3")),
            avg_price=_float(row.get("ft_ccld_unpr3")),
            orig_qty=ordered,
            exec_qty=executed,
            exec_quote=_float(row.get("ft_ccld_amt3")),
            time_in_force=TimeInForce.GTC,
            updated_at=_order_time(row, order_id=order_id),
        )

    # ---- streams ---------------------------------------------------------

    async def _stream_key(self, rejected_key: str | None = None) -> str:
        """Share one metered renewal between price and execution streams."""

        async with self._stream_approval_lock:
            if self._stream_approval_key is not None and self._stream_approval_key != rejected_key:
                return self._stream_approval_key
            await self._claim_budget("/oauth2/Approval", wait=True)
            key = await self._auth.approval_key(self.async_session, rejected_key=rejected_key)
            self._stream_approval_key = key
            return key

    def _stream_transport(self) -> KisStreamManager:
        if self._shared_stream is None:
            if self._stream_approval_key is None:
                raise UnsupportedOperation("kis websocket needs initialize() first")
            self._shared_stream = KisStreamManager(
                approval_key=self._stream_approval_key,
                approval_key_provider=self._stream_key,
                testnet=self.environment is KisEnvironment.DEMO,
            )
        return self._shared_stream

    def order_stream(self) -> OrderStreamBinding:
        """The account's execution notices, which need the account's HTS id.

        Subscribed with that id rather than with an instrument, so one
        subscription covers the HTS login's linked accounts and costs one slot
        of the socket's cap rather than one per instrument. The logical feed
        passes only notices matching this client's full account identity.

        Refused rather than skipped when the id is absent. A stream is an
        accelerator and a run without one is correct, so the caller catches
        this and polls — but it has to be told, because a binding that silently
        carried nothing would report a venue as pushing fills it never sends.
        """

        self._account()
        if self._stream_approval_key is None:
            raise UnsupportedOperation(
                "kis websocket needs an approval key; call initialize() first"
            )
        if self._hts_id is None:
            raise UnsupportedOperation(
                "kis execution notices are subscribed with the account's HTS id; "
                "state it as the venue credential hts_id_env to use this stream"
            )
        transaction = NOTICE_TR_ID[self.environment.value]
        return OrderStreamBinding(
            manager=self._stream_transport().consumer(transaction, account_ids=self._account()),
            order_events=(transaction,),
            subscriptions=(f"{transaction}:{self._hts_id.reveal()}",),
        )

    def market_stream(self, symbols: Sequence[str]) -> MarketStreamBinding:
        """The price feed, and which stream carries which instrument.

        Built from the instrument master rather than from the symbols as given,
        because the venue spells an instrument on this socket as ``D`` plus its
        market plus its ticker — and which market a ticker is on is exactly what
        the master is for.

        A caller reaching this before :meth:`initialize` gets the master's
        refusal, not an empty mapping: a binding that silently carried no
        streams would report every price as needing a fetch.
        """

        if self._stream_approval_key is None:
            raise UnsupportedOperation(
                "kis websocket needs an approval key; call initialize() first"
            )
        streams = {}
        for symbol in symbols:
            instrument = self._instrument(symbol)
            streams[symbol] = price_stream_name(instrument.realtime_symbol)
        return MarketStreamBinding(
            manager=self._stream_transport().consumer(PRICE_TR_ID),
            mark_price_streams=streams,
        )

    # ---- writing -----------------------------------------------------------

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
        """Place one limit order and report it as the venue accepted it.

        **A client order id is refused rather than echoed.** KIS carries no
        field for one: the order body names the account, the venue, the ticker,
        a quantity and a price, and nothing else comes back out. A caller that
        passed one would get it returned from this call and then fail to find
        it on any later read, because the venue never stored it. Refusing names
        that at the one place that can, instead of handing back an identity
        that exists only in this process.

        Whoever needs to recognise its own resting orders here has to do it by
        the venue's order id.
        """

        self._account()
        if order_type.upper() != "LIMIT":
            raise UnsupportedOperation(
                "kis overseas stock takes limit orders only; it has no market order"
            )
        if price is None:
            raise UnsupportedOperation("kis limit orders require a price")
        if client_order_id is not None:
            raise UnsupportedOperation(
                "kis carries no client order id; identify an order by the venue id it answers"
            )
        normalized = side.upper()
        if normalized not in {"BUY", "SELL"}:
            raise UnsupportedOperation(f"kis order side must be BUY or SELL, not {side!r}")

        instrument = self._instrument(symbol)
        quantity = self.round_amount(symbol, amount)
        limit = self.round_price(symbol, price)
        if Decimal(quantity) <= 0:
            raise UnsupportedOperation(
                f"kis order for {symbol} rounds to no whole shares from {amount}"
            )
        body = {
            **self._account_fields(),
            # The long code. `market` is the master's short spelling (`NAS`),
            # and the trading endpoints take `NASD`.
            "OVRS_EXCG_CD": instrument.long_market,
            "PDNO": instrument.symbol,
            "ORD_QTY": quantity,
            "OVRS_ORD_UNPR": limit,
            "ORD_SVR_DVSN_CD": "0",
            "ORD_DVSN": _LIMIT_ORDER_DIVISION,
        }
        if normalized == "SELL":
            # The venue asks a sell to name which lot it is selling from, and
            # "00" is the ordinary one. A buy carries no such field.
            body["SLL_TYPE"] = "00"

        transaction = (_BUY_TR_ID if normalized == "BUY" else _SELL_TR_ID)[self.environment.value]
        data = await self._order_write(_ORDER_PATH, transaction, body)

        output = data.get("output") or {}
        venue_order_id = str(output.get("ODNO", "")).strip()
        if not venue_order_id:
            # The only handle this venue gives out. Without it the order cannot
            # be cancelled or followed, so an acknowledgement that omits it is
            # not an acknowledgement this connector can report.
            raise AmbiguousOrderSubmission(
                self.name, "no-odno", "kis accepted the order without naming it"
            )
        return ExchangeOrder(
            order_id=venue_order_id,
            client_order_id="",
            symbol=symbol,
            status=OrderStatus.PENDING,
            type=OrderType.LIMIT,
            side=OrderSide.BUY if normalized == "BUY" else OrderSide.SELL,
            position_side=ExchangePositionSide.BOTH,
            price=float(limit),
            avg_price=0.0,
            orig_qty=float(quantity),
            exec_qty=0.0,
            exec_quote=0.0,
            # Not GTC. A US stock order rests for this session and the venue
            # cancels what is unfilled at the close.
            time_in_force=TimeInForce.DAY,
            updated_at=datetime.now(UTC),
        )

    async def cancel_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        """Cancel one resting order, by the venue id it was acknowledged with."""

        if client_order_id is not None:
            raise UnsupportedOperation(
                "kis carries no client order id; cancel by the venue id it answers"
            )
        if not order_id:
            raise UnsupportedOperation("kis cancellation requires the venue order id")

        resting = await self._open_order(symbol, order_id)
        if resting is None:
            # Already gone -- filled or cancelled between the caller deciding
            # and this call. Nothing is resting, which is what was asked for.
            return {"symbol": symbol, "order_id": order_id, "status": "not-resting"}
        return await self._cancel_resting(symbol, resting)

    async def _cancel_resting(self, symbol: str, resting: ExchangeOrder) -> dict[str, Any]:
        """Cancel an order already read off the book.

        Takes the order rather than its id so a caller that has just listed the
        book does not make this read it again. Cancelling everything on an
        instrument is the case that makes the difference: one listing plus one
        write each, instead of a fresh listing per order -- and a listing is
        itself one call per account market -- against a budget that is two
        requests a second on a paper account.

        The quantity is the order's own remaining, from that read. A cancel
        that states some other number is at best ignored and at worst cancels
        that many shares and leaves the rest resting; the venue accepts it
        either way, so nothing here would say which happened.
        """

        instrument = self._instrument(symbol)
        remaining = resting.orig_qty - resting.exec_qty
        body = {
            **self._account_fields(),
            "OVRS_EXCG_CD": instrument.long_market,
            "PDNO": instrument.symbol,
            "ORGN_ODNO": resting.order_id,
            "RVSE_CNCL_DVSN_CD": _CANCEL_DIVISION,
            "ORD_QTY": self.round_amount(symbol, remaining),
            "OVRS_ORD_UNPR": "0",
        }
        # Not `_order_write`. That translates a failure into a *submission*
        # outcome, and `DefinitiveOrderRejection` means "the venue refused this
        # order before accepting it" -- which is not what a refused cancel is.
        # Binance and Bybit both let a cancel's venue error through as itself.
        #
        # Measured on a live account 2026-09-17: cancelling immediately after
        # an acknowledgement is refused with `APBK0047`, "거래소 미접수" -- KIS
        # accepted the order but the US exchange has not, and until it does the
        # order cannot be amended or cancelled. A second attempt seconds later
        # succeeded. Reporting the first as a definitive rejection would read
        # as "this cancel will never work".
        #
        # **Nothing here retries it, and the runtime only sometimes does.**
        # `LiveExecutionEngine.tick` re-requests a cancel for an order left in
        # `CANCEL_PENDING` -- but not one whose intent `rests`, which it skips
        # by design so a long-lived resting order is not expired on a seconds
        # deadline (`execution.py:783`). So for a resting order a refused
        # cancel is asked once. A caller that must see it through watches for
        # `KisAPIError.code == "APBK0047"` and asks again.
        data = await self._submit(_CANCEL_PATH, _CANCEL_TR_ID[self.environment.value], body)
        return dict(data.get("output") or {})

    async def cancel_all_open_orders(self, symbol: str) -> dict[str, Any]:
        """Cancel every resting order on one instrument.

        KIS has no bulk cancel for overseas stock, so this is one listing and
        then one write per order.

        **It does not stop at the first failure**, and **it returns only when
        every one of them went.** Those are two separate decisions and both
        matter.

        Stopping at the first failure leaves the rest resting with no record of
        which ones, which is the worst outcome available on a flatten. So every
        order is attempted.

        Returning after a partial would be worse in a different way. Binance and
        Bybit both raise on a failed cancel and return `{"status": "CANCELED"}`
        otherwise, so the contract a caller writes against is "it returned, so
        the book is empty" -- and `IExchange` states no other. A caller reading
        a partial result as success records a completed flatten while orders
        rest on a funded account. Every failure is named in one refusal instead.
        """

        resting = await self.get_open_orders(symbol)
        cancelled: list[str] = []
        failed: dict[str, str] = {}
        for order in resting:
            try:
                await self._cancel_resting(symbol, order)
            except (LiveError, UnsupportedOperation) as exc:
                failed[order.order_id] = str(exc)
            else:
                cancelled.append(order.order_id)
        if failed:
            raise LiveError(
                f"kis cancelled {len(cancelled)} of the {len(resting)} orders resting on "
                f"{symbol}; these are still there -- "
                + "; ".join(f"{order_id}: {reason}" for order_id, reason in failed.items())
            )
        return {"status": "CANCELED", "symbol": symbol, "cancelled": cancelled}

    async def _order_write(
        self,
        path: str,
        transaction: str,
        body: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Submit one order and translate its failure into what it means.

        Only submission goes through here. A cancellation's failure is not a
        submission outcome, so it is raised as the venue error it is.

        A refusal KIS *answered* is definitive: the venue spells a refusal in
        the body of an HTTP 200 with `rt_cd` set, so a well-formed envelope
        means it read the request and declined it. Nothing was placed.

        A body that is *not* that envelope proves nothing. `_submit` raises
        `KisUnanswered` for it, and it lands here as ambiguous -- an HTML 502
        from a gateway in front of KIS says the answer was lost, not that the
        order was refused.

        A request that never got an answer is ambiguous, and the runtime treats
        the two differently -- one marks the order rejected, the other opens a
        recovery. Reporting a timeout as a rejection would let a resting order
        go unwatched.

        **Per-second refusals are definitive here**, as they are on Binance and
        Bybit. `ohlryn.application.live.runner` records that a submission
        refused for request rate used to raise `AmbiguousOrderSubmission`, and
        that its coordinator declined to retry one on that basis. On KIS the
        opposite is provable: `EGW00201` arrives in an `rt_cd` envelope,
        which is the venue having read the request and declined it, so nothing
        is resting and a retry cannot double anything. Reporting it as
        ambiguous would open a recovery for an order that certainly does not
        exist.
        """

        try:
            return await self._submit(path, transaction, body)
        except KisAuthError as exc:
            # Nothing was sent, so operationally this is a rejection -- but say
            # what actually failed. Blaming the venue for declining an order it
            # never saw sends an operator to read KIS refusal codes for what is
            # an expired credential or a dead socket to the token endpoint.
            raise DefinitiveOrderRejection(
                self.name, "auth", f"kis could not authenticate the order: {exc}"
            ) from exc
        except KisAPIError as exc:
            raise DefinitiveOrderRejection(self.name, exc.code, exc.message) from exc
        except KisUnanswered as exc:
            raise AmbiguousOrderSubmission(
                self.name,
                "no-answer",
                "kis did not answer the order; it may or may not have been accepted",
            ) from exc

    async def _open_order(self, symbol: str, order_id: str) -> ExchangeOrder | None:
        """One resting order by its venue id, or `None` when it is not on the book.

        `None` rather than a refusal: an order that is gone by the time someone
        asks to cancel it has usually just filled, and that is an ordinary race
        rather than a caller mistake.
        """

        for order in await self.get_open_orders(symbol):
            if order.order_id == order_id:
                return order
        return None

    async def get_executions(self, symbol: str, order_id: str) -> list[ExchangeExecution]:
        """Refuse: KIS publishes no per-fill ledger for overseas stock.

        Its fill history reports an order's cumulative executed quantity and
        average price, not the individual executions or the commission charged
        for each. Synthesizing one execution from those aggregates would report
        a fee of zero as a fee the venue charged.
        """

        raise UnsupportedOperation("kis publishes order-level fill totals, not an execution ledger")


def _venue_date(value: Any) -> date | None:
    """A ``YYYYMMDD`` the venue states, or None where it states none."""

    text = str(value or "").strip()
    if len(text) != 8 or not text.isdigit():
        return None
    return datetime.strptime(text, "%Y%m%d").date()


def _dividend(row: Mapping[str, Any], symbol: str, kind: str) -> KisDividend | None:
    """One period-rights row as a confirmed dividend of exactly ``symbol``, or None."""

    if str(row.get("pdno", "")).strip() != symbol:
        return None
    if str(row.get("dfnt_yn", "")).strip().upper() != "Y":
        return None
    # A confirmed dividend of this symbol that cannot be read is a failure, not
    # an absence: dropped, it would read as "no dividend" to the strategy.
    ex_date = _venue_date(row.get("acpl_bass_dt"))
    try:
        # Per share in the trading currency; ``cash_alct_rt`` is the same
        # figure as a percentage of one unit.
        amount = Decimal(str(row.get("alct_frcr_unpr", "")).strip())
    except ArithmeticError:
        amount = Decimal("NaN")
    if ex_date is None or not amount.is_finite() or amount <= 0:
        raise LiveError(
            f"kis stated a confirmed {kind} dividend of {symbol} it did not date or price"
        )
    return KisDividend(
        symbol=symbol,
        kind=kind,
        ex_date=ex_date,
        amount=amount,
        currency=str(row.get("crcy_cd") or "").strip() or "USD",
    )


def _window_is_covered(
    candles: Mapping[datetime, Any], *, since: datetime | None, limit: int
) -> bool:
    """Whether walking further back would add anything the caller asked for."""

    if not candles:
        return False
    if since is not None:
        return min(candles) <= since
    return len(candles) >= limit


def _held_quantity(row: Mapping[str, Any]) -> float:
    """Shares held, which is not the same number as shares orderable.

    ``ord_psbl_qty`` is what may still be sold, so a resting sell order
    subtracts from it while the shares are still held. Sizing against it
    under-reports the position by exactly the quantity already working.

    A row that does not carry the field raises rather than reading as zero.
    Zero is how this connector spells "no position", so defaulting to it would
    turn a renamed or missing field into an account that reports itself flat —
    and a planner handed a flat account buys its whole target from scratch.
    """

    quantity = _optional_float(row.get("ovrs_cblc_qty"))
    if quantity is None:
        raise ValueError(
            f"KIS holding {row.get('ovrs_pdno') or '<unnamed>'} carries no balance quantity"
        )
    return quantity


def _position_value(row: Mapping[str, Any]) -> float:
    """This holding's market value, falling back to price times quantity.

    ``frcr_pchs_amt1`` beside it is the *purchase* amount and never the
    valuation, so it is not a fallback: using it would price a position at
    what it cost.

    When neither the valuation nor a price is there, the holding has no value
    this connector can state, and it says so. Falling through to zero would
    put a number into the equity that the subtraction of unrealized PnL then
    turns negative — a cost basis below nothing, from a field that was simply
    absent.
    """

    valued = _optional_float(row.get("ovrs_stck_evlu_amt"))
    if valued is not None:
        return valued
    price = _optional_float(row.get("now_pric2"))
    if price is None:
        raise ValueError(
            f"KIS holding {row.get('ovrs_pdno') or '<unnamed>'} carries neither "
            "a valuation nor a price"
        )
    return _held_quantity(row) * price


def _reserved_cash(rows: Sequence[Mapping[str, Any]]) -> float:
    """Cash the account has committed to buy orders that have not filled.

    KIS answers the balance question with *orderable* currency, which already
    has this subtracted, and the shares are not in the holdings yet either. So
    for as long as a buy rests, that money is in neither figure, and an equity
    built from the two alone is short by the whole working notional. It is
    reconstructed from the orders rather than guessed at.

    Read from the venue's rows rather than from parsed orders, and reading only
    the four fields it needs. Equity would otherwise inherit every reason an
    order fails to parse — a status this connector has not seen, an order with
    no timestamp — and one unreadable resting order would make the account's
    NAV unreadable with it. Those refusals belong to :meth:`get_open_orders`,
    which is about the orders; this is about the money.

    Two things it is not. It is a *lower* bound: KIS holds estimated fees
    alongside an order's value, and an FX buffer on a cross-currency account,
    so slightly more was taken out than is added back here. And it is not a
    snapshot — the holdings are read first, so a buy that fills between the two
    reads is in neither. That ordering is deliberate: the money goes missing
    for one read rather than being counted twice, which under-reports equity
    and makes a planner under-buy rather than overdraw.
    """

    reserved = 0.0
    for row in rows:
        code = str(row.get("sll_buy_dvsn_cd") or "").strip()
        if code != _BUY_CODE:
            if code not in _SELL_BUY_CODES:
                # Not knowably a buy, so it reserves nothing here, and the read
                # that is *about* the orders refuses the same row loudly. This
                # is logged at error rather than warning because a deployment
                # that only reads the balance never meets that refusal: for it,
                # this line is the sole signal that equity is now understated.
                logger.error(
                    "kis open order %s carries an unknown buy/sell code %r; "
                    "the cash it may reserve is missing from this account's equity",
                    row.get("odno") or "<unnamed>",
                    code,
                )
            continue
        remaining = _float(row.get("ft_ord_qty")) - _float(row.get("ft_ccld_qty"))
        if remaining <= 0:
            continue
        price = _optional_float(row.get("ft_ord_unpr3"))
        if price is None or price <= 0:
            # A resting buy holds cash whether or not this connector can price
            # it. KIS converts a US market order to a limit before it rests, so
            # a working buy without a price is not an expected shape — and
            # skipping it would put the gap this function exists to close back
            # into the equity, silently.
            raise ValueError(
                f"KIS resting buy {row.get('odno') or '<unnamed>'} carries no usable price, "
                "so the cash it reserves cannot be stated"
            )
        reserved += remaining * price
    return reserved


def _daily_candle(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """One daily bar, stamped at UTC midnight of the session it covers.

    KIS states a daily bar's date and no time, so there is no venue timestamp
    to report. UTC midnight of that date is how a stored daily bar is stamped,
    and a live run merges this bar onto that stored history by open time. A
    bar stamped at New York midnight instead (04:00 UTC) lands four hours off
    the stored one for the same session, and the merged frame holds two daily
    intervals that overlap.
    """

    day = str(row.get("xymd") or "").strip()
    if len(day) != 8 or not day.isdigit():
        return None
    return {
        "date": datetime.strptime(day, "%Y%m%d").replace(tzinfo=UTC),
        "open": _float(row.get("open")),
        "high": _float(row.get("high")),
        "low": _float(row.get("low")),
        # The daily series spells the close ``clos`` and the minute series
        # spells it ``last``. They are the same field under two names.
        "close": _float(row.get("clos")),
        "volume": _float(row.get("tvol")),
    }


def _minute_candle(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """One minute bar, whose ``xymd``/``xhms`` are exchange-local by definition.

    The response carries the Korean-time pair ``kymd``/``khms`` beside them,
    which is what makes the local reading of these two unambiguous.
    """

    stamp = f"{str(row.get('xymd') or '').strip()}{str(row.get('xhms') or '').strip()}"
    if len(stamp) != 14 or not stamp.isdigit():
        return None
    return {
        "date": datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=ET).astimezone(UTC),
        "open": _float(row.get("open")),
        "high": _float(row.get("high")),
        "low": _float(row.get("low")),
        "close": _float(row.get("last")),
        "volume": _float(row.get("evol")),
    }


def _decode(body: bytes, status: int, path: str) -> dict[str, Any]:
    try:
        decoded = json.loads(body)
    except ValueError as exc:
        raise KisAPIError(
            status,
            f"kis answered {path} with a body that is not JSON",
            status=status,
            endpoint=path,
        ) from exc
    if not isinstance(decoded, Mapping):
        raise KisAPIError(status, f"kis answered {path} with a non-object body", endpoint=path)
    return dict(decoded)


def _split_account_no(value: str) -> tuple[str, str]:
    """``12345678-01`` -> ``("12345678", "01")``.

    An account number without the product-code suffix is rejected here rather
    than becoming two empty strings that every request afterwards carries: KIS
    answers a request with a blank ``CANO`` as a refusal about something else.
    """

    cano, separator, product_code = value.strip().partition("-")
    if not separator or not cano.isdigit() or not product_code.isdigit():
        raise ValueError("kis account number must be spelled as 12345678-01")
    return cano, product_code


def _history_status(
    row: Mapping[str, Any],
    *,
    ordered: float,
    executed: float,
    remaining: float,
) -> OrderStatus:
    """Derive an order's end state from quantities first, text second.

    Quantities are unambiguous and stable; ``prcs_stat_name`` is localized
    prose that only has to be consulted for the one distinction quantities
    cannot express — an order that stopped short because it was cancelled
    rather than because it is still working.
    """

    if str(row.get("rjct_rson") or "").strip():
        return OrderStatus.REJECTED
    # Three numbers have to agree before an order is called finished: the venue
    # says nothing is left, and what traded covers what was asked for. When
    # they disagree the order falls through to the partial reading, which is
    # the safe one — calling a partial fill complete strands the remainder.
    if executed >= ordered > 0 and remaining <= 0:
        return OrderStatus.FILLED
    if "취소" in str(row.get("prcs_stat_name") or ""):
        return OrderStatus.CANCELED
    if executed > 0:
        return OrderStatus.PARTIALLY_FILLED
    return OrderStatus.PENDING


__all__ = [
    "KisDividend",
    "KisDividendAnnouncement",
    "KisEnvironment",
    "KisUsStockClient",
    "require_aiohttp",
]
