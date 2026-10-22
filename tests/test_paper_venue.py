"""The paper book: what it fills, at what price, for what fee, and what it remembers.

Prices, fees and funding are checked against the backtest's own accounting
functions rather than against numbers typed here, so a paper result and a
backtest result are computed by the same sign rules.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from _paper_market import Clock, PublicMarket

from ohlryn.application.live.bot_config import PaperSettings
from ohlryn.application.live.paper import PaperExchange
from ohlryn.backtest.accounting import calculate_fill_cost, calculate_funding_cost
from ohlryn.live import (
    DefinitiveOrderRejection,
    ExchangePositionDirection,
    FundingRate,
    OrderNotSent,
    OrderStatus,
    TimeInForce,
    UnsupportedOperation,
)
from ohlryn.models.trade import PositionEffect, PositionSide

START = datetime(2026, 10, 10, 0, 0, tzinfo=UTC)
SYMBOL = "BTC/USDT:USDT"
SETTINGS = PaperSettings(
    starting_balance=10_000.0, maker_fee=0.0002, taker_fee=0.0005, slippage_bps=2.0
)


@pytest.fixture
def market() -> PublicMarket:
    return PublicMarket({"BTCUSDT": 100.0})


@pytest.fixture
def clock() -> Clock:
    return Clock(START)


async def _venue(
    market: PublicMarket, clock: Clock, path: Path, settings: PaperSettings = SETTINGS
) -> PaperExchange:
    venue = PaperExchange(market, settings=settings, path=path, now=clock, watch_interval=None)
    await venue.initialize()
    return venue


@pytest.mark.parametrize("tif", ["GTE_GTC", TimeInForce.GTE_GTC])
async def test_a_binance_observation_tif_is_not_simulated_as_a_gtc_order(
    market, clock, tmp_path, tif
) -> None:
    venue = await _venue(market, clock, tmp_path / "book.db")
    try:
        with pytest.raises(OrderNotSent, match="GTE_GTC"):
            await venue.create_order(
                SYMBOL, "BUY", "LIMIT", 1.0, price=90.0, params={"timeInForce": tif}
            )
        assert await venue.get_open_orders() == []
    finally:
        await venue.close()


def _cost_model(settings: PaperSettings):
    """The backtest's cost model at the paper book's taker fee and slippage."""

    from ohlryn.backtest.spec import CostComponentSpec, CostModelSpec, FundingCostSpec

    return CostModelSpec(
        commission=CostComponentSpec(True, "proportional", settings.taker_fee),
        slippage=CostComponentSpec(True, "proportional", settings.slippage_bps / 10_000),
        funding=FundingCostSpec(True),
    )


async def test_a_market_order_fills_as_the_backtest_would_price_it(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    venue = await _venue(market, clock, tmp_path / "book.db")

    order = await venue.create_order(SYMBOL, "BUY", "MARKET", 2.0, client_order_id="entry")

    expected = calculate_fill_cost(
        _cost_model(SETTINGS),
        reference_price=100.0,
        quantity=2.0,
        multiplier=1,
        side=PositionSide.LONG,
        effect=PositionEffect.OPEN,
    )
    assert order.status is OrderStatus.FILLED
    assert order.client_order_id == "entry"
    assert order.avg_price == pytest.approx(expected.execution_price)
    assert order.commission == pytest.approx(expected.commission)
    assert order.exec_qty == 2.0
    (position,) = await venue.get_positions()
    assert position.direction is ExchangePositionDirection.LONG
    assert position.position_amount == 2.0
    assert position.avg_price == pytest.approx(expected.execution_price)
    balance = (await venue.get_balance())["USDT"]
    assert balance.total == pytest.approx(10_000.0 - expected.commission)
    assert balance.unrealized_pnl == pytest.approx(2.0 * (100.0 - expected.execution_price))
    assert market.account_calls == []


async def test_closing_realizes_the_difference_and_pays_both_fees(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    venue = await _venue(market, clock, tmp_path / "book.db")
    entry = await venue.create_order(SYMBOL, "SELL", "MARKET", 1.0)
    market.prices["BTCUSDT"] = 90.0
    clock.advance(minutes=5)
    exit_ = await venue.create_order(SYMBOL, "BUY", "MARKET", 1.0, reduce_only=True)

    assert await venue.get_positions() == []
    realized = entry.avg_price - exit_.avg_price
    balance = (await venue.get_balance())["USDT"]
    assert balance.total == pytest.approx(10_000.0 + realized - entry.commission - exit_.commission)
    executions = await venue.get_executions(SYMBOL, exit_.order_id)
    assert sum(row.amount for row in executions) == exit_.exec_qty
    assert executions[0].realized_pnl == pytest.approx(realized)
    assert not executions[0].is_maker


async def test_a_resting_limit_fills_at_its_own_price_as_a_maker(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    venue = await _venue(market, clock, tmp_path / "book.db")
    order = await venue.create_order(SYMBOL, "BUY", "LIMIT", 1.0, price=95.0)
    assert order.status is OrderStatus.PENDING
    assert [o.order_id for o in await venue.get_open_orders(SYMBOL)] == [order.order_id]

    market.prices["BTCUSDT"] = 96.0
    assert (await venue.get_order(SYMBOL, order.order_id)).status is OrderStatus.PENDING
    market.prices["BTCUSDT"] = 94.0
    filled = await venue.get_order(SYMBOL, order.order_id)

    assert filled.status is OrderStatus.FILLED
    assert filled.avg_price == 95.0
    assert filled.commission == pytest.approx(95.0 * SETTINGS.maker_fee)
    (execution,) = await venue.get_executions(SYMBOL, order.order_id)
    assert execution.is_maker
    assert await venue.get_open_orders() == []


async def test_a_limit_that_crosses_takes_no_worse_than_its_limit(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    venue = await _venue(market, clock, tmp_path / "book.db")

    crossing = await venue.create_order(SYMBOL, "BUY", "LIMIT", 1.0, price=100.0)
    post_only = await venue.create_order(
        SYMBOL, "BUY", "LIMIT", 1.0, price=101.0, params={"timeInForce": TimeInForce.POST_ONLY}
    )
    immediate = await venue.create_order(
        SYMBOL, "BUY", "LIMIT", 1.0, price=90.0, params={"timeInForce": TimeInForce.IOC}
    )

    assert crossing.status is OrderStatus.FILLED
    # 슬리피지를 얹은 값(100.02)이 지정가를 넘으면 지정가에서 멈춘다.
    assert crossing.avg_price == 100.0
    assert crossing.commission == pytest.approx(100.0 * SETTINGS.taker_fee)
    assert post_only.status is OrderStatus.EXPIRED
    assert immediate.status is OrderStatus.EXPIRED


async def test_a_stop_rests_until_crossed_then_reports_itself_triggered(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    venue = await _venue(market, clock, tmp_path / "book.db")
    await venue.create_order(SYMBOL, "BUY", "MARKET", 1.0)
    stop = await venue.create_order(SYMBOL, "SELL", "STOP_MARKET", 1.0, price=95.0)
    take = await venue.create_order(SYMBOL, "SELL", "TAKE_PROFIT_MARKET", 1.0, price=110.0)
    assert stop.status is take.status is OrderStatus.PENDING

    market.prices["BTCUSDT"] = 94.0
    fired = await venue.get_order(SYMBOL, stop.order_id)

    assert fired.status is OrderStatus.FILLED
    assert fired.conditional_triggered
    assert fired.avg_price == pytest.approx(94.0 * (1 - SETTINGS.slippage_bps / 10_000))
    assert fired.commission == pytest.approx(fired.avg_price * SETTINGS.taker_fee)
    assert await venue.get_positions() == []
    # 익절 주문은 남아 있다. 이 장부는 OCO를 흉내 내지 않는다.
    assert (await venue.get_order(SYMBOL, take.order_id)).status is OrderStatus.PENDING


async def test_a_conditional_order_that_would_fire_at_once_is_refused(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    venue = await _venue(market, clock, tmp_path / "book.db")

    with pytest.raises(DefinitiveOrderRejection, match="immediately trigger"):
        await venue.create_order(SYMBOL, "SELL", "STOP_MARKET", 1.0, price=101.0)
    with pytest.raises(DefinitiveOrderRejection, match="immediately trigger"):
        await venue.create_order(SYMBOL, "BUY", "TAKE_PROFIT_MARKET", 1.0, price=101.0)
    with pytest.raises(UnsupportedOperation):
        await venue.create_order(SYMBOL, "SELL", "TRAILING_STOP_MARKET", 1.0, price=90.0)


async def test_reduce_only_is_held_to_the_position(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    venue = await _venue(market, clock, tmp_path / "book.db")

    with pytest.raises(DefinitiveOrderRejection, match="would not reduce"):
        await venue.create_order(SYMBOL, "SELL", "MARKET", 1.0, reduce_only=True)
    await venue.create_order(SYMBOL, "BUY", "MARKET", 1.0)
    with pytest.raises(DefinitiveOrderRejection, match="would not reduce"):
        await venue.create_order(SYMBOL, "BUY", "MARKET", 1.0, reduce_only=True)

    oversized = await venue.create_order(SYMBOL, "SELL", "MARKET", 3.0, reduce_only=True)

    assert oversized.status is OrderStatus.EXPIRED
    assert oversized.exec_qty == 1.0
    assert await venue.get_positions() == []


async def test_exposure_the_account_cannot_margin_is_refused(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    small = PaperSettings(starting_balance=100.0, maker_fee=0.0, taker_fee=0.0, slippage_bps=0.0)
    venue = await _venue(market, clock, tmp_path / "book.db", small)

    with pytest.raises(DefinitiveOrderRejection, match="margin is insufficient"):
        await venue.create_order(SYMBOL, "BUY", "MARKET", 2.0)
    with pytest.raises(DefinitiveOrderRejection, match="margin is insufficient"):
        await venue.create_order(SYMBOL, "BUY", "LIMIT", 2.0, price=99.0)
    await venue.set_leverage_strict(SYMBOL, 3)
    assert (await venue.create_order(SYMBOL, "BUY", "MARKET", 2.0)).status is OrderStatus.FILLED
    (position,) = await venue.get_positions()
    assert position.leverage == 3.0
    assert position.initial_margin == pytest.approx(200.0 / 3)


async def test_what_the_venue_would_not_accept_is_never_sent(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    venue = await _venue(market, clock, tmp_path / "book.db")

    with pytest.raises(OrderNotSent, match="rounds to zero"):
        await venue.create_order(SYMBOL, "BUY", "MARKET", 0.0004)
    market.min_quantity = 0.01
    with pytest.raises(OrderNotSent, match="below minimum"):
        await venue.create_order(SYMBOL, "BUY", "MARKET", 0.005)
    market.min_quantity = None
    with pytest.raises(OrderNotSent, match="order value is below minimum"):
        await venue.create_order(SYMBOL, "BUY", "MARKET", 0.01)
    await venue.create_order(SYMBOL, "BUY", "MARKET", 1.0, client_order_id="once")
    with pytest.raises(DefinitiveOrderRejection, match="already used"):
        await venue.create_order(SYMBOL, "BUY", "MARKET", 1.0, client_order_id="once")


async def test_a_cancel_is_confirmed_by_the_next_read_and_history_stays_readable(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    venue = await _venue(market, clock, tmp_path / "book.db")
    resting = await venue.create_order(SYMBOL, "BUY", "LIMIT", 1.0, price=90.0, client_order_id="r")

    with pytest.raises(UnsupportedOperation):
        await venue.cancel_algo_order(SYMBOL, resting.order_id)
    await venue.cancel_order(SYMBOL, client_order_id="r")
    market.prices["BTCUSDT"] = 80.0

    by_label = await venue.get_order(SYMBOL, client_order_id="r")
    assert by_label.status is OrderStatus.CANCELED
    assert by_label.exec_qty == 0
    assert (await venue.cancel_order(SYMBOL, order_id=resting.order_id))["status"] == "CANCELED"
    assert await venue.get_order(SYMBOL, order_id="no-such-order") is None
    history = await venue.get_orders(SYMBOL, START - timedelta(days=1), START + timedelta(days=1))
    assert [order.order_id for order in history] == [resting.order_id]


async def test_a_reopened_book_answers_exactly_as_before(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    """재시작 뒤의 복구 조회가 재시작 전과 같은 답을 낸다."""

    path = tmp_path / "book.db"
    before = await _venue(market, clock, path)
    await before.set_leverage_strict(SYMBOL, 2)
    await before.create_order(SYMBOL, "BUY", "MARKET", 1.5, client_order_id="entry")
    await before.create_order(SYMBOL, "SELL", "STOP_MARKET", 1.5, price=90.0, client_order_id="sl")
    await before.create_order(SYMBOL, "BUY", "LIMIT", 0.5, price=80.0, client_order_id="add")
    answers = (
        await before.get_open_orders_strict(),
        await before.get_positions(),
        await before.get_balance(),
        await before.get_order(SYMBOL, client_order_id="entry"),
    )
    await before.close()

    after = await _venue(market, clock, path)

    assert (
        await after.get_open_orders_strict(),
        await after.get_positions(),
        await after.get_balance(),
        await after.get_order(SYMBOL, client_order_id="entry"),
    ) == answers
    # 이어서 거래해도 식별자가 겹치지 않는다.
    following = await after.create_order(SYMBOL, "BUY", "MARKET", 0.1)
    assert int(following.order_id) == 4


async def test_funding_is_charged_on_the_position_held_at_settlement(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    path = tmp_path / "book.db"
    venue = await _venue(market, clock, path)
    await venue.create_order(SYMBOL, "BUY", "MARKET", 2.0)
    first = START + timedelta(hours=8)
    second = START + timedelta(hours=16)
    market.funding["BTCUSDT"] = [
        FundingRate("BTCUSDT", 0.0001, first, 105.0),
        FundingRate("BTCUSDT", -0.0002, second, None),
    ]
    market.candles["BTCUSDT"] = _minute(second, open_=110.0)
    clock.now = first + timedelta(hours=1)
    # 두 번째 정산 전에 절반을 줄인다. 정산은 그 시각의 포지션에 매긴다.
    await venue.create_order(SYMBOL, "SELL", "MARKET", 1.0, reduce_only=True)
    clock.now = second + timedelta(minutes=1)
    wallet_before = (await venue.get_balance())["USDT"].total

    events = await venue.get_account_funding_fee_events(START, clock.now)

    paid = calculate_funding_cost(0.0001, notional=2.0 * 105.0, side=PositionSide.LONG)
    received = calculate_funding_cost(-0.0002, notional=1.0 * 110.0, side=PositionSide.LONG)
    assert [(event.event_type, event.event_time) for event in events] == [
        ("funding_fee", first),
        ("funding_fee", second),
    ]
    assert [event.amount for event in events] == pytest.approx([paid, received])
    assert events[0].event_id != events[1].event_id
    # 정산은 한 번만 반영된다: 다시 묻고 다시 열어도 같다.
    assert await venue.get_funding_fee_events(SYMBOL, START, clock.now) == events
    await venue.close()
    reopened = await _venue(market, clock, path)
    assert await reopened.get_account_funding_fee_events(START, clock.now) == events
    assert (await reopened.get_balance())["USDT"].total == pytest.approx(wallet_before)


async def test_a_short_receives_a_positive_rate(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    venue = await _venue(market, clock, tmp_path / "book.db")
    await venue.create_order(SYMBOL, "SELL", "MARKET", 1.0)
    settled = START + timedelta(hours=8)
    market.funding["BTCUSDT"] = [FundingRate("BTCUSDT", 0.0003, settled, 100.0)]
    clock.now = settled + timedelta(seconds=1)

    (event,) = await venue.get_account_funding_fee_events(START, clock.now)

    assert event.amount == pytest.approx(
        calculate_funding_cost(0.0003, notional=100.0, side=PositionSide.SHORT)
    )
    assert event.amount < 0


async def test_a_pushed_price_fires_a_resting_stop_without_a_request(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    venue = await _venue(market, clock, tmp_path / "book.db")
    await venue.create_order(SYMBOL, "BUY", "MARKET", 1.0)
    stop = await venue.create_order(SYMBOL, "SELL", "STOP_MARKET", 1.0, price=95.0)
    binding = venue.market_stream([SYMBOL])
    binding.manager.add_stream_data_handler(binding.mark_price_streams[SYMBOL], _parse(binding))
    reads = market.price_reads

    await market.manager.push("BTCUSDT", 94.5, clock.now)
    await _settled(venue)

    # The account itself, read without a refreshing call.
    assert stop.order_id not in _resting(venue)
    assert market.price_reads == reads
    assert (await venue.get_order(SYMBOL, stop.order_id)).avg_price == pytest.approx(
        94.5 * (1 - SETTINGS.slippage_bps / 10_000)
    )


async def test_the_price_tap_reports_the_subscriptions_its_manager_reports(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    """구독 상태는 감싼 관리자의 것이다. 관리자에 없으면 tap도 지어내지 않는다."""

    venue = await _venue(market, clock, tmp_path / "book.db")
    assert not hasattr(venue.market_stream([SYMBOL]).manager, "get_subscription_status")

    async def status() -> dict:
        return {"connection_state": "connected", "active": ["btcusdt@price"]}

    market.manager.get_subscription_status = status  # type: ignore[attr-defined]
    tapped = venue.market_stream([SYMBOL]).manager
    assert await tapped.get_subscription_status() == await status()  # type: ignore[attr-defined]


def _resting(venue: PaperExchange) -> set[str]:
    return {order.order_id for order in venue._account.resting()}  # noqa: SLF001


def _parse(binding):
    async def handler(event):
        binding.manager.parse_mark_price_stream(event)

    return handler


async def _settled(venue: PaperExchange) -> None:
    import asyncio

    while venue._tasks:  # noqa: SLF001 - waiting for the push this check made
        await asyncio.gather(*venue._tasks)  # noqa: SLF001


def _minute(at: datetime, *, open_: float):
    import pandas as pd

    return pd.DataFrame(
        {
            "date": [pd.Timestamp(at)],
            "open": [open_],
            "high": [open_],
            "low": [open_],
            "close": [open_],
            "volume": [1.0],
        }
    )


async def test_two_reads_racing_for_one_settlement_charge_it_once(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    """런너의 계좌 감사는 잔고와 포지션을 동시에 읽는다. 같은 정산을 두 번 매기지 않는다."""

    import asyncio

    venue = await _venue(market, clock, tmp_path / "book.db")
    entry = await venue.create_order(SYMBOL, "BUY", "MARKET", 1.0)
    settled = START + timedelta(hours=8)
    market.funding["BTCUSDT"] = [FundingRate("BTCUSDT", 0.001, settled, 100.0)]
    clock.now = settled + timedelta(seconds=1)

    await asyncio.gather(
        venue.get_account_funding_fee_events(START, clock.now),
        venue.get_funding_fee_events(SYMBOL, START, clock.now),
    )

    wallet = (await venue.get_balance())["USDT"].total
    assert wallet == pytest.approx(10_000.0 - entry.commission - 1.0 * 100.0 * 0.001)


async def test_limit_and_trigger_prices_rest_on_the_venues_tick(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    """커넥터가 보낼 때처럼 지정가·트리거 가격을 거래소 tick에 맞춘다."""

    venue = await _venue(market, clock, tmp_path / "book.db")
    await venue.create_order(SYMBOL, "BUY", "MARKET", 1.0)

    target = await venue.create_order(SYMBOL, "SELL", "TAKE_PROFIT_MARKET", 1.0, price=110.04)
    limit = await venue.create_order(SYMBOL, "BUY", "LIMIT", 0.5, price=95.06)

    assert target.price == 110.0
    assert limit.price == 95.1


async def test_an_account_read_reports_the_book_and_fills_nothing(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    """계좌 조회는 장부를 그대로 보고한다. 조회한 감사가 원장보다 먼저 체결을 보면 안 된다."""

    venue = await _venue(market, clock, tmp_path / "book.db")
    await venue.create_order(SYMBOL, "BUY", "MARKET", 1.0)
    stop = await venue.create_order(SYMBOL, "SELL", "STOP_MARKET", 1.0, price=95.0)
    market.prices["BTCUSDT"] = 90.0

    (position,) = await venue.get_positions()
    await venue.get_position(SYMBOL)
    await venue.get_balance()

    assert position.position_amount == 1.0
    assert [order.order_id for order in await venue.get_open_orders(SYMBOL)] == [stop.order_id]
    assert [order.order_id for order in await venue.get_open_orders_strict()] == [stop.order_id]
    (still,) = await venue.get_positions()
    assert still.position_amount == 1.0

    # 그 주문을 직접 묻는 쪽은 바로 답을 받는다.
    assert (await venue.get_order(SYMBOL, stop.order_id)).status is OrderStatus.FILLED


async def test_what_the_book_fills_on_its_own_is_pushed_on_its_order_stream(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    import asyncio

    venue = await _venue(market, clock, tmp_path / "book.db")
    await venue.create_order(SYMBOL, "BUY", "MARKET", 1.0)
    stop = await venue.create_order(SYMBOL, "SELL", "STOP_MARKET", 1.0, price=95.0)
    resting = await venue.create_order(SYMBOL, "BUY", "LIMIT", 0.5, price=80.0)
    binding = venue.order_stream()
    heard = []

    async def on_event(event):
        heard.extend(binding.manager.parse_order_streams(event))

    for event in binding.order_events:
        binding.manager.add_user_stream_event_handler(event, on_event)
    await binding.manager.start()
    prices = venue.market_stream([SYMBOL])
    prices.manager.add_stream_data_handler(prices.mark_price_streams[SYMBOL], _parse(prices))

    await market.manager.push("BTCUSDT", 94.0, clock.now)
    await _settled(venue)
    await venue.cancel_order(SYMBOL, order_id=resting.order_id)
    await _settled(venue)

    assert [(order.order_id, order.status) for order in heard] == [
        (stop.order_id, OrderStatus.FILLED),
        (resting.order_id, OrderStatus.CANCELED),
    ]
    assert heard[0].conditional_triggered
    assert binding.manager.connected and binding.manager.connection_epoch == 1
    await venue.close()
    assert not binding.manager.connected
    assert asyncio.iscoroutinefunction(binding.manager.publish)


async def test_a_stale_price_is_asked_for_while_orders_rest(
    market: PublicMarket, tmp_path: Path
) -> None:
    """가격 스트림이 없거나 끊기면 REST 가격으로 대기 주문을 계속 본다."""

    import asyncio

    venue = PaperExchange(market, settings=SETTINGS, path=tmp_path / "book.db", watch_interval=0.01)
    await venue.initialize()
    await venue.create_order(SYMBOL, "BUY", "MARKET", 1.0)
    stop = await venue.create_order(SYMBOL, "SELL", "STOP_MARKET", 1.0, price=95.0)
    market.prices["BTCUSDT"] = 94.0

    for _ in range(200):
        if stop.order_id not in _resting(venue):
            break
        await asyncio.sleep(0.01)
    await venue.close()

    assert stop.order_id not in _resting(venue)


async def test_one_order_through_flat_opens_the_rest_at_its_price(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    free = PaperSettings(starting_balance=10_000.0, maker_fee=0.0, taker_fee=0.0, slippage_bps=0.0)
    venue = await _venue(market, clock, tmp_path / "book.db", free)
    await venue.create_order(SYMBOL, "BUY", "MARKET", 1.0)
    market.prices["BTCUSDT"] = 110.0

    await venue.create_order(SYMBOL, "SELL", "MARKET", 3.0)

    (position,) = await venue.get_positions()
    assert position.direction is ExchangePositionDirection.SHORT
    assert position.position_amount == 2.0
    assert position.avg_price == 110.0
    assert (await venue.get_balance())["USDT"].total == pytest.approx(10_010.0)


async def test_a_resting_limit_that_adds_exposure_holds_its_margin(
    market: PublicMarket, clock: Clock, tmp_path: Path
) -> None:
    venue = await _venue(market, clock, tmp_path / "book.db")
    await venue.set_leverage_strict(SYMBOL, 2)

    await venue.create_order(SYMBOL, "BUY", "LIMIT", 10.0, price=90.0)

    balance = (await venue.get_balance())["USDT"]
    assert balance.used == pytest.approx(10.0 * 90.0 / 2)
    assert balance.free == pytest.approx(10_000.0 - 450.0)


async def test_another_instruments_loss_counts_against_new_exposure(
    clock: Clock, tmp_path: Path
) -> None:
    """교차 증거금: 다른 종목의 미실현 손실도 새 진입의 여유 증거금에서 뺀다."""

    market = PublicMarket({"BTCUSDT": 100.0, "ETHUSDT": 100.0})
    small = PaperSettings(starting_balance=200.0, maker_fee=0.0, taker_fee=0.0, slippage_bps=0.0)
    venue = await _venue(market, clock, tmp_path / "book.db", small)
    await venue.set_leverage_strict("ETH/USDT:USDT", 10)
    await venue.set_leverage_strict(SYMBOL, 10)
    await venue.create_order("ETH/USDT:USDT", "BUY", "MARKET", 10.0)  # margin 100
    binding = venue.market_stream(["ETH/USDT:USDT"])
    binding.manager.add_stream_data_handler(
        binding.mark_price_streams["ETH/USDT:USDT"], _parse(binding)
    )
    await market.manager.push("ETHUSDT", 95.0, clock.now)  # 50 down
    await _settled(venue)

    # free: 200 - 100 margin - 50 loss = 50; 6 BTC at 10x needs 60.
    with pytest.raises(DefinitiveOrderRejection, match="margin is insufficient"):
        await venue.create_order(SYMBOL, "BUY", "MARKET", 6.0)
    assert (await venue.create_order(SYMBOL, "BUY", "MARKET", 4.0)).status is OrderStatus.FILLED


async def test_a_failed_write_leaves_memory_as_the_file_has_it(
    market: PublicMarket, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """파일이 롤백되면 메모리의 잔고·포지션도 되돌아가, 재시작한 답과 같다."""

    path = tmp_path / "book.db"
    venue = await _venue(market, clock, path)
    await venue.create_order(SYMBOL, "BUY", "MARKET", 1.0, client_order_id="paper-2")
    # A caller's id that is what the book would have generated next.
    second = await venue.create_order(SYMBOL, "BUY", "MARKET", 1.0)
    assert second.client_order_id != "paper-2"

    def refuse(order):
        raise RuntimeError("disk full")

    monkeypatch.setattr(venue._store, "save_order", refuse)  # noqa: SLF001
    with pytest.raises(RuntimeError, match="disk full"):
        await venue.create_order(SYMBOL, "BUY", "MARKET", 1.0)
    monkeypatch.undo()
    in_memory = (await venue.get_positions(), (await venue.get_balance())["USDT"].total)
    await venue.close()

    reopened = await _venue(market, clock, path)
    assert (await reopened.get_positions(), (await reopened.get_balance())["USDT"].total) == (
        in_memory
    )
    assert in_memory[0][0].position_amount == 2.0
