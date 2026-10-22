"""What the Binance connector has to get right for live money to be safe.

These pin the behaviours that fail quietly. A wrong average price does not
raise, a truncated query window returns fewer rows rather than an error, and a
dropped order update looks exactly like an order that never changed. Each test
below is one of those.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import itertools
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from _live_fixtures import (
    FakeResponse,
    FakeSyncResponse,
    FakeSyncSession,
    client_with,
    error,
    exchange_info,
    funding_income,
    order_row,
    position_row,
    user_trade,
    with_instruments,
)
from aiohttp import ClientConnectionError, web

from ohlryn.live import (
    AmbiguousOrderSubmission,
    AsyncRateLimiter,
    BinanceAPIError,
    BinanceFuturesClient,
    DefinitiveOrderRejection,
    ExchangePositionDirection,
    ExchangePositionSide,
    ExchangeRateLimited,
    InvalidClientOrderIdentity,
    MarginMode,
    ObservedCostEvent,
    OrderNotSent,
    OrderStatus,
    Secret,
    TimeInForce,
    UnsupportedOperation,
)
from ohlryn.live.exchange.binance import MAX_QUERY_WINDOW_MS
from ohlryn.models.trade import OrderType

_A_DAY = (datetime(2025, 1, 1, tzinfo=UTC), datetime(2025, 1, 2, tzinfo=UTC))


@pytest.mark.parametrize(
    "mode, wire_mode", [(MarginMode.CROSS, "CROSSED"), (MarginMode.ISOLATED, "ISOLATED")]
)
async def test_margin_assurance_sets_each_instrument(mode, wire_mode) -> None:
    client, session = client_with({}, error(-4046, "No need to change margin type."))
    await client.ensure_margin_mode(("BTC/USDT:USDT", "ETH/USDT:USDT"), mode)
    assert len(session.requests) == 2
    assert [session.params_at(i)["symbol"] for i in range(2)] == ["BTCUSDT", "ETHUSDT"]
    assert all(session.params_at(i)["marginType"] == wire_mode for i in range(2))
    assert all(
        r["method"] == "POST" and r["url"].endswith("/fapi/v1/marginType") for r in session.requests
    )


_SUBMISSION_FIXTURES = json.loads(
    (Path(__file__).parent / "fixtures" / "live_order_submission_outcomes.json").read_text()
)


async def test_ohlcv_since_bounds_the_requested_page_forward() -> None:
    """History pagination gets the page after its cursor, not the latest page."""

    row = [
        1_700_000_000_000,
        "100",
        "101",
        "99",
        "100",
        "1",
        1_700_000_899_999,
        "100",
        1,
        "0.5",
        "50",
        "0",
    ]
    client, session = client_with([row])
    since = datetime(2026, 1, 1, tzinfo=UTC)

    frame = await client.fetch_ohlcv("BTC/USDT:USDT", "15m", limit=1000, since=since)

    params = session.params_at(0)
    assert params["startTime"] == int(since.timestamp() * 1000)
    assert params["endTime"] == int((since + timedelta(minutes=15) * 999).timestamp() * 1000)
    assert str(frame["date"].dt.tz) == "UTC"


@pytest.fixture(autouse=True)
def _no_real_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retry back-off is behaviour under test; waiting it out is not."""

    async def _instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr("ohlryn.live.exchange.binance._rest.asyncio.sleep", _instant)


# ---------------------------------------------------------------------------
# Positions: margin is quoted at entry, not against the mark
# ---------------------------------------------------------------------------


async def test_position_margin_is_the_margin_committed_at_entry() -> None:
    """A position whose mark ran up did not thereby commit more margin.

    Binance's ``positionInitialMargin`` is computed against the mark notional,
    so it grows as the position gains. A caller reconciling against its own
    entries would read that as capital it never committed.
    """

    client, _ = client_with([position_row()])

    (position,) = await client.get_positions()

    # 25000 notional / 2500 raw margin = 10x, and 1.0 BTC entered at 20000
    # committed 2000, not the 2500 the mark-based figure reports.
    assert position.leverage == 10
    assert position.initial_margin == pytest.approx(2000.0)
    assert position.avg_price == pytest.approx(20000.0)
    assert position.position_side is ExchangePositionSide.BOTH


async def test_a_flat_symbol_is_reported_as_no_position() -> None:
    """Zero size is absence, not a position of size zero."""

    client, _ = client_with([position_row(position_amt="0")])

    assert await client.get_positions() == []


@pytest.mark.parametrize(
    "isolated_wallet,isolated_margin,credit", [("0", "0", 2500), ("2000", "7000", None)]
)
async def test_cross_releasable_margin_preserves_current_requirement_separately_from_entry_cost(
    isolated_wallet, isolated_margin, credit
):
    row = position_row()
    row.update(isolatedWallet=isolated_wallet, isolatedMargin=isolated_margin)
    client, _ = client_with([row])
    (position,) = await client.get_positions()
    assert position.initial_margin == 2000
    assert position.releasable_margin == credit


async def test_a_position_uses_the_venues_side_and_reports_absolute_size() -> None:
    client, _ = client_with([position_row(position_amt="-2.0", position_side="LONG")])

    (position,) = await client.get_positions()

    assert position.position_side is ExchangePositionSide.LONG
    assert position.direction is ExchangePositionDirection.SHORT
    assert position.position_amount == pytest.approx(2.0)


async def test_a_post_only_open_order_is_normalized_without_dropping_the_list() -> None:
    client, _ = client_with([order_row(timeInForce="GTX")], {"orders": []})

    (order,) = await client.get_open_orders()

    assert order.time_in_force is TimeInForce.POST_ONLY


@pytest.mark.parametrize("strict", [False, True])
async def test_manual_gte_gtc_orders_do_not_break_the_open_order_observation(strict) -> None:
    """Existing fixtures with the reported TIF, not captured account payloads."""

    client, session = client_with(
        [
            order_row(order_id="1", status="NEW", executed_qty="0"),
            order_row(
                order_id="2",
                status="PARTIALLY_FILLED",
                executed_qty="0.4",
                avg_price="20000",
                cum_quote="8000",
                timeInForce="GTE_GTC",
                type="STOP",
                clientOrderId="web-manual-2",
            ),
        ],
        {
            "orders": [
                {
                    "algoId": "77",
                    "clientAlgoId": "web-manual-77",
                    "symbol": "BTCUSDT",
                    "side": "SELL",
                    "orderType": "STOP_MARKET",
                    "algoStatus": "NEW",
                    "triggerPrice": "18000",
                    "quantity": "1.0",
                    "actualQty": "0",
                    "timeInForce": "GTE_GTC",
                    "updateTime": 1_700_000_000_000,
                }
            ]
        },
    )

    orders = await (client.get_open_orders_strict() if strict else client.get_open_orders())

    assert [order.order_id for order in orders] == ["1", "2", "77"]
    ordinary, manual, conditional = orders
    assert ordinary.time_in_force is TimeInForce.GTC
    assert manual.time_in_force.value == conditional.time_in_force.value == "GTE_GTC"
    assert manual.client_order_id == "web-manual-2"
    assert manual.type is OrderType.STOP
    assert manual.status is OrderStatus.PARTIALLY_FILLED
    assert (manual.orig_qty, manual.exec_qty, manual.exec_quote, manual.avg_price) == (
        1.0,
        0.4,
        8000.0,
        20000.0,
    )
    assert conditional.client_order_id == "web-manual-77"
    assert conditional.type is OrderType.STOP_MARKET
    assert conditional.status is OrderStatus.PENDING
    assert (conditional.orig_qty, conditional.exec_qty, conditional.price) == (1.0, 0, 18000)
    assert conditional.updated_at == manual.updated_at
    assert all(request["method"] == "GET" for request in session.requests)


# ---------------------------------------------------------------------------
# Orders: an acknowledgement is not a fill report
# ---------------------------------------------------------------------------


async def test_a_filled_order_missing_its_average_price_is_asked_about() -> None:
    """Binance can acknowledge a filled order with ``avgPrice`` zero.

    Believing the acknowledgement records a fill at price zero, which prices
    the whole trade wrongly and never raises.
    """

    client, session = client_with(
        order_row(status="FILLED", executed_qty="1.0", avg_price="0", cum_quote="0"),
        [
            user_trade(trade_id=1, price="20000", qty="0.5", commission="0.4"),
            user_trade(trade_id=2, price="20100", qty="0.5", commission="0.4"),
        ],
    )

    order = await client.get_order("BTC/USDT:USDT", order_id="1")

    assert order is not None
    assert order.avg_price == pytest.approx(20050.0)
    assert order.exec_qty == pytest.approx(1.0)
    assert order.exec_quote == pytest.approx(20050.0)
    assert order.commission == pytest.approx(0.8)
    assert order.commission_asset == "USDT"
    assert len(order.fills) == 2
    assert "/v1/userTrades" in session.endpoints()[1]


async def test_a_cancelled_order_with_a_fill_recovers_its_actual_fill_price() -> None:
    client, _ = client_with(
        order_row(status="CANCELED", executed_qty="0.4", avg_price="0", cum_quote="0"),
        [user_trade(trade_id=1, price="20000", qty="0.4")],
    )

    order = await client.get_order("BTC/USDT:USDT", order_id="1")

    assert order is not None
    assert order.status is OrderStatus.CANCELED
    assert order.exec_qty == pytest.approx(0.4)
    assert order.exec_quote == pytest.approx(8000.0)
    assert order.avg_price == pytest.approx(20000.0)


async def test_a_filled_order_collects_every_execution_page() -> None:
    client, session = client_with(
        order_row(status="FILLED", origQty="1001", executed_qty="1001"),
        [user_trade(trade_id=index, price="1", qty="1") for index in range(1, 1001)],
        [
            user_trade(trade_id=1000, price="1", qty="1"),
            user_trade(trade_id=1001, price="1", qty="1"),
        ],
    )

    order = await client.get_order("BTC/USDT:USDT", order_id="1")

    assert order is not None
    assert order.exec_qty == pytest.approx(1001.0)
    assert len(order.fills) == 1001
    assert session.params_at(2)["fromId"] == 1000


async def test_an_order_lookup_refuses_a_nonempty_but_incomplete_fill_history() -> None:
    client, _ = client_with(
        order_row(status="FILLED", executed_qty="1"),
        [user_trade(trade_id=1, price="20000", qty="0.4")],
    )

    with pytest.raises(ValueError, match="incomplete Binance fills"):
        await client.get_order("BTC/USDT:USDT", order_id="1")


async def test_an_order_the_venue_has_no_record_of_is_absent_not_an_error() -> None:
    """``-2013`` is an answer: there is no such order."""

    client, session = client_with(
        error(-2013, "Ordinary order does not exist."),
        error(-2013, "Algo order does not exist."),
    )

    assert await client.get_order("BTC/USDT:USDT", order_id="404") is None
    assert [request["url"].rsplit("/", 1)[-1] for request in session.requests] == [
        "order",
        "algoOrder",
    ]


async def test_an_order_denied_by_label_was_asked_for_in_both_books() -> None:
    """``None`` by our label means neither book has it.

    The coordinator closes a never-acknowledged market order on that answer,
    so it must not come from the ordinary book alone.
    """

    label = "oh1_b4197efbc4d04933a9dd2c71fcddc5b4"
    client, session = client_with(
        error(-2013, "Order does not exist."),
        error(-2013, "Algo order does not exist."),
    )

    assert await client.get_order("BTC/USDT:USDT", client_order_id=label) is None
    assert [
        (
            request["url"].rsplit("/", 1)[-1],
            request["params"].get("origClientOrderId"),
            request["params"].get("clientAlgoId"),
        )
        for request in session.requests
    ] == [("order", label, None), ("algoOrder", None, label)]


async def test_a_placed_order_survives_a_failed_follow_up_read() -> None:
    """The order exists whether or not the fill read that follows succeeds.

    Raising here would tell the caller the placement failed while an order is
    live on the exchange, which is the most expensive mistake available.
    """

    client, _ = with_instruments_client(
        order_row(status="FILLED", executed_qty="1.0"),
        error(-1021, "timestamp for this request was outside recvWindow"),
    )

    order = await client.create_order("BTC/USDT:USDT", "buy", "limit", 1.0, price=20000)

    assert order.order_id == "1"
    assert order.status is OrderStatus.FILLED


async def test_primary_decrease_and_account_protector_have_distinct_wire_flags() -> None:
    client, session = with_instruments_client(
        order_row(
            order_id="1",
            status="NEW",
            executed_qty="0",
            clientOrderId="primary-decrease",
        ),
        order_row(
            order_id="2",
            status="NEW",
            executed_qty="0",
            clientOrderId="account-protector",
        ),
    )

    await client.create_order(
        "BTC/USDT:USDT",
        "sell",
        "market",
        1.0,
        client_order_id="primary-decrease",
        reduce_only=False,
    )
    await client.create_order(
        "BTC/USDT:USDT",
        "sell",
        "market",
        1.0,
        client_order_id="account-protector",
        reduce_only=True,
    )

    assert session.params_at(0)["symbol"] == "BTCUSDT"
    assert "reduceOnly" not in session.params_at(0)
    assert session.params_at(1)["reduceOnly"] == "true"


async def test_reduce_only_cannot_be_smuggled_through_binance_params() -> None:
    client, session = with_instruments_client()

    with pytest.raises(ValueError, match="reduceOnly.*reduce_only"):
        await client.create_order(
            "BTC/USDT:USDT",
            "sell",
            "market",
            1.0,
            params={"reduceOnly": "true"},
        )

    assert session.requests == []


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
    response = (
        {"algoId": 77, "algoStatus": "NEW", "clientAlgoId": "sizing-test"}
        if order_type == "stop_market"
        else order_row(status="NEW", executed_qty="0", origQty="0.001")
    )
    client, session = with_instruments_client(response)

    await client.create_order(
        "BTC/USDT:USDT",
        "sell",
        order_type,
        amount,
        price=20_000.06,
        reduce_only=reduce_only,
    )

    payload = session.params_at(0)
    assert payload["quantity"] == "0.001"
    assert payload.get("reduceOnly") == ("true" if reduce_only else None)
    if order_type != "market":
        assert payload["triggerPrice" if order_type == "stop_market" else "price"] == "20000.10"
    if order_type == "stop_market":
        assert payload["workingType"] == "CONTRACT_PRICE"


@pytest.mark.parametrize(
    "amount, min_qty, price, reason",
    [
        (0.0006, "0.001", 20_000, "zero"),
        (0.0016, "0.0015", 20_000, "minimum"),
        (0.0016, "0.001", 4_000, "minimum"),
    ],
)
async def test_untradable_floor_is_rejected_without_upsizing_or_transport(
    amount: float, min_qty: str, price: float, reason: str
) -> None:
    client, session = with_instruments_client()
    with_instruments(client, exchange_info(min_qty=min_qty))

    with pytest.raises(ValueError, match=reason):
        await client.create_order("BTC/USDT:USDT", "buy", "limit", amount, price=price)

    assert session.requests == []


def _no_quantity_step(client: BinanceFuturesClient) -> None:
    client.precisions["BTCUSDT"]["quantity_step"] = "0"


@pytest.mark.parametrize(
    ("order_type", "amount", "kwargs", "prepare"),
    [
        # A live account's last BTC lot, before float residue was read as a step.
        ("market", 0.0000001, {"reduce_only": True}, None),
        ("limit", 0.0016, {"price": 4_000}, None),
        ("limit", 1.0, {}, None),
        ("stop_market", 0.001, {"reduce_only": True}, None),
        ("market", 0.0016, {"params": {"quantity": "0.002"}}, None),
        ("market", 0.0016, {}, _no_quantity_step),
    ],
    ids=["rounds-to-zero", "min-notional", "limit-price", "trigger-price", "params", "no-step"],
)
async def test_every_refusal_before_the_request_says_the_order_was_not_sent(
    order_type: str, amount: float, kwargs: dict, prepare
) -> None:
    """Whatever the connector refuses before the request is final: nothing went out.

    Said as one type for the whole stretch before transport rather than one
    message at a time, so the coordinator closes the attempt instead of
    polling the venue for an order it was never sent.
    """

    client, session = with_instruments_client()
    if prepare is not None:
        prepare(client)

    with pytest.raises(OrderNotSent) as caught:
        await client.create_order("BTC/USDT:USDT", "sell", order_type, amount, **kwargs)

    assert isinstance(caught.value, ValueError)
    assert caught.value.venue == "binance"
    assert session.requests == []


async def test_params_cannot_override_the_normalized_submission_quantity() -> None:
    client, session = with_instruments_client()

    with pytest.raises(ValueError, match="quantity.*amount"):
        await client.create_order(
            "BTC/USDT:USDT", "buy", "market", 0.0016, params={"quantity": "0.002"}
        )

    assert session.requests == []


@pytest.mark.parametrize("fixture", _SUBMISSION_FIXTURES["binance"]["definitive"])
async def test_create_order_maps_documented_definitive_refusals(fixture: dict) -> None:
    client, session = with_instruments_client(
        FakeResponse(fixture["body"], status=fixture["status"])
    )

    with pytest.raises(DefinitiveOrderRejection) as caught:
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            1.0,
            client_order_id="client-1",
            price=20_000,
        )

    assert caught.value.code == fixture["body"]["code"]
    assert len(session.requests) == 1


async def test_missing_conditional_parameter_is_a_definitive_rejection() -> None:
    client, session = with_instruments_client(
        error(
            -1102,
            "Mandatory parameter 'triggerprice' was not sent, was empty/null, or malformed.",
        )
    )

    with pytest.raises(DefinitiveOrderRejection) as caught:
        await client.create_order(
            "BTC/USDT:USDT",
            "sell",
            "take_profit_market",
            1.0,
            client_order_id="oh1_" + "c" * 32,
            price=21_000,
            reduce_only=True,
        )

    assert caught.value.code == -1102
    assert len(session.requests) == 1


@pytest.mark.parametrize("fixture", _SUBMISSION_FIXTURES["binance"]["ambiguous"])
async def test_create_order_maps_documented_unknown_outcomes_as_ambiguous(
    fixture: dict,
) -> None:
    client, session = with_instruments_client(
        FakeResponse(fixture["body"], status=fixture["status"])
    )

    with pytest.raises(AmbiguousOrderSubmission) as caught:
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            1.0,
            client_order_id="client-1",
            price=20_000,
        )

    assert caught.value.code == fixture["body"]["code"]
    assert len(session.requests) == 1


async def test_an_order_held_back_by_a_running_ip_ban_is_definitive_and_never_sent() -> None:
    """The client knows the ban is still on and does not send; nothing can exist."""

    client, session = with_instruments_client()
    client._rate_limit_until_ms = int(time.time() * 1000) + 60_000

    with pytest.raises(DefinitiveOrderRejection):
        await client.create_order("BTC/USDT:USDT", "buy", "limit", 0.001, price=20_000)

    assert session.requests == []


async def test_a_waf_refusal_without_a_binance_code_is_definitive() -> None:
    client, session = with_instruments_client(FakeResponse({}, status=403))

    with pytest.raises(DefinitiveOrderRejection):
        await client.create_order("BTC/USDT:USDT", "buy", "limit", 0.001, price=20_000)

    assert len(session.requests) == 1


async def test_create_order_maps_connection_loss_as_ambiguous() -> None:
    class ConnectionLoss(FakeResponse):
        async def __aenter__(self) -> FakeResponse:
            raise ClientConnectionError("connection lost after write")

    client, session = with_instruments_client(ConnectionLoss({}))

    with pytest.raises(AmbiguousOrderSubmission) as caught:
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            1.0,
            client_order_id="client-1",
            price=20_000,
        )

    assert isinstance(caught.value.__cause__, ClientConnectionError)
    assert len(session.requests) == 1


@pytest.mark.parametrize(
    "acknowledgement",
    [
        {},
        order_row(status="NEW", executed_qty="0", clientOrderId="different-client"),
    ],
)
async def test_create_order_maps_unusable_success_ack_as_ambiguous(
    acknowledgement: dict,
) -> None:
    client, session = with_instruments_client(FakeResponse(acknowledgement))

    with pytest.raises(AmbiguousOrderSubmission) as caught:
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            1.0,
            client_order_id="client-1",
            price=20_000,
        )

    assert caught.value.code == "INVALID_ACK"
    assert len(session.requests) == 1


async def test_create_order_maps_unparseable_success_ack_as_ambiguous() -> None:
    class InvalidJSON(FakeResponse):
        async def read(self) -> bytes:
            return b"not-json"

    client, session = with_instruments_client(InvalidJSON({}))

    with pytest.raises(AmbiguousOrderSubmission):
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            1.0,
            client_order_id="client-1",
            price=20_000,
        )

    assert len(session.requests) == 1


async def test_asking_for_an_order_without_either_id_is_refused() -> None:
    client, _ = client_with()

    with pytest.raises(ValueError, match="order_id or client_order_id"):
        await client.get_order("BTC/USDT:USDT")


# ---------------------------------------------------------------------------
# Retry: which refusals are worth asking again about
# ---------------------------------------------------------------------------


async def test_signed_query_matches_the_raw_query_sent_by_aiohttp() -> None:
    """The bytes Binance verifies are the bytes the connector signed."""

    async def verify(request: web.Request) -> web.Response:
        raw_query = request.rel_url.raw_query_string
        unsigned_query, signature = raw_query.rsplit("&signature=", 1)
        expected = hmac.new(b"test-secret", unsigned_query.encode(), hashlib.sha256).hexdigest()
        return web.json_response(
            {
                "signature_matches": hmac.compare_digest(signature, expected),
                "raw_query": raw_query,
            }
        )

    app = web.Application()
    app.router.add_post("/signed", verify)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    assert site._server is not None
    port = site._server.sockets[0].getsockname()[1]

    client = BinanceFuturesClient(Secret("test-key"), Secret("test-secret"))
    client.base_url = f"http://127.0.0.1:{port}"
    try:
        result = await client._request_async(
            "POST",
            "/signed",
            params={"newClientOrderId": "strategy:symbol:el:1700000000"},
            signed=True,
        )
    finally:
        await client.close()
        await runner.cleanup()

    assert "newClientOrderId=strategy%3Asymbol%3Ael%3A1700000000" in result["raw_query"]
    assert result["signature_matches"] is True


@pytest.mark.parametrize("code", [-1015, -1008])
async def test_a_rate_limit_refusal_is_retried(code: int) -> None:
    """Order and server throttling mean "later", so the request is made again."""

    client, session = client_with(error(code), [position_row()])

    (position,) = await client.get_positions()

    assert position.symbol == "BTCUSDT"
    assert len(session.requests) == 2


async def test_an_ip_ban_is_not_retried_or_queried_again_before_expiry() -> None:
    banned_until = int((time.time() + 60) * 1000)
    client, session = client_with(
        error(-1003, f"Way too many requests; IP banned until {banned_until}.", status=418)
    )

    for _ in range(2):
        with pytest.raises(ExchangeRateLimited):
            await client.get_positions()

    assert len(session.requests) == 1


async def test_a_request_weight_refusal_respects_retry_after_without_more_calls() -> None:
    client, session = client_with(
        FakeResponse(
            {"code": -1003, "msg": "Too many requests."},
            status=429,
            headers={"Retry-After": "30"},
        )
    )

    for _ in range(2):
        with pytest.raises(ExchangeRateLimited):
            await client.get_positions()

    assert len(session.requests) == 1


def _kline_answer(used_weight: int) -> FakeResponse:
    return FakeResponse([], headers={"X-MBX-USED-WEIGHT-1M": str(used_weight)})


class _VenueMinute:
    """A venue clock ``second`` seconds into a minute that moves only when waited on."""

    def __init__(self, second: float) -> None:
        self.now = 1_700_000_040 + second
        self.slept: list[float] = []

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _venue_minute_clock(client, *, second: float) -> list[float]:
    clock = _VenueMinute(second)
    client._candle_admission._clock = clock
    return clock.slept


async def test_candle_reads_go_out_back_to_back_while_the_ip_has_weight_to_spare() -> None:
    """A fixed client-side pace delayed the decision the reads were for.

    An incremental read costs one unit of 2,400 a minute. Waiting a quarter of
    a second per read, whatever the venue said it had left, put an entry 1.07s
    past the candle it was meant to precede on 2026-10-06.
    """

    client, session = client_with(*(_kline_answer(10 + index) for index in range(8)))
    slept = _venue_minute_clock(client, second=10)

    for _ in range(8):
        await client.fetch_ohlcv("BTC/USDT:USDT", "15m", limit=3)

    assert len(session.requests) == 8
    assert slept == []


async def test_a_candle_read_waits_out_the_minute_once_the_ip_weight_nears_its_limit() -> None:
    """The IP's budget is shared with this account's orders and other bots on the host."""

    client, session = client_with(_kline_answer(1_920), _kline_answer(4))
    slept = _venue_minute_clock(client, second=30)

    await client.fetch_ohlcv("BTC/USDT:USDT", "15m", limit=3)
    await client.fetch_ohlcv("BTC/USDT:USDT", "15m", limit=3)

    assert len(session.requests) == 2
    assert slept == [pytest.approx(30.0)]


def test_the_weight_ceiling_follows_the_limit_the_venue_publishes() -> None:
    client, _ = client_with()
    payload = exchange_info()
    payload["rateLimits"] = [
        {"rateLimitType": "REQUEST_WEIGHT", "interval": "MINUTE", "intervalNum": 1, "limit": 1200},
        {"rateLimitType": "ORDERS", "interval": "MINUTE", "intervalNum": 1, "limit": 1200},
    ]

    with_instruments(client, payload)

    assert client._candle_admission.ceiling == 960


async def test_a_refusal_that_retrying_cannot_fix_is_raised_immediately() -> None:
    """An invalid symbol will still be invalid on the next attempt."""

    client, session = client_with(error(-1121, "Invalid symbol."))

    with pytest.raises(BinanceAPIError) as caught:
        await client.get_positions()

    assert caught.value.code == -1121
    assert not isinstance(caught.value, ExchangeRateLimited)
    assert len(session.requests) == 1


@pytest.mark.parametrize(
    "response",
    [
        error(-1003, "Too many requests."),
        error(-1008, "Server is currently overloaded."),
        # A gateway ban answers before the body is written, so the status is
        # the only thing that says what happened.
        FakeResponse({"msg": "Way too many requests"}, status=429),
        FakeResponse({"msg": "Banned until 1700000000"}, status=418),
    ],
)
async def test_a_refusal_about_request_rate_names_itself_as_one(
    response: FakeResponse,
) -> None:
    """A caller on a clock has to tell congestion from a run that went blind.

    It cannot do that by comparing numbers -- it runs against more than one
    venue, and the numbers are each venue's own -- so the connector is what
    names this refusal.
    """

    client, session = client_with(response)

    with pytest.raises(ExchangeRateLimited):
        await client.get_positions(retry_rate_limit=False)

    assert len(session.requests) == 1


async def test_too_many_new_orders_is_not_a_reason_to_skip_an_observation() -> None:
    """-1015 bounds new orders, and an observation is not one.

    Reading it as request-rate exhaustion would have a run stand its account
    audit down because an order was refused, which is one budget's ceiling
    being read off the other's.
    """

    client, _ = client_with(error(-1015, "Too many new orders."), [position_row()])

    (position,) = await client.get_positions()

    assert position.symbol == "BTCUSDT"


async def test_a_throttled_conditional_book_is_not_reported_as_a_smaller_book() -> None:
    """Stops live on their own endpoint, and that endpoint can be the refused one.

    Answering with the ordinary half alone would tell a caller that this run's
    resting stop-losses are gone, which is the opposite of what happened.
    """

    client, session = client_with([order_row(timeInForce="GTX")], error(-1003))

    with pytest.raises(ExchangeRateLimited):
        await client.get_open_orders(retry_rate_limit=False)

    assert len(session.requests) == 2


async def test_a_low_priority_caller_can_decline_to_wait_out_a_rate_limit() -> None:
    """A background read should fail fast rather than hold a slot."""

    client, session = client_with(error(-1003))

    with pytest.raises(BinanceAPIError):
        await client.get_positions(retry_rate_limit=False)

    assert len(session.requests) == 1


async def test_every_attempt_is_signed_over_its_own_parameters() -> None:
    """A retry cannot reuse the first attempt's signature.

    Each attempt is stamped with the time it is actually sent, and the stamp is
    part of what is signed. Reusing either would be rejected for falling
    outside the receive window — after the back-off wait, which is exactly when
    a retry happens.
    """

    client, session = client_with(error(-1008), [position_row()])

    await client.get_positions()

    assert len(session.requests) == 2
    for index in (0, 1):
        params = dict(session.params_at(index))
        signature = params.pop("signature")
        assert params["recvWindow"] == 5000
        # Signing the request's own parameters reproduces what was sent, which
        # it would not if a stale signature had been carried over.
        assert client._sign(params) == signature

    assert session.params_at(1)["timestamp"] >= session.params_at(0)["timestamp"]


async def test_signed_read_recovers_timestamp_rejection_with_server_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A signed read rejected as stale is synchronized and signed once more."""

    client, session = client_with(
        error(-1021, "Timestamp for this request is outside of the recvWindow."),
        {"serverTime": 1_006_200},
        [position_row()],
    )
    local_times = itertools.count(1_000_000, 100)
    monkeypatch.setattr(client, "_local_time_ms", lambda: next(local_times))

    (position,) = await client.get_positions()

    assert position.symbol == "BTCUSDT"
    assert len(session.requests) == 3
    assert session.requests[1]["url"].endswith("/fapi/v1/time")
    assert session.params_at(0)["timestamp"] == 1_000_000
    assert session.params_at(2)["timestamp"] == 1_006_350
    assert session.params_at(0)["signature"] != session.params_at(2)["signature"]


async def test_initialize_synchronizes_time_before_signed_bootstrap() -> None:
    client, session = client_with(
        {"serverTime": 1_006_200},
        [
            {
                "rateLimitType": "ORDERS",
                "interval": "SECOND",
                "intervalNum": 10,
                "limit": 300,
            }
        ],
    )
    client._session = FakeSyncSession([FakeSyncResponse(exchange_info())])

    await client.initialize()

    assert session.requests[0]["url"].endswith("/fapi/v1/time")
    assert session.requests[1]["url"].endswith("/fapi/v1/rateLimit/order")
    assert client.rate_limiter is not None


async def test_initialize_continues_when_server_time_is_unavailable() -> None:
    client, session = client_with(
        error(-1000, "server time unavailable", status=500),
        [
            {
                "rateLimitType": "ORDERS",
                "interval": "SECOND",
                "intervalNum": 10,
                "limit": 300,
            }
        ],
    )
    client._session = FakeSyncSession([FakeSyncResponse(exchange_info())])

    await client.initialize()

    assert [request["url"].rsplit("/fapi", 1)[-1] for request in session.requests] == [
        "/v1/time",
        "/v1/rateLimit/order",
    ]
    assert client.rate_limiter is not None


async def test_timestamp_rejection_does_not_retry_an_order_write() -> None:
    client, session = with_instruments_client(
        error(-1021, "Timestamp for this request is outside of the recvWindow.")
    )

    with pytest.raises(DefinitiveOrderRejection) as caught:
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            1.0,
            price=20_000,
        )

    assert caught.value.code == -1021
    assert len(session.requests) == 1
    assert session.requests[0]["url"].endswith("/fapi/v1/order")


async def test_unknown_server_failure_is_an_ambiguous_submission() -> None:
    client, session = with_instruments_client(
        error(-1000, "An unknown error occurred.", status=500)
    )

    with pytest.raises(AmbiguousOrderSubmission) as caught:
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            1.0,
            price=20_000,
        )

    assert caught.value.code == -1000
    assert len(session.requests) == 1
    assert session.requests[0]["url"].endswith("/fapi/v1/order")


async def test_second_timestamp_rejection_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = client_with(
        error(-1021, "timestamp outside recvWindow"),
        {"serverTime": 1_006_200},
        error(-1021, "timestamp still outside recvWindow"),
    )
    local_times = itertools.count(1_000_000, 100)
    monkeypatch.setattr(client, "_local_time_ms", lambda: next(local_times))

    with pytest.raises(BinanceAPIError) as caught:
        await client.get_positions()

    assert caught.value.code == -1021
    assert len(session.requests) == 3


async def test_timestamp_replay_is_final_after_a_connection_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ConnectionFailure(FakeResponse):
        async def __aenter__(self) -> FakeResponse:
            raise ClientConnectionError("connection lost after timestamp recovery")

    client, session = client_with(
        error(-1021, "timestamp outside recvWindow"),
        {"serverTime": 1_006_200},
        ConnectionFailure({}),
        [position_row()],
    )
    local_times = itertools.count(1_000_000, 100)
    monkeypatch.setattr(client, "_local_time_ms", lambda: next(local_times))

    with pytest.raises(ClientConnectionError):
        await client.get_positions()

    assert len(session.requests) == 3


async def test_shared_failed_time_sync_does_not_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = client_with(
        error(-1021, "timestamp outside recvWindow"),
        [position_row()],
    )

    seen_generations: list[int | None] = []

    async def shared_failure(*, expected_generation: int | None = None) -> bool:
        seen_generations.append(expected_generation)
        return False

    monkeypatch.setattr(client, "_sync_server_time", shared_failure)

    with pytest.raises(BinanceAPIError) as caught:
        await client.get_positions()

    assert caught.value.code == -1021
    assert len(session.requests) == 1
    assert seen_generations == [0]


async def test_failed_time_sync_surfaces_the_timestamp_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = client_with(
        error(-1021, "timestamp outside recvWindow"),
        error(-1000, "server time unavailable", status=500),
    )
    local_times = iter((1_000_000, 1_000_100))
    monkeypatch.setattr(client, "_local_time_ms", lambda: next(local_times))

    with pytest.raises(BinanceAPIError) as caught:
        await client.get_positions()

    assert caught.value.code == -1021
    assert len(session.requests) == 2


async def test_server_time_probe_is_not_retried_inside_midpoint_measurement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = client_with(
        error(-1021, "timestamp outside recvWindow"),
        error(-1003, "server time probe was rate limited"),
        {"serverTime": 1_006_200},
        [position_row()],
    )
    local_times = iter((1_000_000, 1_000_100))
    monkeypatch.setattr(client, "_local_time_ms", lambda: next(local_times))

    with pytest.raises(BinanceAPIError) as caught:
        await client.get_positions()

    assert caught.value.code == -1021
    assert len(session.requests) == 2
    assert session.remaining == 2


async def test_concurrent_timestamp_failures_share_one_server_time_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = client_with({"serverTime": 1_006_200})
    local_times = iter((1_000_100, 1_000_200))
    monkeypatch.setattr(client, "_local_time_ms", lambda: next(local_times))

    results = await asyncio.gather(
        client._sync_server_time(expected_generation=0),
        client._sync_server_time(expected_generation=0),
    )

    assert results == [True, True]
    assert len(session.requests) == 1
    assert session.requests[0]["url"].endswith("/fapi/v1/time")


async def test_concurrent_failed_time_sync_shares_the_failed_result() -> None:
    client, session = client_with(error(-1000, "server time unavailable", status=500))

    results = await asyncio.gather(
        client._sync_server_time(expected_generation=0),
        client._sync_server_time(expected_generation=0),
        return_exceptions=True,
    )

    assert isinstance(results[0], BinanceAPIError)
    assert results[1] is False
    assert len(session.requests) == 1


async def test_timestamp_recovery_uses_the_generation_of_the_rejected_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = client_with(
        error(-1008, "server throttled"),
        error(-1021, "timestamp outside recvWindow"),
        {"serverTime": 1_006_200},
        [position_row()],
    )
    local_times = iter((1_000_000, 1_000_100, 1_000_200, 1_000_300, 1_000_400))
    monkeypatch.setattr(client, "_local_time_ms", lambda: next(local_times))

    async def complete_concurrent_sync(_seconds: float) -> None:
        client._time_offset_ms = 50
        client._time_sync_generation += 1

    monkeypatch.setattr(
        "ohlryn.live.exchange.binance._rest.asyncio.sleep", complete_concurrent_sync
    )

    (position,) = await client.get_positions()

    assert position.symbol == "BTCUSDT"
    assert [request["url"].rsplit("/fapi", 1)[-1] for request in session.requests] == [
        "/v3/positionRisk",
        "/v3/positionRisk",
        "/v1/time",
        "/v3/positionRisk",
    ]


async def test_the_venues_own_usage_counters_are_kept() -> None:
    """Weight headers are how an operator sees a ban coming."""

    from _live_fixtures import FakeResponse

    client, _ = client_with(FakeResponse([position_row()], headers={"X-MBX-USED-WEIGHT-1M": "42"}))

    await client.get_positions()

    assert client.last_rate_limit_headers == {"X-MBX-USED-WEIGHT-1M": "42"}


# ---------------------------------------------------------------------------
# Windows and paging: the limits the venue does not enforce loudly
# ---------------------------------------------------------------------------


async def test_a_long_history_is_split_into_windows_the_venue_accepts() -> None:
    """Over seven days the venue truncates rather than refusing."""

    start = datetime(2025, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=20)
    # Each window reads its orders, then the algo orders that fired in it.
    client, session = client_with([], [], [], [], [], [])

    await client.get_orders("BTC/USDT:USDT", start_date=start, end_date=end)

    assert len(session.requests) == 6
    for request in session.requests:
        span = request["params"]["endTime"] - request["params"]["startTime"]
        assert span < timedelta(days=7).total_seconds() * 1000


async def test_windows_do_not_overlap_or_leave_a_gap() -> None:
    start = datetime(2025, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=20)
    client, session = client_with([], [], [], [], [], [])

    await client.get_orders("BTC/USDT:USDT", start_date=start, end_date=end)

    bounds = [
        (r["params"]["startTime"], r["params"]["endTime"])
        for r in session.requests
        if r["url"].endswith("/allOrders")
    ]
    assert len(bounds) > 1
    for (_, previous_end), (next_start, _) in zip(bounds, bounds[1:], strict=False):
        assert next_start == previous_end + 1


async def test_windowed_fill_collection_pages_by_id_not_by_time() -> None:
    """``fromId`` cannot be sent with ``startTime`` or ``endTime``.

    The documentation says so outright, and sending both is refused, so the
    first page is asked by time and every page after it by id alone.
    """

    first_page = [user_trade(trade_id=i) for i in range(1, 1001)]
    # ``fromId`` is inclusive, so the venue repeats trade 1000 on page two.
    # A fixture that started page two at 1001 would let a missing dedup pass.
    client, session = client_with(
        first_page, [user_trade(trade_id=1000), user_trade(trade_id=1001)]
    )

    fills = await client.get_executions_window(
        "BTC/USDT:USDT",
        datetime(2025, 1, 1, tzinfo=UTC),
        datetime(2025, 1, 5, tzinfo=UTC),
    )

    assert len(fills) == 1001
    second_params = session.params_at(1)
    assert second_params["fromId"] == 1000
    assert "startTime" not in second_params
    assert "endTime" not in second_params


async def test_orders_are_rebuilt_from_fills_when_the_order_read_is_refused() -> None:
    """``allOrders`` answers ``-1000`` for some symbols; the fills survive."""

    client, _ = client_with(
        error(-1000, "An unknown error occurred while processing the request."),
        [
            user_trade(trade_id=1, order_id="7", qty="0.5", price="20000"),
            user_trade(trade_id=2, order_id="7", qty="0.5", price="20100"),
        ],
        [],
    )

    orders = await client.get_orders(
        "BTC/USDT:USDT",
        start_date=datetime(2025, 1, 1, tzinfo=UTC),
        end_date=datetime(2025, 1, 2, tzinfo=UTC),
    )

    (order,) = orders
    assert order.order_id == "7"
    assert order.exec_qty == pytest.approx(1.0)
    assert order.avg_price == pytest.approx(20050.0)
    # A fill row names no client id: who placed it cannot be said.
    assert not order.authorship_known


async def test_an_order_a_fired_algo_order_placed_names_that_algo_order() -> None:
    """A triggered conditional order is a separate order under the venue's own client id.

    Binance's ``actualOrderId`` is "orderId if triggered" (Query Algo Order), so
    the fired order of an Ohlryn stop carries the stop's client id as its parent.
    """

    stop = "oh1_" + "s" * 32
    client, session = client_with(
        [
            order_row(
                order_id="9001", clientOrderId="venue-child", avg_price="19000", cum_quote="19000"
            ),
            order_row(
                order_id="9002", clientOrderId="web_8f2c1d", avg_price="19000", cum_quote="19000"
            ),
        ],
        [
            {"algoId": 77, "clientAlgoId": stop, "actualOrderId": "9001", "algoStatus": "FINISHED"},
            {"algoId": 78, "clientAlgoId": "web_other", "actualOrderId": "", "algoStatus": "NEW"},
        ],
    )

    orders = await client.get_orders("BTC/USDT:USDT", *_A_DAY)

    by_id = {order.order_id: order for order in orders}
    assert by_id["9001"].parent_client_order_id == stop
    assert by_id["9002"].parent_client_order_id == ""
    assert all(order.authorship_known for order in orders)
    assert session.requests[1]["url"].endswith("/fapi/v1/allAlgoOrders")
    assert session.params_at(1)["limit"] == 1000
    # A stop placed days before the window can fire inside it: its parent is
    # looked for over the longest span the venue serves, back from the window's end.
    algo, orders = session.params_at(1), session.params_at(0)
    assert algo["endTime"] == orders["endTime"]
    assert algo["startTime"] == orders["endTime"] - MAX_QUERY_WINDOW_MS


@pytest.mark.parametrize(
    "algo_answer",
    [
        error(-1000, "An unknown error occurred while processing the request."),
        [{"algoId": n, "clientAlgoId": f"c{n}", "actualOrderId": ""} for n in range(1000)],
    ],
    ids=["refused", "a full page"],
)
async def test_orders_whose_fired_parents_cannot_all_be_read_have_no_known_author(
    algo_answer,
) -> None:
    client, _ = client_with(
        [
            order_row(
                order_id="9001", clientOrderId="venue-child", avg_price="19000", cum_quote="19000"
            )
        ],
        algo_answer,
    )

    (order,) = await client.get_orders("BTC/USDT:USDT", *_A_DAY)

    assert not order.authorship_known


async def test_completing_a_liquidation_from_its_fills_keeps_it_the_venues() -> None:
    """Only the fill figures come from the trades; who placed the order stays."""

    client, _ = client_with(
        [order_row(order_id="5", status="FILLED", executed_qty="1.0", type="LIQUIDATION")],
        [user_trade(trade_id=1, order_id="5", qty="1.0", price="20000")],
        [],
    )

    (order,) = await client.get_orders("BTC/USDT:USDT", *_A_DAY)

    assert order.created_by == "LIQUIDATION"
    assert order.avg_price == pytest.approx(20000.0)


# ---------------------------------------------------------------------------
# Funding: an observed cost, signed as a ledger reads
# ---------------------------------------------------------------------------


async def test_funding_received_is_a_negative_cost() -> None:
    """Binance signs funding as income; a cost ledger signs it the other way."""

    client, _ = client_with([funding_income(income="1.5")])

    (event,) = await client.get_funding_fee_events(
        "BTC/USDT:USDT",
        datetime(2025, 1, 1, tzinfo=UTC),
        datetime(2025, 1, 2, tzinfo=UTC),
    )

    assert isinstance(event, ObservedCostEvent)
    assert event.amount == pytest.approx(-1.5)
    assert event.event_type == "funding_fee"
    assert event.exchange == "binance"


async def test_funding_paid_is_a_positive_cost() -> None:
    client, _ = client_with([funding_income(income="-2.25")])

    (event,) = await client.get_funding_fee_events(
        "BTC/USDT:USDT",
        datetime(2025, 1, 1, tzinfo=UTC),
        datetime(2025, 1, 2, tzinfo=UTC),
    )

    assert event.amount == pytest.approx(2.25)


async def test_an_observed_cost_carries_no_account_and_no_raw_payload() -> None:
    """The public fact is the charge, not who was charged or the row it came in.

    An account identifier is a deployment's secret and the raw row is the
    venue's private shape; putting either in a public value publishes it.
    """

    client, _ = client_with([funding_income()])

    (event,) = await client.get_funding_fee_events(
        "BTC/USDT:USDT",
        datetime(2025, 1, 1, tzinfo=UTC),
        datetime(2025, 1, 2, tzinfo=UTC),
    )

    fields = set(ObservedCostEvent.__dataclass_fields__)
    assert "account" not in fields
    assert "raw" not in fields
    assert not hasattr(event, "raw")


async def test_the_funding_ledger_pages_forward_until_it_is_exhausted() -> None:
    """The current income contract advances with its explicit page number."""

    first_row_ms = int(datetime(2025, 1, 2, tzinfo=UTC).timestamp() * 1000)
    full_page = [funding_income(time_ms=first_row_ms + i) for i in range(1000)]
    last_row_ms = int(datetime(2025, 6, 1, tzinfo=UTC).timestamp() * 1000)
    client, session = client_with(full_page, [funding_income(time_ms=last_row_ms)])

    events = await client.get_funding_fee_events(
        "BTC/USDT:USDT",
        datetime(2025, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 1, tzinfo=UTC),
    )

    assert len(events) == 1001
    assert session.params_at(0)["page"] == 1
    assert session.params_at(1)["page"] == 2
    assert session.params_at(1)["startTime"] == session.params_at(0)["startTime"]


async def test_the_account_wide_ledger_asks_without_a_symbol() -> None:
    """One weighted call for every pair, rather than that weight per pair."""

    client, session = client_with([funding_income()])

    await client.get_account_funding_fee_events(
        datetime(2025, 1, 1, tzinfo=UTC), datetime(2025, 1, 2, tzinfo=UTC)
    )

    assert "symbol" not in session.params_at(0)


async def test_account_cash_flows_distinguish_futures_wallet_in_and_out() -> None:
    client, session = client_with(
        [
            {
                "symbol": "",
                "incomeType": "TRANSFER",
                "income": "250.5",
                "asset": "USDT",
                "time": 1_735_689_600_000,
                "tranId": 11,
            },
            {
                "symbol": "",
                "incomeType": "TRANSFER",
                "income": "-40",
                "asset": "USDT",
                "time": 1_735_689_601_000,
                "tranId": 12,
            },
        ]
    )

    flows = await client.get_account_cash_flows(*_A_DAY)

    assert [(flow.kind.value, flow.amount) for flow in flows] == [
        ("deposit", 250.5),
        ("withdrawal", 40.0),
    ]
    assert session.params_at(0)["incomeType"] == "TRANSFER"
    assert not hasattr(flows[0], "raw")


# ---------------------------------------------------------------------------
# Capabilities the venue does not have
# ---------------------------------------------------------------------------


async def test_an_unsupported_ledger_read_refuses_rather_than_reporting_nothing() -> None:
    """An empty list would say "this venue charged nothing", which is a lie."""

    class VenueWithoutALedger(BinanceFuturesClient):
        pass

    client = VenueWithoutALedger(api_key=Secret("k"), secret_key=Secret("s"))
    # Reach the base implementation, which is what a venue lacking the
    # capability would inherit.
    with pytest.raises(UnsupportedOperation):
        await super(BinanceFuturesClient, client).get_funding_fee_events(
            "BTC/USDT:USDT",
            datetime(2025, 1, 1, tzinfo=UTC),
            datetime(2025, 1, 2, tzinfo=UTC),
        )


async def test_an_unknown_maximum_leverage_is_none_so_entry_is_not_blocked() -> None:
    """A failed bracket read must not look like "this pair allows none"."""

    client, _ = client_with(
        error(-1003), error(-1003), error(-1003), error(-1003), error(-1003), error(-1003)
    )

    assert await client.get_max_leverage("BTC/USDT:USDT") is None


async def test_a_failed_bracket_read_is_not_cached() -> None:
    """Caching a failure would keep every pair unknown for the process's life."""

    client, _ = client_with(error(-1121, "Invalid symbol."))

    assert await client.get_max_leverage("BTC/USDT:USDT") is None
    assert client._max_leverage_cache is None


async def test_the_bracket_table_is_fetched_once_for_every_symbol() -> None:
    """Asking per pair spends IP weight the live account shares."""

    client, session = client_with(
        [
            {"symbol": "BTCUSDT", "brackets": [{"initialLeverage": 125}]},
            {"symbol": "ETHUSDT", "brackets": [{"initialLeverage": 100}]},
        ]
    )

    assert await client.get_max_leverage("BTC/USDT:USDT") == 125
    assert await client.get_max_leverage("ETH/USDT:USDT") == 100
    assert len(session.requests) == 1


# ---------------------------------------------------------------------------
# Balance
# ---------------------------------------------------------------------------


async def test_committed_margin_is_derived_from_equity_and_availability() -> None:
    """Binance's available balance already includes unrealized PnL."""

    client, _ = client_with(
        [
            {
                "asset": "USDT",
                "balance": "1000",
                "crossUnPnl": "100",
                "availableBalance": "800",
            },
            {"asset": "BNB", "balance": "5", "crossUnPnl": "0", "availableBalance": "5"},
        ]
    )

    balances = await client.get_balance()

    assert set(balances) == {"USDT", "BNB"}
    usdt = balances["USDT"]
    assert usdt.total_equity == pytest.approx(1100.0)
    assert usdt.total == pytest.approx(1000.0)
    assert usdt.free == pytest.approx(800.0)
    assert usdt.used == pytest.approx(300.0)
    assert balances["BNB"].total == pytest.approx(5.0)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def with_instruments_client(*responses):
    """An initialized client that knows BTCUSDT's constraints, for order tests.

    Standing in for ``initialize()``: without a rate limiter the order path
    initializes lazily, which would spend the queued responses on bootstrap
    rather than on the behaviour under test.
    """

    client, session = client_with(*responses)
    with_instruments(client, exchange_info())
    client.rate_limiter = AsyncRateLimiter(max_calls=300, period=10.0)
    return client, session


def test_exchange_info_is_exposed_as_a_canonical_catalog_snapshot() -> None:
    client, _ = client_with()
    payload = exchange_info()
    payload["symbols"][0].update(
        {
            "baseAsset": "BTC",
            "quoteAsset": "USDT",
            "orderTypes": ["LIMIT", "MARKET", "A_FUTURE_TYPE"],
            "timeInForce": ["GTC", "IOC", "A_FUTURE_TIF"],
        }
    )
    with_instruments(client, payload)

    snapshot = client.get_instrument_catalog()

    assert [entry.instrument_id for entry in snapshot.entries] == ["BTC/USDT:USDT"]
    assert snapshot.entries[0].status == "trading"
    assert snapshot.entries[0].order_types == frozenset({OrderType.LIMIT, OrderType.MARKET})
    assert snapshot.entries[0].time_in_force == frozenset({TimeInForce.GTC, TimeInForce.IOC})
    spec = snapshot.entries[0].instrument_spec()
    assert spec is not None
    assert (spec.currency, spec.settlement_currency, spec.instrument_type, spec.multiplier) == (
        "BTC",
        "USDT",
        "perpetual",
        1,
    )


def test_a_dated_contract_does_not_claim_the_perpetual_identity() -> None:
    """Binance lists quarterlies beside the perpetual on the same pair.

    ``BTCUSDT`` and ``BTCUSDT_260925`` report the same base and quote, so an
    identity spelled from those alone puts two instruments under
    ``BTC/USDT:USDT`` and the snapshot refuses the whole catalog -- every
    unrelated instrument with it, which is how a bot resolving a dynamic
    universe loses its venue over a contract it never trades.
    """

    client, _ = client_with()
    payload = exchange_info()
    payload["symbols"][0].update({"baseAsset": "BTC", "quoteAsset": "USDT"})
    quarterly = exchange_info(symbol="BTCUSDT_260925", contract_type="CURRENT_QUARTER")
    quarterly["symbols"][0].update({"baseAsset": "BTC", "quoteAsset": "USDT"})
    payload["symbols"].extend(quarterly["symbols"])
    with_instruments(client, payload)

    snapshot = client.get_instrument_catalog()

    assert [entry.instrument_id for entry in snapshot.entries] == [
        "BTC/USDT:USDT",
        "BTC/USDT:USDT-260925",
    ]
    assert [entry.contract for entry in snapshot.entries] == ["perpetual", "current_quarter"]


async def test_orders_missing_their_fill_figures_are_completed_in_one_extra_call() -> None:
    """``allOrders`` can report filled orders with no average price.

    The fills are recoverable, but asking per order does not scale to a long
    history — so one windowed read covers every incomplete order in the window.
    """

    client, session = client_with(
        [
            order_row(order_id="1", status="FILLED", executed_qty="1.0"),
            order_row(order_id="2", status="FILLED", executed_qty="2.0"),
        ],
        [
            user_trade(trade_id=1, order_id="1", qty="1.0", price="20000"),
            user_trade(trade_id=2, order_id="2", qty="2.0", price="21000"),
        ],
        [],
    )

    orders = await client.get_orders(
        "BTC/USDT:USDT",
        start_date=datetime(2025, 1, 1, tzinfo=UTC),
        end_date=datetime(2025, 1, 2, tzinfo=UTC),
    )

    by_id = {order.order_id: order for order in orders}
    assert by_id["1"].avg_price == pytest.approx(20000.0)
    assert by_id["2"].avg_price == pytest.approx(21000.0)
    # One allOrders read plus one userTrades read, not one read per order
    # (and the window's one allAlgoOrders read).
    assert len(session.requests) == 3


async def test_completing_an_order_keeps_its_own_identity_and_type() -> None:
    """Only the fill figures come from the trades; the order stays itself."""

    client, _ = client_with(
        [order_row(order_id="9", status="FILLED", executed_qty="1.0", type="LIMIT")],
        [user_trade(trade_id=1, order_id="9", qty="1.0", price="20000")],
    )

    (order,) = await client.get_orders(
        "BTC/USDT:USDT",
        start_date=datetime(2025, 1, 1, tzinfo=UTC),
        end_date=datetime(2025, 1, 2, tzinfo=UTC),
    )

    assert order.client_order_id == "client-9"
    assert order.type is OrderType.LIMIT
    assert order.price == pytest.approx(20000.0)
    assert order.avg_price == pytest.approx(20000.0)


async def test_an_acknowledgement_that_already_has_its_fill_price_is_believed() -> None:
    """A complete acknowledgement needs no follow-up read.

    Asking anyway spends weight on every order and risks overwriting good
    figures with a read that raced the fill.
    """

    client, session = with_instruments_client(
        order_row(status="FILLED", executed_qty="1.0", avg_price="20050", cum_quote="20050")
    )

    order = await client.create_order("BTC/USDT:USDT", "buy", "limit", 1.0, price=20000)

    assert order.avg_price == pytest.approx(20050.0)
    assert len(session.requests) == 1


async def test_create_order_translates_neutral_post_only_to_binance_gtx() -> None:
    client, session = with_instruments_client(
        order_row(status="NEW", executed_qty="0", timeInForce="GTX")
    )

    order = await client.create_order(
        "BTC/USDT:USDT",
        "buy",
        "limit",
        1.0,
        price=20000,
        params={"timeInForce": TimeInForce.POST_ONLY},
    )

    assert session.params_at(0)["timeInForce"] == "GTX"
    assert order.time_in_force is TimeInForce.POST_ONLY


async def test_create_order_rejects_an_invalid_client_id_before_transport() -> None:
    client, session = with_instruments_client()

    with pytest.raises(InvalidClientOrderIdentity, match="newClientOrderId"):
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            1.0,
            client_order_id="x" * 37,
            price=20_000,
        )

    assert session.requests == []


async def test_create_order_validates_a_client_id_supplied_through_params() -> None:
    client, session = with_instruments_client()

    with pytest.raises(ValueError, match="newClientOrderId"):
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            1.0,
            price=20_000,
            params={"newClientOrderId": "x" * 37},
        )

    assert session.requests == []


async def test_params_cannot_replace_the_owned_client_id_with_another_valid_id() -> None:
    client, session = with_instruments_client()

    with pytest.raises(ValueError, match="newClientOrderId"):
        await client.create_order(
            "BTC/USDT:USDT",
            "buy",
            "limit",
            1.0,
            client_order_id="owned-id",
            price=20_000,
            params={"newClientOrderId": "different-valid-id"},
        )

    assert session.requests == []


async def test_conditional_order_uses_and_echoes_the_owned_client_algo_id() -> None:
    client_id = "oh1_" + "a" * 32
    client, session = with_instruments_client(
        {"algoId": 77, "clientAlgoId": client_id, "algoStatus": "NEW"}
    )

    order = await client.create_order(
        "BTC/USDT:USDT",
        "sell",
        "stop_market",
        1.0,
        client_order_id=client_id,
        price=19_000,
        reduce_only=True,
    )

    assert session.requests[0]["url"].endswith("/fapi/v1/algoOrder")
    assert session.params_at(0)["clientAlgoId"] == client_id
    assert "newClientOrderId" not in session.params_at(0)
    assert order.client_order_id == client_id


@pytest.mark.parametrize(
    ("side", "order_type", "trigger_price"),
    [
        pytest.param("buy", "stop_market", 21_000, id="short-stop-loss"),
        pytest.param("sell", "stop_market", 19_000, id="long-stop-loss"),
        pytest.param("buy", "take_profit_market", 19_000, id="short-take-profit"),
        pytest.param("sell", "take_profit_market", 21_000, id="long-take-profit"),
    ],
)
async def test_conditional_market_order_sends_its_trigger_price_to_the_algo_endpoint(
    side: str,
    order_type: str,
    trigger_price: int,
) -> None:
    client_id = f"oh1_{side}_{order_type}"
    client, session = with_instruments_client(
        {"algoId": 78, "clientAlgoId": client_id, "algoStatus": "NEW"}
    )

    await client.create_order(
        "BTC/USDT:USDT",
        side,
        order_type,
        1.0,
        client_order_id=client_id,
        price=trigger_price,
        reduce_only=True,
    )

    assert session.requests[0]["url"].endswith("/fapi/v1/algoOrder")
    assert session.params_at(0)["type"] == order_type.upper()
    assert session.params_at(0)["triggerPrice"] == f"{trigger_price:.2f}"


@pytest.mark.parametrize(
    "acknowledgement",
    [
        {"algoId": 77},
        {"algoId": 77, "clientAlgoId": "different-valid-id"},
        {"clientAlgoId": "oh1_" + "a" * 32},
    ],
    ids=["missing-client-id", "different-client-id", "missing-algo-id"],
)
async def test_conditional_order_rejects_an_ack_that_does_not_prove_ownership(
    acknowledgement: dict,
) -> None:
    client_id = "oh1_" + "a" * 32
    client, session = with_instruments_client(acknowledgement)

    with pytest.raises(AmbiguousOrderSubmission, match="acknowledgement"):
        await client.create_order(
            "BTC/USDT:USDT",
            "sell",
            "stop_market",
            1.0,
            client_order_id=client_id,
            price=19_000,
            reduce_only=True,
        )

    assert len(session.requests) == 1


async def test_conditional_cancel_sends_only_the_algo_identity_as_a_business_parameter() -> None:
    client, session = client_with({"algoId": 77})

    await client.cancel_algo_order("BTC/USDT:USDT", "77")

    assert session.requests[0]["url"].endswith("/fapi/v1/algoOrder")
    assert set(session.params_at(0)) - {"timestamp", "recvWindow", "signature"} == {"algoId"}
    assert str(session.params_at(0)["algoId"]) == "77"


@pytest.mark.parametrize("operation", ["query", "cancel"])
async def test_order_lookup_rejects_an_invalid_client_id_before_transport(
    operation: str,
) -> None:
    client, session = client_with()

    with pytest.raises(ValueError, match="origClientOrderId"):
        if operation == "query":
            await client.get_order("BTC/USDT:USDT", client_order_id="x" * 37)
        else:
            await client.cancel_order("BTC/USDT:USDT", client_order_id="x" * 37)

    assert session.requests == []


async def test_cancel_by_venue_id_does_not_revalidate_an_unused_legacy_client_id() -> None:
    client, session = client_with({"orderId": 1})

    await client.cancel_order("BTC/USDT:USDT", order_id="1", client_order_id="x" * 37)

    assert session.params_at(0)["orderId"] == 1
    assert "origClientOrderId" not in session.params_at(0)


async def test_order_lookup_falls_back_to_the_algo_endpoint_by_owned_client_id() -> None:
    client_id = "oh1_" + "b" * 32
    client, session = client_with(
        error(-2013, "ordinary order not found"),
        {
            "algoId": 77,
            "clientAlgoId": client_id,
            "symbol": "BTCUSDT",
            "algoStatus": "NEW",
            "orderType": "STOP_MARKET",
            "side": "SELL",
            "positionSide": "BOTH",
            "triggerPrice": "19000",
            "quantity": "1",
            "updateTime": 1_700_000_000_000,
        },
    )

    order = await client.get_order("BTC/USDT:USDT", order_id="77", client_order_id=client_id)

    assert order is not None
    assert order.order_id == "77"
    assert order.client_order_id == client_id
    assert order.type is OrderType.STOP_MARKET
    assert order.status is OrderStatus.PENDING
    assert [request["url"].rsplit("/", 1)[-1] for request in session.requests] == [
        "order",
        "algoOrder",
    ]
    assert session.params_at(0)["origClientOrderId"] == client_id
    assert session.params_at(1)["clientAlgoId"] == client_id
    assert set(session.params_at(1)) - {"timestamp", "recvWindow", "signature"} == {"clientAlgoId"}


@pytest.mark.parametrize(
    ("algo_status", "actual_qty", "expected"),
    [
        ("TRIGGERED", None, OrderStatus.PENDING),
        ("TRIGGERED", "0.4", OrderStatus.PARTIALLY_FILLED),
        ("TRIGGERED", "1", OrderStatus.FILLED),
        ("FINISHED", "0.4", OrderStatus.PARTIALLY_FILLED),
        ("FINISHED", "1", OrderStatus.FILLED),
        ("CANCELED", "0.4", OrderStatus.CANCELED),
        ("EXPIRED", None, OrderStatus.EXPIRED),
    ],
)
async def test_algo_polling_requires_fill_quantity_before_reporting_a_trigger_as_terminal(
    algo_status: str,
    actual_qty: str | None,
    expected: OrderStatus,
) -> None:
    client_id = "oh1_" + "d" * 32
    response = {
        "algoId": 77,
        "clientAlgoId": client_id,
        "symbol": "BTCUSDT",
        "algoStatus": algo_status,
        "orderType": "STOP_MARKET",
        "side": "SELL",
        "positionSide": "BOTH",
        "triggerPrice": "19000",
        "quantity": "1",
        "actualPrice": "19000" if actual_qty else "0",
        "updateTime": 1_700_000_000_000,
    }
    if actual_qty is not None:
        response["actualQty"] = actual_qty
    client, _ = client_with(error(-2013), response)

    order = await client.get_order("BTC/USDT:USDT", client_order_id=client_id)

    assert order is not None
    assert order.status is expected
    assert order.exec_qty == pytest.approx(float(actual_qty or 0))


async def test_finished_partial_algo_reconciles_the_actual_child_lifecycle() -> None:
    client_id = "oh1_" + "e" * 32
    client, session = client_with(
        error(-2013),
        {
            "algoId": 77,
            "clientAlgoId": client_id,
            "actualOrderId": 9001,
            "symbol": "BTCUSDT",
            "algoStatus": "FINISHED",
            "orderType": "STOP_MARKET",
            "side": "SELL",
            "positionSide": "BOTH",
            "triggerPrice": "19000",
            "quantity": "1",
            "actualQty": "0.4",
            "actualPrice": "19000",
            "updateTime": 1_700_000_000_000,
        },
        order_row(
            order_id="9001",
            clientOrderId="venue-child",
            status="CANCELED",
            type="MARKET",
            side="SELL",
            origQty="1",
            executed_qty="0.4",
            avg_price="19000",
            cum_quote="7600",
        ),
        [user_trade(trade_id=1, order_id="9001", price="19000", qty="0.4")],
    )

    order = await client.get_order("BTC/USDT:USDT", client_order_id=client_id)

    assert order is not None
    assert order.order_id == "77"
    assert order.client_order_id == client_id
    assert order.status is OrderStatus.CANCELED
    assert order.exec_qty == pytest.approx(0.4)
    assert order.conditional_triggered
    assert [request["url"].rsplit("/", 1)[-1] for request in session.requests] == [
        "order",
        "algoOrder",
        "order",
        "userTrades",
    ]
    assert session.params_at(2)["symbol"] == "BTCUSDT"
    assert session.params_at(2)["orderId"] == 9001


async def test_triggered_algo_poll_preserves_trigger_state_while_child_is_partial() -> None:
    client_id = "oh1_" + "f" * 32
    client, _ = client_with(
        error(-2013),
        {
            "algoId": 77,
            "clientAlgoId": client_id,
            "actualOrderId": 9001,
            "symbol": "BTCUSDT",
            "algoStatus": "FINISHED",
            "orderType": "STOP_MARKET",
            "side": "SELL",
            "positionSide": "BOTH",
            "triggerPrice": "19000",
            "quantity": "1",
            "actualQty": "0.4",
            "actualPrice": "19000",
            "updateTime": 1_700_000_000_000,
        },
        order_row(
            order_id="9001",
            clientOrderId="venue-child",
            status="PARTIALLY_FILLED",
            type="MARKET",
            side="SELL",
            origQty="1",
            executed_qty="0.4",
            avg_price="19000",
            cum_quote="7600",
        ),
        [user_trade(order_id="9001", price="19000", qty="0.4")],
    )

    order = await client.get_order("BTC/USDT:USDT", client_order_id=client_id)

    assert order is not None
    assert order.status is OrderStatus.PARTIALLY_FILLED
    assert order.exec_qty == pytest.approx(0.4)
    assert order.conditional_triggered


async def test_reading_one_order_always_asks_for_its_fills() -> None:
    """Legacy average fields are not a substitute for the fee-bearing fills.

    ``avgPrice`` says what it filled at but not what it cost, and commission is
    only on the trades.
    """

    client, session = client_with(
        order_row(status="FILLED", executed_qty="1.0", avg_price="20050", cum_quote="20050"),
        [user_trade(trade_id=1, qty="1.0", price="20050", commission="0.8")],
    )

    order = await client.get_order("BTC/USDT:USDT", order_id="1")

    assert order is not None
    assert order.commission == pytest.approx(0.8)
    assert len(session.requests) == 2


async def test_an_order_the_venue_says_filled_with_no_fills_is_an_error() -> None:
    """Silently reporting a filled order with no fills would price it at zero."""

    client, _ = client_with(
        order_row(status="FILLED", executed_qty="1.0"),
        [],
    )

    with pytest.raises(BinanceAPIError, match="no fills"):
        await client.get_order("BTC/USDT:USDT", order_id="1")


# ---------------------------------------------------------------------------
# Account settings: which refusals mean "already done"
# ---------------------------------------------------------------------------


async def test_leverage_that_cannot_change_because_of_open_orders_is_tolerated() -> None:
    """Not changing leverage is not the same as failing to trade.

    Raising here would abort an entry over a setting the account may already
    be at.
    """

    client, _ = client_with(error(-4067, "Order's position side does not match."))

    await client.set_leverage("BTC/USDT:USDT", 10)


async def test_a_leverage_refusal_we_do_not_recognise_is_raised() -> None:
    """Swallowing every refusal would trade at whatever leverage was set."""

    client, _ = client_with(error(-4028, "Leverage 200 is not valid."))

    with pytest.raises(BinanceAPIError):
        await client.set_leverage("BTC/USDT:USDT", 200)


@pytest.mark.parametrize("code", [-4046, -4067])
async def test_a_margin_mode_already_in_effect_is_not_an_error(code: int) -> None:
    client, _ = client_with(error(code, "No need to change margin type."))

    await client.set_margin_mode("BTC/USDT:USDT", MarginMode.ISOLATED)


async def test_a_margin_mode_refusal_we_do_not_recognise_is_raised() -> None:
    client, _ = client_with(error(-4141, "Symbol is closed."))

    with pytest.raises(BinanceAPIError):
        await client.set_margin_mode("BTC/USDT:USDT", MarginMode.CROSS)


# ---------------------------------------------------------------------------
# Open orders: conditional orders live somewhere else
# ---------------------------------------------------------------------------


async def test_open_orders_include_the_conditional_ones() -> None:
    """A stop-loss resting on the exchange is on a separate endpoint.

    Reading only the ordinary endpoint reports an unprotected position as
    protected.
    """

    client, _ = client_with(
        [order_row(order_id="1", status="NEW", executed_qty="0")],
        {
            "orders": [
                {
                    "algoId": "77",
                    "clientAlgoId": "oh1_" + "c" * 32,
                    "symbol": "BTCUSDT",
                    "side": "SELL",
                    "orderType": "STOP_MARKET",
                    "triggerPrice": "18000",
                    "quantity": "1.0",
                }
            ]
        },
    )

    orders = await client.get_open_orders("BTC/USDT:USDT")

    assert {order.order_id for order in orders} == {"1", "77"}
    conditional = next(order for order in orders if order.order_id == "77")
    assert conditional.client_order_id == "oh1_" + "c" * 32


async def test_ordinary_open_orders_survive_a_failed_conditional_read() -> None:
    """Losing the orders we did read would be worse than missing the algo ones."""

    client, _ = client_with(
        [order_row(order_id="1", status="NEW", executed_qty="0")],
        error(-1121, "Invalid symbol."),
    )

    orders = await client.get_open_orders("BTC/USDT:USDT")

    assert [order.order_id for order in orders] == ["1"]


# ---------------------------------------------------------------------------
# Placing an order
# ---------------------------------------------------------------------------


async def test_an_amount_that_rounds_away_to_nothing_is_refused() -> None:
    """Sending zero quantity is refused by the venue anyway, after the round trip."""

    client, _ = with_instruments_client()

    with pytest.raises(ValueError, match="rounds to zero"):
        await client.create_order("BTC/USDT:USDT", "buy", "market", 0.0000001)


async def test_a_limit_order_without_a_price_is_refused() -> None:
    client, _ = with_instruments_client()

    with pytest.raises(ValueError, match="price is required"):
        await client.create_order("BTC/USDT:USDT", "buy", "limit", 1.0)


async def test_cancelling_without_either_id_is_refused() -> None:
    """Cancelling "some order" is not a thing to guess at."""

    client, _ = client_with()

    with pytest.raises(ValueError, match="order_id or client_order_id"):
        await client.cancel_order("BTC/USDT:USDT")


async def test_a_refusal_that_never_clears_eventually_gives_up() -> None:
    """Retrying forever would hang a caller on a venue that stays angry.

    Six attempts: the first, plus five retries.
    """

    client, session = client_with(*[error(-1008) for _ in range(6)])

    with pytest.raises(BinanceAPIError) as caught:
        await client.get_positions()

    assert caught.value.code == -1008
    assert len(session.requests) == 6


async def test_commission_ledger_rate_limit_refuses_once_for_low_priority_defer() -> None:
    client, session = client_with(error(-1003), [])

    with pytest.raises(BinanceAPIError) as caught:
        await client.get_executions("BTC/USDT:USDT", "order-1")

    assert caught.value.code == -1003
    assert len(session.requests) == 1


async def test_order_execution_history_pages_by_trade_id_without_losing_the_boundary_fill() -> None:
    first_page = [user_trade(trade_id=index, order_id="7") for index in range(1, 1001)]
    client, session = client_with(
        first_page,
        [user_trade(trade_id=1000, order_id="7"), user_trade(trade_id=1001, order_id="7")],
    )

    fills = await client.get_executions("BTC/USDT:USDT", "7")

    assert len(fills) == 1001
    assert session.params_at(0)["fromId"] == 1
    assert str(session.params_at(1)["orderId"]) == "7"
    assert session.params_at(1)["fromId"] == 1000


async def test_a_transport_failure_is_retried_and_then_surfaced() -> None:
    """A connection that never comes back is not silently reported as empty."""

    import aiohttp

    class AlwaysDropping:
        def __init__(self) -> None:
            self.attempts = 0

        def request(self, *args: object, **kwargs: object):
            self.attempts += 1
            raise aiohttp.ClientError("connection reset")

        async def close(self) -> None:
            return None

    client = BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s"))
    session = AlwaysDropping()
    client.async_session = session

    with pytest.raises(aiohttp.ClientError):
        await client.get_positions()

    assert session.attempts == 6


async def test_a_repeated_boundary_fill_is_not_counted_twice() -> None:
    """``fromId`` is inclusive, so every page after the first repeats one fill.

    Counting it twice double-counts that fill's fee and quantity on every page
    boundary — silently, and worse the longer the history.
    """

    first_page = [user_trade(trade_id=i) for i in range(1, 1001)]
    client, _ = client_with(first_page, [user_trade(trade_id=1000)])

    fills = await client.get_executions_window(
        "BTC/USDT:USDT",
        datetime(2025, 1, 1, tzinfo=UTC),
        datetime(2025, 1, 5, tzinfo=UTC),
    )

    assert len(fills) == 1000
    assert len({fill.execution_id for fill in fills}) == 1000


async def test_windowed_fills_stop_at_the_window_even_while_paging_by_id() -> None:
    """Later pages cannot carry ``endTime``, so the window is enforced locally.

    Without it, a symbol with more than one page of fills keeps walking forward
    and attributes fills from after the window to the period being reconciled.
    """

    inside = int(datetime(2025, 1, 3, tzinfo=UTC).timestamp() * 1000)
    outside = int(datetime(2025, 2, 1, tzinfo=UTC).timestamp() * 1000)
    first_page = [user_trade(trade_id=i, time=inside) for i in range(1, 1001)]
    client, session = client_with(
        first_page,
        [user_trade(trade_id=1001, time=outside), user_trade(trade_id=1002, time=outside)],
    )

    fills = await client.get_executions_window(
        "BTC/USDT:USDT",
        datetime(2025, 1, 1, tzinfo=UTC),
        datetime(2025, 1, 5, tzinfo=UTC),
    )

    assert len(fills) == 1000
    assert "endTime" not in session.params_at(1)


async def test_the_funding_page_does_not_step_over_a_settlement_instant() -> None:
    """Funding settles every symbol at the same millisecond.

    A page boundary can land inside that run. Resuming one millisecond later
    would drop the rest of it for good, understating the cost this ledger
    exists to measure.
    """

    settled_at = int(datetime(2025, 1, 2, 8, tzinfo=UTC).timestamp() * 1000)
    earlier = settled_at - 60_000
    page_one = [funding_income(time_ms=earlier, symbol=f"S{i}") for i in range(998)]
    page_one += [funding_income(time_ms=settled_at, symbol="AAA")]
    page_one += [funding_income(time_ms=settled_at, symbol="BBB")]
    page_two = [
        funding_income(time_ms=settled_at, symbol="AAA"),
        funding_income(time_ms=settled_at, symbol="BBB"),
        funding_income(time_ms=settled_at, symbol="CCC"),
    ]
    client, session = client_with(page_one, page_two)

    events = await client.get_account_funding_fee_events(
        datetime(2025, 1, 1, tzinfo=UTC), datetime(2025, 1, 3, tzinfo=UTC)
    )

    assert session.params_at(1)["page"] == 2
    # The two rows the pages share are the same rows, not four charges.
    assert len(events) == 1001
    assert len({event.event_id for event in events}) == 1001


async def test_reported_times_are_timezone_aware_and_in_utc() -> None:
    """A naive timestamp cannot be compared with an aware one without raising.

    Every datetime crossing this interface is UTC-aware, so rows from different
    venues can be sorted and deduplicated together.
    """

    client, _ = client_with(
        [order_row(order_id="1", status="FILLED", executed_qty="1.0", avg_price="20000")],
        [],
        [funding_income()],
    )

    (order,) = await client.get_orders("BTC/USDT:USDT")
    assert order.updated_at.tzinfo is not None
    assert order.updated_at.utcoffset() == timedelta(0)

    (event,) = await client.get_funding_fee_events("BTC/USDT:USDT", *_A_DAY)
    assert event.event_time.tzinfo is not None
    assert event.event_time.utcoffset() == timedelta(0)


async def test_stuck_trade_cursor_fails_instead_of_returning_partial_history() -> None:
    """A stuck page is an incomplete history, not a successful shorter one."""

    stuck_page = [user_trade(trade_id=1) for _ in range(1000)]
    client, session = client_with(stuck_page, stuck_page, stuck_page)

    with pytest.raises(ValueError, match="cannot advance"):
        await asyncio.wait_for(
            client.get_executions_window(
                "BTC/USDT:USDT",
                datetime(2025, 1, 1, tzinfo=UTC),
                datetime(2025, 1, 5, tzinfo=UTC),
            ),
            timeout=5,
        )

    assert len(session.requests) == 2


async def test_income_pages_deduplicate_the_venue_unique_transaction_id() -> None:
    """The official contract makes tranId unique within one income type."""

    settled_at = int(datetime(2025, 1, 2, 8, tzinfo=UTC).timestamp() * 1000)
    later = settled_at + 60_000
    collide = {"tranId": "same-id-from-the-venue"}
    page_one = [funding_income(time_ms=settled_at, symbol=f"S{i}") for i in range(999)]
    page_one += [funding_income(time_ms=settled_at, symbol="AAA") | collide]
    page_two = [
        funding_income(time_ms=settled_at, symbol="AAA") | collide,
        funding_income(time_ms=later, symbol="BBB") | collide,
    ]
    client, _ = client_with(page_one, page_two)

    events = await client.get_account_funding_fee_events(
        datetime(2025, 1, 1, tzinfo=UTC), datetime(2025, 1, 3, tzinfo=UTC)
    )

    assert len(events) == 1000
    assert sum(1 for event in events if event.event_id == "same-id-from-the-venue") == 1


async def test_an_income_page_that_cannot_add_new_ids_stops_without_retrying_forever() -> None:
    """A broken venue page sequence cannot turn into a tight pagination loop."""

    settled_at = int(datetime(2025, 1, 2, 8, tzinfo=UTC).timestamp() * 1000)
    overflowing = [funding_income(time_ms=settled_at, symbol=f"S{i}") for i in range(1000)]
    client, session = client_with(overflowing, overflowing, overflowing)

    events = await asyncio.wait_for(
        client.get_account_funding_fee_events(
            datetime(2025, 1, 1, tzinfo=UTC), datetime(2025, 1, 3, tzinfo=UTC)
        ),
        timeout=5,
    )

    assert len(events) == 1000
    # Two reads, not more: page two proves that advancing adds no new rows.
    assert len(session.requests) == 2


async def test_strict_leverage_propagates_open_order_refusal():
    client, _ = client_with(error(-4067, "Open orders prevent leverage change"))
    with pytest.raises(BinanceAPIError):
        await client.set_leverage_strict("BTC/USDT:USDT", 5)


async def test_strict_leverage_requires_matching_venue_acknowledgement():
    client, session = client_with(
        {"symbol": "BTCUSDT", "leverage": 5, "maxNotionalValue": "100000"}
    )
    await client.set_leverage_strict("BTC/USDT:USDT", 5)
    assert session.params_at(0)["leverage"] == 5
    mismatched, _ = client_with({"symbol": "BTCUSDT", "leverage": 3})
    with pytest.raises(ValueError, match="leverage acknowledgement"):
        await mismatched.set_leverage_strict("BTC/USDT:USDT", 5)


async def test_strict_open_orders_rejects_failed_conditional_read():
    client, _ = client_with([], error(-1121, "Conditional read unavailable"))
    with pytest.raises(BinanceAPIError):
        await client.get_open_orders_strict("BTC/USDT:USDT")
    complete, _ = client_with([], {"orders": []})
    assert await complete.get_open_orders_strict("BTC/USDT:USDT") == []
