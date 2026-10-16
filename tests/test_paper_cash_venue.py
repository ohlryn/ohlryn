"""A paper book in front of a cash-equity broker keeps that broker's rules."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from _paper_market import Clock, PublicMarket

from ohlryn.application.live.bot_config import PaperSettings
from ohlryn.application.live.paper import PaperExchange
from ohlryn.live import UnsupportedOperation
from ohlryn.live.exchange.declarations import VenueDeclarations
from ohlryn.live.instruments import STOCK_TICKER_ID

START = datetime(2026, 10, 14, 15, 0, tzinfo=UTC)
SETTINGS = PaperSettings(starting_balance=1_000.0, maker_fee=0.0, taker_fee=0.0, slippage_bps=0.0)


class CashBroker(PublicMarket):
    """The public half of a broker that takes whole shares at a limit, in cash."""

    name = "broker"
    MAX_ACCOUNT_LEVERAGE = 1
    MARGIN_SUPPORTED = False
    SHORT_SELLING_SUPPORTED = False
    CLIENT_ORDER_ID_SUPPORTED = False
    CONDITIONAL_ORDERS_SUPPORTED = False
    MARKET_ORDERS_SUPPORTED = False
    INSTRUMENT_ID_GRAMMAR = STOCK_TICKER_ID
    balance_currency = "USD"

    def __init__(self, prices: dict[str, float]) -> None:
        super().__init__(prices)
        self.step = Decimal(1)
        self.min_quantity = 1.0
        self.min_notional = None


@pytest.fixture
def broker() -> CashBroker:
    return CashBroker({"SPY": 100.0, "QQQ": 50.0})


async def _book(broker: CashBroker, path: Path, clock: Clock | None = None) -> PaperExchange:
    venue = PaperExchange(
        broker, settings=SETTINGS, path=path, now=clock or Clock(START), watch_interval=None
    )
    await venue.initialize()
    return venue


async def test_the_book_answers_for_the_broker_what_the_broker_declares(broker, tmp_path):
    venue = await _book(broker, tmp_path / "book.db")

    declarations = VenueDeclarations.of(venue)
    assert not declarations.market_orders_supported
    assert not declarations.margin_supported
    assert not declarations.short_selling_supported
    assert declarations.max_account_leverage == 1
    assert declarations.instrument_id_grammar is STOCK_TICKER_ID


@pytest.mark.parametrize(
    ("order_type", "price", "client_order_id", "refusal"),
    [
        ("MARKET", None, None, "takes no market order"),
        ("STOP_MARKET", 95.0, None, "holds no STOP_MARKET order"),
        ("LIMIT", 100.0, "mine", "carries no client order id"),
    ],
)
async def test_the_book_refuses_what_the_broker_would(
    broker, tmp_path, order_type, price, client_order_id, refusal
):
    venue = await _book(broker, tmp_path / "book.db")

    with pytest.raises(UnsupportedOperation, match=refusal):
        await venue.create_order(
            "SPY", "BUY", order_type, 1, client_order_id=client_order_id, price=price
        )
    assert await venue.get_open_orders() == []


async def _buy(venue: PaperExchange, quantity: int, price: float = 100.0):
    return await venue.create_order("SPY", "BUY", "LIMIT", quantity, price=price)


async def test_a_buy_is_paid_from_cash_and_a_gain_does_not_add_to_it(broker, tmp_path):
    from ohlryn.live import DefinitiveOrderRejection

    venue = await _book(broker, tmp_path / "book.db")
    await _buy(venue, 9)
    broker.prices["SPY"] = 200.0

    # The holding is worth 1,800 now, but cash is 100: a margin pool would let
    # the gain buy four more shares, a cash account one at most.
    balance = (await venue.get_balance())["USD"]
    assert balance.free == pytest.approx(100.0)
    with pytest.raises(DefinitiveOrderRejection, match="margin is insufficient"):
        await _buy(venue, 2, price=200.0)
    await _buy(venue, 1, price=100.0)  # rests below the price, holding its 100 back
    with pytest.raises(DefinitiveOrderRejection, match="margin is insufficient"):
        await _buy(venue, 1, price=50.0)


async def test_a_sell_takes_off_only_the_shares_held_and_not_already_offered(broker, tmp_path):
    from ohlryn.live import DefinitiveOrderRejection

    venue = await _book(broker, tmp_path / "book.db")
    await _buy(venue, 3)

    with pytest.raises(DefinitiveOrderRejection, match="sells only what it holds"):
        await venue.create_order("SPY", "SELL", "LIMIT", 4, price=100.0)
    await venue.create_order("SPY", "SELL", "LIMIT", 2, price=150.0)
    with pytest.raises(DefinitiveOrderRejection, match="1 of SPY is free to sell"):
        await venue.create_order("SPY", "SELL", "LIMIT", 2, price=150.0)
    with pytest.raises(DefinitiveOrderRejection, match="sells only what it holds"):
        await venue.create_order("QQQ", "SELL", "LIMIT", 1, price=100.0)


async def test_a_cash_account_borrows_nothing(broker, tmp_path):
    from ohlryn.live import DefinitiveOrderRejection

    venue = await _book(broker, tmp_path / "book.db")

    await venue.set_leverage("SPY", 1)
    with pytest.raises(DefinitiveOrderRejection, match="cash account"):
        await venue.set_leverage("SPY", 2)


async def _session_book(broker: CashBroker, path: Path, clock: Clock) -> PaperExchange:
    from ohlryn.calendar import get_calendar

    venue = PaperExchange(
        broker,
        settings=SETTINGS,
        path=path,
        now=clock,
        watch_interval=None,
        calendar=get_calendar("nyse_rth"),
    )
    await venue.initialize()
    return venue


async def test_nothing_fills_while_the_exchange_is_shut(broker, tmp_path):
    from ohlryn.live import OrderStatus

    # Wednesday 2026-10-14, an hour after the 20:00 UTC close.
    clock = Clock(datetime(2026, 10, 14, 21, 0, tzinfo=UTC))
    venue = await _session_book(broker, tmp_path / "book.db", clock)

    order = await _buy(venue, 1, price=101.0)  # would cross at 100 in a session
    assert order.status is OrderStatus.PENDING
    broker.prices["SPY"] = 99.0
    assert (await venue.get_order("SPY", order.order_id)).status is OrderStatus.PENDING

    clock.now = datetime(2026, 10, 15, 13, 31, tzinfo=UTC)  # Thursday's open
    filled = await venue.get_order("SPY", order.order_id)
    assert filled.status is OrderStatus.FILLED
    # At the price it met at the open, not at its limit.
    assert filled.avg_price == pytest.approx(99.0)


async def test_an_order_placed_while_shut_is_held_to_its_limit_and_cash_never_goes_below_zero(
    broker, tmp_path
):
    from ohlryn.live import DefinitiveOrderRejection, OrderStatus

    broker.prices["SPY"] = 90.0
    clock = Clock(datetime(2026, 10, 14, 21, 0, tzinfo=UTC))
    venue = await _session_book(broker, tmp_path / "book.db", clock)

    # 10 at a 110 limit is 1,100 resting: more than the 1,000 cash, whatever
    # the price is now.
    with pytest.raises(DefinitiveOrderRejection, match="margin is insufficient"):
        await _buy(venue, 10, price=110.0)
    order = await _buy(venue, 9, price=110.0)
    clock.now = datetime(2026, 10, 15, 13, 31, tzinfo=UTC)
    filled = await venue.get_order("SPY", order.order_id)

    assert filled.status is OrderStatus.FILLED
    assert filled.avg_price == pytest.approx(90.0)
    assert (await venue.get_balance())["USD"].free == pytest.approx(1_000.0 - 810.0)


async def test_an_immediate_order_placed_while_shut_expires(broker, tmp_path):
    from ohlryn.live import OrderStatus

    clock = Clock(datetime(2026, 10, 14, 21, 0, tzinfo=UTC))
    venue = await _session_book(broker, tmp_path / "book.db", clock)

    order = await venue.create_order(
        "SPY", "BUY", "LIMIT", 1, price=90.0, params={"timeInForce": "IOC"}
    )

    assert order.status is OrderStatus.EXPIRED
    assert await venue.get_open_orders() == []


async def test_a_resting_buy_holds_back_its_fee_in_a_cash_account(tmp_path):
    from ohlryn.live import DefinitiveOrderRejection

    broker = CashBroker({"SPY": 100.0})
    venue = PaperExchange(
        broker,
        settings=PaperSettings(
            starting_balance=1_000.0, maker_fee=0.01, taker_fee=0.01, slippage_bps=0.0
        ),
        path=tmp_path / "book.db",
        now=Clock(START),
        watch_interval=None,
    )
    await venue.initialize()

    # Ten at 99 is 990, and its 1% fee 9.90: 999.90 of 1,000.
    await _buy(venue, 10, price=99.0)
    with pytest.raises(DefinitiveOrderRejection, match="margin is insufficient"):
        await _buy(venue, 1, price=1.0)


async def test_an_order_left_from_a_closed_session_frees_its_cash_for_any_symbol(broker, tmp_path):
    clock = Clock(START)
    venue = await _session_book(broker, tmp_path / "book.db", clock)
    await venue.create_order("QQQ", "BUY", "LIMIT", 23, price=40.0)  # 920 resting, below 50

    clock.now = datetime(2026, 10, 15, 15, 0, tzinfo=UTC)
    # Yesterday's QQQ order expired at the close; SPY may spend the cash.
    await _buy(venue, 9, price=99.0)


async def test_an_order_expires_at_the_close_of_the_session_it_was_placed_for(broker, tmp_path):
    from ohlryn.live import OrderStatus

    clock = Clock(START)  # Wednesday 15:00 UTC, in the session
    venue = await _session_book(broker, tmp_path / "book.db", clock)
    order = await _buy(venue, 1, price=90.0)

    clock.now = datetime(2026, 10, 14, 19, 59, tzinfo=UTC)
    assert [resting.order_id for resting in await venue.get_open_orders()] == [order.order_id]
    clock.now = datetime(2026, 10, 14, 20, 0, tzinfo=UTC)
    assert await venue.get_open_orders() == []
    broker.prices["SPY"] = 80.0
    clock.now = datetime(2026, 10, 15, 14, 0, tzinfo=UTC)
    assert (await venue.get_order("SPY", order.order_id)).status is OrderStatus.EXPIRED
    assert (await venue.get_balance())["USD"].free == pytest.approx(1_000.0)


async def test_without_a_calendar_the_book_never_closes(broker, tmp_path):
    from ohlryn.live import OrderStatus

    clock = Clock(datetime(2026, 10, 14, 21, 0, tzinfo=UTC))
    venue = await _book(broker, tmp_path / "book.db", clock)

    assert (await _buy(venue, 1, price=101.0)).status is OrderStatus.FILLED


class _Dividend:
    def __init__(self, ex_date, amount: str, currency: str = "USD", kind: str = "regular") -> None:
        self.ex_date = ex_date
        self.kind = kind
        self.amount = Decimal(amount)
        self.currency = currency


class DividendBroker(CashBroker):
    """A broker whose rights read states the dividends a check sets."""

    def __init__(self, prices: dict[str, float]) -> None:
        super().__init__(prices)
        self.dividends: dict[str, list[_Dividend]] = {}
        self.dividend_reads = 0
        self.unanswered: set[str] = set()

    async def fetch_dividends(self, symbol, *, start, end):
        self.dividend_reads += 1
        if symbol in self.unanswered:
            raise LookupError(f"{symbol} is not in the master")
        return [d for d in self.dividends.get(symbol, []) if start <= d.ex_date <= end]


async def test_the_shares_held_going_ex_are_paid_their_dividend_once(tmp_path):
    from datetime import date, timedelta

    broker = DividendBroker({"SPY": 100.0})
    clock = Clock(START)  # Wednesday 2026-10-14
    venue = await _book(broker, tmp_path / "book.db", clock)
    await _buy(venue, 5)
    clock.now = datetime(2026, 10, 15, 15, 0, tzinfo=UTC)
    await _buy(venue, 2)  # bought on the ex-date: not paid
    broker.dividends["SPY"] = [_Dividend(date(2026, 10, 15), "1.5")]

    assert (await venue.get_balance())["USD"].total == pytest.approx(1_000.0 + 7.5)
    clock.advance(minutes=30)
    assert (await venue.get_balance())["USD"].total == pytest.approx(1_007.5)
    assert broker.dividend_reads == 2

    reopened = await _book(broker, tmp_path / "book.db", clock)
    assert (await reopened.get_balance())["USD"].total == pytest.approx(1_007.5)
    clock.advance(minutes=timedelta(days=1).total_seconds() / 60)
    assert (await reopened.get_balance())["USD"].total == pytest.approx(1_007.5)


async def test_a_special_dividend_going_ex_with_a_regular_one_is_paid_too(tmp_path):
    from datetime import date

    broker = DividendBroker({"SPY": 100.0})
    clock = Clock(START)
    venue = await _book(broker, tmp_path / "book.db", clock)
    await _buy(venue, 5)
    broker.dividends["SPY"] = [
        _Dividend(date(2026, 10, 15), "1.0"),
        _Dividend(date(2026, 10, 15), "2.0", kind="special"),
    ]
    clock.now = datetime(2026, 10, 15, 15, 0, tzinfo=UTC)

    assert (await venue.get_balance())["USD"].total == pytest.approx(1_015.0)


async def test_an_instrument_the_market_no_longer_answers_for_keeps_none_other_unpaid(tmp_path):
    from datetime import date

    broker = DividendBroker({"AAA": 10.0, "SPY": 100.0})
    clock = Clock(START)
    venue = await _book(broker, tmp_path / "book.db", clock)
    await venue.create_order("AAA", "BUY", "LIMIT", 1, price=10.0)
    await _buy(venue, 5)
    broker.unanswered = {"AAA"}
    broker.dividends["SPY"] = [_Dividend(date(2026, 10, 15), "1.0")]
    clock.now = datetime(2026, 10, 15, 15, 0, tzinfo=UTC)

    assert (await venue.get_balance())["USD"].total == pytest.approx(1_005.0)


async def test_a_market_that_states_no_dividends_pays_none(broker, tmp_path):
    venue = await _book(broker, tmp_path / "book.db")
    await _buy(venue, 5)

    assert (await venue.get_balance())["USD"].total == pytest.approx(1_000.0)


async def test_an_order_placed_while_shut_trades_at_the_open_only_once(broker, tmp_path):
    from ohlryn.live import OrderStatus

    clock = Clock(datetime(2026, 10, 14, 21, 0, tzinfo=UTC))
    venue = await _session_book(broker, tmp_path / "book.db", clock)
    overnight = await _buy(venue, 1, price=95.0)
    clock.now = datetime(2026, 10, 15, 13, 31, tzinfo=UTC)  # opens at 100: not reached
    assert (await venue.get_order("SPY", overnight.order_id)).status is OrderStatus.PENDING
    intraday = await _buy(venue, 1, price=95.0)

    # A restart in between does not hand it the open again.
    venue = await _session_book(broker, tmp_path / "book.db", clock)
    broker.prices["SPY"] = 90.0
    clock.advance(hours=1)
    fills = [await venue.get_order("SPY", order.order_id) for order in (overnight, intraday)]

    assert [fill.avg_price for fill in fills] == [95.0, 95.0]


async def test_slippage_cannot_take_a_cash_account_below_zero(tmp_path):
    from ohlryn.live import DefinitiveOrderRejection

    broker = CashBroker({"SPY": 100.0})
    venue = PaperExchange(
        broker,
        settings=PaperSettings(
            starting_balance=1_000.0, maker_fee=0.0, taker_fee=0.0, slippage_bps=100.0
        ),
        path=tmp_path / "book.db",
        now=Clock(START),
        watch_interval=None,
    )
    await venue.initialize()

    # Ten crossing at 100 fill at 101 with 1% slippage: 1,010 of 1,000.
    with pytest.raises(DefinitiveOrderRejection, match="margin is insufficient"):
        await _buy(venue, 10, price=101.0)
    await _buy(venue, 9, price=101.0)
    assert (await venue.get_balance())["USD"].free == pytest.approx(1_000.0 - 909.0)


async def test_a_post_only_order_placed_while_shut_does_not_take_at_the_open(broker, tmp_path):
    from ohlryn.live import OrderStatus

    clock = Clock(datetime(2026, 10, 14, 21, 0, tzinfo=UTC))
    venue = await _session_book(broker, tmp_path / "book.db", clock)
    order = await venue.create_order(
        "SPY", "BUY", "LIMIT", 1, price=110.0, params={"timeInForce": "GTX"}
    )
    clock.now = datetime(2026, 10, 15, 13, 31, tzinfo=UTC)

    assert (await venue.get_order("SPY", order.order_id)).status is OrderStatus.EXPIRED
