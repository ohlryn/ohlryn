"""KIS overseas stock behaviour pinned to captured and documented responses.

Every test here runs against a fake session that refuses to place an order, so
the read-only claim is proved by the suite rather than asserted in a comment.
"""

from __future__ import annotations

import base64
import copy
import stat
from datetime import UTC, datetime

import pytest

from ohlryn.live import (
    BinanceFuturesClient,
    BybitFuturesClient,
    ExchangePositionDirection,
    ExchangePositionSide,
    KisAPIError,
    KisEnvironment,
    KisHistoryUnavailable,
    KisMasterUnavailable,
    KisRateLimited,
    KisUsStockClient,
    MarginMode,
    OrderSide,
    OrderStatus,
    Secret,
    StreamData,
    UnsupportedOperation,
)
from ohlryn.live.exchange.kis import _rest, _stream
from ohlryn.live.exchange.kis._auth import KisAuth, KisAuthError
from ohlryn.live.exchange.kis._stream import KisStreamManager, KisSubscriptionLimitReached
from tests._kis_fixtures import (
    WRITE_PATHS,
    FakeKisSession,
    FakeResponse,
    VenueWriteAttempted,
    client,
    initialized_client,
    load,
    refusal,
)

BALANCE = "/uapi/overseas-stock/v1/trading/inquire-balance"
PSAMOUNT = "/uapi/overseas-stock/v1/trading/inquire-psamount"
OPEN_ORDERS = "/uapi/overseas-stock/v1/trading/inquire-nccs"
PRICE = "/uapi/overseas-price/v1/quotations/price"
DAILY = "/uapi/overseas-price/v1/quotations/dailyprice"
MINUTE = "/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice"
HISTORY = "/uapi/overseas-stock/v1/trading/inquire-ccnl"


async def _noop(*_a, **_k) -> None:
    return None


@pytest.fixture
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let a throttle retry happen without spending the wall clock on it."""

    async def instantly(_seconds: float) -> None:
        return None

    monkeypatch.setattr(_rest.asyncio, "sleep", instantly)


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


async def test_rounding_refuses_when_the_venue_published_nothing() -> None:
    connector, _ = await initialized_client()

    with pytest.raises(ValueError):
        connector.round_price("NOPE", 1.0)


def test_clean_symbol_keeps_the_ticker_rather_than_folding_in_a_quote() -> None:
    connector, _ = client()

    assert connector.clean_symbol("AAPL/USD:USD") == "AAPL"
    assert connector.clean_symbol("aapl") == "AAPL"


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


def test_the_crypto_venues_declare_none_of_them() -> None:
    """기본값이 기존 판정을 그대로 두는지가 이 변경의 회귀 경계다."""

    for venue in (BinanceFuturesClient, BybitFuturesClient):
        assert venue.MAX_ACCOUNT_LEVERAGE is None
        assert venue.MARGIN_SUPPORTED is True
        assert venue.SHORT_SELLING_SUPPORTED is True


async def test_every_order_path_refuses() -> None:
    connector, _ = await initialized_client()

    with pytest.raises(UnsupportedOperation):
        await connector.create_order("AAPL", "buy", "limit", 1.0, price=100.0)
    with pytest.raises(UnsupportedOperation):
        await connector.cancel_order("AAPL", order_id="1")
    with pytest.raises(UnsupportedOperation):
        await connector.cancel_all_open_orders("AAPL")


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


async def test_open_order_timestamps_are_read_as_exchange_local_time() -> None:
    connector, _ = await initialized_client(account_session())

    order = (await connector.get_open_orders())[0]

    # 09:35 on a July session is five minutes into New York, not an hour
    # before Seoul opens. 2026-07-20 is inside EDT, so UTC is four hours on.
    assert order.updated_at == datetime(2026, 7, 20, 13, 35, tzinfo=UTC)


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
    # The fill history states its dates in exchange-local time too.
    assert orders[0].updated_at == datetime(2026, 7, 20, 14, 5, tzinfo=UTC)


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
        "2026-07-16T04:00:00+00:00",
        "2026-07-17T04:00:00+00:00",
        "2026-07-20T04:00:00+00:00",
    ]
    assert frame["close"].tolist() == [500.30, 499.50, 500.70]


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

    # A daily bar is stamped at exchange midnight, which is 04:00 UTC in EDT.
    frame = await connector.fetch_ohlcv(
        "SPY", "1d", limit=10, since=datetime(2026, 7, 15, 4, tzinfo=UTC)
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


async def test_the_throttling_refusal_is_told_apart_from_the_others(no_backoff) -> None:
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


async def test_a_caller_willing_to_wait_gets_the_read_after_a_throttled_second(
    no_backoff,
) -> None:
    session = account_session()
    session.queue(
        PRICE,
        refusal("EGW00201", "초당 거래건수를 초과하였습니다"),
        FakeResponse(load("kis-price.json")),
    )
    connector, _ = await initialized_client(session)

    assert await connector.get_current_price("SPY") == 500.70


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
    # A paper account gets two calls a second. Spend one, so the mint takes
    # the last slot and the read it was for has none.
    await connector.rate_limiter.acquire()

    with pytest.raises(KisRateLimited):
        await connector.get_positions(retry_rate_limit=False)

    # Refused before the account was touched at all. Asserting only that it
    # raised would pass just as well with the mint unmetered — the read would
    # simply have run out one request later.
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
    # paper account's whole budget in the first read of every tick.
    assert (real.rate_limiter.max_calls, demo.rate_limiter.max_calls) == (19, 2)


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
    # 현금 계좌라 레버리지 1 을 넘는 선언은 조립에서 거부된다.
    document["account"]["margin"]["max_leverage"] = 1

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
    # 40, and the vendor's own client raises above it. 41 was an off-by-one in
    # the implementation this connector was ported away from.
    assert _stream.MAX_SUBSCRIPTIONS == 40


async def test_more_instruments_than_one_socket_carries_is_a_refusal() -> None:
    manager = _manager()
    manager.connection_manager.send_message = _noop  # type: ignore[method-assign]
    for index in range(40):
        await manager.subscribe(f"HDFSCNT0:DNAS{index:04d}")

    # Not a log line and a dropped instrument: that would leave some prices
    # pushed and the rest silently stale, and nothing downstream can tell a
    # quiet instrument from an unsubscribed one.
    with pytest.raises(KisSubscriptionLimitReached, match="without the stream"):
        await manager.subscribe("HDFSCNT0:DNASOVER")


async def test_resubscribing_what_is_already_on_does_not_consume_the_cap() -> None:
    manager = _manager()
    manager.connection_manager.send_message = _noop  # type: ignore[method-assign]
    for index in range(40):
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

_NOTICE_KEY = "0123456789abcdef0123456789abcdef"
_NOTICE_IV = "abcdef9876543210"


def _notice_body(**overrides: str) -> str:
    row = dict.fromkeys(_stream._NOTICE_COLUMNS, "")
    row.update(
        {
            "CUST_ID": "hts-id",
            "ACNT_NO": "12345678",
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
