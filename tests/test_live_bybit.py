"""Bybit V5 behavior pinned to deterministic public-schema fixtures."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import itertools
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from _bybit_fixtures import (
    FakeResponse,
    FakeSession,
    FakeSyncResponse,
    FakeSyncSession,
    client_with,
    ok,
    secret_pair,
)
from aiohttp import ClientConnectionError, ClientRequest, web
from yarl import URL

from ohlryn.live import (
    AmbiguousOrderSubmission,
    BybitAPIError,
    BybitFuturesClient,
    DefinitiveOrderRejection,
    ExchangePositionDirection,
    ExchangePositionSide,
    ExchangeRateLimited,
    InvalidClientOrderIdentity,
    LiveError,
    MarginMode,
    OrderNotSent,
    OrderStatus,
    TimeInForce,
    UnsupportedOperation,
)
from ohlryn.models.trade import OrderType

_SUBMISSION_FIXTURES = json.loads(
    (Path(__file__).parent / "fixtures" / "live_order_submission_outcomes.json").read_text()
)


async def test_binance_observation_tif_does_not_become_a_bybit_submission_option() -> None:
    client, session = order_client_with()

    with pytest.raises(OrderNotSent, match="GTE_GTC"):
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            1.0,
            price=20000,
            params={"timeInForce": "GTE_GTC"},
        )

    assert session.requests == []
    assert TimeInForce.GTE_GTC not in client.supported_time_in_force(OrderType.LIMIT)


def timestamp_error() -> FakeResponse:
    return FakeResponse(
        {
            "retCode": 10002,
            "retMsg": "The request time exceeds the time window range.",
        }
    )


async def test_margin_assurance_reads_account_once_for_all_symbols() -> None:
    client, session = client_with(ok({"unifiedMarginStatus": 5, "marginMode": "REGULAR_MARGIN"}))

    await client.ensure_margin_mode(("BTC/USDT:USDT", "ETH/USDT:USDT"), MarginMode.CROSS)

    assert len(session.requests) == 1
    request = session.requests[0]
    assert request["method"] == "GET"
    assert request["url"].endswith("/v5/account/info")
    assert request["params"] == {}
    assert "X-BAPI-SIGN" in request["headers"]


@pytest.mark.parametrize("mode", ["ISOLATED_MARGIN", "PORTFOLIO_MARGIN"])
async def test_margin_assurance_refuses_mismatched_account_without_write(mode: str) -> None:
    client, session = client_with(ok({"unifiedMarginStatus": 5, "marginMode": mode}))

    with pytest.raises(LiveError, match="margin mode mismatch.*cross"):
        await client.ensure_margin_mode(("BTC/USDT:USDT",), MarginMode.CROSS)

    assert [request["method"] for request in session.requests] == ["GET"]


@pytest.mark.parametrize("status", [1, 2, 7, None, "5", True, 5.0, [], {}])
async def test_margin_assurance_requires_known_uta_account(status: object) -> None:
    client, session = client_with(
        ok({"unifiedMarginStatus": status, "marginMode": "REGULAR_MARGIN"})
    )

    with pytest.raises(UnsupportedOperation, match="UTA"):
        await client.ensure_margin_mode(("BTC/USDT:USDT",), MarginMode.CROSS)

    assert len(session.requests) == 1


@pytest.mark.parametrize(
    "result",
    [
        None,
        [],
        {},
        {"unifiedMarginStatus": 5},
        {"unifiedMarginStatus": 5, "marginMode": None},
        {"unifiedMarginStatus": 5, "marginMode": []},
        {"unifiedMarginStatus": 5, "marginMode": "FUTURE_MODE"},
    ],
)
async def test_margin_assurance_refuses_unavailable_account_mode(result: object) -> None:
    client, session = client_with(FakeResponse({"retCode": 0, "result": result}))

    with pytest.raises(LiveError, match="account|UTA"):
        await client.ensure_margin_mode(("BTC/USDT:USDT",), MarginMode.CROSS)

    assert len(session.requests) == 1


async def test_margin_assurance_requires_explicit_success() -> None:
    client, _ = client_with(
        FakeResponse({"result": {"unifiedMarginStatus": 5, "marginMode": "REGULAR_MARGIN"}})
    )
    with pytest.raises(LiveError, match="account"):
        await client.ensure_margin_mode(("BTC/USDT:USDT",), MarginMode.CROSS)


@pytest.mark.parametrize("status", [3, 4, 5, 6])
@pytest.mark.parametrize(
    "mode, observed",
    [(MarginMode.CROSS, "REGULAR_MARGIN"), (MarginMode.ISOLATED, "ISOLATED_MARGIN")],
)
async def test_margin_assurance_accepts_matching_uta_modes(status, mode, observed) -> None:
    client, session = client_with(
        ok(
            {
                "unifiedMarginStatus": status,
                "marginMode": observed,
                "futureField": None,
                "dcpStatus": None,
            }
        )
    )
    await client.ensure_margin_mode(("BTC/USDT:USDT",), mode)
    assert [r["method"] for r in session.requests] == ["GET"]


async def test_margin_assurance_does_not_cache_across_binding_batches() -> None:
    client, session = client_with(
        ok({"unifiedMarginStatus": 5, "marginMode": "REGULAR_MARGIN"}),
        ok({"unifiedMarginStatus": 5, "marginMode": "ISOLATED_MARGIN"}),
    )
    await client.ensure_margin_mode(("BTC/USDT:USDT",), MarginMode.CROSS)
    with pytest.raises(LiveError, match="mismatch"):
        await client.ensure_margin_mode(("BTC/USDT:USDT", "ETH/USDT:USDT"), MarginMode.CROSS)
    assert len(session.requests) == 2


async def test_margin_assurance_empty_batch_needs_no_account_request() -> None:
    client, session = client_with()
    await client.ensure_margin_mode((), MarginMode.CROSS)
    assert session.requests == []


async def test_ohlcv_since_bounds_the_requested_page_forward() -> None:
    """History pagination gets the page after its cursor, not the latest page."""

    row = ["1700000000000", "100", "101", "99", "100", "1", "100"]
    client, session = client_with(ok({"list": [row]}))
    since = datetime(2026, 1, 1, tzinfo=UTC)

    frame = await client.fetch_ohlcv("BTC/USDT:USDT", "15m", limit=1000, since=since)

    params = session.requests[0]["params"]
    assert params["start"] == int(since.timestamp() * 1000)
    assert params["end"] == int((since + timedelta(minutes=15) * 999).timestamp() * 1000)
    assert str(frame["date"].dt.tz) == "UTC"


def server_time() -> FakeResponse:
    return FakeResponse(
        {
            "retCode": 0,
            "retMsg": "OK",
            "result": {"timeSecond": "1006", "timeNano": "1006200000000"},
            "time": 1_006_200,
        }
    )


def order_client_with(*responses: FakeResponse) -> tuple[BybitFuturesClient, FakeSession]:
    client, session = client_with(*responses)
    client.price_filters["BTCUSDT"] = {"tickSize": "0.10"}
    client.lot_size_filters["BTCUSDT"] = {
        "qtyStep": "0.001",
        "minOrderQty": "0.001",
        "minNotionalValue": "5",
    }
    return client, session


def order_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "orderId": "order-1",
        "orderLinkId": "client-1",
        "symbol": "BTCUSDT",
        "orderStatus": "New",
        "orderType": "Limit",
        "side": "Buy",
        "positionIdx": 1,
        "price": "100",
        "avgPrice": "",
        "qty": "2",
        "cumExecQty": "0",
        "cumExecValue": "0",
        "cumFeeDetail": {},
        "timeInForce": "PostOnly",
        "updatedTime": "1700000000000",
    }
    row.update(overrides)
    return row


def execution_row(exec_id: str = "fill-1", fee: str = "0.03") -> dict[str, object]:
    return {
        "symbol": "BTCUSDT",
        "orderId": "order-1",
        "execId": exec_id,
        "execPrice": "100",
        "execQty": "1",
        "execValue": "100",
        "execFee": fee,
        "feeCurrency": "USDT",
        "side": "Buy",
        "isMaker": False,
    }


async def test_get_signs_the_sorted_query_string(monkeypatch: pytest.MonkeyPatch) -> None:
    client, session = client_with(FakeResponse({"retCode": 0, "result": {}}))
    monkeypatch.setattr("ohlryn.live.exchange.bybit._rest.time.time", lambda: 1_700_000_000.0)

    await client._request_async(
        "GET",
        "/v5/order/realtime",
        params={
            "symbol": "BTCUSDT",
            "cursor": "opaque/page+1 value",
            "category": "linear",
        },
        signed=True,
    )

    request = session.requests[0]
    prepared = ClientRequest("GET", URL(request["url"]), params=request["params"])
    query = prepared.url.raw_query_string
    assert query == "category=linear&cursor=opaque/page%2B1+value&symbol=BTCUSDT"
    origin = f"1700000000000test-key5000{query}"
    expected = hmac.new(b"test-secret", origin.encode(), hashlib.sha256).hexdigest()
    assert request["headers"]["X-BAPI-SIGN"] == expected


async def test_http_200_error_envelope_is_a_bybit_refusal() -> None:
    client, _ = client_with(FakeResponse({"retCode": 110001, "retMsg": "Order not found"}))

    with pytest.raises(BybitAPIError) as caught:
        await client._request_async("GET", "/v5/order/history", signed=True)

    assert caught.value.code == 110001
    assert caught.value.status == 200
    assert caught.value.endpoint == "/v5/order/history"


async def test_post_signs_the_exact_json_body(monkeypatch: pytest.MonkeyPatch) -> None:
    client, session = client_with(ok({}))
    monkeypatch.setattr("ohlryn.live.exchange.bybit._rest.time.time", lambda: 1_700_000_000.0)

    await client._request_async(
        "POST", "/v5/order/create", params={"category": "linear", "qty": "1"}, signed=True
    )

    request = session.requests[0]
    body = '{"category":"linear","qty":"1"}'
    origin = f"1700000000000test-key5000{body}"
    expected = hmac.new(b"test-secret", origin.encode(), hashlib.sha256).hexdigest()
    assert request["data"] == body
    assert request["params"] is None
    assert request["headers"]["X-BAPI-SIGN"] == expected


async def test_post_signature_matches_the_json_body_received_by_aiohttp() -> None:
    async def verify(request: web.Request) -> web.Response:
        body = await request.read()
        origin = (
            request.headers["X-BAPI-TIMESTAMP"]
            + request.headers["X-BAPI-API-KEY"]
            + request.headers["X-BAPI-RECV-WINDOW"]
        ).encode() + body
        expected = hmac.new(b"test-secret", origin, hashlib.sha256).hexdigest()
        return web.json_response(
            {
                "retCode": 0,
                "retMsg": "OK",
                "result": {
                    "signatureMatches": hmac.compare_digest(
                        request.headers["X-BAPI-SIGN"], expected
                    ),
                    "body": body.decode(),
                },
            }
        )

    app = web.Application()
    app.router.add_post("/v5/order/create", verify)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    assert site._server is not None
    port = site._server.sockets[0].getsockname()[1]

    client, _ = client_with()
    client.BASE_URL = f"http://127.0.0.1:{port}"
    client.async_session = None
    try:
        response = await client._request_async(
            "POST",
            "/v5/order/create",
            params={"category": "linear", "orderLinkId": "client_1-with-dash"},
            signed=True,
        )
    finally:
        await client.close()
        await runner.cleanup()

    assert response["result"] == {
        "signatureMatches": True,
        "body": '{"category":"linear","orderLinkId":"client_1-with-dash"}',
    }


async def test_rate_limit_error_retries_with_fresh_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = client_with(
        FakeResponse({"retCode": 10006, "retMsg": "Too many visits"}), ok({"done": True})
    )
    waits: list[float] = []

    async def record_wait(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr("ohlryn.live.exchange.bybit._rest.asyncio.sleep", record_wait)

    result = await client._request_async("GET", "/v5/position/list", signed=True)

    assert result["result"] == {"done": True}
    assert len(session.requests) == 2
    assert waits == [1.0]


class _CandlePacing:
    """A pacing clock that yields while it waits, so another read can arrive meanwhile."""

    def __init__(self) -> None:
        self.now = 1_000.0
        self.slept: list[float] = []

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        until = self.now + seconds
        await asyncio.sleep(0)
        self.now = max(self.now, until)


def _candles_refused() -> FakeResponse:
    return FakeResponse({"retCode": 10006, "retMsg": "Too many visits"})


def _candles() -> FakeResponse:
    return ok({"list": []})


def _stamp_requests(session: FakeSession, pacing: _CandlePacing) -> list[tuple[str, float]]:
    sent: list[tuple[str, float]] = []
    request = session.request

    def stamped(method, url, *args, **kwargs):
        sent.append((str(url).rsplit("/v5/", 1)[-1], pacing.now))
        return request(method, url, *args, **kwargs)

    session.request = stamped  # type: ignore[method-assign]
    return sent


async def test_a_refused_candle_read_holds_every_candle_read_until_it_eases() -> None:
    """Bybit refuses candle reads at a close, and only by refusing them.

    Its public candle endpoint carries no usage header, so there is nothing to
    pace by beforehand. What there is, is the refusal: on 2026-09-20..10-06 every
    10006 a Bybit bot logged was on `/v5/market/kline`, 5-13s after a 15m close.
    Each refused read used to back off alone while the next one went straight
    into the same refusal; side by side reads would make that a herd.
    """

    client, session = client_with(_candles_refused(), _candles(), _candles())
    pacing = _CandlePacing()
    client._candle_pacing = pacing
    sent = _stamp_requests(session, pacing)

    async def first() -> None:
        await client.fetch_ohlcv("BTC/USDT:USDT", "15m", limit=3)

    async def meanwhile() -> None:
        while not sent:
            await asyncio.sleep(0)
        await client.fetch_ohlcv("ETH/USDT:USDT", "15m", limit=3)

    await asyncio.gather(first(), meanwhile())

    assert sent[0] == ("market/kline", 1_000.0)
    assert [at for _, at in sent[1:]] == [1_001.0, 1_001.0]


async def test_candle_reads_are_not_paced_once_the_refusal_has_eased() -> None:
    client, session = client_with(_candles_refused(), _candles(), _candles(), _candles())
    pacing = _CandlePacing()
    client._candle_pacing = pacing
    sent = _stamp_requests(session, pacing)

    await client.fetch_ohlcv("BTC/USDT:USDT", "15m", limit=3)
    slept = list(pacing.slept)
    for _ in range(2):
        await client.fetch_ohlcv("BTC/USDT:USDT", "15m", limit=3)

    assert slept == [1.0]
    assert pacing.slept == slept
    assert len(sent) == 4


async def test_a_candle_read_that_gives_up_still_holds_the_next_one() -> None:
    """The last refusal is as much news about the next second as the first was."""

    from ohlryn.live.exchange.bybit._rest import _MAX_RETRIES
    from ohlryn.live.trace import TraceStage, trace_run

    refusals = [_candles_refused() for _ in range(_MAX_RETRIES + 1)]
    client, session = client_with(*refusals, _candles())
    pacing = _CandlePacing()
    client._candle_pacing = pacing
    sent = _stamp_requests(session, pacing)

    records = []
    with trace_run(records.append), pytest.raises(ExchangeRateLimited):
        await client.fetch_ohlcv("BTC/USDT:USDT", "15m", limit=3)
    gave_up_at = pacing.now
    await client.fetch_ohlcv("ETH/USDT:USDT", "15m", limit=3)

    assert sent[-1][1] > gave_up_at

    wire = [row for row in records if row["stage"] == TraceStage.EXCHANGE_WIRE]
    assert [row["attributes"]["http.request.resend_count"] for row in wire] == list(
        range(_MAX_RETRIES + 1)
    )
    retries = [row for row in records if row["stage"] == TraceStage.EXCHANGE_RETRY]
    assert [row["attributes"]["http.request.resend_count"] for row in retries] == list(
        range(_MAX_RETRIES)
    )
    assert all(row["attributes"]["ohlryn.exchange.retry_reason"] == "rate_limit" for row in retries)
    assert all(row["trace_id"] == wire[0]["trace_id"] for row in records)
    assert sum(row["stage"] == TraceStage.EXCHANGE_WAIT for row in records) > len(wire)


async def test_an_account_read_is_not_held_by_a_candle_refusal() -> None:
    client, session = client_with(_candles_refused(), ok({"list": []}), _candles())
    pacing = _CandlePacing()
    client._candle_pacing = pacing
    sent = _stamp_requests(session, pacing)

    async def candles() -> None:
        await client.fetch_ohlcv("BTC/USDT:USDT", "15m", limit=3)

    async def positions() -> None:
        while not sent:
            await asyncio.sleep(0)
        await client.get_positions()

    await asyncio.gather(candles(), positions())

    assert ("position/list", 1_000.0) in sent


async def test_low_priority_rate_limit_refusal_does_not_retry() -> None:
    client, session = client_with(FakeResponse({"retCode": 10006, "retMsg": "Too many visits"}))

    with pytest.raises(BybitAPIError):
        await client._request_async(
            "GET", "/v5/account/transaction-log", signed=True, retry_rate_limit=False
        )

    assert len(session.requests) == 1


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse({"retCode": 10006, "retMsg": "Too many visits"}),
        # Bybit also refuses before the body, and 403 alone does not say why.
        FakeResponse({"retMsg": "access too frequent"}, status=403),
    ],
)
async def test_a_refusal_about_request_rate_names_itself_as_one(
    response: FakeResponse,
) -> None:
    """The venue knows which of its numbers means "too often"; a caller does not."""

    client, session = client_with(response)

    with pytest.raises(ExchangeRateLimited):
        await client.get_positions(retry_rate_limit=False)

    assert len(session.requests) == 1


async def test_a_gateway_429_is_congestion_even_without_the_error_envelope() -> None:
    """A gateway refuses before Bybit does, so it writes prose and no `retCode`.

    This is the shape the connector's own fallback builds from an unparseable
    body. Requiring the venue's wording here would leave the commonest
    HTTP-level throttle counting as an account this run cannot see.
    """

    client, _ = client_with(
        FakeResponse({"retCode": 429, "retMsg": "Too Many Requests"}, status=429)
    )

    with pytest.raises(ExchangeRateLimited):
        await client.get_positions(retry_rate_limit=False)


async def test_a_forbidden_request_is_not_mistaken_for_congestion() -> None:
    """403 is also what a key without the permission gets, and that never eases."""

    client, _ = client_with(
        FakeResponse({"retCode": 10005, "retMsg": "Permission denied"}, status=403)
    )

    with pytest.raises(BybitAPIError) as caught:
        await client.get_positions(retry_rate_limit=False)

    assert not isinstance(caught.value, ExchangeRateLimited)


async def test_commission_ledger_rate_limit_refuses_once_for_low_priority_defer() -> None:
    client, session = client_with(
        FakeResponse({"retCode": 10006, "retMsg": "Too many visits"}),
        ok({"list": [], "nextPageCursor": ""}),
    )

    with pytest.raises(BybitAPIError) as caught:
        await client.get_executions("BTC/USDT", "order-1")

    assert caught.value.code == 10006
    assert len(session.requests) == 1


async def test_rate_limit_headers_are_recorded() -> None:
    client, _ = client_with(
        FakeResponse(
            {"retCode": 0, "result": {}},
            headers={"X-Bapi-Limit": "25", "X-Bapi-Limit-Status": "24"},
        )
    )

    await client._request_async("GET", "/v5/position/list")

    assert client.last_rate_limit_headers == {
        "X-Bapi-Limit": "25",
        "X-Bapi-Limit-Status": "24",
    }


async def test_initialize_synchronizes_time_before_instrument_bootstrap() -> None:
    client, session = client_with(server_time())
    client._session = FakeSyncSession(
        [
            FakeSyncResponse(
                {
                    "retCode": 0,
                    "retMsg": "OK",
                    "result": {
                        "list": [],
                        "nextPageCursor": "",
                    },
                }
            )
        ]
    )

    await client.initialize()

    assert len(session.requests) == 1
    assert session.requests[0]["url"].endswith("/v5/market/time")
    assert client._session.requests[0]["url"].endswith("/v5/market/instruments-info")


async def test_initialize_continues_when_server_time_is_unavailable() -> None:
    client, session = client_with(
        FakeResponse(
            {"retCode": 10000, "retMsg": "Server timeout"},
            status=500,
        )
    )
    client._session = FakeSyncSession(
        [
            FakeSyncResponse(
                {
                    "retCode": 0,
                    "retMsg": "OK",
                    "result": {"list": [], "nextPageCursor": ""},
                }
            )
        ]
    )

    await client.initialize()

    assert len(session.requests) == 1
    assert session.requests[0]["url"].endswith("/v5/market/time")
    assert client._session.requests[0]["url"].endswith("/v5/market/instruments-info")


def test_bybit_declares_its_secret_constructor_contract() -> None:
    assert BybitFuturesClient.REQUIRED_CREDENTIALS == ("api_key", "secret_key")


def test_instrument_info_pages_by_opaque_cursor_and_preserves_rounding() -> None:
    api_key, secret_key = secret_pair()
    client = BybitFuturesClient(api_key=api_key, secret_key=secret_key)
    client._session = FakeSyncSession(
        [
            FakeSyncResponse(
                {
                    "retCode": 0,
                    "result": {
                        "list": [
                            {
                                "symbol": "BTCUSDT",
                                "baseCoin": "BTC",
                                "quoteCoin": "USDT",
                                "contractType": "LinearPerpetual",
                                "status": "Trading",
                                "priceFilter": {"tickSize": "0.10"},
                                "lotSizeFilter": {
                                    "qtyStep": "0.001",
                                    "minOrderQty": "0.001",
                                    "minNotionalValue": "5",
                                },
                            }
                        ],
                        "nextPageCursor": "opaque/page+1",
                    },
                }
            ),
            FakeSyncResponse(
                {
                    "retCode": 0,
                    "result": {
                        "list": [
                            {
                                "symbol": "ETHUSDT",
                                "baseCoin": "ETH",
                                "quoteCoin": "USDT",
                                "contractType": "LinearPerpetual",
                                "status": "Trading",
                                "priceFilter": {"tickSize": "0.01"},
                                "lotSizeFilter": {
                                    "qtyStep": "0.01",
                                    "minOrderQty": "0.01",
                                    "minNotionalValue": "5",
                                },
                            }
                        ],
                        "nextPageCursor": "",
                    },
                }
            ),
        ]
    )

    client._load_exchange_info()

    assert client._session.requests[1]["params"]["cursor"] == "opaque/page+1"
    assert client.round_price("BTC/USDT:USDT", 100.06) == "100.10"
    assert client.round_amount("BTC/USDT:USDT", 0.0014) == "0.001"
    assert client.round_amount("BTC/USDT:USDT", 0.0016) == "0.001"
    assert client.round_amount_down("BTC/USDT:USDT", 0.0016) == "0.001"
    # Float residue a hair below a whole step is that step when an order is
    # placed, and still one fewer when a budget is sized.
    assert client.round_amount("BTC/USDT:USDT", 0.013 - 0.006) == "0.007"
    assert client.round_amount("BTC/USDT:USDT", 0.013 - 0.006 - 0.006) == "0.001"
    assert client.round_amount("BTC/USDT:USDT", 0.0069) == "0.006"
    assert client.round_amount_down("BTC/USDT:USDT", 0.013 - 0.006) == "0.006"
    with pytest.raises(UnsupportedOperation, match="quantity step"):
        client.round_amount_down("UNKNOWN", 0.0016)
    assert client.get_price_precision("UNKNOWN") is None
    snapshot = client.get_instrument_catalog()
    assert [entry.instrument_id for entry in snapshot.entries] == [
        "BTC/USDT:USDT",
        "ETH/USDT:USDT",
    ]
    assert [entry.instrument_spec().currency for entry in snapshot.entries] == ["BTC", "ETH"]
    assert all(entry.instrument_spec().settlement_currency == "USDT" for entry in snapshot.entries)


def test_a_dated_contract_does_not_claim_the_perpetual_identity() -> None:
    """Bybit lists dated futures beside the perpetual on the same pair.

    ``BTCUSDT`` and ``BTCUSDT-25SEP26`` report the same base and quote, so an
    identity spelled from those alone puts two instruments under
    ``BTC/USDT:USDT`` and the snapshot refuses the whole catalog.
    """

    api_key, secret_key = secret_pair()
    client = BybitFuturesClient(api_key=api_key, secret_key=secret_key)
    client.instrument_info = {
        "BTCUSDT": {
            "symbol": "BTCUSDT",
            "baseCoin": "BTC",
            "quoteCoin": "USDT",
            "contractType": "LinearPerpetual",
            "status": "Trading",
        },
        "BTCUSDT-25SEP26": {
            "symbol": "BTCUSDT-25SEP26",
            "baseCoin": "BTC",
            "quoteCoin": "USDT",
            "contractType": "LinearFutures",
            "status": "Trading",
        },
    }

    snapshot = client.get_instrument_catalog()

    assert [entry.instrument_id for entry in snapshot.entries] == [
        "BTC/USDT:USDT",
        "BTC/USDT:USDT-25SEP26",
    ]
    assert [entry.contract for entry in snapshot.entries] == ["perpetual", "linearfutures"]


async def test_symbol_scoped_margin_mode_is_loudly_unsupported() -> None:
    api_key, secret_key = secret_pair()
    client = BybitFuturesClient(api_key=api_key, secret_key=secret_key)

    with pytest.raises(UnsupportedOperation, match="account-wide"):
        await client.set_margin_mode("BTC/USDT:USDT", MarginMode.ISOLATED)


async def test_positions_keep_direction_slot_and_fractional_leverage() -> None:
    client, _ = client_with(
        ok(
            {
                "list": [
                    {
                        "symbol": "BTCUSDT",
                        "side": "Sell",
                        "positionIdx": 1,
                        "leverage": "3.5",
                        "markPrice": "150",
                        "avgPrice": "100",
                        "size": "2",
                        "positionIM": "60",
                        "positionMM": "1.5",
                        "unrealisedPnl": "-100",
                    }
                ]
            }
        )
    )

    (position,) = await client.get_positions()

    assert position.position_side is ExchangePositionSide.LONG
    assert position.direction is ExchangePositionDirection.SHORT
    assert position.leverage == pytest.approx(3.5)
    assert position.initial_margin == pytest.approx(200 / 3.5)
    assert position.position_amount == pytest.approx(2.0)


async def test_usdc_uses_the_settlement_coin_for_account_reads_and_perp_for_symbols():
    from ohlryn.acquisition.bybit import symbol_for_pair

    pair = "BTC/USDC:USDC"
    client = BybitFuturesClient(*secret_pair(), balance_currency="USDC")
    session = FakeSession([ok({"list": [], "nextPageCursor": ""}) for _ in range(3)])
    client.async_session = session
    assert symbol_for_pair(pair) == "BTCPERP"
    assert symbol_for_pair("BTC/USDC") == "BTCUSDC"
    assert await client.get_positions() == []
    assert await client.get_open_orders_strict() == []
    assert await client.get_open_orders_strict(pair) == []
    positions, all_orders, selected = [request["params"] for request in session.requests]
    assert positions["settleCoin"] == all_orders["settleCoin"] == "USDC"
    assert selected["symbol"] == "BTCPERP"
    assert "settleCoin" not in selected


async def test_positions_page_by_opaque_cursor() -> None:
    base = {
        "symbol": "BTCUSDT",
        "side": "Buy",
        "positionIdx": 0,
        "leverage": "5",
        "markPrice": "100",
        "avgPrice": "100",
        "size": "1",
        "positionMM": "1",
        "unrealisedPnl": "0",
    }
    client, session = client_with(
        ok({"list": [base], "nextPageCursor": "position/page-2"}),
        ok({"list": [{**base, "symbol": "ETHUSDT"}], "nextPageCursor": ""}),
    )

    positions = await client.get_positions()

    assert [position.symbol for position in positions] == ["BTCUSDT", "ETHUSDT"]
    assert session.requests[1]["params"]["cursor"] == "position/page-2"


async def test_wallet_balance_returns_every_coin() -> None:
    client, _ = client_with(
        ok(
            {
                "list": [
                    {
                        "coin": [
                            {
                                "coin": "USDT",
                                "walletBalance": "100",
                                "equity": "102",
                                "totalPositionIM": "10",
                                "totalOrderIM": "2",
                                "unrealisedPnl": "2",
                            },
                            {
                                "coin": "BTC",
                                "walletBalance": "1",
                                "equity": "1",
                                "totalPositionIM": "0",
                                "totalOrderIM": "0",
                                "unrealisedPnl": "0",
                            },
                        ]
                    }
                ]
            }
        )
    )

    balances = await client.get_balance()

    assert set(balances) == {"USDT", "BTC"}
    assert balances["USDT"].free == pytest.approx(90.0)
    assert balances["USDT"].used == pytest.approx(12.0)


async def test_open_orders_page_and_normalize_post_only_and_position_slot() -> None:
    client, session = client_with(
        ok({"list": [order_row()], "nextPageCursor": "cursor-2"}),
        ok({"list": [order_row(orderId="order-2", positionIdx=2)], "nextPageCursor": ""}),
    )
    client._session = FakeSyncSession([])

    first, second = await client.get_open_orders()

    assert first.time_in_force is TimeInForce.POST_ONLY
    assert first.position_side is ExchangePositionSide.LONG
    assert second.position_side is ExchangePositionSide.SHORT
    assert session.requests[1]["params"]["cursor"] == "cursor-2"
    assert client._session.requests == []


async def test_order_lookup_keeps_the_newer_realtime_fill_when_history_lags() -> None:
    client, session = client_with(
        ok({"list": [order_row(orderStatus="New", updatedTime="1700000000000")]}),
        ok(
            {
                "list": [
                    order_row(
                        orderStatus="PartiallyFilled",
                        avgPrice="100",
                        cumExecQty="1",
                        cumExecValue="100",
                        updatedTime="1700000001000",
                    )
                ]
            }
        ),
    )

    order = await client.get_order("BTC/USDT:USDT", order_id="order-1")

    assert order is not None
    assert order.exec_qty == 1.0
    assert session.requests[0]["url"].endswith("/v5/order/history")
    assert session.requests[1]["url"].endswith("/v5/order/realtime")


async def test_order_lookup_checks_realtime_when_history_has_no_order() -> None:
    client, _ = client_with(
        FakeResponse({"retCode": 110001, "retMsg": "order not exists", "result": {}}),
        ok({"list": [order_row()]}),
    )

    order = await client.get_order("BTC/USDT:USDT", order_id="order-1")

    assert order is not None
    assert order.order_id == "order-1"


async def test_order_lookup_reports_no_evidence_when_both_retained_views_expire() -> None:
    missing = FakeResponse({"retCode": 110001, "retMsg": "order not exists", "result": {}})
    client, session = client_with(missing, missing)

    assert await client.get_order("BTC/USDT:USDT", order_id="order-1") is None
    assert len(session.requests) == 2


async def test_order_lookup_refuses_a_partial_history_response() -> None:
    client, _ = client_with(
        ok({}),
        ok({"list": [order_row(orderId="order-1")], "nextPageCursor": ""}),
    )

    with pytest.raises(ValueError, match="incomplete Bybit order lookup response"):
        await client.get_order("BTC/USDT:USDT", order_id="order-1")


async def test_order_lookup_accepts_the_cursor_bybit_sends_with_a_single_order() -> None:
    """Captured from the venue: ``/v5/order/realtime`` asked for one
    ``orderLinkId`` returns that one order *and* a non-empty ``nextPageCursor``.
    Reading the cursor as a missing page refused every startup that looked an
    order up, and the bot never started."""

    client, _ = client_with(
        ok({"list": [], "nextPageCursor": ""}),
        ok(
            {
                "list": [order_row(orderId="order-1")],
                "nextPageCursor": "7148e834%3A1790553635515%2C7148e834%3A1790553635515",
            }
        ),
    )

    order = await client.get_order("BTC/USDT:USDT", order_id="order-1")

    assert order is not None


async def test_order_lookup_still_refuses_a_cursor_with_more_than_one_row() -> None:
    client, _ = client_with(
        ok({"list": [], "nextPageCursor": ""}),
        ok(
            {
                "list": [order_row(orderId="order-1"), order_row(orderId="order-1")],
                "nextPageCursor": "page-2",
            }
        ),
    )

    with pytest.raises(ValueError, match="incomplete Bybit order lookup response"):
        await client.get_order("BTC/USDT:USDT", order_id="order-1")


async def test_order_lookup_refuses_a_row_for_another_order() -> None:
    client, _ = client_with(ok({"list": [order_row(orderId="another-order")]}))

    with pytest.raises(ValueError, match="identity disagrees"):
        await client.get_order("BTC/USDT:USDT", order_id="order-1")


@pytest.mark.parametrize("status", ["Filled", "Cancelled"])
async def test_order_lookup_recovers_missing_fill_price_from_executions(status: str) -> None:
    client, session = client_with(
        ok({"list": [order_row(orderStatus=status, cumExecQty="1", cumExecValue="0")]}),
        ok({"list": []}),
        ok({"list": [execution_row()], "nextPageCursor": ""}),
    )

    order = await client.get_order("BTC/USDT:USDT", order_id="order-1")

    assert order is not None
    assert order.exec_qty == 1.0
    assert order.exec_quote == 100.0
    assert order.avg_price == 100.0
    assert session.requests[2]["url"].endswith("/v5/execution/list")


async def test_order_lookup_refuses_incomplete_execution_fallback() -> None:
    client, _ = client_with(
        ok({"list": [order_row(orderStatus="Filled", cumExecQty="2", cumExecValue="0")]}),
        ok({"list": []}),
        ok({"list": [execution_row()], "nextPageCursor": ""}),
    )

    with pytest.raises(ValueError, match="incomplete Bybit fills"):
        await client.get_order("BTC/USDT:USDT", order_id="order-1")


def test_triggered_conditional_order_is_not_reported_as_filled() -> None:
    order = BybitFuturesClient._parse_order(
        order_row(
            orderStatus="Triggered",
            orderType="Market",
            side="Sell",
            triggerDirection=2,
            triggerPrice="90",
            price="0",
        )
    )

    assert order.status.value == "NEW"
    assert order.conditional_triggered


@pytest.mark.parametrize(
    ("venue_status", "filled", "expected_status", "triggered"),
    [
        ("PartiallyFilled", "0.4", OrderStatus.PARTIALLY_FILLED, True),
        ("Cancelled", "0.4", OrderStatus.CANCELED, True),
        ("Cancelled", "0", OrderStatus.CANCELED, False),
        ("Deactivated", "0", OrderStatus.CANCELED, False),
        ("Rejected", "0", OrderStatus.REJECTED, False),
    ],
)
def test_conditional_stop_distinguishes_fills_from_pretrigger_failures(
    venue_status, filled, expected_status, triggered
):
    order = BybitFuturesClient._parse_order(
        order_row(
            orderStatus=venue_status,
            orderType="Market",
            stopOrderType="Stop",
            side="Sell",
            triggerDirection=2,
            triggerPrice="90",
            price="0",
            cumExecQty=filled,
        )
    )

    assert order.type is OrderType.STOP_MARKET
    assert order.status is expected_status
    assert order.exec_qty == pytest.approx(float(filled))
    assert order.conditional_triggered is triggered


@pytest.mark.parametrize(
    "side,direction,expected",
    [
        ("Sell", 2, OrderType.STOP_MARKET),
        ("Buy", 1, OrderType.STOP_MARKET),
        ("Sell", 1, OrderType.TAKE_PROFIT_MARKET),
        ("Buy", 2, OrderType.TAKE_PROFIT_MARKET),
    ],
)
def test_conditional_market_order_restores_trigger_type_and_level(side, direction, expected):
    order = BybitFuturesClient._parse_order(
        order_row(
            orderStatus="Untriggered",
            orderType="Market",
            stopOrderType="Stop",
            side=side,
            triggerDirection=direction,
            triggerPrice="90.5",
            price="0",
        )
    )

    assert order.type is expected
    assert order.price == 90.5


def test_conditional_market_order_with_unknown_direction_fails_closed() -> None:
    with pytest.raises(LiveError, match="known trigger direction"):
        BybitFuturesClient._parse_order(
            order_row(
                orderStatus="Untriggered",
                orderType="Market",
                stopOrderType="Stop",
                side="Sell",
                triggerDirection=0,
                triggerPrice="90.5",
                price="0",
            )
        )


async def test_order_history_pages_at_venue_limit_and_honors_requested_total() -> None:
    client, session = client_with(
        ok({"list": [order_row(orderId="order-1")], "nextPageCursor": "next"}),
        ok({"list": [order_row(orderId="order-2")], "nextPageCursor": "unused"}),
    )

    orders = await client.get_orders("BTC/USDT", limit=2)

    assert [order.order_id for order in orders] == ["order-1", "order-2"]
    assert session.requests[0]["params"]["limit"] == 2
    assert session.requests[1]["params"]["cursor"] == "next"
    assert session.requests[1]["params"]["limit"] == 1


async def test_order_history_refuses_an_incomplete_page_or_repeated_cursor() -> None:
    incomplete, _ = client_with(ok({"nextPageCursor": ""}))
    with pytest.raises(ValueError, match="incomplete Bybit order history response"):
        await incomplete.get_orders("BTC/USDT", limit=2)

    repeated, _ = client_with(
        ok({"list": [order_row(orderId="order-1")], "nextPageCursor": "same"}),
        ok({"list": [], "nextPageCursor": "same"}),
    )
    with pytest.raises(ValueError, match="repeated Bybit order history cursor"):
        await repeated.get_orders("BTC/USDT", limit=2)


async def test_create_order_reports_the_venues_acknowledgement_time() -> None:
    client, session = client_with(
        FakeResponse(
            {
                "retCode": 0,
                "retMsg": "OK",
                "result": {"orderId": "order-1", "orderLinkId": "client-1"},
                "time": 1_700_000_000_123,
            }
        )
    )
    client.price_filters["BTCUSDT"] = {"tickSize": "0.10"}
    client.lot_size_filters["BTCUSDT"] = {
        "qtyStep": "0.001",
        "minOrderQty": "0.001",
        "minNotionalValue": "5",
    }

    order = await client.create_order(
        "BTC/USDT:USDT",
        "buy",
        "limit",
        0.1,
        client_order_id="client-1",
        price=100.06,
    )

    assert session.requests[0]["data"] == (
        '{"category":"linear","symbol":"BTCUSDT","side":"Buy",'
        '"orderType":"Limit","qty":"0.100","price":"100.10",'
        '"timeInForce":"GTC","orderLinkId":"client-1"}'
    )
    assert order.updated_at == datetime.fromtimestamp(1_700_000_000.123, tz=UTC)


async def test_primary_decrease_and_account_protector_have_distinct_wire_flags() -> None:
    client, session = order_client_with(
        FakeResponse(
            {
                "retCode": 0,
                "retMsg": "OK",
                "result": {"orderId": "order-1", "orderLinkId": "primary-decrease"},
                "time": 1_700_000_000_123,
            }
        ),
        FakeResponse(
            {
                "retCode": 0,
                "retMsg": "OK",
                "result": {"orderId": "order-2", "orderLinkId": "account-protector"},
                "time": 1_700_000_000_124,
            }
        ),
    )

    await client.create_order(
        "BTC/USDT:USDT",
        "sell",
        "market",
        0.1,
        client_order_id="primary-decrease",
        reduce_only=False,
    )
    await client.create_order(
        "BTC/USDT:USDT",
        "sell",
        "market",
        0.1,
        client_order_id="account-protector",
        reduce_only=True,
    )

    primary = json.loads(session.requests[0]["data"])
    protector = json.loads(session.requests[1]["data"])
    assert primary["symbol"] == "BTCUSDT"
    assert "reduceOnly" not in primary
    assert protector["reduceOnly"] is True


@pytest.mark.parametrize("amount", [0.0016, 0.001])
@pytest.mark.parametrize(
    "order_type, reduce_only",
    [
        ("market", False),
        ("limit", False),
        ("market", True),
        ("stop_market", False),
        ("stop_market", True),
    ],
)
async def test_submission_floors_quantity_without_changing_price_or_reduce_only(
    amount: float, order_type: str, reduce_only: bool
) -> None:
    client, session = order_client_with(
        FakeResponse(
            {
                "retCode": 0,
                "result": {"orderId": "order-1"},
                "time": 1_700_000_000_123,
            }
        )
    )

    await client.create_order(
        "BTC/USDT:USDT",
        "sell",
        order_type,
        amount,
        price=20_000.06,
        reduce_only=reduce_only,
    )

    payload = json.loads(session.requests[0]["data"])
    assert payload["qty"] == "0.001"
    assert payload.get("reduceOnly") == (True if reduce_only else None)
    if order_type != "market":
        assert payload["triggerPrice" if order_type == "stop_market" else "price"] == "20000.10"
    if order_type == "stop_market":
        assert payload["triggerBy"] == "LastPrice"


@pytest.mark.parametrize(
    "amount, min_qty, price",
    [(0.0006, "0.001", 20_000), (0.0016, "0.0015", 20_000), (0.0016, "0.001", 4_000)],
)
async def test_untradable_floor_is_rejected_without_upsizing_or_transport(
    amount: float, min_qty: str, price: float
) -> None:
    client, session = order_client_with()
    client.lot_size_filters["BTCUSDT"]["minOrderQty"] = min_qty

    with pytest.raises(ValueError, match="zero|minimum"):
        await client.create_order("BTC/USDT:USDT", "buy", "limit", amount, price=price)

    assert session.requests == []


def _no_quantity_step(client: BybitFuturesClient) -> None:
    client.lot_size_filters["BTCUSDT"]["qtyStep"] = "0"


def _unlisted(client: BybitFuturesClient) -> None:
    # Moved rather than dropped: an empty table makes the client reload it.
    client.lot_size_filters["ETHUSDT"] = client.lot_size_filters.pop("BTCUSDT")


@pytest.mark.parametrize(
    ("order_type", "amount", "kwargs", "prepare"),
    [
        ("market", 0.0006, {"reduce_only": True}, None),
        ("limit", 0.0016, {"price": 4_000}, None),
        ("limit", 1.0, {}, None),
        ("stop_market", 0.001, {"reduce_only": True}, None),
        ("market", 0.0016, {"params": {"qty": "0.002"}}, None),
        ("market", 0.0016, {}, _no_quantity_step),
        ("market", 0.0016, {}, _unlisted),
    ],
    ids=[
        "rounds-to-zero",
        "min-notional",
        "limit-price",
        "trigger-price",
        "params",
        "no-step",
        "no-lot-filter",
    ],
)
async def test_every_refusal_before_the_request_says_the_order_was_not_sent(
    order_type: str, amount: float, kwargs: dict, prepare
) -> None:
    client, session = order_client_with()
    if prepare is not None:
        prepare(client)

    with pytest.raises(OrderNotSent) as caught:
        await client.create_order("BTC/USDT:USDT", "sell", order_type, amount, **kwargs)

    assert isinstance(caught.value, ValueError)
    assert caught.value.venue == "bybit"
    assert session.requests == []


async def test_a_closing_order_is_not_held_to_the_minimum_notional_value() -> None:
    """Bybit exempts closing orders from the minimum notional value, not from the quantity."""

    client, session = order_client_with(
        FakeResponse({"retCode": 0, "result": {"orderId": "o-1", "orderLinkId": "c-1"}, "time": 1})
    )

    await client.create_order(
        "BTC/USDT:USDT",
        "sell",
        "take_profit_market",
        0.001,
        client_order_id="c-1",
        price=4_000,
        reduce_only=True,
    )

    assert len(session.requests) == 1


async def test_params_cannot_override_the_normalized_submission_quantity() -> None:
    client, session = order_client_with()

    with pytest.raises(ValueError, match="qty.*amount"):
        await client.create_order("BTC/USDT:USDT", "buy", "market", 0.0016, params={"qty": "0.002"})

    assert session.requests == []


async def test_zero_floor_cannot_become_a_bybit_close_all_order() -> None:
    client, session = order_client_with()
    client.lot_size_filters["BTCUSDT"].pop("minOrderQty")

    with pytest.raises(ValueError, match="zero"):
        await client.create_order(
            "BTC/USDT:USDT",
            "sell",
            "market",
            0.0006,
            reduce_only=True,
            params={"closeOnTrigger": True},
        )

    assert session.requests == []


@pytest.mark.parametrize(
    ("side", "order_type", "trigger_price", "trigger_direction"),
    [
        pytest.param("buy", "stop_market", 21_000, 1, id="short-stop-loss-rises"),
        pytest.param("sell", "stop_market", 19_000, 2, id="long-stop-loss-falls"),
        pytest.param("buy", "take_profit_market", 19_000, 2, id="short-take-profit-falls"),
        pytest.param("sell", "take_profit_market", 21_000, 1, id="long-take-profit-rises"),
    ],
)
async def test_long_and_short_protectors_use_bybit_conditional_market_wire(
    side: str,
    order_type: str,
    trigger_price: int,
    trigger_direction: int,
) -> None:
    client_id = f"protector-{side}-{order_type}"
    client, session = order_client_with(
        FakeResponse(
            {
                "retCode": 0,
                "retMsg": "OK",
                "result": {"orderId": "order-1", "orderLinkId": client_id},
                "time": 1_700_000_000_123,
            }
        )
    )

    await client.create_order(
        "BTC/USDT:USDT",
        side,
        order_type,
        0.1,
        client_order_id=client_id,
        price=trigger_price,
        reduce_only=True,
    )

    payload = json.loads(session.requests[0]["data"])
    assert payload["orderType"] == "Market"
    assert payload["triggerPrice"] == f"{trigger_price:.2f}"
    assert payload["triggerDirection"] == trigger_direction


async def test_strategy_stop_submission_margin_refusal_is_definitive() -> None:
    client, session = order_client_with(
        FakeResponse({"retCode": 110007, "retMsg": "available balance is insufficient"})
    )

    with pytest.raises(DefinitiveOrderRejection) as rejected:
        await client.create_order(
            "BTC/USDT:USDT",
            "sell",
            "stop_market",
            0.1,
            client_order_id="strategy-stop",
            price=19_000,
            reduce_only=False,
        )

    assert rejected.value.code == 110007
    payload = json.loads(session.requests[0]["data"])
    assert payload["triggerBy"] == "LastPrice"
    assert "reduceOnly" not in payload
    assert "closeOnTrigger" not in payload


async def test_conditional_order_rejects_an_unknown_side_before_transport() -> None:
    client, session = order_client_with()

    with pytest.raises(ValueError, match="conditional order side"):
        await client.create_order(
            "BTC/USDT:USDT",
            "hold",
            "stop_market",
            0.1,
            price=21_000,
            reduce_only=True,
        )

    assert session.requests == []


async def test_reduce_only_cannot_be_smuggled_through_bybit_params() -> None:
    client, session = order_client_with()

    with pytest.raises(ValueError, match="reduceOnly.*reduce_only"):
        await client.create_order(
            "BTC/USDT:USDT",
            "sell",
            "market",
            0.1,
            params={"reduceOnly": True},
        )

    assert session.requests == []


@pytest.mark.parametrize("fixture", _SUBMISSION_FIXTURES["bybit"]["definitive"])
async def test_create_order_maps_documented_definitive_refusals(fixture: dict) -> None:
    refusal = FakeResponse(fixture["body"], status=fixture["status"])
    responses = (
        (refusal, server_time(), FakeResponse(fixture["body"], status=fixture["status"]))
        if fixture["body"]["retCode"] == 10002
        else (refusal,)
    )
    client, session = order_client_with(*responses)

    with pytest.raises(DefinitiveOrderRejection) as caught:
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            0.1,
            client_order_id="client-1",
            price=100,
        )

    assert caught.value.code == fixture["body"]["retCode"]
    assert len(session.requests) == (3 if fixture["body"]["retCode"] == 10002 else 1)


@pytest.mark.parametrize("fixture", _SUBMISSION_FIXTURES["bybit"]["ambiguous"])
async def test_create_order_maps_documented_unknown_outcomes_without_replaying(
    fixture: dict,
) -> None:
    client, session = order_client_with(FakeResponse(fixture["body"], status=fixture["status"]))

    with pytest.raises(AmbiguousOrderSubmission) as caught:
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            0.1,
            client_order_id="client-1",
            price=100,
        )

    assert caught.value.code == fixture["body"]["retCode"]
    assert len(session.requests) == 1


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (429, {}),
        (403, {"retMsg": "access too frequent"}),
        (403, {}),
    ],
    ids=["429", "403-rate", "403"],
)
async def test_create_order_maps_a_gate_refusal_as_definitive(status: int, body: dict) -> None:
    """Turned away at the gate, in prose rather than Bybit's envelope: nothing was taken."""

    client, session = order_client_with(FakeResponse(body, status=status))

    with pytest.raises(DefinitiveOrderRejection):
        await client.create_order(
            "BTC/USDT:USDT", "buy", "limit", 0.1, client_order_id="client-1", price=100
        )

    assert len(session.requests) == 1


async def test_create_order_maps_connection_loss_as_ambiguous() -> None:
    class ConnectionLoss(FakeResponse):
        async def __aenter__(self) -> FakeResponse:
            raise ClientConnectionError("connection lost after write")

    client, session = order_client_with(ConnectionLoss({}))

    with pytest.raises(AmbiguousOrderSubmission) as caught:
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            0.1,
            client_order_id="client-1",
            price=100,
        )

    assert isinstance(caught.value.__cause__, ClientConnectionError)
    assert len(session.requests) == 1


@pytest.mark.parametrize(
    "result",
    [
        {},
        {"orderId": "order-1", "orderLinkId": "different-client"},
    ],
)
async def test_create_order_maps_unusable_success_ack_as_ambiguous(result: dict) -> None:
    client, session = order_client_with(
        FakeResponse({"retCode": 0, "retMsg": "OK", "result": result, "time": 1_000})
    )

    with pytest.raises(AmbiguousOrderSubmission) as caught:
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            0.1,
            client_order_id="client-1",
            price=100,
        )

    assert caught.value.code == "INVALID_ACK"
    assert len(session.requests) == 1


async def test_create_order_maps_unparseable_success_ack_as_ambiguous() -> None:
    class InvalidJSON(FakeResponse):
        async def read(self) -> bytes:
            return b"not-json"

    client, session = order_client_with(InvalidJSON({}))

    with pytest.raises(AmbiguousOrderSubmission):
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            0.1,
            client_order_id="client-1",
            price=100,
        )

    assert len(session.requests) == 1


async def test_create_order_rejects_an_invalid_client_id_before_transport() -> None:
    client, session = order_client_with()

    with pytest.raises(InvalidClientOrderIdentity, match="orderLinkId"):
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            0.1,
            client_order_id="legacy:colon:id",
            price=100,
        )

    assert session.requests == []


async def test_create_order_validates_a_client_id_supplied_through_params() -> None:
    client, session = order_client_with()

    with pytest.raises(ValueError, match="orderLinkId"):
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            0.1,
            price=100,
            params={"orderLinkId": "legacy:colon:id"},
        )

    assert session.requests == []


async def test_params_cannot_replace_the_owned_client_id_with_another_valid_id() -> None:
    client, session = order_client_with()

    with pytest.raises(ValueError, match="orderLinkId"):
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            0.1,
            client_order_id="owned-id",
            price=100,
            params={"orderLinkId": "different-valid-id"},
        )

    assert session.requests == []


@pytest.mark.parametrize("operation", ["query", "cancel"])
async def test_order_lookup_rejects_an_invalid_client_id_before_transport(
    operation: str,
) -> None:
    client, session = client_with()

    with pytest.raises(ValueError, match="orderLinkId"):
        if operation == "query":
            await client.get_order("BTC/USDT:USDT", client_order_id="legacy:colon:id")
        else:
            await client.cancel_order("BTC/USDT:USDT", client_order_id="legacy:colon:id")

    assert session.requests == []


async def test_cancel_by_venue_id_does_not_revalidate_an_unused_legacy_client_id() -> None:
    client, session = client_with(ok({"orderId": "order-1"}))

    await client.cancel_order(
        "BTC/USDT:USDT",
        order_id="order-1",
        client_order_id="legacy:colon:id",
    )

    assert '"orderId":"order-1"' in session.requests[0]["data"]
    assert "orderLinkId" not in session.requests[0]["data"]


async def test_signed_order_recovers_timestamp_rejection_with_server_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timestamp-window refusal is safe to sign and send once more."""

    client, session = order_client_with(
        timestamp_error(),
        server_time(),
        FakeResponse(
            {
                "retCode": 0,
                "retMsg": "OK",
                "result": {"orderId": "order-1", "orderLinkId": "client-1"},
                "time": 1_006_400,
            }
        ),
    )
    acquire = AsyncMock()
    monkeypatch.setattr(client.rate_limiter, "acquire", acquire)
    local_times = iter((1_000_000, 1_000_100, 1_000_200, 1_000_300))
    monkeypatch.setattr(client, "_local_time_ms", lambda: next(local_times))

    order = await client.create_order(
        "BTC/USDT:USDT",
        "buy",
        "limit",
        0.1,
        client_order_id="client-1",
        price=100,
    )

    assert order.order_id == "order-1"
    assert len(session.requests) == 3
    assert session.requests[1]["url"].endswith("/v5/market/time")
    assert session.requests[0]["headers"]["X-BAPI-TIMESTAMP"] == "1000000"
    assert session.requests[2]["headers"]["X-BAPI-TIMESTAMP"] == "1006350"
    assert session.requests[0]["data"] == session.requests[2]["data"]
    assert '"orderLinkId":"client-1"' in session.requests[0]["data"]
    assert acquire.await_count == 2
    assert (
        session.requests[0]["headers"]["X-BAPI-SIGN"]
        != (session.requests[2]["headers"]["X-BAPI-SIGN"])
    )


async def test_signed_read_timestamp_replay_does_not_consume_a_write_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = client_with(timestamp_error(), server_time(), ok({"list": []}))
    acquire = AsyncMock()
    monkeypatch.setattr(client.rate_limiter, "acquire", acquire)
    local_times = itertools.count(1_000_000, 100)
    monkeypatch.setattr(client, "_local_time_ms", lambda: next(local_times))

    assert await client.get_positions() == []

    assert len(session.requests) == 3
    assert session.requests[1]["url"].endswith("/v5/market/time")
    assert acquire.await_count == 0


async def test_second_timestamp_rejection_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = order_client_with(
        timestamp_error(),
        server_time(),
        timestamp_error(),
    )
    local_times = itertools.count(1_000_000, 100)
    monkeypatch.setattr(client, "_local_time_ms", lambda: next(local_times))

    with pytest.raises(DefinitiveOrderRejection) as caught:
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            0.1,
            price=100,
        )

    assert caught.value.code == 10002
    assert len(session.requests) == 3


async def test_shared_failed_time_sync_does_not_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = client_with(timestamp_error(), ok({"list": []}))

    seen_generations: list[int | None] = []

    async def shared_failure(*, expected_generation: int | None = None) -> bool:
        seen_generations.append(expected_generation)
        return False

    monkeypatch.setattr(client, "_sync_server_time", shared_failure)

    with pytest.raises(BybitAPIError) as caught:
        await client.get_positions()

    assert caught.value.code == 10002
    assert len(session.requests) == 1
    assert seen_generations == [0]


async def test_failed_time_sync_surfaces_the_timestamp_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = client_with(
        timestamp_error(),
        FakeResponse(
            {"retCode": 10000, "retMsg": "Server timeout"},
            status=500,
        ),
    )
    local_times = iter((1_000_000, 1_000_100))
    monkeypatch.setattr(client, "_local_time_ms", lambda: next(local_times))

    with pytest.raises(BybitAPIError) as caught:
        await client.get_positions()

    assert caught.value.code == 10002
    assert len(session.requests) == 2


async def test_server_time_probe_is_not_retried_inside_midpoint_measurement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = client_with(
        timestamp_error(),
        FakeResponse({"retCode": 10016, "retMsg": "Server error"}, status=500),
        server_time(),
        ok({"list": []}),
    )
    local_times = iter((1_000_000, 1_000_100))
    monkeypatch.setattr(client, "_local_time_ms", lambda: next(local_times))

    with pytest.raises(BybitAPIError) as caught:
        await client.get_positions()

    assert caught.value.code == 10002
    assert len(session.requests) == 2


async def test_concurrent_timestamp_failures_share_one_server_time_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = client_with(server_time())
    local_times = iter((1_000_100, 1_000_200))
    monkeypatch.setattr(client, "_local_time_ms", lambda: next(local_times))

    results = await asyncio.gather(
        client._sync_server_time(expected_generation=0),
        client._sync_server_time(expected_generation=0),
    )

    assert results == [True, True]
    assert len(session.requests) == 1
    assert session.requests[0]["url"].endswith("/v5/market/time")


async def test_concurrent_failed_time_sync_shares_the_failed_result() -> None:
    client, session = client_with(
        FakeResponse({"retCode": 10000, "retMsg": "Server timeout"}, status=500)
    )

    results = await asyncio.gather(
        client._sync_server_time(expected_generation=0),
        client._sync_server_time(expected_generation=0),
        return_exceptions=True,
    )

    assert isinstance(results[0], BybitAPIError)
    assert results[1] is False
    assert len(session.requests) == 1


async def test_timestamp_replay_is_final_after_an_application_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = order_client_with(
        timestamp_error(),
        server_time(),
        FakeResponse({"retCode": 10016, "retMsg": "Server error"}, status=500),
        ok({"orderId": "must-not-be-sent"}),
    )
    local_times = iter((1_000_000, 1_000_100, 1_000_200, 1_000_300))
    monkeypatch.setattr(client, "_local_time_ms", lambda: next(local_times))

    with pytest.raises(AmbiguousOrderSubmission) as caught:
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            0.1,
            client_order_id="client-1",
            price=100,
        )

    assert caught.value.code == 10016
    assert len(session.requests) == 3


async def test_timestamp_replay_is_final_after_a_connection_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ConnectionFailure(FakeResponse):
        async def __aenter__(self) -> FakeResponse:
            raise ClientConnectionError("connection lost after timestamp recovery")

    client, session = order_client_with(
        timestamp_error(),
        server_time(),
        ConnectionFailure({}),
        ok({"orderId": "must-not-be-sent"}),
    )
    local_times = iter((1_000_000, 1_000_100, 1_000_200, 1_000_300))
    monkeypatch.setattr(client, "_local_time_ms", lambda: next(local_times))

    with pytest.raises(AmbiguousOrderSubmission) as caught:
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            0.1,
            client_order_id="client-1",
            price=100,
        )

    assert len(session.requests) == 3
    assert isinstance(caught.value.__cause__, ClientConnectionError)


def test_server_time_parser_accepts_the_documented_result_fallback() -> None:
    assert (
        BybitFuturesClient._server_time_ms(
            {"result": {"timeSecond": "1006", "timeNano": "1006200000000"}}
        )
        == 1_006_200
    )


async def test_server_timeout_is_an_ambiguous_submission() -> None:
    client, session = order_client_with(
        FakeResponse(
            {"retCode": 10000, "retMsg": "Server timeout"},
            status=500,
        )
    )

    with pytest.raises(AmbiguousOrderSubmission) as caught:
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            0.1,
            price=100,
        )

    assert caught.value.code == 10000
    assert len(session.requests) == 1
    assert session.requests[0]["url"].endswith("/v5/order/create")


async def test_create_order_translates_and_returns_the_effective_time_in_force() -> None:
    client, session = client_with(
        FakeResponse(
            {
                "retCode": 0,
                "retMsg": "OK",
                "result": {"orderId": "order-1"},
                "time": 1_700_000_000_123,
            }
        )
    )
    client.price_filters["BTCUSDT"] = {"tickSize": "0.10"}
    client.lot_size_filters["BTCUSDT"] = {
        "qtyStep": "0.001",
        "minOrderQty": "0.001",
        "minNotionalValue": "5",
    }

    order = await client.create_order(
        "BTC/USDT:USDT",
        "buy",
        "limit",
        0.1,
        price=100,
        params={"timeInForce": TimeInForce.POST_ONLY},
    )

    assert '"timeInForce":"PostOnly"' in session.requests[0]["data"]
    assert order.time_in_force is TimeInForce.POST_ONLY


async def test_execution_pages_keep_fees_and_mark_realized_pnl_unpublished() -> None:
    client, session = client_with(
        ok({"list": [execution_row("fill-1", "0.04")], "nextPageCursor": "next"}),
        ok(
            {
                "list": [execution_row("fill-1", "0.04"), execution_row("fill-2", "0.03")],
                "nextPageCursor": "",
            }
        ),
    )

    executions = await client.get_executions("BTC/USDT", "order-1")

    assert [item.execution_id for item in executions] == ["fill-1", "fill-2"]
    assert [item.realized_pnl for item in executions] == [None, None]
    assert session.requests[1]["params"]["cursor"] == "next"


async def test_execution_history_refuses_a_partial_response_and_repeated_cursor() -> None:
    incomplete, _ = client_with(ok({"nextPageCursor": ""}))
    with pytest.raises(ValueError, match="incomplete Bybit execution response"):
        await incomplete.get_executions("BTC/USDT", "order-1")

    repeated, _ = client_with(
        ok({"list": [execution_row("fill-1", "0.04")], "nextPageCursor": "same"}),
        ok({"list": [execution_row("fill-2", "0.03")], "nextPageCursor": "same"}),
    )
    with pytest.raises(ValueError, match="repeated Bybit execution cursor"):
        await repeated.get_executions("BTC/USDT", "order-1")


async def test_funding_pages_normalize_venue_income_to_signed_cost() -> None:
    client, session = client_with(
        ok(
            {
                "list": [
                    {
                        "id": "funding-1",
                        "symbol": "BTCUSDT",
                        "funding": "0.8",
                        "currency": "USDT",
                        "transactionTime": "1704067200000",
                        "displayType": "Funding",
                    }
                ],
                "nextPageCursor": "next-funding",
            }
        ),
        ok(
            {
                "list": [
                    {
                        "id": "funding-2",
                        "symbol": "BTCUSDT",
                        "funding": "-0.3",
                        "currency": "USDT",
                        "transactionTime": "1704096000000",
                    }
                ],
                "nextPageCursor": "",
            }
        ),
    )

    events = await client.get_funding_fee_events(
        "BTC/USDT",
        datetime(2024, 1, 1, tzinfo=UTC),
        datetime(2024, 1, 2, tzinfo=UTC),
    )

    assert [event.amount for event in events] == [pytest.approx(-0.8), pytest.approx(0.3)]
    assert [event.event_id for event in events] == ["funding-1", "funding-2"]
    assert "symbol" not in session.requests[0]["params"]
    assert session.requests[1]["params"]["cursor"] == "next-funding"


async def test_account_funding_collects_all_symbols_in_one_cursor_walk() -> None:
    client, session = client_with(
        ok(
            {
                "list": [
                    {
                        "id": "funding-btc",
                        "symbol": "BTCUSDT",
                        "funding": "0.8",
                        "currency": "USDT",
                        "transactionTime": "1704067200000",
                    },
                    {
                        "id": "funding-eth",
                        "symbol": "ETHUSDT",
                        "funding": "-0.3",
                        "currency": "USDT",
                        "transactionTime": "1704096000000",
                    },
                ],
                "nextPageCursor": "",
            }
        )
    )

    events = await client.get_account_funding_fee_events(
        datetime(2024, 1, 1, tzinfo=UTC),
        datetime(2024, 1, 2, tzinfo=UTC),
    )

    assert [event.symbol for event in events] == ["BTCUSDT", "ETHUSDT"]
    assert "symbol" not in session.requests[0]["params"]


async def test_account_cash_flows_distinguish_unified_account_transfer_direction() -> None:
    client, session = client_with(
        ok(
            {
                "list": [
                    {
                        "id": "transfer-in-1",
                        "cashFlow": "100",
                        "currency": "USDT",
                        "transactionTime": "1704067200000",
                    }
                ],
                "nextPageCursor": "",
            }
        ),
        ok(
            {
                "list": [
                    {
                        "id": "transfer-out-1",
                        "cashFlow": "-25",
                        "currency": "USDT",
                        "transactionTime": "1704067300000",
                    }
                ],
                "nextPageCursor": "",
            }
        ),
    )

    flows = await client.get_account_cash_flows(
        datetime(2024, 1, 1, tzinfo=UTC),
        datetime(2024, 1, 2, tzinfo=UTC),
    )

    assert [(flow.kind.value, flow.amount) for flow in flows] == [
        ("deposit", 100.0),
        ("withdrawal", 25.0),
    ]
    assert [request["params"]["type"] for request in session.requests] == [
        "TRANSFER_IN",
        "TRANSFER_OUT",
    ]
    assert all("category" not in request["params"] for request in session.requests)


async def test_pair_funding_filters_account_rows_without_api_symbol_filter() -> None:
    client, session = client_with(
        ok(
            {
                "list": [
                    {
                        "id": "funding-btc",
                        "symbol": "BTCUSDT",
                        "funding": "0.8",
                        "currency": "USDT",
                        "transactionTime": "1704067200000",
                    },
                    {
                        "id": "funding-eth",
                        "symbol": "ETHUSDT",
                        "funding": "-0.3",
                        "currency": "USDT",
                        "transactionTime": "1704096000000",
                    },
                ],
                "nextPageCursor": "",
            }
        )
    )

    events = await client.get_funding_fee_events(
        "BTC/USDT",
        datetime(2024, 1, 1, tzinfo=UTC),
        datetime(2024, 1, 2, tzinfo=UTC),
    )

    assert [event.event_id for event in events] == ["funding-btc"]
    assert "symbol" not in session.requests[0]["params"]


async def test_funding_windows_advance_past_the_inclusive_boundary() -> None:
    client, session = client_with(
        ok({"list": [], "nextPageCursor": ""}),
        ok({"list": [], "nextPageCursor": ""}),
    )

    await client.get_account_funding_fee_events(
        datetime(2024, 1, 1, tzinfo=UTC),
        datetime(2024, 1, 10, tzinfo=UTC),
    )

    assert session.requests[1]["params"]["startTime"] == (
        session.requests[0]["params"]["endTime"] + 1
    )


async def test_strict_leverage_sets_both_sides_and_accepts_only_actual_unchanged():
    client, session = client_with(
        ok({}), FakeResponse({"retCode": 110043, "retMsg": "leverage not modified", "result": {}})
    )
    await client.set_leverage_strict("BTC/USDT:USDT", 5)
    payload = json.loads(session.requests[0]["data"])
    assert payload["buyLeverage"] == payload["sellLeverage"] == "5"
    await client.set_leverage_strict("BTC/USDT:USDT", 5)
    failed, _ = client_with(
        FakeResponse({"retCode": 110013, "retMsg": "Cannot set leverage", "result": {}})
    )
    with pytest.raises(BybitAPIError):
        await failed.set_leverage_strict("BTC/USDT:USDT", 5)


async def test_strict_leverage_rejects_missing_success_acknowledgement():
    client, _ = client_with(FakeResponse({"result": {}}))
    with pytest.raises(ValueError, match="leverage acknowledgement"):
        await client.set_leverage_strict("BTC/USDT:USDT", 5)


async def test_strict_open_orders_pages_all_types_and_refuses_missing_or_repeated_cursor():
    client, session = client_with(
        ok({"list": [order_row()], "nextPageCursor": "second"}),
        ok({"list": [order_row(orderId="second-order")], "nextPageCursor": ""}),
    )
    assert len(await client.get_open_orders_strict("BTC/USDT:USDT")) == 2
    assert all("orderFilter" not in row["params"] for row in session.requests)
    for pages in (
        [ok({})],
        [ok({"list": [], "nextPageCursor": "again"}), ok({"list": [], "nextPageCursor": "again"})],
    ):
        incomplete, _ = client_with(*pages)
        with pytest.raises(ValueError, match="open order"):
            await incomplete.get_open_orders_strict("BTC/USDT:USDT")


@pytest.mark.parametrize("create_type", ["CreateByUser", "CreateByLiq", "CreateByAdl_PassThrough"])
def test_an_order_says_what_placed_it(create_type) -> None:
    """Bybit's createType tells the operator's orders from the venue's own closes."""

    order = BybitFuturesClient._parse_order(order_row(createType=create_type))

    assert order.created_by == create_type
