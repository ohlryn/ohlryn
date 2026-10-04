"""Resting orders that come due together are confirmed by one open-order listing.

A grid's levels, restored together or placed in one burst, came due on the same
tick every five minutes, and each was a lookup of its own -- two requests on
Bybit. Seventy-six levels held a tick for seconds, on candle boundaries
included. These pin what a listing may stand in for, what it may not, and that
orders polled together drift apart again.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from _bybit_fixtures import FakeResponse as BybitResponse
from _bybit_fixtures import client_with as bybit_with
from _execution_doubles import (
    NOW,
    MemoryEventSink,
    MemoryRepository,
    MutableClock,
)
from _live_fixtures import client_with as binance_with
from _live_fixtures import order_row as binance_order
from _live_fixtures import user_trade as binance_trade

from ohlryn.live import (
    ExchangeOrder,
    ExchangePositionSide,
    ExchangeRateLimited,
    ExecutionOrderRole,
    ExecutionStatus,
    LiveExecutionCoordinator,
    OrderSide,
    OrderStatus,
    TimeInForce,
)
from ohlryn.live.exchange.base import UnsupportedOperation
from ohlryn.live.execution import ExecutionCheckpoint, ExecutionOrderSnapshot
from ohlryn.models.trade import OrderType

SAFETY_NET = timedelta(minutes=5)


def _client_id(index: int) -> str:
    return f"oh1_{index:032x}"


def resting(index: int, **changes: object) -> ExecutionOrderSnapshot:
    """A grid level acknowledged an hour ago and due now."""

    created = NOW - timedelta(hours=1)
    snapshot = ExecutionOrderSnapshot(
        client_order_id=_client_id(index),
        order_id=f"venue-{index}",
        symbol="BTC/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        amount=1.0,
        price=100.0 - index,
        reduce_only=False,
        role=ExecutionOrderRole.PRIMARY,
        strategy_id="grid",
        status=ExecutionStatus.PENDING,
        cumulative_filled_quantity=0.0,
        cumulative_filled_quote=0.0,
        average_fill_price=0.0,
        created_at=created,
        updated_at=created,
        deadline=NOW,
        cancel_requested_at=None,
        last_fill_at=None,
        event_sequence=1,
        rests=True,
        time_in_force=TimeInForce.GTC,
    )
    return replace(snapshot, **changes)


def venue_row(
    snapshot: ExecutionOrderSnapshot,
    *,
    status: OrderStatus = OrderStatus.PENDING,
    executed_quantity: float = 0.0,
    conditional_triggered: bool = False,
) -> ExchangeOrder:
    return ExchangeOrder(
        order_id=snapshot.order_id,
        client_order_id=snapshot.client_order_id,
        symbol=snapshot.symbol,
        status=status,
        type=snapshot.order_type,
        side=snapshot.side,
        position_side=ExchangePositionSide.BOTH,
        price=snapshot.price or 0.0,
        avg_price=(snapshot.price or 0.0) if executed_quantity else 0.0,
        orig_qty=snapshot.amount,
        exec_qty=executed_quantity,
        exec_quote=executed_quantity * (snapshot.price or 0.0),
        time_in_force=TimeInForce.GTC,
        updated_at=NOW,
        conditional_triggered=conditional_triggered,
    )


class ListingExchange:
    """A venue that lists open orders and answers lookups, and counts both."""

    def __init__(self, listed=(), lookups=None, listing_error: Exception | None = None) -> None:
        self.listed = list(listed)
        self.lookups = dict(lookups or {})
        self.listing_error = listing_error
        self.listings: list[str] = []
        self.order_reads: list[str] = []

    async def get_open_orders_strict(self, symbol: str | None = None) -> list[ExchangeOrder]:
        self.listings.append(symbol)
        if self.listing_error is not None:
            raise self.listing_error
        return [row for row in self.listed if row.symbol == symbol]

    async def get_order(self, *, symbol, order_id=None, client_order_id=None):
        self.order_reads.append(client_order_id)
        return self.lookups.get(client_order_id)

    async def cancel_order(self, **_kwargs: object) -> dict[str, str]:
        return {"status": "CANCELED"}


async def restored(
    exchange: object,
    *snapshots: ExecutionOrderSnapshot,
    clock: MutableClock | None = None,
) -> LiveExecutionCoordinator:
    repository = MemoryRepository(
        ExecutionCheckpoint(
            revision=1,
            saved_at=NOW,
            orders=snapshots,
            unmatched_updates=(),
            pending_events=(),
            position_event_sequence=0,
        )
    )
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
        clock=clock or MutableClock(),
    )
    await coordinator.recover([])
    coordinator.poll_resting_every(SAFETY_NET)
    return coordinator


def on_the_cadence(deadline: datetime, now: datetime = NOW) -> bool:
    return now + SAFETY_NET * 0.9 <= deadline <= now + SAFETY_NET


async def test_resting_orders_due_together_are_confirmed_by_one_listing() -> None:
    levels = [resting(index) for index in range(5)]
    exchange = ListingExchange(listed=[venue_row(level) for level in levels])
    coordinator = await restored(exchange, *levels)
    saved_before = coordinator._repository.checkpoint

    changed = await coordinator.tick(NOW)

    # A restart after this tick does not find them all due at once again.
    saved = coordinator._repository.checkpoint
    assert saved is not saved_before
    assert all(on_the_cadence(order.deadline) for order in saved.orders)

    assert exchange.listings == ["BTC/USDT:USDT"]
    assert exchange.order_reads == []
    assert {order.client_order_id for order in changed} == {
        level.client_order_id for level in levels
    }
    for level in levels:
        order = coordinator.get_order(level.client_order_id)
        assert order.status is ExecutionStatus.PENDING
        assert order.last_venue_observed_at == NOW
        assert on_the_cadence(order.deadline)


async def test_an_order_missing_from_the_listing_is_still_asked_about_and_can_fill() -> None:
    """Missing is not finished: the lookup is what says it filled."""

    levels = [resting(index) for index in range(3)]
    filled = levels[1]
    exchange = ListingExchange(
        listed=[venue_row(levels[0]), venue_row(levels[2])],
        lookups={
            filled.client_order_id: venue_row(
                filled, status=OrderStatus.FILLED, executed_quantity=1.0
            )
        },
    )
    coordinator = await restored(exchange, *levels)

    await coordinator.tick(NOW)

    assert exchange.listings == ["BTC/USDT:USDT"]
    assert exchange.order_reads == [filled.client_order_id]
    order = coordinator.get_order(filled.client_order_id)
    assert order.status is ExecutionStatus.FILLED
    assert order.cumulative_filled_quantity == pytest.approx(1.0)


async def test_an_order_missing_from_the_listing_and_cancelled_is_closed_by_its_lookup() -> None:
    levels = [resting(index) for index in range(2)]
    exchange = ListingExchange(
        listed=[venue_row(levels[0])],
        lookups={levels[1].client_order_id: venue_row(levels[1], status=OrderStatus.CANCELED)},
    )
    coordinator = await restored(exchange, *levels)

    await coordinator.tick(NOW)

    assert exchange.order_reads == [levels[1].client_order_id]
    assert coordinator.get_order(levels[1].client_order_id).status is ExecutionStatus.CANCELED
    assert coordinator.get_order(levels[0].client_order_id).status is ExecutionStatus.PENDING


async def test_an_order_missing_from_the_listing_and_from_the_lookup_is_not_closed() -> None:
    levels = [resting(index) for index in range(2)]
    exchange = ListingExchange(listed=[venue_row(levels[0])])
    coordinator = await restored(exchange, *levels)

    await coordinator.tick(NOW)

    assert exchange.order_reads == [levels[1].client_order_id]
    assert coordinator.get_order(levels[1].client_order_id).status is ExecutionStatus.PENDING


@pytest.mark.parametrize(
    "listed_as",
    [
        {"status": OrderStatus.PARTIALLY_FILLED, "executed_quantity": 0.4},
        {"conditional_triggered": True},
        {"status": OrderStatus.CANCELED},
        {"order_id": "venue-other"},
    ],
    ids=["an-unapplied-fill", "triggered", "terminal", "another-venue-id"],
)
async def test_a_listed_order_that_changed_is_asked_about_on_its_own(listed_as) -> None:
    """A listing carries no fill detail; the lookup that fetches it applies the change."""

    levels = [resting(index) for index in range(2)]
    looked_up = venue_row(levels[1], status=OrderStatus.PARTIALLY_FILLED, executed_quantity=0.4)
    order_id = listed_as.pop("order_id", levels[1].order_id)
    shown = replace(venue_row(levels[1], **listed_as), order_id=order_id)
    exchange = ListingExchange(
        listed=[venue_row(levels[0]), shown],
        lookups={levels[1].client_order_id: looked_up},
    )
    coordinator = await restored(exchange, *levels)

    await coordinator.tick(NOW)

    assert exchange.order_reads == [levels[1].client_order_id]
    order = coordinator.get_order(levels[1].client_order_id)
    assert order.status is ExecutionStatus.PARTIALLY_FILLED
    assert order.cumulative_filled_quantity == pytest.approx(0.4)


async def test_a_partly_filled_order_listed_as_known_is_confirmed() -> None:
    levels = [
        resting(0),
        resting(
            1,
            status=ExecutionStatus.PARTIALLY_FILLED,
            cumulative_filled_quantity=0.4,
            cumulative_filled_quote=39.6,
            average_fill_price=99.0,
        ),
    ]
    exchange = ListingExchange(
        listed=[
            venue_row(levels[0]),
            venue_row(levels[1], status=OrderStatus.PARTIALLY_FILLED, executed_quantity=0.4),
        ]
    )
    coordinator = await restored(exchange, *levels)

    await coordinator.tick(NOW)

    assert exchange.order_reads == []
    assert coordinator.get_order(levels[1].client_order_id).cumulative_filled_quantity == 0.4


async def test_two_rows_naming_one_order_confirm_neither() -> None:
    levels = [resting(index) for index in range(2)]
    shown = venue_row(levels[1])
    exchange = ListingExchange(
        listed=[venue_row(levels[0]), shown, shown],
        lookups={levels[1].client_order_id: shown},
    )
    coordinator = await restored(exchange, *levels)

    await coordinator.tick(NOW)

    assert exchange.order_reads == [levels[1].client_order_id]


@pytest.mark.parametrize(
    "failure",
    [
        ValueError("incomplete open order response"),
        UnsupportedOperation("venue does not confirm complete open-order observations"),
    ],
    ids=["failed", "unsupported"],
)
async def test_a_listing_that_fails_falls_back_to_one_lookup_per_order(failure) -> None:
    levels = [resting(index) for index in range(3)]
    exchange = ListingExchange(
        listing_error=failure,
        lookups={level.client_order_id: venue_row(level) for level in levels},
    )
    coordinator = await restored(exchange, *levels)

    await coordinator.tick(NOW)

    assert exchange.listings == ["BTC/USDT:USDT"]
    assert exchange.order_reads == [level.client_order_id for level in levels]
    for level in levels:
        assert on_the_cadence(coordinator.get_order(level.client_order_id).deadline)


async def test_a_refused_listing_is_not_followed_by_lookups_into_the_same_refusal() -> None:
    levels = [resting(index) for index in range(3)]
    exchange = ListingExchange(listing_error=ExchangeRateLimited(-1003, "too many requests"))
    coordinator = await restored(exchange, *levels)

    with pytest.raises(ExchangeRateLimited):
        await coordinator.tick(NOW)

    assert exchange.order_reads == []
    assert all(coordinator.get_order(level.client_order_id).deadline == NOW for level in levels)


async def test_one_due_resting_order_is_asked_about_on_its_own() -> None:
    """A listing costs Binance two requests where a lookup costs one."""

    level = resting(0)
    exchange = ListingExchange(
        listed=[venue_row(level)], lookups={level.client_order_id: venue_row(level)}
    )
    coordinator = await restored(exchange, level, resting(1, deadline=NOW + timedelta(minutes=1)))

    await coordinator.tick(NOW)

    assert exchange.listings == []
    assert exchange.order_reads == [level.client_order_id]


async def test_orders_not_simply_resting_keep_their_own_lookup() -> None:
    """Not resting, awaiting a cancel, or never acknowledged: each asked about as before."""

    levels = [resting(index) for index in range(2)]
    others = [
        resting(10, rests=False, deadline=NOW),
        resting(11, status=ExecutionStatus.CANCEL_PENDING, cancel_requested_at=NOW),
        resting(12, order_id=None),
    ]
    exchange = ListingExchange(
        listed=[venue_row(snapshot) for snapshot in (*levels, *others)],
        lookups={snapshot.client_order_id: venue_row(snapshot) for snapshot in others},
    )
    coordinator = await restored(exchange, *levels, *others)

    await coordinator.tick(NOW)

    assert exchange.listings == ["BTC/USDT:USDT"]
    assert sorted(exchange.order_reads) == sorted(other.client_order_id for other in others)


async def test_each_instrument_is_listed_once() -> None:
    btc = [resting(index) for index in range(2)]
    eth = [resting(index, symbol="ETH/USDT:USDT") for index in range(2, 4)]
    exchange = ListingExchange(listed=[venue_row(level) for level in (*btc, *eth)])
    coordinator = await restored(exchange, *btc, *eth)

    await coordinator.tick(NOW)

    assert sorted(exchange.listings) == ["BTC/USDT:USDT", "ETH/USDT:USDT"]
    assert exchange.order_reads == []


async def test_orders_restored_together_come_due_on_different_ticks() -> None:
    """Restored together, polled together once, then spread across the cadence's tenth."""

    levels = [resting(index) for index in range(40)]
    exchange = ListingExchange(listed=[venue_row(level) for level in levels])
    clock = MutableClock()
    coordinator = await restored(exchange, *levels, clock=clock)

    await coordinator.tick(NOW)

    deadlines = [coordinator.get_order(level.client_order_id).deadline for level in levels]
    assert all(on_the_cadence(deadline) for deadline in deadlines)
    five_second_ticks = {(deadline - NOW) // timedelta(seconds=5) for deadline in deadlines}
    assert len(five_second_ticks) >= 4

    # And the next one asks only about those due by then, not all forty.
    clock.current = min(deadlines)
    changed = await coordinator.tick(clock.current)
    due = sum(deadline <= clock.current for deadline in deadlines)
    assert 0 < len(changed) == due < len(levels)


async def test_the_fast_fallback_cadence_is_not_spread() -> None:
    levels = [resting(index) for index in range(2)]
    exchange = ListingExchange(listed=[venue_row(level) for level in levels])
    coordinator = await restored(exchange, *levels)
    coordinator.poll_resting_every(None)

    await coordinator.tick(NOW)

    assert {coordinator.get_order(level.client_order_id).deadline for level in levels} == {
        NOW + timedelta(seconds=10)
    }


# -- through the connectors ------------------------------------------------


async def test_binance_lists_once_and_looks_up_only_the_missing_order() -> None:
    levels = [resting(index) for index in range(4)]
    filled = levels[3]

    def listed(level: ExecutionOrderSnapshot) -> dict:
        return binance_order(
            order_id=level.order_id,
            status="NEW",
            executed_qty="0",
            clientOrderId=level.client_order_id,
            price=str(level.price),
            origQty="1",
        )

    client, session = binance_with(
        [listed(level) for level in levels[:3]],
        {"orders": []},
        binance_order(
            order_id=filled.order_id,
            status="FILLED",
            executed_qty="1",
            avg_price=str(filled.price),
            cum_quote=str(filled.price),
            clientOrderId=filled.client_order_id,
            origQty="1",
        ),
        [binance_trade(order_id=filled.order_id, price=str(filled.price), qty="1")],
    )
    coordinator = await restored(client, *levels)

    await coordinator.tick(NOW)

    assert session.endpoints() == [
        "/v1/openOrders",
        "/v1/openAlgoOrders",
        "/v1/order",
        "/v1/userTrades",
    ]
    assert session.remaining == 0
    assert coordinator.get_order(filled.client_order_id).status is ExecutionStatus.FILLED
    for level in levels[:3]:
        assert on_the_cadence(coordinator.get_order(level.client_order_id).deadline)


def _bybit_row(level: ExecutionOrderSnapshot, **overrides: object) -> dict:
    row: dict[str, object] = {
        "orderId": level.order_id,
        "orderLinkId": level.client_order_id,
        "symbol": "BTCUSDT",
        "orderStatus": "New",
        "orderType": "Limit",
        "side": "Buy",
        "positionIdx": 0,
        "price": str(level.price),
        "avgPrice": "",
        "qty": "1",
        "cumExecQty": "0",
        "cumExecValue": "0",
        "cumFeeDetail": {},
        "timeInForce": "GTC",
        "updatedTime": "1700000000000",
    }
    row.update(overrides)
    return row


def _bybit_ok(rows: list[dict]) -> BybitResponse:
    return BybitResponse(
        {"retCode": 0, "retMsg": "OK", "result": {"list": rows, "nextPageCursor": ""}}
    )


async def test_bybit_lists_once_and_looks_up_only_the_missing_order() -> None:
    """Before, each of these four was two requests; now the listing is one."""

    levels = [resting(index) for index in range(4)]
    filled = levels[3]
    client, session = bybit_with(
        _bybit_ok([_bybit_row(level) for level in levels[:3]]),
        _bybit_ok(
            [
                _bybit_row(
                    filled,
                    orderStatus="Filled",
                    avgPrice=str(filled.price),
                    cumExecQty="1",
                    cumExecValue=str(filled.price),
                )
            ]
        ),
        _bybit_ok([]),
    )
    coordinator = await restored(client, *levels)

    await coordinator.tick(NOW)

    assert [request["url"].split("/v5")[-1] for request in session.requests] == [
        "/order/realtime",
        "/order/history",
        "/order/realtime",
    ]
    assert session.requests[0]["params"]["symbol"] == "BTCUSDT"
    assert coordinator.get_order(filled.client_order_id).status is ExecutionStatus.FILLED
    for level in levels[:3]:
        assert on_the_cadence(coordinator.get_order(level.client_order_id).deadline)
