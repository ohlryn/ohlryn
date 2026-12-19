"""Reading Binance payloads, without a connection to read them from.

Quantization and payload parsing are pure: they take what the venue published
and produce what a caller acts on. They are separated from the connector tests
because nothing here needs a session, and because these are the functions that
change when the venue changes a response.
"""

from __future__ import annotations

import pytest
from _live_fixtures import exchange_info, order_row, order_trade_update, with_instruments

from ohlryn.application.live.orders import ReadOnlyExchange
from ohlryn.live import (
    BinanceFuturesClient,
    ExchangePositionSide,
    OrderStatus,
    Secret,
    TimeInForce,
    UnsupportedOperation,
)
from ohlryn.live.exchange.binance._rest import _parse_algo_order
from ohlryn.live.exchange.binance._stream import (
    _parse_algo_stream_payload,
    _parse_order_stream_payload,
)
from ohlryn.models.trade import OrderType

# ---------------------------------------------------------------------------
# Instrument constraints and quantization
# ---------------------------------------------------------------------------


def test_a_price_is_snapped_to_the_venues_tick() -> None:
    client = with_instruments(
        BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s")),
        exchange_info(tick_size="0.10"),
    )

    # The tick's own scale is kept, so a 0.10 tick prints two decimals. That
    # is the string the venue is sent, and it is within the tick either way.
    assert client.round_price("BTC/USDT:USDT", 20000.04) == "20000.00"
    assert client.round_price("BTC/USDT:USDT", 20000.06) == "20000.10"


def test_a_small_step_is_written_in_full_rather_than_as_an_exponent() -> None:
    """The venue rejects ``1E-5``; the string has to be plain decimal."""

    client = with_instruments(
        BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s")),
        exchange_info(step_size="0.00001"),
    )

    assert client.round_amount("BTC/USDT:USDT", 0.00001) == "0.00001"
    assert "E" not in client.round_amount("BTC/USDT:USDT", 0.000012)


@pytest.mark.parametrize(
    ("step", "amount", "expected"),
    [("1", 100.6, "100"), ("0.025", 0.074, "0.050"), ("0.00001", 0.000016, "0.00001")],
)
def test_budget_rounding_is_downward_and_identical_through_read_only_gate(step, amount, expected):
    client = with_instruments(
        BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s")),
        exchange_info(step_size=step),
    )
    assert client.round_amount_down("BTC/USDT:USDT", amount) == expected
    assert ReadOnlyExchange(client).round_amount_down("BTC/USDT:USDT", amount) == expected
    assert float(expected) <= amount
    assert client.round_amount("BTC/USDT:USDT", float(expected)) == expected
    assert client.round_amount("BTC/USDT:USDT", amount) == expected


@pytest.mark.parametrize(
    ("step", "amount", "submitted", "budgeted"),
    [
        ("0.001", 0.013 - 0.006, "0.007", "0.006"),
        ("0.001", 0.013 - 0.006 - 0.006, "0.001", "0.000"),
        ("1", 6.999999999999, "7", "6"),
        ("1", 6.99999999, "6", "6"),
        ("1", 6.9, "6", "6"),
    ],
)
def test_order_rounding_reads_float_residue_as_the_step_but_budget_rounding_stays_down(
    step, amount, submitted, budgeted
):
    """A held 0.006999999999999999 is seven lots; a budget that size buys six."""

    client = with_instruments(
        BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s")),
        exchange_info(step_size=step),
    )
    assert client.round_amount("BTC/USDT:USDT", amount) == submitted
    assert ReadOnlyExchange(client).round_amount("BTC/USDT:USDT", amount) == submitted
    assert client.round_amount_down("BTC/USDT:USDT", amount) == budgeted


def test_budget_rounding_refuses_unknown_quantity_step():
    client = with_instruments(
        BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s")), exchange_info()
    )
    with pytest.raises(UnsupportedOperation, match="quantity step"):
        client.round_amount_down("UNKNOWN/USDT:USDT", 100.6)


def test_price_precision_counts_the_ticks_significant_decimals() -> None:
    """``0.10`` is a one-decimal tick, whatever its trailing zero suggests."""

    client = with_instruments(
        BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s")),
        exchange_info(tick_size="0.10"),
    )

    assert client.get_price_precision("BTC/USDT:USDT") == 1


def test_a_symbol_publishing_no_minimum_notional_falls_back_to_the_venue_default() -> None:
    """Five is Binance's own default, not a rule this package invents."""

    client = with_instruments(
        BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s")),
        exchange_info(min_notional=None),
    )

    assert client.get_min_notional_value("BTC/USDT:USDT") == pytest.approx(5.0)


def test_an_unknown_symbol_has_no_constraints_rather_than_invented_ones() -> None:
    client = with_instruments(
        BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s")), exchange_info()
    )

    assert client.get_min_order_quantity("DOGE/USDT:USDT") is None
    assert client.get_min_notional_value("DOGE/USDT:USDT") is None
    assert client.get_price_precision("DOGE/USDT:USDT") is None


@pytest.mark.parametrize("currency", ["USDT", "USDC"])
def test_only_trading_perpetuals_in_the_selected_wallet_are_listed(currency: str) -> None:
    client = BinanceFuturesClient(balance_currency=currency)
    client.exchange_info = {
        "symbols": [
            {"symbol": "BTCUSDT", "status": "TRADING", "contractType": "PERPETUAL"},
            {"symbol": "ETHUSDT", "status": "BREAK", "contractType": "PERPETUAL"},
            {"symbol": "SOLUSDT", "status": "TRADING", "contractType": "CURRENT_QUARTER"},
            {"symbol": "BTCUSDC", "status": "TRADING", "contractType": "PERPETUAL"},
        ]
    }

    assert client.get_all_futures_pairs() == [f"BTC/{currency}:{currency}"]


@pytest.mark.parametrize("given", ["BTC/USDT:USDT", "BTC/USDT", "BTCUSDT"])
def test_a_pair_is_accepted_in_either_spelling(given: str) -> None:
    client = BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s"))

    assert client.clean_symbol(given) == "BTCUSDT"


# ---------------------------------------------------------------------------
# The order stream: fields the venue omits rather than zeroes
# ---------------------------------------------------------------------------


def test_an_order_event_without_a_fee_is_read_rather_than_dropped() -> None:
    """A new or cancelled order carries no ``n`` or ``N`` at all.

    Reading them directly raises inside a handler, where the exception is
    logged and swallowed — so the order update disappears and the position the
    caller believes in stops matching the exchange.
    """

    order = _parse_order_stream_payload(order_trade_update()["o"])

    assert order.commission == 0.0
    assert order.commission_asset == ""
    assert order.status is OrderStatus.PENDING
    assert order.fills == ()


def test_an_order_event_outside_hedge_mode_reports_the_net_position() -> None:
    """``ps`` is absent in one-way mode; that means ``BOTH``, not invalid."""

    order = _parse_order_stream_payload(order_trade_update()["o"])

    assert order.position_side is ExchangePositionSide.BOTH


def test_binance_post_only_wire_value_is_normalized() -> None:
    order = _parse_order_stream_payload(order_trade_update(f="GTX")["o"])

    assert order.time_in_force is TimeInForce.POST_ONLY
    assert order.time_in_force.value == "POST_ONLY"


def test_binance_good_til_date_wire_value_is_preserved() -> None:
    order = _parse_order_stream_payload(order_trade_update(f="GTD")["o"])

    assert order.time_in_force is TimeInForce.GTD


def test_gte_gtc_is_received_without_advertising_a_new_binance_order_policy() -> None:
    client = BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s"))

    assert client.supported_time_in_force(OrderType.LIMIT) == frozenset(
        {
            TimeInForce.GTC,
            TimeInForce.IOC,
            TimeInForce.FOK,
            TimeInForce.POST_ONLY,
            TimeInForce.RPI,
        }
    )
    assert client.supported_time_in_force(OrderType.STOP_MARKET) == frozenset()


@pytest.mark.parametrize("source", ["rest", "algo-rest", "ws", "algo-ws"])
@pytest.mark.parametrize(
    "wire, expected",
    [(value, value) for value in ("GTC", "IOC", "FOK", "GTD", "RPI", "GTE_GTC")]
    + [("GTX", "POST_ONLY"), (None, "GTC"), ("", "GTC")],
)
def test_binance_order_sources_preserve_time_in_force(source, wire, expected) -> None:
    """GTE_GTC is the reported value inserted into existing schema fixtures."""

    order = _order_from_source(source, wire)

    assert order is not None
    assert order.time_in_force is TimeInForce(expected)
    assert order.time_in_force.value == expected
    assert order.order_id == "1"
    assert order.client_order_id == "client-1"
    assert order.status is OrderStatus.FILLED
    assert (order.orig_qty, order.exec_qty, order.avg_price) == (1.0, 1.0, 20100.0)


@pytest.mark.parametrize("source", ["rest", "algo-rest", "ws", "algo-ws"])
@pytest.mark.parametrize("wire", ["SOMETHING_NEW", "gte_gtc", 123])
def test_unknown_binance_time_in_force_still_fails(source, wire) -> None:
    with pytest.raises(ValueError):
        _order_from_source(source, wire)


def _order_from_source(source, wire):
    if source == "rest":
        client = BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s"))
        return client._parse_rest_order(order_row(avg_price="20100", timeInForce=wire))
    if source == "algo-rest":
        return _parse_algo_order(
            {
                "algoId": "1",
                "clientAlgoId": "client-1",
                "algoStatus": "FINISHED",
                "quantity": "1",
                "actualQty": "1",
                "actualPrice": "20100",
                "timeInForce": wire,
            }
        )
    if source == "ws":
        return _parse_order_stream_payload(
            order_trade_update(
                f=wire,
                X="FILLED",
                z="1",
                ap="20100",
                l="1",
                L="20100",
            )["o"]
        )
    assert source == "algo-ws"
    return _parse_algo_stream_payload(
        {
            "aid": "1",
            "caid": "client-1",
            "X": "FINISHED",
            "q": "1",
            "aq": "1",
            "ap": "20100",
            "f": wire,
        }
    )


def test_a_filled_order_event_reports_its_fee_and_last_fill() -> None:
    payload = order_trade_update(
        X="FILLED", x="TRADE", l="0.5", L="20100", z="0.5", ap="20100", n="0.4", N="USDT"
    )

    order = _parse_order_stream_payload(payload["o"])

    assert order.status is OrderStatus.FILLED
    assert order.commission == pytest.approx(0.4)
    assert order.commission_asset == "USDT"
    assert order.last_fill_price == pytest.approx(20100.0)
    assert len(order.fills) == 1


def test_an_amendment_event_carrying_a_modify_id_is_still_readable() -> None:
    """``M`` was added on 2026-07-30 and is not a field this parser knows."""

    payload = order_trade_update(x="AMENDMENT", X="NEW", M="my-modify-id")

    order = _parse_order_stream_payload(payload["o"])

    assert order.order_id == "1"


def test_an_unknown_field_added_by_the_venue_does_not_break_the_parser() -> None:
    """Binance adds response fields without warning; it did so this month."""

    payload = order_trade_update(somethingNew="whatever", anotherOne=123)

    assert _parse_order_stream_payload(payload["o"]).order_id == "1"


def test_an_order_expired_by_self_trade_prevention_is_read() -> None:
    """``EXPIRED_IN_MATCH`` is a documented status the venue really sends.

    Self-trade prevention is mandatory on some venues and in some
    jurisdictions, so this arrives on ordinary accounts. An unlisted status
    raises inside a handler, where it is logged and swallowed — the order
    update simply disappears and the caller's position stops matching.
    """

    order = _parse_order_stream_payload(order_trade_update(X="EXPIRED_IN_MATCH", x="TRADE")["o"])

    assert order.status is OrderStatus.EXPIRED_IN_MATCH


def test_a_status_the_contract_does_not_know_is_refused_not_guessed() -> None:
    """A catch-all would report an unknown state as a known one."""

    with pytest.raises(ValueError):
        _parse_order_stream_payload(order_trade_update(X="SOMETHING_NEW")["o"])


def test_an_order_event_keeps_the_order_price_and_the_fill_price_apart() -> None:
    """``p`` is what was asked for and ``ap`` is what was got.

    Collapsing them loses the slippage between the two, which is the whole
    difference a live fill reports against its own order.
    """

    order = _parse_order_stream_payload(
        order_trade_update(
            X="FILLED", x="TRADE", p="20000", ap="20100", l="1.0", L="20100", z="1.0"
        )["o"]
    )

    assert order.price == pytest.approx(20000.0)
    assert order.avg_price == pytest.approx(20100.0)


def test_a_liquidation_order_in_the_history_is_read_as_the_venues_market_order() -> None:
    """One LIQUIDATION row must not fail an order history; it is marked, not dropped."""

    client = BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s"))
    order = client._parse_rest_order(
        {
            "orderId": 8886774,
            "clientOrderId": "autoclose-1697",
            "symbol": "PAXGUSDT",
            "status": "FILLED",
            "type": "LIQUIDATION",
            "side": "BUY",
            "price": "0",
            "avgPrice": "2650",
            "origQty": "1.026",
            "executedQty": "1.026",
            "cumQuote": "2718.9",
            "timeInForce": "IOC",
            "updateTime": 1760355230000,
        }
    )

    assert order.type.value == "MARKET"
    assert order.created_by == "LIQUIDATION"


@pytest.mark.parametrize("close_all", [True, False, "true", "false", None])
def test_binance_close_all_algo_quantity_is_not_lost(close_all):
    expected = close_all in (True, "true")
    rest = _parse_algo_order(
        {"algoId": 1, "algoStatus": "NEW", "side": "SELL", "closePosition": close_all}
    )
    pushed = _parse_algo_stream_payload({"aid": 1, "X": "NEW", "S": "SELL", "cp": close_all})
    assert rest.close_position is expected
    assert pushed is not None and pushed.close_position is expected
