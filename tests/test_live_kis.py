"""KIS overseas stock behaviour pinned to captured and documented responses.

Every test here runs against a fake session that refuses to place an order, so
the read-only claim is proved by the suite rather than asserted in a comment.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import functools
import io
import json
import logging
import stat
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiohttp
import pandas as pd
import pytest
from _clocks import InstantClock
from _execution_doubles import MemoryRepository, NullEventSink
from _kis_fixtures import (
    WRITE_PATHS,
    FakeKisSession,
    FakeResponse,
    VenueWriteAttempted,
    client,
    initialized_client,
    load,
    refusal,
)

from ohlryn.application.live.driven_services import VenueCandleSource
from ohlryn.application.live.stored_candles import LocalCandleStore
from ohlryn.backtest.engine.data import resolve_data_file
from ohlryn.backtest.engine.market import MarketType
from ohlryn.calendar import CalendarId, get_calendar
from ohlryn.data.providers import LiveCandleProvider
from ohlryn.live import (
    AmbiguousOrderSubmission,
    BinanceFuturesClient,
    BybitFuturesClient,
    CredentialsNotGiven,
    DefinitiveOrderRejection,
    ExchangeOrder,
    ExchangePositionDirection,
    ExchangePositionSide,
    KisAPIError,
    KisEnvironment,
    KisHistoryUnavailable,
    KisMasterUnavailable,
    KisRateLimited,
    KisUnreachable,
    KisUsStockClient,
    LiveError,
    MarginMode,
    OrderSide,
    OrderStatus,
    Secret,
    StreamData,
    TimeInForce,
    UnsupportedOperation,
)
from ohlryn.live.exchange.kis import _stream
from ohlryn.live.exchange.kis._auth import KisAuth, KisAuthError
from ohlryn.live.exchange.kis._master import EXCHANGE_LONG_CODES
from ohlryn.live.exchange.kis._stream import KisStreamManager, KisSubscriptionLimitReached
from ohlryn.live.models import OrderType as VenueOrderType
from ohlryn.models.trade import OrderType

BALANCE = "/uapi/overseas-stock/v1/trading/inquire-balance"
PSAMOUNT = "/uapi/overseas-stock/v1/trading/inquire-psamount"
OPEN_ORDERS = "/uapi/overseas-stock/v1/trading/inquire-nccs"
PRICE = "/uapi/overseas-price/v1/quotations/price"
DAILY = "/uapi/overseas-price/v1/quotations/dailyprice"
MINUTE = "/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice"
HISTORY = "/uapi/overseas-stock/v1/trading/inquire-ccnl"


async def _noop(*_a, **_k) -> None:
    return None


def account_session() -> FakeKisSession:
    """The captured account, on the three endpoints one account read fans out to."""

    session = FakeKisSession()
    session.always(BALANCE, FakeResponse(load("kis-balance.json")))
    session.always(PSAMOUNT, FakeResponse(load("kis-psamount.json")))
    session.always(OPEN_ORDERS, FakeResponse(load("kis-open-orders.json")))
    return session


# ---- credentials and account identity ----------------------------------


def test_credentials_must_arrive_as_secrets() -> None:
    with pytest.raises(TypeError):
        KisUsStockClient(
            app_key="plain",  # type: ignore[arg-type]
            app_secret=Secret("s"),
            account_no=Secret("12345678-01"),
        )


def test_account_number_without_a_product_code_is_refused() -> None:
    # Splitting it leniently leaves CANO empty on every later request, and KIS
    # answers that with a refusal about something else entirely.
    with pytest.raises(ValueError, match="12345678-01"):
        KisUsStockClient(
            app_key=Secret("k"),
            app_secret=Secret("s"),
            account_no=Secret("12345678"),
        )


def test_the_account_number_is_never_printed_in_full() -> None:
    connector, _ = client()

    assert connector.masked_account == "****5678-01"
    assert "12345678" not in repr(connector)
    assert len(connector.account_fingerprint) == 64


class _Unreachable(aiohttp.BaseConnector):
    """Fails each request inside aiohttp's own request path, before any socket.

    The failure is built from the request aiohttp assembled, so the URL in it is
    the one the venue would have been sent -- query string and all.
    """

    def __init__(self, failure) -> None:
        super().__init__()
        self._failure = failure

    async def connect(self, req, traces, timeout):
        raise self._failure(req)


def _timing_out(connector: KisUsStockClient) -> contextlib.AbstractAsyncContextManager[None]:
    # aiohttp itself turns this into ConnectionTimeoutError naming the URL.
    return _through(connector, _Unreachable(lambda req: TimeoutError()))


def _refusing(connector: KisUsStockClient) -> contextlib.AbstractAsyncContextManager[None]:
    return _through(
        connector,
        _Unreachable(
            lambda req: aiohttp.ClientConnectorError(
                req.connection_key, ConnectionRefusedError(61, "Connection refused")
            )
        ),
    )


@contextlib.asynccontextmanager
async def _through(connector: KisUsStockClient, transport: aiohttp.BaseConnector):
    connector.async_session = aiohttp.ClientSession(connector=transport)
    try:
        yield
    finally:
        await connector.async_session.close()


@contextlib.asynccontextmanager
async def _answering(connector: KisUsStockClient, answer, transport=None):
    """A loopback server that answers each request with ``answer(request)``'s raw bytes.

    Raw bytes, so what reaches aiohttp's response parser is exactly what a
    broken gateway would send, and the exception is the one its parser raises.
    ``request`` is the request line and headers as they arrived.
    """

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = await reader.readuntil(b"\r\n\r\n")
        writer.write(answer(request))
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    connector._base_url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    try:
        async with _through(connector, transport or aiohttp.TCPConnector()):
            yield
    finally:
        server.close()
        await server.wait_closed()


def _bad_status_line(connector: KisUsStockClient) -> contextlib.AbstractAsyncContextManager[None]:
    # A gateway that echoes the request into its broken status line: whatever
    # the parser quotes from the line is the account number and the app secret.
    return _answering(
        connector,
        lambda request: b"HTTP/1.1 9x9 " + b" ".join(request.split()) + b"\r\n\r\n",
    )


def _naming_the_values_bare(
    connector: KisUsStockClient, *, reminted: bool = False
) -> contextlib.AbstractAsyncContextManager[None]:
    """A gateway that names the account and the token in its own words, unlabelled.

    No ``CANO=`` and no ``Bearer`` for a shape rule to find: only matching the
    values this client holds can take them out.
    """

    def answer(request: bytes) -> bytes:
        account = request.split(b"CANO=", 1)[1].split(b"&", 1)[0]
        token = request.split(b"Bearer ", 1)[1].split(b"\r\n", 1)[0]
        secret = request.split(b"appsecret: ", 1)[1].split(b"\r\n", 1)[0]
        named = b" ".join((b"account", account, b"with", token, b"and", secret))
        if reminted:
            # Another read was told the token expired while this one waited and
            # minted a new one, so the token held now is not the one sent here.
            # The gateway's words name both.
            connector._auth._access_token = "reminted-meanwhile"
            named += b" while " + connector._auth._access_token.encode()
        return b"HTTP/1.1 9x9 " + named + b" refused\r\n\r\n"

    return _answering(connector, answer)


class _SecondConnectionTimesOut(aiohttp.TCPConnector):
    def __init__(self) -> None:
        super().__init__()
        self._connections = 0

    async def connect(self, req, traces, timeout):
        self._connections += 1
        if self._connections > 1:
            # aiohttp itself turns this into ConnectionTimeoutError naming the URL.
            raise TimeoutError()
        return await super().connect(req, traces, timeout)


def _timing_out_on_the_next_page(
    connector: KisUsStockClient,
) -> contextlib.AbstractAsyncContextManager[None]:
    """The first page answers with a cursor holding a quote; the next one times out.

    The cursor is the venue's and goes back in the next page's query, so the URL
    the timeout names carries a quote partway through its query string.
    """

    page = load("kis-balance.json")
    page["ctx_area_nk200"] = "page'two-cursor"
    body = json.dumps(page).encode()
    first = (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\ntr_cont: M\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body
    )
    return _answering(connector, lambda request: first, _SecondConnectionTimesOut())


def _redirecting_to_itself(
    connector: KisUsStockClient,
) -> contextlib.AbstractAsyncContextManager[None]:
    return _answering(
        connector,
        lambda request: (
            b"HTTP/1.1 302 Found\r\nLocation: " + request.split()[1] + b"\r\n"
            b"Content-Length: 0\r\nConnection: close\r\n\r\n"
        ),
    )


class _RecordingNotifier:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send_error(self, context: str, error: str) -> None:
        self.sent.append(error)


@pytest.mark.parametrize(
    ("failing", "said"),
    [
        (_timing_out, ("ConnectionTimeoutError: Connection timeout to host",)),
        (_refusing, ("ClientConnectorError: Cannot connect to host", "Connection refused")),
        (_timing_out_on_the_next_page, ("ConnectionTimeoutError: Connection timeout to host",)),
        (_bad_status_line, ("ClientResponseError: 400, message=", "Invalid status code")),
        (_naming_the_values_bare, ("ClientResponseError: 400, message=", "refused")),
        (
            functools.partial(_naming_the_values_bare, reminted=True),
            ("ClientResponseError: 400, message=", "refused"),
        ),
        (_redirecting_to_itself, ("TooManyRedirects: 0, message=",)),
    ],
    ids=[
        "timeout",
        "refused",
        "next-page-timeout",
        "bad-status-line",
        "bare-values",
        "reminted",
        "redirect-loop",
    ],
)
async def test_a_failed_account_read_does_not_carry_the_account_into_the_log(failing, said) -> None:
    """계좌 조회는 계좌번호를 쿼리에, 앱 키·시크릿·토큰을 헤더에 싣는다. 실패해도 새지 않는다.

    가리는 포매터 없이 `logger.exception` 이 쓰는 그대로와 Telegram 원인 줄을 본다 --
    예외 자체가 깨끗해야 로그·journal·알림·운영 화면 어디로 가도 깨끗하다. 값만 가리고
    오류 문구는 남는다. 그것이 실패 원인을 말한다.
    """

    from ohlryn.application.live.telegram_transport import TelegramLoggingHandler

    connector, _ = await initialized_client(account_session())
    stream = io.StringIO()
    notifier = _RecordingNotifier()
    handlers = [logging.StreamHandler(stream), TelegramLoggingHandler(notifier)]  # type: ignore[arg-type]
    observer = logging.getLogger("test.kis.observation")
    for handler in handlers:
        observer.addHandler(handler)
    try:
        async with failing(connector):
            with pytest.raises(KisUnreachable) as caught:
                await connector.get_positions(retry_rate_limit=False)
        try:
            raise caught.value
        except KisUnreachable:
            observer.exception("live account observation failed")
    finally:
        for handler in handlers:
            observer.removeHandler(handler)

    logged = stream.getvalue()
    written = "\n".join([logged, *notifier.sent, _chain_repr(caught.value)])
    for held in ("12345678", "test-app-key", "test-app-secret", "test-token", "reminted-meanwhile"):
        assert held not in written
    # The query goes whole, not only the values in it.
    for field in ("OVRS_EXCG_CD", "CTX_AREA_NK200", "two-cursor", "TR_CRCY_CD"):
        assert field not in written
    # Which read failed, and why, is still said.
    assert f"GET {BALANCE}: {said[0]}" in logged
    assert all(words in logged for words in said)
    assert notifier.sent and said[0] in notifier.sent[0]
    # Still a network failure to every caller that stops short on one.
    assert isinstance(caught.value, OSError)


def _chain_repr(exc: BaseException) -> str:
    """Every exception reachable from ``exc``, whether or not Python would print it."""

    seen: list[BaseException] = []
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or any(current is known for known in seen):
            continue
        seen.append(current)
        pending += [current.__cause__, current.__context__]
    return "\n".join(f"{item!r} {item.args!r}" for item in seen)


async def test_an_unanswered_order_does_not_carry_the_request_headers() -> None:
    """주문 요청 헤더에는 앱 시크릿과 토큰이 있다. 응답 오류가 그것을 들고 나가지 않는다."""

    connector, _ = await _order_client()
    async with _bad_status_line(connector):
        with pytest.raises(AmbiguousOrderSubmission) as caught:
            await connector.create_order("AAPL", "buy", "limit", 1.0, price=100.0)

    for held in ("12345678", "test-app-key", "test-app-secret", "test-token"):
        assert held not in _chain_repr(caught.value)
    assert "Invalid status code" in str(caught.value.__cause__)


async def _market_only(*, testnet: bool = False) -> tuple[KisUsStockClient, FakeKisSession]:
    connector = KisUsStockClient(
        app_key=Secret("test-app-key"),
        app_secret=Secret("test-app-secret"),
        testnet=testnet,
        clock=InstantClock(),
    )
    session = FakeKisSession()
    connector.async_session = session
    # A paper gateway's startup asks for the account's open orders; a client
    # with no account must not, and this session answers no such read.
    await connector.initialize()
    session.requests.clear()
    return connector, session


@pytest.mark.parametrize("testnet", [False, True])
async def test_a_client_without_an_account_reads_the_market(testnet) -> None:
    connector, session = await _market_only(testnet=testnet)
    session.queue(PRICE, FakeResponse(load("kis-price.json")))

    assert connector.public_only
    assert await connector.get_current_price("SPY") == 500.70
    assert connector.masked_account == "no account"
    assert connector.market_stream(["SPY"]).mark_price_streams


async def test_a_client_without_an_account_sends_nothing_for_the_account() -> None:
    connector, session = await _market_only()

    for read in (
        connector.get_balance(),
        connector.get_positions(),
        connector.get_open_orders(),
        connector.create_order("SPY", "BUY", "limit", 1, price=500.0),
    ):
        with pytest.raises(CredentialsNotGiven):
            await read
    with pytest.raises(CredentialsNotGiven):
        connector.order_stream()
    with pytest.raises(CredentialsNotGiven):
        _ = connector.account_fingerprint
    assert session.requests == []


def test_the_fingerprint_separates_two_accounts() -> None:
    one, _ = client()
    other = KisUsStockClient(
        app_key=Secret("k"), app_secret=Secret("s"), account_no=Secret("87654321-01")
    )

    assert one.account_fingerprint != other.account_fingerprint


# ---- instrument constraints come from the venue ------------------------


async def test_price_precision_comes_from_the_instrument_master() -> None:
    session = FakeKisSession(instruments=(("AAPL", "4", "1"),))
    connector, _ = await initialized_client(session)

    # Not two. KIS publishes the decimals per instrument, and a sub-dollar US
    # share is quoted in ten-thousandths.
    assert connector.get_price_precision("AAPL") == 4


async def test_order_quantity_unit_comes_from_the_instrument_master() -> None:
    session = FakeKisSession(instruments=(("AAPL", "4", "5"),))
    connector, _ = await initialized_client(session)

    assert connector.get_min_order_quantity("AAPL") == 5.0


async def test_a_class_share_the_venue_lists_with_a_slash_still_resolves() -> None:
    session = FakeKisSession(instruments=(("BRK/B", "4", "1"),))
    connector, _ = await initialized_client(session)

    # Stripping the quote leg is right for AAPL/USD and wrong for a ticker the
    # venue itself spells with a slash, so the literal spelling is tried first.
    assert connector.get_price_precision("BRK/B") == 4
    assert connector.get_min_order_quantity("BRK/B") == 1.0


async def test_a_pair_spelling_still_has_its_quote_leg_stripped() -> None:
    session = FakeKisSession(instruments=(("AAPL", "4", "1"),))
    connector, _ = await initialized_client(session)

    assert connector.get_price_precision("AAPL/USD:USD") == 4


async def test_the_catalog_is_every_listed_share_in_the_accounts_currency() -> None:
    session = FakeKisSession(instruments=(("AAPL", "4", "1"), ("BRK/B", "4", "1")))
    connector, _ = await initialized_client(session)

    catalog = connector.get_instrument_catalog()

    assert [entry.instrument_id for entry in catalog.entries] == ["AAPL", "BRK/B"]
    for entry in catalog.entries:
        assert (entry.contract, entry.status, entry.asset_class) == ("spot", "trading", "equity")
        assert (entry.quote, entry.settlement_currency) == ("USD", "USD")
        assert entry.order_types == frozenset({OrderType.LIMIT})
        spec = entry.instrument_spec()
        assert spec is not None and spec.instrument_type.value == "spot"
    # The master is loaded once, so the screen's every search reads one build.
    assert connector.get_instrument_catalog() is catalog


async def test_no_catalog_is_offered_before_the_master_is_loaded() -> None:
    connector, _ = client()

    with pytest.raises(KisMasterUnavailable):
        connector.get_instrument_catalog()


async def test_constraints_are_unknown_rather_than_guessed_for_an_unlisted_symbol() -> None:
    connector, _ = await initialized_client()

    assert connector.get_price_precision("NOPE") is None
    assert connector.get_min_order_quantity("NOPE") is None
    assert connector.get_min_notional_value("AAPL") is None


async def test_rounding_uses_the_published_constraints() -> None:
    session = FakeKisSession(instruments=(("AAPL", "2", "1"),))
    connector, _ = await initialized_client(session)

    assert connector.round_price("AAPL", 150.119) == "150.12"
    # Down, never up: rounding a quantity up spends cash the caller did not size.
    assert connector.round_amount("AAPL", 3.9) == "3"


async def test_an_order_price_of_a_dollar_or_more_goes_out_in_cents() -> None:
    # The master's float_position is 4 for 12,850 of 12,851 US listings
    # (measured 2026-10-15): a display precision, not the order tick. KIS
    # refused a TQQQ limit at four places with APTR0057 ("1$이상 소수점
    # 2자리까지만 가능") at the open of a live rehearsal.
    session = FakeKisSession(instruments=(("TQQQ", "4", "1"), ("PENNY", "4", "1")))
    connector, _ = await initialized_client(session)

    assert connector.round_price("TQQQ", 74.18537) == "74.19"
    assert connector.round_price("TQQQ", 1.0) == "1.00"
    # Below a dollar the published four places still apply (SEC Rule 612).
    assert connector.round_price("PENNY", 0.51237) == "0.5124"


async def test_rounding_refuses_when_the_venue_published_nothing() -> None:
    connector, _ = await initialized_client()

    with pytest.raises(ValueError):
        connector.round_price("NOPE", 1.0)


def test_clean_symbol_keeps_the_ticker_rather_than_folding_in_a_quote() -> None:
    connector, _ = client()

    assert connector.clean_symbol("AAPL/USD:USD") == "AAPL"
    assert connector.clean_symbol("aapl") == "AAPL"
    # A share class is part of the ticker, not a quote leg.
    assert connector.clean_symbol("BRK/B") == "BRK/B"
    assert connector.clean_symbol("BRK/B:USD") == "BRK/B"
    assert connector.clean_symbol("BRK/B/USD:USD") == "BRK/B"


# ---- the cash account refuses what it cannot do ------------------------


async def test_set_leverage_refuses_instead_of_quietly_doing_nothing() -> None:
    connector, session = await initialized_client()

    with pytest.raises(UnsupportedOperation, match="cash account"):
        await connector.set_leverage("AAPL", 1)
    assert session.requests == []


async def test_margin_mode_refuses_for_one_symbol_and_for_the_batch() -> None:
    connector, _ = await initialized_client()

    with pytest.raises(UnsupportedOperation, match="margin mode"):
        await connector.set_margin_mode("AAPL", MarginMode.CROSS)
    with pytest.raises(UnsupportedOperation, match="margin mode"):
        await connector.ensure_margin_mode(("AAPL",), MarginMode.CROSS)


async def test_the_venue_declares_its_own_leverage_ceiling() -> None:
    connector, _ = await initialized_client()

    # Not None. A cash account's ceiling is a fact the venue has, and assembly
    # needs it from here rather than from whatever an operator wrote down.
    assert await connector.get_max_leverage("AAPL") == 1


def test_the_cash_account_declares_its_three_constraints() -> None:
    """어댑터가 삼키는 대신 venue 가 선언하고 Ohlryn 이 강제한다."""

    assert KisUsStockClient.MAX_ACCOUNT_LEVERAGE == 1
    assert KisUsStockClient.MARGIN_SUPPORTED is False
    assert KisUsStockClient.SHORT_SELLING_SUPPORTED is False


def test_shares_are_configured_by_their_tickers() -> None:
    """KIS 봇 문서의 종목은 티커다. 기동 시 바인딩이 그 형식을 받아야 한다."""

    from ohlryn.live.exchange.declarations import VenueDeclarations
    from ohlryn.live.instruments import STOCK_TICKER_ID, InstrumentSymbols

    connector, _ = client()
    grammar = VenueDeclarations.of(connector).instrument_id_grammar
    assert grammar is STOCK_TICKER_ID
    symbols = InstrumentSymbols.bind(("TQQQ",), connector.clean_symbol, grammar)
    assert symbols.venue("TQQQ") == "TQQQ"
    # A catalog refresh extends the same registry in the same grammar, and two
    # classes of one company stay two instruments under the venue's listing.
    symbols.add(("BRK/A", "BRK/B"), connector.clean_symbol)
    assert symbols.venue("BRK/B") == "BRK/B"
    assert symbols.venue("BRK/A") == "BRK/A"
    with pytest.raises(ValueError, match="stock ticker"):
        InstrumentSymbols.bind(("TQQQ/USD:USD",), connector.clean_symbol, grammar)


def test_the_crypto_venues_declare_none_of_them() -> None:
    """기본값이 기존 판정을 그대로 두는지가 이 변경의 회귀 경계다."""

    for venue in (BinanceFuturesClient, BybitFuturesClient):
        assert venue.MAX_ACCOUNT_LEVERAGE is None
        assert venue.MARGIN_SUPPORTED is True
        assert venue.SHORT_SELLING_SUPPORTED is True


ORDER = "/uapi/overseas-stock/v1/trading/order"
CANCEL = "/uapi/overseas-stock/v1/trading/order-rvsecncl"


def _accepted() -> FakeResponse:
    """실계좌가 실제로 돌려준 수락 응답 (2026-09-17, 출처는 픽스처 _meta)."""

    return FakeResponse(load("kis-order-accepted.json"))


ACCEPTED_ORDER_ID = "0030787646"


async def _order_client(**kwargs):
    session = FakeKisSession(writes_allowed=True, **kwargs)
    return await initialized_client(session)


async def test_what_this_venue_cannot_be_asked_for_is_refused_by_name() -> None:
    """거절은 남아 있다 — 다만 '아직 배선 안 됨'이 아니라 거래소의 제약이다."""

    connector, _ = await _order_client()

    with pytest.raises(UnsupportedOperation, match="market order"):
        await connector.create_order("AAPL", "buy", "market", 1.0)
    with pytest.raises(UnsupportedOperation, match="require a price"):
        await connector.create_order("AAPL", "buy", "limit", 1.0)
    with pytest.raises(UnsupportedOperation, match="BUY or SELL"):
        await connector.create_order("AAPL", "short", "limit", 1.0, price=100.0)


async def test_a_client_order_id_is_refused_rather_than_echoed() -> None:
    """KIS 에 그 필드가 없다. 돌려주면 다음 읽기에서 못 찾는다."""

    connector, _ = await _order_client()

    with pytest.raises(UnsupportedOperation, match="no client order id"):
        await connector.create_order(
            "AAPL", "buy", "limit", 1.0, client_order_id="oh1_abc", price=100.0
        )
    with pytest.raises(UnsupportedOperation, match="no client order id"):
        await connector.cancel_order("AAPL", client_order_id="oh1_abc")


async def test_a_buy_states_the_long_market_code_and_rests_for_the_session() -> None:
    connector, fake = await _order_client()
    fake.queue(ORDER, _accepted())

    order = await connector.create_order("AAPL", "buy", "limit", 3.0, price=234.567)

    body = fake.requests[-1]["json"]
    # 마스터는 짧은 코드(NAS)로 적지만 거래 엔드포인트는 긴 코드(NASD)를 받는다.
    instrument = connector._instrument("AAPL")
    assert body["OVRS_EXCG_CD"] == EXCHANGE_LONG_CODES[instrument.market]
    assert body["OVRS_EXCG_CD"] != instrument.market
    assert body["PDNO"] == "AAPL"
    assert body["ORD_QTY"] == "3"
    assert body["ORD_DVSN"] == "00"
    assert "SLL_TYPE" not in body
    assert order.order_id == ACCEPTED_ORDER_ID
    assert order.client_order_id == ""
    # 장 마감에 사라지는 주문을 GTC 라고 말하지 않는다.
    assert order.time_in_force is TimeInForce.DAY
    assert order.side is OrderSide.BUY
    assert order.orig_qty == 3.0


async def test_a_sell_names_which_lot_it_sells_from() -> None:
    connector, fake = await _order_client()
    fake.queue(ORDER, _accepted())

    await connector.create_order("AAPL", "sell", "limit", 2.0, price=100.0)

    assert fake.requests[-1]["json"]["SLL_TYPE"] == "00"


async def test_an_order_the_venue_refused_is_definitive() -> None:
    """거래소가 본문으로 답한 거절은 주문이 없다는 뜻이다."""

    connector, fake = await _order_client()
    fake.queue(ORDER, refusal("40310000", "주문가능수량을 초과하였습니다"))

    with pytest.raises(DefinitiveOrderRejection, match="40310000"):
        await connector.create_order("AAPL", "buy", "limit", 1.0, price=100.0)


async def test_an_order_without_an_answer_is_ambiguous_and_is_not_retried() -> None:
    """수락된 뒤 타임아웃이면 주문은 살아 있다. 다시 보내면 두 개가 된다."""

    connector, fake = await _order_client()
    attempts = []

    def explode(url: str, **kwargs):
        attempts.append(url)
        raise TimeoutError("no answer")

    fake.post = explode  # type: ignore[method-assign]

    with pytest.raises(AmbiguousOrderSubmission, match="may or may not"):
        await connector.create_order("AAPL", "buy", "limit", 1.0, price=100.0)

    # 한 번만 보냈다. 이것이 이 테스트의 전부다.
    assert len(attempts) == 1


async def test_an_acknowledgement_without_an_order_id_is_ambiguous() -> None:
    """ODNO 가 이 거래소가 주는 유일한 손잡이다. 없으면 따라갈 수 없다."""

    connector, fake = await _order_client()
    fake.queue(ORDER, FakeResponse({"rt_cd": "0", "output": {}}))

    with pytest.raises(AmbiguousOrderSubmission, match="without naming it"):
        await connector.create_order("AAPL", "buy", "limit", 1.0, price=100.0)


async def test_a_cancel_states_the_remaining_quantity_rather_than_one() -> None:
    """수량을 잘못 적으면 그만큼만 취소되고 나머지가 조용히 남는다."""

    connector, fake = await _order_client()
    fake.always(OPEN_ORDERS, FakeResponse(load("kis-open-orders.json")))
    fake.queue(CANCEL, FakeResponse(load("kis-cancel-accepted.json")))

    resting = (await connector.get_open_orders("SPY"))[0]
    await connector.cancel_order("SPY", order_id=resting.order_id)

    body = fake.requests[-1]["json"]
    assert body["ORGN_ODNO"] == resting.order_id
    assert body["RVSE_CNCL_DVSN_CD"] == "02"
    # 3 주문 · 1 체결 → 2. 거래소도 nccs_qty 로 2 를 말한다.
    assert body["ORD_QTY"] == "2"
    assert resting.orig_qty - resting.exec_qty == 2.0


def _resting(*order_ids: str) -> FakeResponse:
    payload = load("kis-open-orders.json")
    row = payload["output"][0]
    payload["output"] = [dict(row, odno=order_id) for order_id in order_ids]
    return FakeResponse(payload)


async def test_a_gateway_page_is_not_the_venue_declining() -> None:
    """프록시의 HTML 502 를 '확실한 거절'로 보고하면 살아 있는 주문이 안 보이게 된다."""

    connector, fake = await _order_client()
    fake.queue(ORDER, FakeResponse(None, raw=b"<html>502 Bad Gateway</html>", status=502))

    with pytest.raises(AmbiguousOrderSubmission):
        await connector.create_order("AAPL", "buy", "limit", 1.0, price=100.0)


async def test_a_body_without_an_rt_cd_is_not_a_kis_answer() -> None:
    """KIS 5xx 봉투는 error_description 을 싣는다. 그것을 거절로 읽으면 안 된다."""

    connector, fake = await _order_client()
    fake.queue(ORDER, FakeResponse({"error_description": "server error", "error_code": "500"}))

    with pytest.raises(AmbiguousOrderSubmission):
        await connector.create_order("AAPL", "buy", "limit", 1.0, price=100.0)


async def test_cancelling_everything_reads_the_book_once(tmp_path) -> None:
    """취소마다 목록을 다시 읽으면 모의 계좌 예산 2/s 를 스스로 굶긴다."""

    connector, fake = await _order_client()
    fake.always(OPEN_ORDERS, _resting("0000000001", "0000000002", "0000000003"))
    fake.always(CANCEL, FakeResponse(load("kis-cancel-accepted.json")))

    result = await connector.cancel_all_open_orders("SPY")

    reads = sum(1 for r in fake.requests if r["path"] == OPEN_ORDERS)
    writes = sum(1 for r in fake.requests if r["path"] == CANCEL)
    assert (reads, writes) == (1, 3)
    assert result["status"] == "CANCELED"
    assert result["cancelled"] == ["0000000001", "0000000002", "0000000003"]


async def test_cancelling_everything_attempts_all_then_names_what_is_left() -> None:
    """중간에 멈추면 어느 것이 남았는지 기록도 없이 호가에 남는다.

    그렇다고 부분 성공을 조용히 반환하지도 않는다 — binance·bybit 은 실패에
    raise 하므로 호출자가 쓰는 계약은 "반환됐다 = 호가가 비었다" 이다.
    """

    connector, fake = await _order_client()
    fake.always(OPEN_ORDERS, _resting("0000000001", "0000000002", "0000000003"))
    fake.queue(
        CANCEL,
        FakeResponse(load("kis-cancel-accepted.json")),
        FakeResponse(load("kis-cancel-not-yet.json")),
        FakeResponse(load("kis-cancel-accepted.json")),
    )

    with pytest.raises(LiveError) as caught:
        await connector.cancel_all_open_orders("SPY")

    # 시도는 셋 다 했고, 남은 것을 이름으로 말한다.
    assert sum(1 for r in fake.requests if r["path"] == CANCEL) == 3
    assert "cancelled 2 of the 3" in str(caught.value)
    assert "0000000002" in str(caught.value)


async def test_cancelling_none_of_them_is_not_a_successful_flatten() -> None:
    """하나도 못 취소한 것은 당연히 성공이 아니다."""

    connector, fake = await _order_client()
    fake.always(OPEN_ORDERS, _resting("0000000001", "0000000002"))
    fake.always(CANCEL, FakeResponse(load("kis-cancel-not-yet.json")))

    with pytest.raises(LiveError, match="cancelled 0 of the 2"):
        await connector.cancel_all_open_orders("SPY")


async def test_nothing_resting_is_not_a_failure() -> None:
    """취소할 것이 없는 것과 못 취소한 것은 다르다."""

    connector, fake = await _order_client()
    fake.always(OPEN_ORDERS, FakeResponse({"rt_cd": "0", "output": []}))

    result = await connector.cancel_all_open_orders("SPY")

    # 형제 커넥터와 같은 모양으로 답한다.
    assert result["status"] == "CANCELED"
    assert result["cancelled"] == []


async def test_an_order_gone_before_its_cancel_is_not_a_failure() -> None:
    """체결돼 사라진 주문을 취소해 달라는 것은 이미 이뤄진 요청이다."""

    connector, fake = await _order_client()
    fake.always(OPEN_ORDERS, _resting("0000000001"))

    result = await connector.cancel_order("SPY", order_id="0000000002")

    assert result["status"] == "not-resting"
    assert not [r for r in fake.requests if r["path"] == CANCEL]


async def test_a_refused_cancel_is_not_a_submission_outcome() -> None:
    """취소 거절은 '주문이 수락 전에 거절됨'이 아니다. 실계좌가 보여준 경우다.

    수락 직후 취소하면 KIS 가 `APBK0047 거래소 미접수` 로 거절한다 — 미국
    거래소가 아직 접수하지 않아서이고, 몇 초 뒤 재시도는 성공한다. 이것을
    `DefinitiveOrderRejection` 으로 보고하면 "이 취소는 영영 안 된다" 로 읽힌다.
    """

    connector, fake = await _order_client()
    fake.always(OPEN_ORDERS, _resting(ACCEPTED_ORDER_ID))
    fake.queue(CANCEL, FakeResponse(load("kis-cancel-not-yet.json")))

    with pytest.raises(KisAPIError) as caught:
        await connector.cancel_order("SPY", order_id=ACCEPTED_ORDER_ID)

    assert caught.value.code == "APBK0047"
    assert not isinstance(caught.value, DefinitiveOrderRejection)
    assert not isinstance(caught.value, AmbiguousOrderSubmission)


async def test_a_cancellation_is_answered_with_its_own_order_id() -> None:
    """취소도 주문이라 자기 ODNO 를 받는다 — 취소한 주문의 것이 아니다."""

    connector, fake = await _order_client()
    fake.always(OPEN_ORDERS, _resting(ACCEPTED_ORDER_ID))
    fake.queue(CANCEL, FakeResponse(load("kis-cancel-accepted.json")))

    result = await connector.cancel_order("SPY", order_id=ACCEPTED_ORDER_ID)

    assert result["ODNO"] != ACCEPTED_ORDER_ID
    assert result["ODNO"] == "0030787983"


async def test_a_token_that_cannot_be_minted_is_not_the_venue_refusing() -> None:
    """토큰을 못 받으면 주문 엔드포인트에 닿은 적이 없다.

    그것을 거래소의 거절로 보고하면 운영자가 만료된 credential 을 두고
    KIS 거절 코드를 뒤진다.
    """

    connector, fake = await _order_client()
    connector._auth.invalidate_access_token()
    fake.queue("/oauth2/tokenP", FakeResponse(None, raw=b"", status=500))

    with pytest.raises(DefinitiveOrderRejection) as caught:
        await connector.create_order("AAPL", "buy", "limit", 1.0, price=100.0)

    assert caught.value.code == "auth"
    assert "authenticate" in caught.value.message
    # 주문 엔드포인트는 닿지도 않았다.
    assert not [r for r in fake.requests if r["path"] == ORDER]


async def test_a_socket_that_dies_while_minting_is_not_an_order_outcome() -> None:
    """토큰을 받다 소켓이 죽으면 주문 엔드포인트에 닿은 적이 없다.

    이것이 `_ensure_token` 을 try 밖에 둔 이유다. 안에 두면 전송 오류가
    `KisUnanswered` 가 되고, 존재한 적 없는 주문에 recovery 가 열린다.
    """

    connector, fake = await _order_client()
    connector._auth.invalidate_access_token()
    reached: list[str] = []

    original = fake.post

    def post(url: str, **kwargs):
        reached.append(url)
        if "/oauth2/tokenP" in url:
            raise TimeoutError("socket died while minting")
        return original(url, **kwargs)

    fake.post = post  # type: ignore[method-assign]

    with pytest.raises(DefinitiveOrderRejection) as caught:
        await connector.create_order("AAPL", "buy", "limit", 1.0, price=100.0)

    # 결과는 "아무것도 안 들어갔다" 이고, 문장은 인증 실패라고 말한다.
    assert caught.value.code == "auth"
    assert not isinstance(caught.value, AmbiguousOrderSubmission)
    assert not any(ORDER in url for url in reached)


async def test_a_rate_refusal_is_definitive_because_the_venue_answered() -> None:
    """EGW00201 은 rt_cd 봉투로 온다 — 읽고 거절했다는 뜻이라 아무것도 안 남는다."""

    connector, fake = await _order_client()
    fake.always(ORDER, refusal("EGW00201", "초당 거래건수를 초과하였습니다"))

    with pytest.raises(DefinitiveOrderRejection) as caught:
        await connector.create_order("AAPL", "buy", "limit", 1.0, price=100.0)

    assert caught.value.code == "EGW00201"
    assert not isinstance(caught.value, AmbiguousOrderSubmission)


async def test_the_refusal_table_names_four_actions() -> None:
    """판정 표 자체를 고정한다.

    두 루프가 이것을 *쓴다* 는 것은 여기서 증명되지 않는다 — 그건 읽기 경로의
    remint·throttle 테스트가 잡고, 쓰기 경로는 그 위의 주문 테스트가 잡는다.
    """

    connector, _ = await _order_client()

    for envelope, expected in (
        ({"rt_cd": "0"}, "ok"),
        ({"rt_cd": "1", "msg_cd": "EGW00123"}, "remint"),
        ({"rt_cd": "1", "msg_cd": "EGW00201"}, "throttle"),
        ({"rt_cd": "1", "msg_cd": "APBK0047"}, "refuse"),
    ):
        assert connector._refusal_action(envelope) == expected


async def test_the_coordinator_drives_a_venue_that_stores_no_client_order_id() -> None:
    """이름표가 없는 거래소도 몬다 — 이름표는 로컬 키다.

    #180 은 이 자리에서 거절했다. 그때는 제출이 `client_order_id` 를 무조건
    넘겨서 KIS 가 거절했고, 그 거절이 두 handler 어느 쪽도 안 잡혀 주문이
    종결 이벤트 없이 남았기 때문이다. 이제 원인을 고쳤으므로 소리를 낼
    이유가 없다.
    """

    from ohlryn.live.execution import LiveExecutionCoordinator

    connector = client()[0]

    coordinator = LiveExecutionCoordinator(connector, object(), object())  # type: ignore[arg-type]

    # #180 은 여기서 거절했다. 지금은 몰고, 그것이 선언과 일치한다.
    assert KisUsStockClient.CLIENT_ORDER_ID_SUPPORTED is False
    assert coordinator._sends_client_order_id is False
    # 그리고 실제로 이 커넥터가 그 선언대로 거절하는지까지 -- 선언과 동작이
    # 갈리면 조립은 통과하고 첫 주문에서 깨진다.
    with pytest.raises(UnsupportedOperation, match="no client order id"):
        await connector.create_order(
            "AAPL", "buy", "limit", 1.0, client_order_id="oh1_abc", price=100.0
        )
    with pytest.raises(UnsupportedOperation, match="no client order id"):
        await connector.cancel_order("AAPL", order_id="1", client_order_id="oh1_abc")


# ── Driving a venue that stores no client order id ──────────────────────────
#
# A fake shaped like `KisUsStockClient`: it refuses a label on *both* write
# endpoints, which is what the real one does, and records what it was handed so
# a test can assert the omission rather than the flag.


def _venue_order(symbol: str, amount: float, price: float, status, *, exec_qty: float = 0.0):
    """One `ExchangeOrder` as a no-label venue answers: its own id, no label."""

    return ExchangeOrder(
        order_id=ACCEPTED_ORDER_ID,
        client_order_id="",
        symbol=symbol,
        status=status,
        type=VenueOrderType.LIMIT,
        side=OrderSide.BUY,
        position_side=ExchangePositionSide.BOTH,
        price=price,
        avg_price=price if exec_qty else 0.0,
        orig_qty=amount,
        exec_qty=exec_qty,
        exec_quote=price * exec_qty,
        time_in_force=TimeInForce.DAY,
        updated_at=datetime(2026, 9, 17, 13, 0, tzinfo=UTC),
    )


class _NoLabelVenue:
    CLIENT_ORDER_ID_SUPPORTED = False
    # Declared because the real connector declares it. A fake more permissive
    # than the venue it stands in for lets a defect through green -- which is
    # how the orphan-wedge above first escaped.
    SHORT_SELLING_SUPPORTED = False

    def __init__(self) -> None:
        self.received: list[object] = []

    def _record(self, client_order_id):
        self.received.append(client_order_id)
        if client_order_id is not None and not self.CLIENT_ORDER_ID_SUPPORTED:
            raise UnsupportedOperation("kis carries no client order id")

    async def create_order(
        self,
        *,
        symbol,
        side,
        order_type,
        amount,
        client_order_id=None,
        price=None,
        params=None,
        reduce_only=False,
        **kwargs,
    ):
        self._record(client_order_id)
        return _venue_order(symbol, amount, price or 0.0, OrderStatus.PENDING)

    async def cancel_order(self, *, symbol, order_id=None, client_order_id=None):
        self._record(client_order_id)
        return {"order_id": order_id}

    async def cancel_algo_order(self, symbol, algo_id):
        raise UnsupportedOperation("no algo orders here")

    async def get_order(self, *, symbol, order_id=None, client_order_id=None):
        # `KisUsStockClient.get_order` 그대로. 이 거절이 없으면 이 페이크는
        # 실물보다 관대해지고, 물어볼 id 가 없는 주문을 reconcile 이 고르는
        # 결함이 조용히 통과한다.
        if not order_id:
            raise ValueError("kis identifies an order by its venue order id")
        self._record(client_order_id)
        return None


def sent_ids(coordinator) -> list[object]:
    """Every non-None label the venue was handed, in order."""

    return [value for value in coordinator._exchange.received if value is not None]


class _Sink:
    def __init__(self) -> None:
        self.events: list[object] = []

    async def emit(self, events, *a, **k):
        self.events.extend(events if isinstance(events, (list, tuple)) else [events])


def _coordinator(venue, repository=None, sink=None):
    from ohlryn.live.execution import ExecutionPolicy, LiveExecutionCoordinator

    return LiveExecutionCoordinator(
        venue,  # type: ignore[arg-type]
        repository or MemoryRepository(),  # type: ignore[arg-type]
        sink or _Sink(),  # type: ignore[arg-type]
        policy=ExecutionPolicy(),
    )


def _intent(client_order_id: str = "oh1_local_only"):
    from ohlryn.live.execution import OrderIntent
    from ohlryn.models.trade import OrderType as DomainOrderType

    return OrderIntent(
        client_order_id=client_order_id,
        symbol="AAPL",
        side=OrderSide.BUY,
        order_type=DomainOrderType.LIMIT,
        amount=3.0,
        price=234.0,
        strategy_id="s",
        time_in_force=TimeInForce.DAY,
    )


async def test_the_id_is_kept_local_rather_than_sent() -> None:
    """선언이 False 면 거래소로 넘기지 않는다. 장부는 그대로 그 id 로 키잉된다.

    **제출과 취소 둘 다**여야 한다. 한쪽만 빼면 이 coordinator 는 포지션을
    열 수는 있고 닫을 수는 없는 venue 를 몰게 된다.
    """

    class Venue(_NoLabelVenue):
        CLIENT_ORDER_ID_SUPPORTED = False

    coordinator = _coordinator(Venue())
    assert coordinator._sends_client_order_id is False

    snapshot = await coordinator.submit(_intent())
    assert sent_ids(coordinator) == []

    await coordinator.cancel(snapshot.client_order_id)
    assert sent_ids(coordinator) == [], "the cancel handed the venue an id it cannot store"
    assert coordinator.get_order("oh1_local_only") is not None

    class Carries(_NoLabelVenue):
        CLIENT_ORDER_ID_SUPPORTED = True

    carrying = _coordinator(Carries())
    assert carrying._sends_client_order_id is True
    await carrying.cancel((await carrying.submit(_intent())).client_order_id)
    # 그리고 이름표를 나르는 venue 는 지금까지처럼 둘 다 받는다.
    assert sent_ids(carrying) == ["oh1_local_only", "oh1_local_only"]


async def test_a_terminal_update_that_beats_its_acknowledgement_is_not_dropped() -> None:
    """라벨 없는 venue 에서는 버퍼가 유일한 길이다.

    이름표를 나르는 venue 는 `create_order` 를 부르기 *전에* 그 이름표로 장부에
    등록되므로 비행 중 업데이트가 이름표로 매칭된다. 라벨이 없으면 이름표도
    `order_id` 도 아직 없어서 `_find_order` 가 비고, 버퍼 게이트가 체결 두 종만
    받으면 `CANCELED`·`REJECTED`·`EXPIRED` 가 조용히 버려진다. 그러면 이미
    끝난 주문을 살아 있는 익스포저로 세고, 타임아웃에 없는 것을 취소하려 든다.
    """

    for status in (
        OrderStatus.CANCELED,
        OrderStatus.REJECTED,
        OrderStatus.EXPIRED,
        OrderStatus.PARTIALLY_FILLED,
    ):
        coordinator = _coordinator(_NoLabelVenue())
        # 아직 제출 전이라 장부에 해당 주문이 없는 상태에서 관측이 먼저 온다.
        await coordinator.submit(_intent())
        resting = coordinator.get_order("oh1_local_only")
        assert resting is not None
        coordinator._orders["oh1_local_only"].order_id = None
        coordinator._client_id_by_order_id.clear()

        applied = await coordinator.on_exchange_update(
            _venue_order("AAPL", 3.0, 234.0, status, exec_qty=1.0)
        )
        assert applied is None, "매칭될 리가 없다 -- 아직 이을 id 가 없다"
        assert coordinator._unmatched_updates, f"{status} 가 버려졌다"


async def test_a_submission_interrupted_before_the_venue_answered_is_loud() -> None:
    """예외 없이 프로세스가 멈춘 경우에도 고아 주문이 조용하면 안 된다.

    체크포인트는 `create_order` 를 부르기 전에 쓰인다. 거기서 프로세스가 죽으면
    `order_id` 없이 복원되는데, 라벨 없는 venue 에서는 거래소 스냅샷을 그 주문에
    붙일 방법이 없다 -- 보낸 이름표도 없고 돌아온 id 도 없다. 예외가 안 났으니
    `AmbiguousOrderSubmission` 도 안 열렸다. 그래서 여기서 연다.
    """

    from ohlryn.live.execution import ExecutionEventKind, ExecutionStatus

    venue = _NoLabelVenue()
    repo = MemoryRepository()
    sink = _Sink()
    first = _coordinator(venue, repo, sink)

    venue.create_order = _dies_before_answering  # type: ignore[assignment]
    with pytest.raises(SystemExit):
        await first.submit(_intent())

    assert repo.checkpoint is not None
    stored = repo.checkpoint.orders[0]
    assert stored.order_id is None and stored.status is ExecutionStatus.SUBMITTING

    revived = _coordinator(_NoLabelVenue(), MemoryRepository(repo.checkpoint), sink := _Sink())
    await revived.recover([])

    kinds = [getattr(event, "kind", None) for event in sink.events]
    assert ExecutionEventKind.RECOVERY_REQUIRED in kinds, (
        "라이브 주문이 주인 없이 남았는데 아무도 모른다"
    )

    # **그리고 그 다음 tick 이 돌아야 한다.** 소리만 내고 주문을 만기된 채
    # 장부에 두면 reconcile 이 그것을 고르고, 물어볼 id 가 없는 상태로
    # `get_order` 를 불러 tick 전체가 깨진다 -- 다른 심볼의 다른 주문까지.
    # 그리고 그 주문은 장부를 떠날 수 없으므로 매 tick 마다 다시 깨진다.
    later = datetime(2026, 9, 18, 13, 0, tzinfo=UTC)
    await revived.tick(later)
    await revived.tick(later + timedelta(minutes=5))
    assert revived.get_order("oh1_local_only") is not None, "취소로 위장하지 않는다"


async def test_a_labelled_venue_does_not_buffer_other_peoples_orders() -> None:
    """버퍼를 넓힌 것은 라벨 없는 venue 때문이다. 나머지는 그대로여야 한다.

    이름표를 나르는 venue 에서 매칭 안 되는 업데이트는 남의 주문이다 -- 다른
    전략, 다른 프로세스, 같은 종목의 수동 주문. 그것을 전부 들고 있으면 남의
    호가 변동 하나마다 체크포인트를 한 번씩 쓰게 된다.
    """

    class Carries(_NoLabelVenue):
        CLIENT_ORDER_ID_SUPPORTED = True

    coordinator = _coordinator(Carries(), repo := MemoryRepository())
    await coordinator.submit(_intent())

    foreign = _venue_order("AAPL", 1.0, 100.0, OrderStatus.PENDING)
    for _ in range(20):
        await coordinator.on_exchange_update(
            replace(foreign, order_id="someone-else", updated_at=foreign.updated_at)
        )
    assert coordinator._unmatched_updates == [], "남의 호가 변동을 들고 있다"

    # 라벨 없는 venue 에서는 같은 업데이트가 버퍼로 들어간다 -- 유일한 길이라서.
    unlabelled = _coordinator(_NoLabelVenue())
    await unlabelled.submit(_intent())
    unlabelled._orders["oh1_local_only"].order_id = None
    unlabelled._client_id_by_order_id.clear()
    await unlabelled.on_exchange_update(replace(foreign, order_id="someone-else"))
    assert unlabelled._unmatched_updates, "라벨 없는 venue 의 유일한 길이 막혔다"
    assert repo is not None


async def _dies_before_answering(**kwargs):
    raise SystemExit("the process stopped here, without an exception the coordinator sees")


def test_a_venue_that_carries_one_is_unaffected() -> None:
    """선언이 없는 커넥터는 지금까지처럼 이름표를 보낸다."""

    from ohlryn.live.execution import LiveExecutionCoordinator

    binance = BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s"))

    assert LiveExecutionCoordinator(binance, object(), object()) is not None  # type: ignore[arg-type]


def test_the_declaration_says_what_the_venue_stores() -> None:
    """선언은 "이 거래소가 이름표를 저장하는가" 이지 "몰 수 있는가" 가 아니다."""

    from ohlryn.live.exchange.base import IExchange

    assert IExchange.CLIENT_ORDER_ID_SUPPORTED is True
    assert KisUsStockClient.CLIENT_ORDER_ID_SUPPORTED is False
    # 커넥터 자체는 여전히 만들어지고 계좌를 읽는다.
    assert client()[0] is not None


async def test_the_coordinator_submits_through_kis_end_to_end() -> None:
    """#180 이 막았던 그 경로가 실제로 지나간다.

    coordinator 가 자기 장부를 자기 id 로 키잉하고, 거래소에는 그것을 넘기지
    않고, 돌아온 `ODNO` 로 둘을 잇는다.
    """

    from ohlryn.live.execution import (
        ExecutionPolicy,
        LiveExecutionCoordinator,
        OrderIntent,
    )
    from ohlryn.models.trade import OrderType as DomainOrderType

    connector, fake = await _order_client()
    fake.queue(ORDER, _accepted())

    coordinator = LiveExecutionCoordinator(
        connector,
        MemoryRepository(),
        NullEventSink(),
        policy=ExecutionPolicy(),  # type: ignore[arg-type]
    )
    intent = OrderIntent(
        client_order_id="oh1_local_only",
        symbol="AAPL",
        side=OrderSide.BUY,
        order_type=DomainOrderType.LIMIT,
        amount=3.0,
        price=234.0,
        strategy_id="s",
        time_in_force=TimeInForce.DAY,
    )

    snapshot = await coordinator.submit(intent)

    # 거래소에는 이름표를 안 보냈다.
    body = fake.requests[-1]["json"]
    assert "oh1_local_only" not in str(body)
    # 장부는 여전히 그 id 로 찾는다.
    assert coordinator.get_order("oh1_local_only") is not None
    # 그리고 거래소 번호로 되돌아온다.
    assert snapshot.order_id == ACCEPTED_ORDER_ID
    assert coordinator._client_id_by_order_id[ACCEPTED_ORDER_ID] == "oh1_local_only"


async def test_a_read_only_session_still_refuses_a_write() -> None:
    """쓰기가 생겼다고 읽기 전용 보장이 사라지면 안 된다."""

    connector, _ = await initialized_client()

    with pytest.raises(VenueWriteAttempted):
        await connector.create_order("AAPL", "buy", "limit", 1.0, price=100.0)


async def test_executions_refuse_rather_than_reporting_a_fee_of_zero() -> None:
    connector, _ = await initialized_client()

    # KIS publishes an order's cumulative fill, not its executions. An empty
    # list would say "this order cost nothing".
    with pytest.raises(UnsupportedOperation, match="execution ledger"):
        await connector.get_executions("AAPL", "1")


# ---- account reads ------------------------------------------------------


async def test_positions_report_shares_held_not_shares_still_orderable() -> None:
    connector, _ = await initialized_client(account_session())

    positions = await connector.get_positions()

    # The captured account holds 10 SPY with 8 orderable, because 2 are inside
    # a resting sell. Sizing against 8 under-reports the position by the
    # quantity already working.
    assert [(p.symbol, p.position_amount) for p in positions] == [("SPY", 10.0)]
    assert positions[0].direction is ExchangePositionDirection.LONG
    assert positions[0].position_side is ExchangePositionSide.BOTH
    assert positions[0].leverage == 1.0
    assert positions[0].maintenance_margin == 0.0


async def test_one_symbol_position_is_read_from_the_same_holdings() -> None:
    connector, _ = await initialized_client(account_session())

    assert (await connector.get_position("SPY/USD:USD")).position_amount == 10.0


async def test_balance_values_holdings_at_valuation_not_at_purchase_amount() -> None:
    connector, _ = await initialized_client(account_session())

    balance = (await connector.get_balance())["USD"]

    # The captured holding cost 4,000 and is worth 5,000. Reading the purchase
    # amount would understate NAV by the whole gain.
    assert balance.free == 1000.0
    assert balance.unrealized_pnl == 1000.0
    # 5,000 of holdings plus the 1,000 sitting behind the captured account's
    # unfilled buy (2 of 3 shares at 500).
    assert balance.used == 6000.0
    assert balance.total_equity == 7000.0


async def test_balance_includes_reusable_sale_proceeds_without_adding_them_twice() -> None:
    session = account_session()
    session.always(
        PSAMOUNT,
        FakeResponse(
            {
                "rt_cd": "0",
                "output": {
                    "tr_crcy_cd": "USD",
                    "ord_psbl_frcr_amt": "40.00",
                    "sll_ruse_psbl_amt": "605.00",
                    # The venue's final amount need not equal the two above.
                    "ovrs_ord_psbl_amt": "640.00",
                    "echm_af_ord_psbl_amt": "9000.00",
                },
            }
        ),
    )
    connector, _ = await initialized_client(session)

    balance = (await connector.get_balance())["USD"]

    assert balance.free == 640.0
    # Held shares (5,000) plus only the unfilled part of a buy (2 * 500).
    assert balance.used == 6000.0
    assert balance.total_equity == 6640.0
    assert balance.total == 5640.0
    assert balance.unrealized_pnl == 1000.0


@pytest.mark.parametrize("environment", [KisEnvironment.REAL, KisEnvironment.DEMO])
@pytest.mark.parametrize("cash,proceeds,available", [(80, 0, 80), (30, 605, 630), (80, 0, 0)])
async def test_cash_only_balance_uses_final_buying_power_in_real_and_demo(
    environment, cash, proceeds, available
) -> None:
    session = FakeKisSession()
    session.always(BALANCE, FakeResponse({"rt_cd": "0", "output1": []}))
    session.always(OPEN_ORDERS, FakeResponse({"rt_cd": "0", "output": []}))
    session.always(
        PSAMOUNT,
        FakeResponse(
            {
                "rt_cd": "0",
                "output": {
                    "ord_psbl_frcr_amt": str(cash),
                    "sll_ruse_psbl_amt": str(proceeds),
                    "ovrs_ord_psbl_amt": str(available),
                },
            }
        ),
    )
    connector, _ = await initialized_client(session, environment=environment)

    balance = (await connector.get_balance())["USD"]

    assert balance.free == balance.total == balance.total_equity == available
    assert balance.used == balance.unrealized_pnl == 0
    (request,) = [r for r in session.requests if r["path"] == PSAMOUNT]
    assert request["headers"]["tr_id"] == (
        "TTTS3007R" if environment is KisEnvironment.REAL else "VTTS3007R"
    )


@pytest.mark.parametrize("value", [None, "", "garbled", "NaN", "inf", "-inf", "-1"])
async def test_invalid_final_buying_power_refuses_instead_of_falling_back_to_cash(value) -> None:
    payload = load("kis-psamount.json")
    payload["output"]["ovrs_ord_psbl_amt"] = value
    session = account_session()
    session.always(PSAMOUNT, FakeResponse(payload))
    connector, _ = await initialized_client(session)

    with pytest.raises(ValueError, match="ovrs_ord_psbl_amt"):
        await connector.get_balance()


@pytest.mark.parametrize("output", [{"ord_psbl_frcr_amt": "1000"}, {}, [], None])
async def test_missing_final_buying_power_is_not_an_empty_account(output) -> None:
    session = account_session()
    session.always(PSAMOUNT, FakeResponse({"rt_cd": "0", "output": output}))
    connector, _ = await initialized_client(session)

    with pytest.raises(ValueError, match="ovrs_ord_psbl_amt"):
        await connector.get_balance()


async def test_balance_does_not_require_unused_buying_power_fields() -> None:
    session = account_session()
    session.always(PSAMOUNT, FakeResponse({"rt_cd": "0", "output": {"ovrs_ord_psbl_amt": "640"}}))
    connector, _ = await initialized_client(session)

    assert (await connector.get_balance())["USD"].free == 640


@pytest.mark.parametrize("retry", [False, True])
async def test_buying_power_read_preserves_rate_limit_retry_choice(retry) -> None:
    session = account_session()
    session.queue(PSAMOUNT, refusal("EGW00201"), FakeResponse(load("kis-psamount.json")))
    connector, _ = await initialized_client(session)

    if retry:
        assert (await connector.get_balance())["USD"].free == 1000
    else:
        with pytest.raises(KisRateLimited):
            await connector.get_balance(retry_rate_limit=False)
    assert len([r for r in session.requests if r["path"] == PSAMOUNT]) == (2 if retry else 1)


async def test_buying_power_api_refusal_is_preserved() -> None:
    session = account_session()
    session.queue(PSAMOUNT, refusal("APBK9999"))
    connector, _ = await initialized_client(session)

    with pytest.raises(KisAPIError, match="APBK9999"):
        await connector.get_balance()


async def test_a_missing_balance_quantity_raises_instead_of_reporting_a_flat_account() -> None:
    payload = copy.deepcopy(load("kis-balance.json"))
    del payload["output1"][0]["ovrs_cblc_qty"]
    session = account_session()
    session.always(BALANCE, FakeResponse(payload))
    connector, _ = await initialized_client(session)

    # Zero is how this connector spells "no position", so a renamed or dropped
    # field must not read as one — a planner handed a flat account would buy
    # the whole target again.
    with pytest.raises(ValueError, match="balance quantity"):
        await connector.get_positions()


async def test_a_holding_with_no_price_at_all_raises_rather_than_valuing_at_zero() -> None:
    payload = copy.deepcopy(load("kis-balance.json"))
    del payload["output1"][0]["ovrs_stck_evlu_amt"]
    del payload["output1"][0]["now_pric2"]
    session = account_session()
    session.always(BALANCE, FakeResponse(payload))
    connector, _ = await initialized_client(session)

    # Zero here would be carried into equity and then have unrealized PnL
    # subtracted from it, reporting a cost basis below nothing.
    with pytest.raises(ValueError, match="neither a valuation nor a price"):
        await connector.get_balance()


async def test_only_resting_buys_reserve_cash() -> None:
    payload = copy.deepcopy(load("kis-open-orders.json"))
    payload["output"][0]["sll_buy_dvsn_cd"] = "01"
    session = account_session()
    session.always(OPEN_ORDERS, FakeResponse(payload))
    connector, _ = await initialized_client(session)

    balance = (await connector.get_balance())["USD"]

    # A resting sell commits shares, not cash, and those shares are already in
    # the holdings. Counting it would inflate equity by the notional twice.
    assert balance.used == 5000.0
    assert balance.total_equity == 6000.0


async def test_equity_survives_an_order_the_order_read_would_refuse() -> None:
    payload = copy.deepcopy(load("kis-open-orders.json"))
    payload["output"][0]["ord_tmd"] = ""
    session = account_session()
    session.always(OPEN_ORDERS, FakeResponse(payload))
    connector, _ = await initialized_client(session)

    # The order read still refuses this row — a fill reconciled against a
    # missing timestamp is worse than no answer.
    with pytest.raises(ValueError, match="order timestamp"):
        await connector.get_open_orders()

    # Equity does not, because none of what it needs is missing. Putting NAV
    # behind every reason an order fails to parse would make one unreadable
    # resting order make the whole account unreadable.
    assert (await connector.get_balance())["USD"].total_equity == 7000.0


async def test_an_unrecognized_side_reserves_nothing_rather_than_blocking_equity() -> None:
    payload = copy.deepcopy(load("kis-open-orders.json"))
    payload["output"][0]["sll_buy_dvsn_cd"] = "09"
    session = account_session()
    session.always(OPEN_ORDERS, FakeResponse(payload))
    connector, _ = await initialized_client(session)

    # Not knowably a buy, so it reserves nothing; the order read is where that
    # code is refused.
    assert (await connector.get_balance())["USD"].total_equity == 6000.0


async def test_a_resting_buy_with_no_price_refuses_rather_than_reserving_nothing() -> None:
    payload = copy.deepcopy(load("kis-open-orders.json"))
    payload["output"][0]["ft_ord_unpr3"] = "0"
    session = account_session()
    session.always(OPEN_ORDERS, FakeResponse(payload))
    connector, _ = await initialized_client(session)

    # Skipping it would put the very gap this reconstruction closes back into
    # equity, without saying so.
    with pytest.raises(ValueError, match="no usable price"):
        await connector.get_balance()


async def test_balance_sums_every_page_the_venue_offers() -> None:
    second = copy.deepcopy(load("kis-balance.json"))
    second["output1"][0]["ovrs_pdno"] = "QQQ"
    session = account_session()
    session.queue(
        BALANCE,
        FakeResponse(load("kis-balance.json"), tr_cont="M"),
        FakeResponse(second, tr_cont="D"),
    )
    connector, _ = await initialized_client(session)

    balance = (await connector.get_balance())["USD"]

    # A hundred-holding account arrives in pages; stopping at the first one
    # reports the rest of the portfolio as sold.
    assert balance.used == 10000.0 + 1000.0


async def test_pagination_ends_on_the_header_even_when_a_cursor_is_echoed() -> None:
    page = copy.deepcopy(load("kis-balance.json"))
    page["ctx_area_fk200"] = "CURSOR"
    page["ctx_area_nk200"] = "CURSOR"
    session = account_session()
    session.queue(BALANCE, FakeResponse(page, tr_cont="D"))
    connector, fake = await initialized_client(session)

    await connector.get_positions()

    assert fake.paths.count(BALANCE) == 1


async def test_a_paper_account_reads_every_us_market() -> None:
    connector, fake = await initialized_client(account_session(), environment=KisEnvironment.DEMO)

    await connector.get_positions()

    # On a live account NASD means every US market; on a paper one it means
    # NASDAQ alone, so reading only it reports a NYSE holding as sold.
    markets = [request["params"]["OVRS_EXCG_CD"] for request in fake.requests]
    assert markets == ["NASD", "NYSE", "AMEX"]


async def test_open_orders_separate_a_partial_fill_from_an_untouched_order() -> None:
    connector, _ = await initialized_client(account_session())

    orders = await connector.get_open_orders()

    assert len(orders) == 1
    order = orders[0]
    assert order.symbol == "SPY"
    assert order.side is OrderSide.BUY
    assert order.orig_qty == 3.0
    assert order.exec_qty == 1.0
    assert order.status is OrderStatus.PARTIALLY_FILLED


async def test_open_order_timestamps_are_read_in_korean_time() -> None:
    connector, _ = await initialized_client(account_session())

    order = (await connector.get_open_orders())[0]

    # The open-order inquiry carries the same ord_dt/ord_tmd the fill history
    # does: a New York date and a Korean time. 09:35 in Seoul on 2026-07-20 in
    # New York is the morning of the 21st in Seoul, 00:35 UTC.
    assert order.updated_at == datetime(2026, 7, 21, 0, 35, tzinfo=UTC)


async def test_open_orders_filter_to_the_requested_symbol() -> None:
    connector, _ = await initialized_client(account_session())

    assert await connector.get_open_orders("QQQ") == []


async def test_an_unknown_buy_sell_code_raises_instead_of_defaulting_to_sell() -> None:
    payload = copy.deepcopy(load("kis-open-orders.json"))
    payload["output"][0]["sll_buy_dvsn_cd"] = "99"
    session = account_session()
    session.queue(OPEN_ORDERS, FakeResponse(payload))
    connector, _ = await initialized_client(session)

    with pytest.raises(ValueError, match="buy/sell code"):
        await connector.get_open_orders()


async def test_an_order_without_a_venue_timestamp_raises_rather_than_using_now() -> None:
    payload = copy.deepcopy(load("kis-open-orders.json"))
    payload["output"][0]["ord_tmd"] = ""
    session = account_session()
    session.queue(OPEN_ORDERS, FakeResponse(payload))
    connector, _ = await initialized_client(session)

    with pytest.raises(ValueError, match="order timestamp"):
        await connector.get_open_orders()


async def test_order_history_derives_a_completed_order_from_its_quantities() -> None:
    session = account_session()
    session.queue(HISTORY, FakeResponse(load("kis-order-history.json")))
    connector, _ = await initialized_client(session)

    orders = await connector.get_orders("SPY")

    assert len(orders) == 1
    assert orders[0].order_id == "0000000002"
    assert orders[0].status is OrderStatus.FILLED
    assert orders[0].exec_qty == 4.0
    # 23:05 in Seoul, which is 10:05 in an EDT New York session.
    assert orders[0].updated_at == datetime(2026, 7, 20, 14, 5, tzinfo=UTC)


async def test_a_fill_is_stamped_in_korean_time_as_measured_on_a_live_account() -> None:
    # The SPY row reshaped to what a live account returned on 2026-10-15 for a
    # fill at 09:35:39 in New York: ord_* and the Korean dmst_*/thco_* agree.
    payload = copy.deepcopy(load("kis-order-history.json"))
    payload["output"][0].update(
        ord_dt="20261015", ord_tmd="223539", dmst_ord_dt="20261015", thco_ord_tmd="223539"
    )
    session = account_session()
    session.queue(HISTORY, FakeResponse(payload))
    connector, _ = await initialized_client(session)

    (order,) = await connector.get_orders("SPY")

    # Read as New York time this was 2026-10-16 02:35:39 UTC, thirteen hours late.
    assert order.updated_at == datetime(2026, 10, 15, 13, 35, 39, tzinfo=UTC)


async def test_a_fill_after_korean_midnight_keeps_its_new_york_date() -> None:
    # What a live account returned on 2026-10-16 for a fill at 13:48:24 in New
    # York: ord_dt is the New York date and ord_tmd the Korean time, which is
    # already the next day there (dmst_ord_dt). Read as one Korean stamp it
    # landed a day early.
    payload = copy.deepcopy(load("kis-order-history.json"))
    payload["output"][0].update(
        ord_dt="20261016", ord_tmd="024824", dmst_ord_dt="20261017", thco_ord_tmd="024824"
    )
    session = account_session()
    session.queue(HISTORY, FakeResponse(payload))
    connector, _ = await initialized_client(session)

    (order,) = await connector.get_orders("SPY")

    assert order.updated_at == datetime(2026, 10, 16, 17, 48, 24, tzinfo=UTC)


async def test_a_fill_is_placed_by_its_korean_date_when_the_row_states_one() -> None:
    # The fill history states the Korean date beside the New York one. Read
    # first, it places the order without assuming what ord_dt counts: here a
    # row whose ord_dt is not the New York calendar date of the instant.
    payload = copy.deepcopy(load("kis-order-history.json"))
    payload["output"][0].update(
        ord_dt="20261019", ord_tmd="000000", dmst_ord_dt="20261017", thco_ord_tmd="103000"
    )
    session = account_session()
    session.queue(HISTORY, FakeResponse(payload))
    connector, _ = await initialized_client(session)

    (order,) = await connector.get_orders("SPY")

    assert order.updated_at == datetime(2026, 10, 17, 1, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    ("ord_dt", "ord_tmd", "expected"),
    [
        # The fill after Korean midnight, without its Korean date.
        ("20261016", "024824", datetime(2026, 10, 16, 17, 48, 24, tzinfo=UTC)),
        # Winter (EST, Korea 14 hours ahead): 23:59 and 00:00 in Seoul fall on
        # either side of Korean midnight and on the same New York date.
        ("20261210", "235900", datetime(2026, 12, 10, 14, 59, tzinfo=UTC)),
        ("20261210", "000000", datetime(2026, 12, 10, 15, 0, tzinfo=UTC)),
        # A post-market fill at 19:59 in New York is 09:59 the next day in Seoul.
        ("20261210", "095900", datetime(2026, 12, 11, 0, 59, tzinfo=UTC)),
        # 13:30 in Seoul sits on the line between the two Korean dates, and the
        # line moves with New York's offset: 00:30 New York in summer, the
        # previous evening's 23:30 in winter.
        ("20260715", "133000", datetime(2026, 7, 15, 4, 30, tzinfo=UTC)),
        ("20261210", "133000", datetime(2026, 12, 11, 4, 30, tzinfo=UTC)),
        # The Sunday New York leaves daylight time reads both 00:30 EDT and
        # 23:30 EST as 13:30 in Seoul; the earlier is taken.
        ("20261101", "133000", datetime(2026, 11, 1, 4, 30, tzinfo=UTC)),
    ],
)
async def test_without_its_korean_date_an_order_lands_on_the_new_york_date_it_states(
    ord_dt: str, ord_tmd: str, expected: datetime
) -> None:
    payload = copy.deepcopy(load("kis-order-history.json"))
    payload["output"][0].update(ord_dt=ord_dt, ord_tmd=ord_tmd)
    for korean in ("dmst_ord_dt", "thco_ord_tmd"):
        payload["output"][0].pop(korean)
    session = account_session()
    session.queue(HISTORY, FakeResponse(payload))
    connector, _ = await initialized_client(session)

    (order,) = await connector.get_orders("SPY")

    assert order.updated_at == expected


async def test_a_zero_filled_korean_date_is_read_as_no_korean_date() -> None:
    payload = copy.deepcopy(load("kis-order-history.json"))
    payload["output"][0].update(
        ord_dt="20261016", ord_tmd="024824", dmst_ord_dt="00000000", thco_ord_tmd="000000"
    )
    session = account_session()
    session.queue(HISTORY, FakeResponse(payload))
    connector, _ = await initialized_client(session)

    (order,) = await connector.get_orders("SPY")

    assert order.updated_at == datetime(2026, 10, 16, 17, 48, 24, tzinfo=UTC)


async def test_a_partly_filled_order_is_not_reported_as_complete() -> None:
    session = account_session()
    session.queue(HISTORY, FakeResponse(load("kis-order-history.json")))
    connector, _ = await initialized_client(session)

    orders = await connector.get_orders("IWM")

    # 2 of 5 traded with 3 still outstanding. Calling that finished strands the
    # remainder: nothing downstream would go looking for the other three.
    assert orders[0].status is OrderStatus.PARTIALLY_FILLED
    assert (orders[0].exec_qty, orders[0].orig_qty) == (2.0, 5.0)


async def test_a_cancelled_order_is_not_reported_as_still_working() -> None:
    session = account_session()
    session.queue(HISTORY, FakeResponse(load("kis-order-history.json")))
    connector, _ = await initialized_client(session)

    orders = await connector.get_orders("QQQ")

    # Nothing filled and nothing left working: only the processing state tells
    # a cancelled order from one the venue is still holding.
    assert orders[0].status is OrderStatus.CANCELED


async def test_one_order_is_looked_up_by_its_venue_id() -> None:
    session = account_session()
    session.always(HISTORY, FakeResponse(load("kis-order-history.json")))
    connector, _ = await initialized_client(session)

    assert (await connector.get_order("SPY", order_id="0000000003")).symbol == "QQQ"
    assert await connector.get_order("SPY", order_id="nosuch") is None


async def test_an_order_lookup_without_an_id_says_what_kis_needs() -> None:
    connector, _ = await initialized_client(account_session())

    with pytest.raises(ValueError, match="venue order id"):
        await connector.get_order("SPY")


async def test_a_paper_account_uses_the_blank_everything_spellings() -> None:
    session = account_session()
    session.queue(HISTORY, FakeResponse(load("kis-order-history.json")))
    connector, fake = await initialized_client(session, environment=KisEnvironment.DEMO)

    await connector.get_orders("SPY")

    # A paper account refuses the "%" a live one requires.
    params = fake.requests[-1]["params"]
    assert (params["PDNO"], params["OVRS_EXCG_CD"], params["SORT_SQN"]) == ("", "", "")


# ---- market data --------------------------------------------------------


async def test_current_price_reads_the_last_trade() -> None:
    session = account_session()
    session.queue(PRICE, FakeResponse(load("kis-price.json")))
    connector, _ = await initialized_client(session)

    assert await connector.get_current_price("SPY") == 500.70


async def test_a_venue_with_no_last_price_refuses_rather_than_answering_zero() -> None:
    payload = copy.deepcopy(load("kis-price.json"))
    payload["output"]["last"] = ""
    session = account_session()
    session.queue(PRICE, FakeResponse(payload))
    connector, _ = await initialized_client(session)

    with pytest.raises(KisAPIError, match="last price"):
        await connector.get_current_price("SPY")


async def test_daily_candles_are_ascending_utc_on_the_session_date() -> None:
    session = account_session()
    session.queue(DAILY, FakeResponse(load("kis-daily-price.json")))
    connector, _ = await initialized_client(session)

    frame = await connector.fetch_ohlcv("SPY", "1d", limit=3)

    assert list(frame.columns) == ["date", "open", "high", "low", "close", "volume"]
    assert [stamp.isoformat() for stamp in frame["date"]] == [
        "2026-07-16T00:00:00+00:00",
        "2026-07-17T00:00:00+00:00",
        "2026-07-20T00:00:00+00:00",
    ]
    assert frame["close"].tolist() == [500.30, 499.50, 500.70]


@pytest.mark.parametrize(
    "sessions",
    [
        # New York leaves daylight time on 2025-11-02 and enters it on 2026-03-08.
        ("20251030", "20251031", "20251103", "20251104"),
        ("20260305", "20260306", "20260309", "20260310"),
    ],
)
async def test_daily_candles_stay_on_utc_midnight_across_a_daylight_saving_change(
    sessions: tuple[str, ...],
) -> None:
    # Stamped at New York midnight, the bars on either side of the change sat
    # an hour off each other's day grid -- 04:00 UTC before it, 05:00 after it
    # in the autumn -- and a window read across the autumn change failed the
    # contiguity check. The session date the venue states has no clock in it.
    payload = copy.deepcopy(load("kis-daily-price.json"))
    template = payload["output2"][0]
    payload["output2"] = [{**template, "xymd": day} for day in reversed(sessions)]
    session = account_session()
    session.always(DAILY, FakeResponse(payload))
    connector, _ = await initialized_client(session)
    last = datetime.strptime(sessions[-1], "%Y%m%d").replace(tzinfo=UTC)
    source = VenueCandleSource(
        connector,
        limits={timedelta(days=1): len(sessions)},
        labels={timedelta(days=1): "1d"},
        calendar=get_calendar(CalendarId.NYSE_RTH),
        clock=lambda: last + timedelta(days=1, hours=1),
    )

    frame = await source.fetch_candles("SPY", timedelta(days=1))

    assert frame is not None
    assert [
        stamp.strftime("%Y%m%d %H:%M") for stamp in pd.to_datetime(frame.open_time, utc=True)
    ] == [f"{day} 00:00" for day in sessions]


async def test_daily_candles_continue_the_stored_history_they_are_merged_onto(
    tmp_path: Path,
) -> None:
    # A live run seeds its daily series from the store, whose bars open at UTC
    # midnight, and merges the venue's newer bars onto it by open time. A KIS
    # bar stamped anywhere else is a second interval for a session the store
    # already holds, and the merge refuses the overlap -- which failed the
    # first daily decision of a KIS rehearsal that had to read past its seed.
    path = resolve_data_file(
        "SPY", "1d", data_dir=tmp_path, exchange="us", market_type=MarketType.STOCK
    )
    path.parent.mkdir(parents=True)
    stored = pd.date_range("2026-07-13", "2026-07-16", freq="D", tz="UTC")
    pd.DataFrame(
        {
            "date": stored,
            "open": 500.0,
            "high": 501.0,
            "low": 499.0,
            "close": 500.0,
            "volume": 1.0,
            "adjusted_close": 500.0,
        }
    ).to_parquet(path)
    session = account_session()
    session.always(DAILY, FakeResponse(load("kis-daily-price.json")))
    connector, _ = await initialized_client(session)
    now = {"value": datetime(2026, 7, 17, 1, tzinfo=UTC)}
    source = VenueCandleSource(
        connector,
        limits={timedelta(days=1): 4},
        labels={timedelta(days=1): "1d"},
        calendar=get_calendar(CalendarId.NYSE_RTH),
        clock=lambda: now["value"],
        store=LocalCandleStore(tmp_path, "us", MarketType.STOCK),
    )
    provider = LiveCandleProvider(source, clock=lambda: now["value"])

    await provider.refresh("SPY", timedelta(days=1))
    now["value"] = datetime(2026, 7, 21, 1, tzinfo=UTC)
    held = await provider.refresh("SPY", timedelta(days=1))

    assert held is not None
    assert [str(day.date()) for day in pd.to_datetime(held.open_time, utc=True)] == [
        "2026-07-13",
        "2026-07-14",
        "2026-07-15",
        "2026-07-16",
        "2026-07-17",
        "2026-07-20",
    ]


@pytest.mark.parametrize(("adjusted", "modp"), [(True, "1"), (False, "0")])
async def test_daily_candles_are_adjusted_unless_the_traded_prices_are_asked_for(
    adjusted: bool, modp: str
) -> None:
    # A live series whose store adjusts it asks for what traded: a bar KIS
    # had already adjusted would be adjusted a second time by the store.
    session = account_session()
    session.queue(DAILY, FakeResponse(load("kis-daily-price.json")))
    connector, _ = await initialized_client(session)

    await connector.fetch_ohlcv("SPY", "1d", limit=3, adjusted=adjusted)

    assert [r["params"]["MODP"] for r in session.requests if r["path"] == DAILY] == [modp]


async def test_minute_candles_are_read_in_exchange_local_time() -> None:
    session = account_session()
    session.queue(MINUTE, FakeResponse(load("kis-minute-price.json")))
    connector, _ = await initialized_client(session)

    frame = await connector.fetch_ohlcv("SPY", "5m", limit=3)

    assert [stamp.isoformat() for stamp in frame["date"]] == [
        "2026-07-20T13:35:00+00:00",
        "2026-07-20T13:40:00+00:00",
        "2026-07-20T13:45:00+00:00",
    ]
    assert frame["close"].tolist() == [499.80, 500.10, 500.70]
    assert frame["volume"].tolist() == [18000.0, 9500.0, 12000.0]


async def test_a_window_the_venue_cannot_reach_raises_instead_of_shortening() -> None:
    exhausted = copy.deepcopy(load("kis-minute-price.json"))
    exhausted["output1"]["next"] = "0"
    session = account_session()
    session.queue(MINUTE, FakeResponse(exhausted))
    connector, _ = await initialized_client(session)

    # KIS keeps roughly five weeks of minutes. Handing back the three bars it
    # does have would report a warmup window the caller never asked for.
    with pytest.raises(KisHistoryUnavailable) as raised:
        await connector.fetch_ohlcv("SPY", "5m", limit=500, since=datetime(2026, 1, 2, tzinfo=UTC))
    assert raised.value.earliest == datetime(2026, 7, 20, 13, 35, tzinfo=UTC)


async def test_a_reachable_window_is_served_forward_from_the_cursor() -> None:
    session = account_session()
    session.queue(MINUTE, FakeResponse(load("kis-minute-price.json")))
    connector, _ = await initialized_client(session)

    frame = await connector.fetch_ohlcv(
        "SPY", "5m", limit=2, since=datetime(2026, 7, 20, 13, 40, tzinfo=UTC)
    )

    # Forward from the cursor, not backward from now: the bar before it is
    # dropped even though the same page carried it.
    assert [stamp.isoformat() for stamp in frame["date"]] == [
        "2026-07-20T13:40:00+00:00",
        "2026-07-20T13:45:00+00:00",
    ]


def minute_page(*stamps: str, more: str = "1") -> FakeResponse:
    """A minute page carrying the given local ``HHMMSS`` bars, newest first."""

    payload = copy.deepcopy(load("kis-minute-price.json"))
    payload["output1"]["next"] = more
    template = payload["output2"][0]
    payload["output2"] = [{**template, "xhms": stamp} for stamp in stamps]
    return FakeResponse(payload)


async def test_the_walk_asks_the_next_page_from_the_bar_it_stopped_on() -> None:
    session = account_session()
    session.queue(
        MINUTE,
        minute_page("094500", "094000"),
        minute_page("094000", "093500", more="0"),
    )
    connector, fake = await initialized_client(session)

    frame = await connector.fetch_ohlcv(
        "SPY", "5m", limit=10, since=datetime(2026, 7, 20, 13, 35, tzinfo=UTC)
    )

    # The second page is asked for from 09:40 itself, not from 09:35, so a
    # venue that treats its cursor as exclusive still cannot drop the bar in
    # between. The repeated 09:40 arrives twice and is kept once.
    assert fake.requests[1]["params"]["KEYB"] == "20260720094000"
    assert [stamp.isoformat() for stamp in frame["date"]] == [
        "2026-07-20T13:35:00+00:00",
        "2026-07-20T13:40:00+00:00",
        "2026-07-20T13:45:00+00:00",
    ]


async def test_a_walk_that_stops_advancing_gives_up_rather_than_looping() -> None:
    session = account_session()
    # A venue that answers every cursor with the same page would otherwise be
    # asked 240 times before the page cap noticed.
    session.queue(MINUTE, minute_page("094500"), minute_page("094500"))
    connector, fake = await initialized_client(session)

    with pytest.raises(KisHistoryUnavailable):
        await connector.fetch_ohlcv(
            "SPY", "5m", limit=10, since=datetime(2026, 7, 20, 13, 0, tzinfo=UTC)
        )
    assert fake.paths.count(MINUTE) == 2


async def test_daily_pages_are_also_asked_from_the_bar_they_stopped_on() -> None:
    first = copy.deepcopy(load("kis-daily-price.json"))
    second = copy.deepcopy(load("kis-daily-price.json"))
    second["output2"] = [{**second["output2"][0], "xymd": "20260715", "clos": "498.00"}]
    session = account_session()
    session.queue(DAILY, FakeResponse(first), FakeResponse(second))
    connector, fake = await initialized_client(session)

    # A daily bar is stamped at UTC midnight of its session.
    frame = await connector.fetch_ohlcv(
        "SPY", "1d", limit=10, since=datetime(2026, 7, 15, tzinfo=UTC)
    )

    # Asked from 2026-07-16, the oldest bar the first page carried, rather than
    # from the day before it.
    assert fake.requests[1]["params"]["BYMD"] == "20260716"
    assert len(frame) == 4


async def test_a_cursor_ahead_of_the_newest_bar_returns_nothing_rather_than_raising() -> None:
    session = account_session()
    session.queue(MINUTE, FakeResponse(load("kis-minute-price.json")))
    connector, _ = await initialized_client(session)

    frame = await connector.fetch_ohlcv(
        "SPY", "5m", limit=10, since=datetime(2026, 7, 21, tzinfo=UTC)
    )

    # Nothing has happened yet at that cursor. That is an empty window, not a
    # window the venue could not reach.
    assert frame.empty


async def test_a_venue_that_serves_nothing_says_so_rather_than_answering_empty() -> None:
    empty = copy.deepcopy(load("kis-minute-price.json"))
    empty["output1"]["next"] = "0"
    empty["output2"] = []
    session = account_session()
    session.queue(MINUTE, FakeResponse(empty))
    connector, _ = await initialized_client(session)

    with pytest.raises(KisHistoryUnavailable, match="no candles at all"):
        await connector.fetch_ohlcv("SPY", "5m", limit=10, since=datetime(2026, 7, 20, tzinfo=UTC))


async def test_a_naive_cursor_is_refused() -> None:
    connector, _ = await initialized_client()

    with pytest.raises(ValueError, match="timezone-aware"):
        await connector.fetch_ohlcv("SPY", "5m", since=datetime(2026, 7, 20))


async def test_an_unserved_timeframe_is_named() -> None:
    connector, _ = await initialized_client()

    with pytest.raises(ValueError, match="1w"):
        await connector.fetch_ohlcv("SPY", "1w")


# ---- refusals, throttling and tokens ------------------------------------


async def test_a_venue_refusal_carries_its_own_code() -> None:
    session = account_session()
    session.queue(PRICE, refusal("APBK0919", "종목코드 오류"))
    connector, _ = await initialized_client(session)

    with pytest.raises(KisAPIError) as raised:
        await connector.get_current_price("SPY")
    assert raised.value.code == "APBK0919"


async def test_the_throttling_refusal_is_told_apart_from_the_others() -> None:
    session = account_session()
    throttled = refusal("EGW00201", "초당 거래건수를 초과하였습니다")
    session.queue(PRICE, throttled, throttled, throttled)
    connector, fake = await initialized_client(session)

    # A caller upstream asks "was this congestion?" by catching the type, never
    # by comparing the venue's number against a table it would have to keep.
    with pytest.raises(KisRateLimited):
        await connector.get_current_price("SPY")
    # Three attempts and then the refusal, rather than retrying without end.
    assert fake.paths.count(PRICE) == 3


async def test_a_caller_willing_to_wait_gets_the_read_after_a_throttled_second() -> None:
    session = account_session()
    session.queue(
        PRICE,
        refusal("EGW00201", "초당 거래건수를 초과하였습니다"),
        FakeResponse(load("kis-price.json")),
    )
    clock = InstantClock()
    connector, _ = await initialized_client(session, clock=clock)

    assert await connector.get_current_price("SPY") == 500.70
    # It waited out the refused second before asking again -- one backoff.
    assert clock.slept == [1.0]


async def test_a_tick_read_is_refused_rather_than_slept_through() -> None:
    connector, _ = await initialized_client(account_session())
    for _ in range(connector.rate_limiter.max_calls):
        await connector.rate_limiter.acquire()

    with pytest.raises(KisRateLimited):
        await connector.get_positions(retry_rate_limit=False)


async def test_a_tick_still_gets_its_token_reminted() -> None:
    session = account_session()
    session.queue(
        BALANCE,
        refusal("EGW00123", "기간이 만료된 token"),
        FakeResponse(load("kis-balance.json")),
    )
    connector, fake = await initialized_client(session)

    # The caller refused to *wait*, and a remint is a round trip rather than a
    # wait. Without this the first tick after an expiry fails and so does every
    # tick after it, until some other caller happens to mint one.
    positions = await connector.get_positions(retry_rate_limit=False)

    assert [p.symbol for p in positions] == ["SPY"]
    assert fake.paths.count("/oauth2/tokenP") == 1


async def test_a_tick_does_not_sleep_off_the_venues_own_throttle() -> None:
    session = account_session()
    session.queue(BALANCE, refusal("EGW00201", "초당 거래건수를 초과하였습니다"))
    connector, fake = await initialized_client(session)

    with pytest.raises(KisRateLimited):
        await connector.get_positions(retry_rate_limit=False)
    # Asked once and gave up; a second attempt would have meant a second spent.
    assert fake.paths.count(BALANCE) == 1


async def test_minting_a_token_spends_a_slot_of_the_same_budget() -> None:
    connector, fake = await initialized_client(account_session(), environment=KisEnvironment.DEMO)
    connector._auth.invalidate_access_token()
    # Spend all but one slot, so the mint takes the last and the read it was
    # for has none. (A paper bot keeps one a second, so nothing is spent here.)
    for _ in range(connector.rate_limiter.max_calls - 1):
        await connector.rate_limiter.acquire()

    with pytest.raises(KisRateLimited):
        await connector.get_positions(retry_rate_limit=False)

    # The mint went out and the account was never touched. An unmetered mint
    # would have left the last slot to the read, which would then have run.
    assert fake.paths.count("/oauth2/tokenP") == 1
    assert fake.paths.count(BALANCE) == 0


async def test_signing_without_a_token_is_a_mistake_not_an_anonymous_request() -> None:
    auth = KisAuth(Secret("k"), Secret("s"), base_url="https://example.invalid")

    # `headers` is synchronous so that minting stays with whoever owns the
    # budget; the cost of that split is this guard.
    with pytest.raises(KisAuthError, match="mint one"):
        auth.headers("TTTS3012R")


async def test_a_paper_account_meters_at_the_slower_published_rate() -> None:
    real, _ = client()
    demo, _ = client(environment=KisEnvironment.DEMO)

    # 20 a second live, 2 a second on paper. One number for both would spend a
    # paper account's whole budget in the first read of every tick. The bot
    # leaves a slice (2 live, 1 paper) to a reference refresh on the same key.
    assert (real.rate_limiter.max_calls, demo.rate_limiter.max_calls) == (17, 1)


async def test_an_expired_token_is_reminted_once_and_the_read_completes() -> None:
    session = account_session()
    session.queue(
        PRICE,
        refusal("EGW00123", "기간이 만료된 token"),
        FakeResponse(load("kis-price.json")),
    )
    connector, fake = await initialized_client(session)

    assert await connector.get_current_price("SPY") == 500.70
    # Both responses were served, so the remint branch is what got past the
    # first one rather than the refusal having been dropped on the way in.
    assert fake.paths.count(PRICE) == 2


async def test_reading_before_initialize_says_so() -> None:
    connector = KisUsStockClient(
        app_key=Secret("k"), app_secret=Secret("s"), account_no=Secret("12345678-01")
    )

    with pytest.raises(KisMasterUnavailable, match="not initialized"):
        await connector.get_current_price("SPY")


# ---- the instrument master ---------------------------------------------


async def test_a_master_that_will_not_download_stops_initialization() -> None:
    connector, _ = client(FakeKisSession(master_status=500))

    # Carrying on with two of three markets would answer "this symbol does not
    # exist" for every instrument on the third.
    with pytest.raises(KisMasterUnavailable):
        await connector.initialize()
    assert connector.async_session is None


async def test_a_paper_account_checks_the_undocumented_transaction_id_at_startup() -> None:
    session = account_session()
    session.queue(OPEN_ORDERS, refusal("EGW00121", "허용되지 않는 TR ID"))
    connector, _ = client(session, environment=KisEnvironment.DEMO)

    # The paper id for this endpoint is a vendor-sample inference, and equity
    # now depends on it. Better a startup failure than a refusal inside a tick.
    with pytest.raises(KisAPIError, match="EGW00121"):
        await connector.initialize()
    assert connector.async_session is None


async def test_a_live_account_does_not_pay_for_that_check() -> None:
    connector, fake = await initialized_client(account_session())

    # Nothing is in doubt on a live account, so startup does not spend a call
    # confirming it.
    assert OPEN_ORDERS not in fake.paths


async def test_the_unfilled_order_read_sends_the_sort_order_the_vendor_documents() -> None:
    connector, fake = await initialized_client(account_session())

    await connector.get_open_orders()

    # Blank against TTTS3018R, per the vendor's own parameter note.
    assert fake.requests[-1]["params"]["SORT_SQN"] == ""


async def test_an_instrument_the_master_does_not_list_is_named() -> None:
    connector, _ = await initialized_client()

    with pytest.raises(KisMasterUnavailable, match="NOPE"):
        await connector.get_current_price("NOPE")


# ---- the live wiring ----------------------------------------------------


def test_the_wiring_asks_for_a_rehearsal_endpoint_in_its_own_word() -> None:
    """배선은 testnet 이라 부르고 KIS 는 모의투자라 부른다 -- 같은 것이다."""

    paper = KisUsStockClient(
        app_key=Secret("k"),
        app_secret=Secret("s"),
        account_no=Secret("12345678-01"),
        testnet=True,
    )

    assert paper.environment is KisEnvironment.DEMO
    # Read back by the composition root, which refuses a connector that took
    # the argument and did not act on it.
    assert paper.testnet is True


def test_a_run_that_states_no_rehearsal_reaches_the_live_gateway() -> None:
    live = KisUsStockClient(
        app_key=Secret("k"), app_secret=Secret("s"), account_no=Secret("12345678-01")
    )

    assert live.environment is KisEnvironment.REAL
    assert live.testnet is False


def test_stating_both_spellings_of_the_same_choice_is_refused() -> None:
    with pytest.raises(ValueError, match="not both"):
        KisUsStockClient(
            app_key=Secret("k"),
            app_secret=Secret("s"),
            account_no=Secret("12345678-01"),
            environment=KisEnvironment.REAL,
            testnet=True,
        )


def test_a_bot_config_can_name_this_venue_and_assemble(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """레지스트리 등록의 의미는 운영자가 exchange: kis 로 고를 수 있다는 것뿐이다."""

    from _bot_configs import with_strategy, write_bot

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config

    monkeypatch.setenv("KIS_APP_KEY", "app-key")
    monkeypatch.setenv("KIS_APP_SECRET", "app-secret")
    monkeypatch.setenv("KIS_ACCOUNT_NO", "12345678-01")
    monkeypatch.setenv("KIS_HTS_ID", "hts-id")
    document = with_strategy()
    # 기존 venue 블록을 그대로 두고 이름과 자격 증명만 갈아끼운다 -- 나머지
    # 필드가 무엇을 요구하는지는 이 테스트의 관심이 아니다.
    document["venue"]["exchange"] = "kis"
    # connector 를 지운다 -- 그것이 있으면 레지스트리를 보지 않으므로, 지워야
    # exchange 이름만으로 커넥터가 찾아지는지가 증명된다.
    document["venue"].pop("connector", None)
    document["venue"]["credentials"] = {
        "app_key_env": "KIS_APP_KEY",
        "app_secret_env": "KIS_APP_SECRET",
        "account_no_env": "KIS_ACCOUNT_NO",
        # The execution-notice stream's credential, through the document rather
        # than through a constructor: this is the path an operator uses, and the
        # schema allowing a field the reader rejects would only show up here.
        "hts_id_env": "KIS_HTS_ID",
    }
    # 현금 계좌라 레버리지 1 을 넘는 선언은 조립에서 거부되고, 정책도 cash 여야 한다.
    document["account"]["margin"]["max_leverage"] = 1
    document["account"]["margin"]["policy"] = "cash"

    composition = compose_live_run(load_live_run_config(write_bot(tmp_path, document)))

    assert isinstance(composition.venue_reference, str)
    assert "KisUsStockClient" in composition.venue_reference


# ---- credential storage --------------------------------------------------


async def test_no_token_touches_the_disk_without_a_path_from_the_caller(tmp_path) -> None:
    connector, _ = await initialized_client()

    assert list(tmp_path.iterdir()) == []
    assert connector.async_session is not None


async def test_a_cached_token_is_readable_only_by_its_owner(tmp_path) -> None:
    cache = tmp_path / "kis" / "token.json"
    connector, _ = await initialized_client(token_cache_path=cache)

    assert cache.exists()
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600
    # The app key is a secret and must not become a filename either.
    assert "test-app-key" not in str(cache)


# ---- the read-only claim, proved ----------------------------------------


async def test_a_full_read_sweep_never_reaches_a_write_endpoint() -> None:
    session = account_session()
    session.queue(PRICE, FakeResponse(load("kis-price.json")))
    session.queue(DAILY, FakeResponse(load("kis-daily-price.json")))
    session.queue(MINUTE, FakeResponse(load("kis-minute-price.json")))
    connector, fake = await initialized_client(session)

    await connector.get_balance()
    await connector.get_positions()
    await connector.get_position("SPY")
    await connector.get_open_orders()
    await connector.get_current_price("SPY")
    await connector.fetch_ohlcv("SPY", "1d", limit=3)
    await connector.fetch_ohlcv("SPY", "5m", limit=3)

    # The fake session raises on any write path, so reaching this line is the
    # assertion. The rest states the same thing in the negative.
    assert {request["method"] for request in fake.requests} == {"GET"}
    assert not any("order" in path and "inquire" not in path for path in fake.paths)


async def test_the_write_tripwire_itself_fires() -> None:
    _, fake = await initialized_client()

    # The read-only claim rests on these two guards, so both are checked
    # rather than assumed: a net nothing touches proves nothing about the net.
    host = "https://openapi.koreainvestment.com:9443"

    # Any POST that is not the token mint, whether or not the path is a known
    # order endpoint — this is the guard that catches a write to an endpoint
    # nobody thought to list.
    with pytest.raises(VenueWriteAttempted):
        fake.post(host + BALANCE, json={})

    # And the order paths, by whichever method they are reached.
    with pytest.raises(VenueWriteAttempted):
        fake.get(host + WRITE_PATHS[0])


async def test_closing_releases_the_session() -> None:
    connector, fake = await initialized_client()

    await connector.close()

    assert fake.closed is True
    assert connector.async_session is None


# ---- the price stream ----------------------------------------------------


def _manager() -> KisStreamManager:
    return KisStreamManager(approval_key="test-approval-key")


def test_a_stream_needs_the_websockets_own_credential() -> None:
    # The REST bearer token is not accepted on this socket.
    with pytest.raises(ValueError, match="approval key"):
        KisStreamManager(approval_key="")


def test_the_price_is_read_by_name_not_by_position() -> None:
    manager = _manager()
    # Shaped like a measured frame (2026-09-17): the subscription key first,
    # then the vendor's documented columns. 26 fields, not the documented 25.
    body = "^".join(
        [
            "DNASAAPL",  # RSYM -- the subscription key, absent from the docs
            "AAPL",  # SYMB
            "4",  # ZDIV
            "20260720",  # TYMD
            "20260720",  # XYMD
            "093500",  # XHMS -- exchange local
            "20260720",  # KYMD
            "223500",  # KHMS -- Korean
            "150.00",  # OPEN
            "151.00",  # HIGH
            "149.50",  # LOW
            "150.70",  # LAST
            "2",
            "1.20",
            "0.80",
            "150.60",  # PBID
            "150.80",  # PASK
            "300",
            "250",
            "1000",
            "70000",
            "10500000",
            "0",
            "0",
            "1.5",
            "1",
        ]
    )
    assert manager._parse_message(f"0|{_stream.PRICE_TR_ID}|001|{body}") is not None

    data = StreamData(
        stream="x",
        timestamp=0,
        data=dict(zip(_stream._PRICE_COLUMNS, body.split("^"), strict=False)),
    )
    mark = manager.parse_mark_price_stream(data)

    assert mark is not None
    # 150.70 is LAST at position 11 of a real frame. The vendor's column list
    # puts it at 10, which is the session low -- a plausible number and the
    # wrong one, which is why this is measured rather than transcribed.
    assert mark.price == 150.70
    # The plain ticker, not the subscription key: the price cache is read by
    # clean_symbol, so DNASAAPL here would make every lookup miss and every
    # price be fetched anyway with the socket open.
    assert mark.symbol == "AAPL"


async def test_a_pushed_price_reaches_the_handler_of_the_stream_it_was_subscribed_as() -> None:
    manager = _manager()
    heard: list[StreamData] = []

    async def hear(event: StreamData) -> None:
        heard.append(event)

    # Subscribed by the master's realtime name, as the connector's binding does.
    stream = _stream.price_stream_name("NASTQQQ")
    manager.subscription_manager.add_stream_data_handler(stream, hear)
    fields = dict.fromkeys(_stream._PRICE_COLUMNS, "1")
    # A live frame carries the subscription key and the plain ticker apart;
    # routing by the ticker dropped every push of a 2026-10-15 premarket as
    # "data with no subscription", and the run fell back to polling silently.
    fields.update(RSYM="DNASTQQQ", SYMB="TQQQ")
    frame = manager._parse_message(f"0|{_stream.PRICE_TR_ID}|001|{'^'.join(fields.values())}")
    assert frame is not None

    await manager._handle_exchange_message(frame)

    assert [event.stream for event in heard] == [stream]


def test_the_pushed_timestamp_is_the_exchanges_own() -> None:
    row = {"SYMB": "DNASAAPL", "LAST": "150.70", "XYMD": "20260720", "XHMS": "093500"}
    mark = _manager().parse_mark_price_stream(StreamData(stream="x", timestamp=1, data=row))

    # 09:35 EDT is 13:35 UTC. The frame carries the Korean pair too, which is
    # what makes reading the local one unambiguous.
    assert mark is not None
    assert mark.timestamp == int(datetime(2026, 7, 20, 13, 35, tzinfo=UTC).timestamp() * 1000)


def test_a_frame_that_is_not_a_price_is_not_read_as_one() -> None:
    manager = _manager()

    assert manager.parse_mark_price_stream(StreamData(stream="x", timestamp=0, data={})) is None
    assert manager.parse_order_streams(StreamData(stream="x", timestamp=0, data={})) == []


def test_a_keepalive_is_told_apart_from_data() -> None:
    manager = _manager()

    assert manager._parse_message('{"header":{"tr_id":"PINGPONG"}}') == {
        "kind": "keepalive",
        "raw": '{"header":{"tr_id":"PINGPONG"}}',
    }
    assert manager._parse_message("nonsense") is None


def test_data_frames_are_not_decoded_as_json() -> None:
    # Trying JSON first would throw on every push, since a data frame is
    # pipe-delimited and only control frames are JSON.
    frame = _manager()._parse_message("0|HDFSCNT0|001|DNASAAPL^4^x")

    assert frame == {"kind": "data", "tr_id": "HDFSCNT0", "body": "DNASAAPL^4^x"}


def test_an_instrument_is_spelled_the_way_this_socket_wants() -> None:
    # Measured against the real master on 2026-09-17: AAPL's realtime name is
    # NASAAPL, and the vendor subscribes it as DNASAAPL.
    assert _stream.price_stream_name("nasaapl") == "HDFSCNT0:DNASAAPL"
    # A class share keeps its slash all the way through: the master spells it
    # BRK/B and streams it as NYSBRK/B.
    assert _stream.price_stream_name("NYSBRK/B") == "HDFSCNT0:DNYSBRK/B"


def test_an_instrument_with_no_realtime_name_cannot_be_subscribed() -> None:
    # Assembling one from market and ticker would be guessing at a spelling the
    # venue publishes, so an instrument missing it says so.
    with pytest.raises(ValueError, match="realtime name"):
        _stream.price_stream_name("")


def test_one_socket_carries_the_number_the_vendor_documents() -> None:
    # KIS's 2026-04-20 account-session notice permits 41 registrations total.
    assert _stream.MAX_SUBSCRIPTIONS == 41


async def test_more_instruments_than_one_socket_carries_is_a_refusal() -> None:
    manager = _manager()
    manager.connection_manager.send_message = _noop  # type: ignore[method-assign]
    for index in range(_stream.MAX_SUBSCRIPTIONS):
        await manager.subscribe(f"HDFSCNT0:DNAS{index:04d}")

    # Not a log line and a dropped instrument: that would leave some prices
    # pushed and the rest silently stale, and nothing downstream can tell a
    # quiet instrument from an unsubscribed one.
    with pytest.raises(KisSubscriptionLimitReached, match="without the stream"):
        await manager.subscribe("HDFSCNT0:DNASOVER")


async def test_resubscribing_what_is_already_on_does_not_consume_the_cap() -> None:
    manager = _manager()
    manager.connection_manager.send_message = _noop  # type: ignore[method-assign]
    for index in range(_stream.MAX_SUBSCRIPTIONS):
        await manager.subscribe(f"HDFSCNT0:DNAS{index:04d}")

    await manager.subscribe("HDFSCNT0:DNAS0000")


def test_a_stream_name_in_no_known_shape_is_refused() -> None:
    import asyncio

    with pytest.raises(ValueError, match="TR_ID:KEY"):
        asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
            _manager().subscribe("HDFSCNT0")
        )


async def test_the_connector_hands_out_a_binding_built_from_the_master() -> None:
    connector, _ = await initialized_client()

    binding = connector.market_stream(("AAPL", "SPY/USD:USD"))

    # The market comes from the master, because which market a ticker is on is
    # exactly what this socket's spelling needs and the caller does not say.
    assert set(binding.mark_price_streams) == {"AAPL", "SPY/USD:USD"}
    assert all(name.startswith("HDFSCNT0:D") for name in binding.mark_price_streams.values())


async def test_a_binding_asked_for_before_initialize_refuses() -> None:
    connector, _ = client()

    with pytest.raises(UnsupportedOperation, match="approval key"):
        connector.market_stream(("AAPL",))


async def test_a_subscribe_acknowledgement_confirms_what_was_pending() -> None:
    manager = _manager()
    manager.connection_manager.send_message = _noop  # type: ignore[method-assign]
    await manager.subscribe("HDFSCNT0:DNASAAPL")
    assert manager.subscription_manager.pending_subscriptions

    # A control frame is JSON, and it is acknowledged by naming the stream
    # rather than by echoing the request id.
    await manager._handle_exchange_message(
        manager._parse_message(
            '{"header":{"tr_id":"HDFSCNT0","tr_key":"DNASAAPL"},'
            '"body":{"msg_cd":"OPSP0000","msg1":"SUBSCRIBE SUCCESS"}}'
        )
        or {}
    )

    assert not manager.subscription_manager.pending_subscriptions
    assert "HDFSCNT0:DNASAAPL" in manager.subscription_manager.active_subscriptions


async def test_a_keepalive_is_answered_with_a_pong_frame() -> None:
    manager = _manager()
    ponged: list[str] = []

    async def record(payload: str = "") -> None:
        ponged.append(payload)

    manager.connection_manager.send_pong = record  # type: ignore[method-assign]

    await manager._handle_exchange_message({"kind": "keepalive", "raw": "PINGPONG"})

    # A protocol pong, not a message: KIS pings and wants the frame back.
    assert ponged == ["PINGPONG"]


# ---- execution notices ---------------------------------------------------

_NOTICE_KEY = "abcd" * 8
_NOTICE_IV = "abcdef9876543210"


def _notice_body(**overrides: str) -> str:
    row = dict.fromkeys(_stream._NOTICE_COLUMNS, "")
    row.update(
        {
            "CUST_ID": "hts-id",
            "ACNT_NO": "1234567801",
            "ODER_NO": "0000000009",
            "SELN_BYOV_CLS": "02",
            "STCK_SHRN_ISCD": "SPY",
            "CNTG_QTY": "3",
            "CNTG_UNPR": "500.25",
            "STCK_CNTG_HOUR": "103000",
            "CNTG_YN": "2",
            "RFUS_YN": "0",
            "ODER_QTY": "3",
        }
    )
    row.update(overrides)
    return "^".join(row[name] for name in _stream._NOTICE_COLUMNS)


def _encrypted(body: str) -> str:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    pad = 16 - (len(body.encode()) % 16)
    padded = body.encode() + bytes([pad]) * pad
    encryptor = Cipher(
        algorithms.AES(_NOTICE_KEY.encode()), modes.CBC(_NOTICE_IV.encode())
    ).encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize()).decode()


def _raw_block(plaintext: bytes) -> str:
    """Encrypt exactly these bytes, padding and all, so a decrypt sees them."""

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    encryptor = Cipher(
        algorithms.AES(_NOTICE_KEY.encode()), modes.CBC(_NOTICE_IV.encode())
    ).encryptor()
    return base64.b64encode(encryptor.update(plaintext) + encryptor.finalize()).decode()


def _notice_manager() -> KisStreamManager:
    manager = KisStreamManager(approval_key="test-approval-key")
    manager._notice_key = _NOTICE_KEY
    manager._notice_iv = _NOTICE_IV
    return manager


def test_the_cipher_arrives_in_the_subscription_response() -> None:
    manager = KisStreamManager(approval_key="test-approval-key")
    assert manager._notice_key is None
    manager._subscribed.add("H0GSCNI0:hts-id")

    frame = manager._parse_message(
        '{"header":{"tr_id":"H0GSCNI0","tr_key":"hts-id"},'
        '"body":{"msg_cd":"OPSP0000","output":{"key":"'
        + _NOTICE_KEY
        + '","iv":"'
        + _NOTICE_IV
        + '"}}}'
    )
    assert frame is not None
    import asyncio

    asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
        manager._handle_control(frame)
    )

    assert (manager._notice_key, manager._notice_iv) == (_NOTICE_KEY, _NOTICE_IV)


def test_an_encrypted_notice_is_decrypted_and_read() -> None:
    manager = _notice_manager()

    frame = manager._parse_message(f"1|H0GSCNI0|001|{_encrypted(_notice_body())}")

    assert frame is not None
    row = dict(zip(_stream._NOTICE_COLUMNS, frame["body"].split("^"), strict=False))
    orders = manager.parse_order_streams(StreamData(stream="x", timestamp=0, data=row))

    assert len(orders) == 1
    assert (orders[0].symbol, orders[0].exec_qty, orders[0].price) == ("SPY", 3.0, 500.25)
    assert orders[0].side is OrderSide.BUY
    assert orders[0].status is OrderStatus.FILLED
    # The frame reports this fill, and the coordinator accumulates.
    assert orders[0].last_fill_qty == 3.0


def test_an_encrypted_frame_before_the_key_is_reported_not_skipped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    manager = KisStreamManager(approval_key="test-approval-key")

    with caplog.at_level("ERROR"):
        assert manager._parse_message(f"1|H0GSCNI0|001|{_encrypted(_notice_body())}") is None

    # Dropping it quietly would lose a fill with nothing saying so. The reason
    # is asserted, not just the None: a decryption that threw would also answer
    # None, and the two need different operator responses.
    assert "before handing over its key" in caplog.text


def test_a_notice_that_reports_no_fill_is_not_read_as_one() -> None:
    manager = _notice_manager()

    for row in (
        _notice_body(CNTG_YN="1"),
        _notice_body(RFUS_YN="1"),
        _notice_body(CNTG_QTY="0"),
    ):
        data = dict(zip(_stream._NOTICE_COLUMNS, row.split("^"), strict=False))
        # An acceptance and a refusal both arrive on this stream. Reading either
        # as a fill would credit a position with shares nothing matched.
        assert manager.parse_order_streams(StreamData(stream="x", timestamp=0, data=data)) == []


def test_a_partial_fill_is_not_reported_as_complete() -> None:
    manager = _notice_manager()
    row = dict(
        zip(
            _stream._NOTICE_COLUMNS,
            _notice_body(CNTG_QTY="1", ODER_QTY="3").split("^"),
            strict=False,
        )
    )

    orders = manager.parse_order_streams(StreamData(stream="x", timestamp=0, data=row))

    assert orders[0].status is OrderStatus.PARTIALLY_FILLED


def test_an_unknown_notice_side_raises_rather_than_moving_a_position_wrongly() -> None:
    manager = _notice_manager()
    row = dict(
        zip(_stream._NOTICE_COLUMNS, _notice_body(SELN_BYOV_CLS="09").split("^"), strict=False)
    )

    with pytest.raises(ValueError, match="notice buy/sell code"):
        manager.parse_order_streams(StreamData(stream="x", timestamp=0, data=row))


def test_padding_that_describes_nothing_is_refused() -> None:
    from ohlryn.live.exchange.kis._crypto import decrypt_notice

    with pytest.raises(ValueError, match="describes nothing"):
        decrypt_notice(_NOTICE_KEY, _NOTICE_IV, _raw_block(b"\x00" * 16))


def test_padding_that_is_inconsistent_is_refused() -> None:
    from ohlryn.live.exchange.kis._crypto import decrypt_notice

    # Last byte says three bytes of padding, and the two before it disagree.
    # The length check alone would let this through and return a body with
    # trailing bytes that then become a field.
    with pytest.raises(ValueError, match="inconsistent"):
        decrypt_notice(_NOTICE_KEY, _NOTICE_IV, _raw_block(b"A" * 13 + b"\x01\x02\x03"))


async def test_the_notice_stream_needs_the_accounts_hts_id() -> None:
    connector, _ = await initialized_client()

    # Refused rather than handed back empty: a binding carrying nothing would
    # report a venue as pushing fills it never sends.
    with pytest.raises(UnsupportedOperation, match="hts_id_env"):
        connector.order_stream()


async def test_a_run_that_states_the_hts_id_gets_one_account_wide_subscription() -> None:
    session = FakeKisSession()
    connector = KisUsStockClient(
        app_key=Secret("k"),
        app_secret=Secret("s"),
        account_no=Secret("12345678-01"),
        hts_id=Secret("hts-id"),
    )
    connector.async_session = session
    await connector.initialize()

    binding = connector.order_stream()

    # One subscription for the whole account, so it costs one slot of the cap
    # rather than one per instrument.
    assert binding.order_events == ("H0GSCNI0",)
    assert binding.subscriptions == ("H0GSCNI0:hts-id",)


def test_an_hts_id_must_be_a_secret() -> None:
    with pytest.raises(TypeError, match="hts_id"):
        KisUsStockClient(
            app_key=Secret("k"),
            app_secret=Secret("s"),
            account_no=Secret("12345678-01"),
            hts_id="plain",  # type: ignore[arg-type]
        )


async def test_a_bot_config_run_gets_a_token_cache_without_asking(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """캐시가 opt-in 이면 기본 설정에서는 재시작마다 새 토큰이다."""

    from _bot_configs import with_strategy, write_bot

    from ohlryn.application.live import composition as comp
    from ohlryn.application.live.config import load_live_run_config

    monkeypatch.setenv("KIS_APP_KEY", "app-key")
    monkeypatch.setenv("KIS_APP_SECRET", "app-secret")
    monkeypatch.setenv("KIS_ACCOUNT_NO", "12345678-01")
    document = with_strategy()
    document["venue"]["exchange"] = "kis"
    document["venue"].pop("connector", None)
    document["venue"]["credentials"] = {
        "app_key_env": "KIS_APP_KEY",
        "app_secret_env": "KIS_APP_SECRET",
        "account_no_env": "KIS_ACCOUNT_NO",
    }
    document["account"]["margin"]["max_leverage"] = 1
    document["account"]["margin"]["policy"] = "cash"
    config = load_live_run_config(write_bot(tmp_path, document))

    built: dict[str, object] = {}
    original = comp._venue

    def spy(reference, credentials, **kwargs):
        built.update(kwargs)
        return original(reference, credentials, **kwargs)

    monkeypatch.setattr(comp, "_venue", spy)
    comp.compose_live_run(config)

    # KIS refuses a second token within a minute, so a run that restarts twice
    # during a deploy cannot come back. Under the run's own directory rather
    # than a shared temporary one, and with no app key in the name.
    cache = built["token_cache_path"]
    assert cache == config.runtime.directory / "venue-token.json"
    assert "app-key" not in str(cache)


def test_a_connector_that_keeps_no_token_is_not_offered_a_path() -> None:
    """binance·bybit 는 이 키워드를 받지 않으므로 배선이 건드리지 않는다."""

    from ohlryn.application.live.composition import _accepts_token_cache
    from ohlryn.live import BinanceFuturesClient, BybitFuturesClient

    assert _accepts_token_cache(KisUsStockClient) is True
    assert _accepts_token_cache(BinanceFuturesClient) is False
    assert _accepts_token_cache(BybitFuturesClient) is False


async def test_a_short_is_refused_where_the_venue_declared_it_cannot_hold_one() -> None:
    """선언이 소비자를 갖는다. Q2 가 "실제 거절은 Q5" 로 미뤄 둔 자리다.

    `SHORT_SELLING_SUPPORTED = False` 는 여기 오기 전까지 **읽는 코드가 하나도
    없었다.** 현금 계좌라 숏이 원천적으로 불가능한데 SHORT intent 는 그냥
    `side=SELL` 로 거래소에 나갔고, 거절의 출처가 우리가 아니라 거래소였다 —
    이 브리프가 Q2 에서 명시적으로 거부한 방식이다.
    """

    from ohlryn.live import ShortSellingUnsupported
    from ohlryn.live.execution import StrategyRisk

    coordinator = _coordinator(_NoLabelVenue())
    opens_a_short = replace(_intent(), side=OrderSide.SELL, logical_risk=StrategyRisk.INCREASE)

    with pytest.raises(ShortSellingUnsupported, match="opens one by selling"):
        await coordinator.submit(opens_a_short)

    # 거래소를 부르지 않았고, 보내지 않은 주문을 장부에 남기지도 않았다.
    assert coordinator._exchange.received == []
    assert coordinator.get_order(opens_a_short.client_order_id) is None


async def test_selling_what_the_account_holds_is_not_a_short() -> None:
    """이 가드가 막으면 안 되는 쪽. 현금 계좌가 하는 일의 절반이 매도다.

    `side is SELL` 만 보면 롱 포지션의 모든 청산이 막힌다. 무엇이 숏인지는
    **노출을 여는가**이고, driver 가 진입에 `INCREASE`·청산에 `DECREASE` 를
    직접 단다.
    """

    from ohlryn.live.execution import StrategyRisk

    coordinator = _coordinator(_NoLabelVenue())
    closes_a_long = replace(
        _intent(),
        side=OrderSide.SELL,
        reduce_only=True,
        logical_risk=StrategyRisk.DECREASE,
    )

    snapshot = await coordinator.submit(closes_a_long)

    assert snapshot.order_id == ACCEPTED_ORDER_ID


async def test_a_venue_that_can_short_is_unaffected() -> None:
    """크립토 venue 의 판정을 바꾸지 않는다 -- 이 항목은 더하기만 한다."""

    from ohlryn.live.execution import StrategyRisk

    class Shortable(_NoLabelVenue):
        SHORT_SELLING_SUPPORTED = True

    coordinator = _coordinator(Shortable())
    opens_a_short = replace(_intent(), side=OrderSide.SELL, logical_risk=StrategyRisk.INCREASE)

    assert (await coordinator.submit(opens_a_short)).order_id == ACCEPTED_ORDER_ID


def test_the_kis_connector_is_the_one_that_declares_it() -> None:
    """장난감이 아니라 실제 커넥터가 그 선언을 들고 있는지."""

    from ohlryn.live.execution import LiveExecutionCoordinator

    connector = client()[0]
    coordinator = LiveExecutionCoordinator(connector, object(), object())  # type: ignore[arg-type]

    assert KisUsStockClient.SHORT_SELLING_SUPPORTED is False
    assert coordinator._venue_can_short is False
