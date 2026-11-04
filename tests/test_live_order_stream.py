"""The push feed beside the poll: what it adds, and what it must not become.

A venue that publishes its own order updates lets a fill be acted on in the
second it happened. What is pinned here is that the stream is an accelerator
and nothing more -- a run whose socket never opens, or opens and then throws,
reaches the same conclusions by polling, because polling is what a fill is.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from _execution_doubles import MemoryRepository, NullEventSink
from _live_driver_fixtures import ReplayVenue, candles

from ohlryn.application.live.streams import (
    PRICE_STALE_AFTER,
    MarkPriceCache,
    StreamedFills,
    StreamedPrices,
    order_stream_binding,
)
from ohlryn.live import (
    ExchangeOrder,
    ExchangePositionSide,
    ExecutionStatus,
    InstrumentSymbols,
    LiveExecutionCoordinator,
    MarketStreamBinding,
    MarkPrice,
    OrderIntent,
    OrderSide,
    OrderStatus,
    OrderStreamBinding,
    StreamData,
    TimeInForce,
)
from ohlryn.live.exchange.base import UnsupportedOperation
from ohlryn.live.exchange.stream import SubscriptionManager
from ohlryn.models.trade import OrderType

_SYMBOL = "EXAMPLE/USDT:USDT"
_NOW = datetime(2026, 3, 1, tzinfo=UTC)


def _order(client_order_id: str = "abc") -> ExchangeOrder:
    return ExchangeOrder(
        order_id="1",
        client_order_id=client_order_id,
        symbol=_SYMBOL,
        status=OrderStatus.FILLED,
        type=OrderType.MARKET,
        side=OrderSide.BUY,
        position_side=ExchangePositionSide.BOTH,
        price=100.0,
        avg_price=100.0,
        orig_qty=1.0,
        exec_qty=1.0,
        exec_quote=100.0,
        time_in_force=TimeInForce.GTC,
        updated_at=_NOW,
    )


class _Manager:
    """A stream manager that records what was asked of it and pushes nothing."""

    def __init__(self, *, parsed=None, parse_raises: bool = False) -> None:
        self.started = False
        self.stopped = False
        self.subscribed: list[str] = []
        self.handlers: dict[str, object] = {}
        self._parsed = [] if parsed is None else parsed
        self._parse_raises = parse_raises

    def add_user_stream_event_handler(self, event_type: str, callback) -> None:
        self.handlers[event_type] = callback

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def subscribe(self, stream: str) -> int:
        self.subscribed.append(stream)
        return 1

    def parse_order_streams(self, stream_data: StreamData):
        if self._parse_raises:
            raise ValueError("a frame this run cannot read")
        return self._parsed


class _Coordinator:
    def __init__(self, *, raises: bool = False) -> None:
        self.applied: list[ExchangeOrder] = []
        self._raises = raises

    async def on_exchange_update(self, update: ExchangeOrder, **_):
        if self._raises:
            raise RuntimeError("the coordinator refused it")
        self.applied.append(update)
        return None


class _PendingExchange:
    async def create_order(self, **kwargs) -> ExchangeOrder:
        return ExchangeOrder(
            order_id="1",
            client_order_id=kwargs["client_order_id"],
            symbol="DOGEUSDT",
            status=OrderStatus.PENDING,
            type=OrderType(kwargs["order_type"]),
            side=OrderSide(kwargs["side"]),
            position_side=ExchangePositionSide.BOTH,
            price=kwargs["price"] or 0.0,
            avg_price=0.0,
            orig_qty=kwargs["amount"],
            exec_qty=0.0,
            exec_quote=0.0,
            time_in_force=TimeInForce.GTC,
            updated_at=_NOW,
        )


class _ParsingManager(_Manager):
    def __init__(self, parser) -> None:
        super().__init__()
        self._parser = parser

    def parse_order_streams(self, stream_data: StreamData):
        return self._parser.parse_order_streams(stream_data)


def _doge_symbols() -> InstrumentSymbols:
    return InstrumentSymbols.bind(
        ("DOGE/USDT:USDT",),
        lambda symbol: symbol.split(":", maxsplit=1)[0].replace("/", ""),
    )


async def _managed_doge(order_type: OrderType = OrderType.MARKET) -> LiveExecutionCoordinator:
    coordinator = LiveExecutionCoordinator(
        exchange=_PendingExchange(),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=NullEventSink(),
        instrument_symbols=_doge_symbols(),
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="client-doge",
            symbol="DOGE/USDT:USDT",
            side=OrderSide.BUY,
            order_type=order_type,
            amount=1.0,
            price=None if order_type is OrderType.MARKET else 0.2,
        )
    )
    return coordinator


def _event() -> StreamData:
    return StreamData(stream="ORDER_TRADE_UPDATE", timestamp=0, data={"o": {}})


async def test_a_pushed_order_update_reaches_the_coordinator() -> None:
    manager = _Manager(parsed=[_order()])
    coordinator = _Coordinator()
    fills = StreamedFills(
        OrderStreamBinding(manager=manager, order_events=("ORDER_TRADE_UPDATE",)), coordinator
    )

    await fills.open()
    await manager.handlers["ORDER_TRADE_UPDATE"](_event())

    assert manager.started
    assert [order.client_order_id for order in coordinator.applied] == ["abc"]


async def test_a_pushed_update_brackets_its_durable_artifact_changes() -> None:
    manager = _Manager(parsed=[_order()])
    coordinator = _Coordinator()
    transitions: list[str] = []

    async def before_update() -> None:
        transitions.append("updating")

    async def after_update() -> None:
        transitions.append("completed")

    fills = StreamedFills(
        OrderStreamBinding(manager=manager, order_events=("ORDER_TRADE_UPDATE",)),
        coordinator,
        before_update=before_update,
        after_update=after_update,
    )

    await fills.open()
    await manager.handlers["ORDER_TRADE_UPDATE"](_event())

    assert transitions == ["updating", "completed"]
    assert [order.client_order_id for order in coordinator.applied] == ["abc"]


async def test_a_pushed_update_resumes_deferred_work_after_projection() -> None:
    manager = _Manager(parsed=[_order()])
    coordinator = _Coordinator()
    transitions: list[str] = []

    async def after_projection(symbol: str, snapshot) -> None:
        assert [order.client_order_id for order in coordinator.applied] == ["abc"]
        transitions.append(symbol)

    fills = StreamedFills(
        OrderStreamBinding(manager=manager, order_events=("ORDER_TRADE_UPDATE",)),
        coordinator,
        after_projection=after_projection,
    )

    await fills.open()
    await manager.handlers["ORDER_TRADE_UPDATE"](_event())

    assert transitions == [_SYMBOL]


async def test_a_deferred_resume_failure_does_not_take_down_the_order_stream() -> None:
    manager = _Manager(parsed=[_order()])
    coordinator = _Coordinator()

    async def unavailable_resume(_symbol: str) -> None:
        raise OSError("decrease state unavailable")

    fills = StreamedFills(
        OrderStreamBinding(manager=manager, order_events=("ORDER_TRADE_UPDATE",)),
        coordinator,
        after_projection=unavailable_resume,
    )

    await fills.open()
    await manager.handlers["ORDER_TRADE_UPDATE"](_event())

    assert [order.client_order_id for order in coordinator.applied] == ["abc"]


async def test_observation_boundary_failure_does_not_drop_a_pushed_fill() -> None:
    manager = _Manager(parsed=[_order()])
    coordinator = _Coordinator()

    async def unavailable_observation() -> None:
        raise OSError("observation storage unavailable")

    fills = StreamedFills(
        OrderStreamBinding(manager=manager, order_events=("ORDER_TRADE_UPDATE",)),
        coordinator,
        before_update=unavailable_observation,
        after_update=unavailable_observation,
    )

    await fills.open()
    await manager.handlers["ORDER_TRADE_UPDATE"](_event())

    assert [order.client_order_id for order in coordinator.applied] == ["abc"]


async def test_a_topic_the_venue_will_not_send_unasked_is_asked_for() -> None:
    # Binance pushes on a listen key without being asked; Bybit sends a topic
    # only once it is subscribed. The venue says which it is, not this layer.
    manager = _Manager()
    fills = StreamedFills(
        OrderStreamBinding(manager=manager, order_events=("order",), subscriptions=("order",)),
        _Coordinator(),
    )

    await fills.open()

    assert manager.subscribed == ["order"]


async def test_a_frame_that_cannot_be_read_does_not_end_the_stream() -> None:
    """One bad payload is a payload, not an outage.

    Raising out of the handler would take the socket down for every instrument
    over one frame -- and take down the accelerator, leaving the run correct
    and slow with nothing saying why.
    """

    manager = _Manager(parse_raises=True)
    fills = StreamedFills(
        OrderStreamBinding(manager=manager, order_events=("ORDER_TRADE_UPDATE",)), _Coordinator()
    )
    await fills.open()

    await manager.handlers["ORDER_TRADE_UPDATE"](_event())

    assert not manager.stopped


async def test_an_update_the_coordinator_refuses_does_not_end_the_stream() -> None:
    manager = _Manager(parsed=[_order()])
    coordinator = _Coordinator(raises=True)
    fills = StreamedFills(
        OrderStreamBinding(manager=manager, order_events=("ORDER_TRADE_UPDATE",)), coordinator
    )
    await fills.open()

    await manager.handlers["ORDER_TRADE_UPDATE"](_event())

    assert coordinator.applied == []
    assert not manager.stopped


async def test_closing_stops_the_socket() -> None:
    manager = _Manager()
    fills = StreamedFills(
        OrderStreamBinding(manager=manager, order_events=("ORDER_TRADE_UPDATE",)), _Coordinator()
    )
    await fills.open()

    await fills.close()

    assert manager.stopped


class _NoStreamVenue:
    name = "quiet"

    def order_stream(self):
        raise UnsupportedOperation("quiet publishes no order stream")


class _NoSuchMethodVenue:
    name = "older"


class _WrongAnswerVenue:
    name = "confused"

    def order_stream(self):
        return "a socket, honest"


class _ThrowingVenue:
    name = "broken"

    def order_stream(self):
        raise RuntimeError("the credentials were not what the stream wanted")


@pytest.mark.parametrize(
    "venue",
    [_NoStreamVenue(), _NoSuchMethodVenue(), _WrongAnswerVenue(), _ThrowingVenue()],
    ids=["refuses", "never heard of it", "answers with the wrong thing", "throws"],
)
def test_a_venue_without_a_usable_stream_costs_the_run_nothing(venue) -> None:
    """Four ways not to have one, and none of them is a refusal to trade.

    A venue is a plugin and most of them are somebody else's. Asking for a
    capability it never claimed is how a run finds out it has none, and finding
    that out must leave the run running.
    """

    assert order_stream_binding(venue) is None


def test_a_binance_client_offers_its_listen_key_stream() -> None:
    from ohlryn.live import BinanceFuturesClient, Secret

    binding = order_stream_binding(
        BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s"))
    )

    assert binding is not None
    assert binding.order_events == ("ORDER_TRADE_UPDATE", "ALGO_UPDATE")
    # A listen-key stream pushes without being asked.
    assert binding.subscriptions == ()


def test_a_testnet_binance_run_is_not_given_a_production_socket() -> None:
    """The refusal that matters most here.

    The stream manager knows one websocket host and it is the production one.
    A testnet run that opened it would be reading the live account's fills into
    a run trading a different one -- so it is refused, and that run polls.
    """

    from ohlryn.live import BinanceFuturesClient, Secret

    client = BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s"), testnet=True)

    assert order_stream_binding(client) is None


def test_a_bybit_client_subscribes_to_the_topic_it_needs() -> None:
    from ohlryn.live import BybitFuturesClient, Secret

    binding = order_stream_binding(BybitFuturesClient(api_key=Secret("k"), secret_key=Secret("s")))

    assert binding is not None
    assert binding.order_events == ("order",)
    assert binding.subscriptions == ("order",)


def _algo_frame(status: str, **overrides) -> StreamData:
    """One Binance ``ALGO_UPDATE``, shaped as the venue publishes it.

    Not the ordinary order payload: the algo id is ``aid``, the owned client
    identity is ``caid``, the trigger is ``tp``, and the filled quantity is
    ``aq``.
    """

    payload = {
        "aid": 5501,
        "caid": "oh1_" + "a" * 32,
        "s": "BTCUSDT",
        "X": status,
        "S": "SELL",
        "tp": "61000",
        "ap": "60950.5",
        "q": "0.5",
        "aq": "0.5",
        "T": 1772334000000,
    }
    payload.update(overrides)
    return StreamData(stream="ALGO_UPDATE", timestamp=0, data={"o": payload})


def _binance_manager():
    from ohlryn.live import BinanceStreamManager, Secret, StreamType

    return BinanceStreamManager(
        stream_type=StreamType.PRIVATE, api_key=Secret("k"), secret_key=Secret("s")
    )


def test_a_triggered_stop_is_read_off_the_conditional_event() -> None:
    """The order whose lateness costs the most, heard when it happens.

    Binance keeps conditional orders on their own endpoint under their own
    identifier, and publishes their life under their own event. A run reading
    only ``ORDER_TRADE_UPDATE`` hears every entry in the second it happened and
    hears its stops a poll later -- which is the poll during which the position
    it thought was protected is not.
    """

    (order,) = _binance_manager().parse_order_streams(_algo_frame("TRIGGERED"))

    assert order.order_id == "5501"
    assert order.status is OrderStatus.FILLED
    assert order.type is OrderType.STOP_MARKET
    assert order.side is OrderSide.SELL
    # The trigger is the price, and the filled quantity is its own field.
    assert order.price == pytest.approx(61000.0)
    assert order.exec_qty == pytest.approx(0.5)
    assert order.avg_price == pytest.approx(60950.5)
    # Derived, because the venue publishes no cumulative quote on this event.
    assert order.exec_quote == pytest.approx(60950.5 * 0.5)
    assert order.client_order_id == "oh1_" + "a" * 32


def test_a_trigger_without_fill_quantity_stays_non_terminal_on_the_stream() -> None:
    (order,) = _binance_manager().parse_order_streams(_algo_frame("TRIGGERED", aq="0", ap="0"))

    assert order.status is OrderStatus.PENDING
    assert order.exec_qty == 0.0


def test_a_finished_algo_with_partial_quantity_is_not_reported_as_fully_filled() -> None:
    (order,) = _binance_manager().parse_order_streams(
        _algo_frame("FINISHED", q="1", aq="0.4", ap="60950.5")
    )

    assert order.status is OrderStatus.PARTIALLY_FILLED
    assert order.exec_qty == pytest.approx(0.4)


@pytest.mark.parametrize(
    "status, expected",
    [
        ("TRIGGERED", OrderStatus.FILLED),
        ("FINISHED", OrderStatus.FILLED),
        ("CANCELED", OrderStatus.CANCELED),
        ("EXPIRED", OrderStatus.EXPIRED),
        ("NEW", OrderStatus.PENDING),
    ],
)
def test_each_conditional_status_means_what_the_venue_means_by_it(status, expected) -> None:
    (order,) = _binance_manager().parse_order_streams(_algo_frame(status))

    assert order.status is expected


def test_a_conditional_status_this_run_does_not_know_is_not_guessed_at() -> None:
    # An invented status would be applied to a real order. Polling still
    # answers for it, so dropping the frame costs latency and nothing else.
    assert _binance_manager().parse_order_streams(_algo_frame("SOMETHING_NEW")) == []


def test_an_ordinary_order_event_is_still_read_as_one() -> None:
    # The conditional path must not have taken the ordinary one with it.
    frame = StreamData(
        stream="ORDER_TRADE_UPDATE",
        timestamp=0,
        data={
            "o": {
                "i": 77,
                "c": "ohlryn:1",
                "s": "BTCUSDT",
                "X": "FILLED",
                "o": "MARKET",
                "S": "BUY",
                "p": "0",
                "ap": "60000",
                "q": "1",
                "z": "1",
                "l": "1",
                "L": "60000",
                "T": 1772334000000,
            }
        },
    )

    (order,) = _binance_manager().parse_order_streams(frame)

    assert order.client_order_id == "ohlryn:1"
    assert order.status is OrderStatus.FILLED


@pytest.mark.parametrize("tif", ["GTC", "GTE_GTC"])
async def test_binance_ordinary_private_order_reaches_the_coordinator_canonically(tif) -> None:
    coordinator = await _managed_doge()
    manager = _ParsingManager(_binance_manager())
    fills = StreamedFills(
        OrderStreamBinding(manager=manager, order_events=("ORDER_TRADE_UPDATE",)), coordinator
    )
    frame = StreamData(
        stream="ORDER_TRADE_UPDATE",
        timestamp=0,
        data={
            "o": {
                "i": 77,
                "c": "client-doge",
                "s": "DOGEUSDT",
                "X": "FILLED",
                "o": "MARKET",
                "f": tif,
                "S": "BUY",
                "p": "0",
                "ap": "0.2",
                "q": "1",
                "z": "1",
                "l": "1",
                "L": "0.2",
                "T": int(_NOW.timestamp() * 1000),
            }
        },
    )

    await fills.open()
    await manager.handlers["ORDER_TRADE_UPDATE"](frame)

    snapshot = coordinator.get_order("client-doge")
    assert snapshot is not None
    assert snapshot.symbol == "DOGE/USDT:USDT"
    assert snapshot.status is ExecutionStatus.FILLED


@pytest.mark.parametrize("tif", ["GTC", "GTE_GTC"])
async def test_binance_algo_private_order_reaches_the_coordinator_canonically(tif) -> None:
    coordinator = await _managed_doge(OrderType.STOP_MARKET)
    manager = _ParsingManager(_binance_manager())
    fills = StreamedFills(
        OrderStreamBinding(manager=manager, order_events=("ALGO_UPDATE",)), coordinator
    )
    frame = _algo_frame(
        "TRIGGERED",
        f=tif,
        caid="client-doge",
        s="DOGEUSDT",
        S="BUY",
        tp="0.19",
        ap="0.2",
        q="1",
        aq="1",
        T=int(_NOW.timestamp() * 1000),
    )

    await fills.open()
    await manager.handlers["ALGO_UPDATE"](frame)

    snapshot = coordinator.get_order("client-doge")
    assert snapshot is not None
    assert snapshot.symbol == "DOGE/USDT:USDT"
    assert snapshot.status is ExecutionStatus.FILLED


async def test_bybit_private_order_batch_canonicalizes_owned_rows_without_adopting_external() -> (
    None
):
    from ohlryn.live import BybitStreamManager, Secret, StreamType

    coordinator = await _managed_doge(OrderType.LIMIT)
    parser = BybitStreamManager(
        stream_type=StreamType.PRIVATE,
        api_key=Secret("k"),
        secret_key=Secret("s"),
    )
    manager = _ParsingManager(parser)
    fills = StreamedFills(
        OrderStreamBinding(manager=manager, order_events=("order",), subscriptions=("order",)),
        coordinator,
    )
    row = {
        "orderId": "bybit-1",
        "orderLinkId": "client-doge",
        "symbol": "DOGEUSDT",
        "orderStatus": "Filled",
        "orderType": "Limit",
        "side": "Buy",
        "positionIdx": 0,
        "price": "0.2",
        "avgPrice": "0.2",
        "qty": "1",
        "cumExecQty": "1",
        "cumExecValue": "0.2",
        "cumFeeDetail": {},
        "timeInForce": "GTC",
        "updatedTime": str(int(_NOW.timestamp() * 1000)),
    }
    external = {**row, "orderId": "manual-1", "orderLinkId": "manual-client"}
    frame = StreamData(stream="order", timestamp=0, data={"data": [row, external]})

    await fills.open()
    await manager.handlers["order"](frame)

    snapshot = coordinator.get_order("client-doge")
    assert snapshot is not None
    assert snapshot.symbol == "DOGE/USDT:USDT"
    assert snapshot.status is ExecutionStatus.FILLED
    assert [order.client_order_id for order in coordinator.orders()] == ["client-doge"]


# --- prices ----------------------------------------------------------------


def _mark(price: float, at: datetime, symbol: str = "BTCUSDT") -> MarkPrice:
    return MarkPrice(
        symbol=symbol,
        price=price,
        index_price=price,
        funding_rate=0.0,
        next_funding_time=0,
        timestamp=int(at.timestamp() * 1000),
    )


def test_a_price_the_venue_just_pushed_is_the_answer() -> None:
    cache = MarkPriceCache()
    cache.record(_mark(60000.0, _NOW))

    assert cache.fresh("BTCUSDT", _NOW + timedelta(seconds=5)) == pytest.approx(60000.0)


def test_a_price_older_than_the_stream_talks_is_not_an_answer() -> None:
    """A stale price is not a cheap price, it is a wrong one.

    A mark price stream publishes about once a second, so a minute of silence
    is the stream having stopped rather than the market having stopped. Acting
    on what it last said would be acting on a market that has moved.
    """

    cache = MarkPriceCache()
    cache.record(_mark(60000.0, _NOW))

    assert cache.fresh("BTCUSDT", _NOW + PRICE_STALE_AFTER + timedelta(seconds=1)) is None


def test_a_price_stamped_in_the_future_is_not_an_answer_either() -> None:
    # A venue clock this run does not share, or a frame replayed out of order.
    # Neither is a price to act on, and "very fresh" would be the reading a
    # plain elapsed check gives it.
    cache = MarkPriceCache()
    cache.record(_mark(60000.0, _NOW + timedelta(hours=1)))

    assert cache.fresh("BTCUSDT", _NOW) is None


def test_an_instrument_the_stream_never_carried_is_not_answered_for() -> None:
    assert MarkPriceCache().fresh("BTCUSDT", _NOW) is None


async def test_a_pushed_price_reaches_the_cache() -> None:
    class _PriceManager(_Manager):
        def __init__(self, mark) -> None:
            super().__init__()
            self.stream_handlers: dict[str, object] = {}
            self._mark = mark

        def add_stream_data_handler(self, stream: str, callback) -> None:
            self.stream_handlers[stream] = callback

        def parse_mark_price_stream(self, stream_data):
            return self._mark

    manager = _PriceManager(_mark(60000.0, _NOW))
    cache = MarkPriceCache()
    prices = StreamedPrices(
        MarketStreamBinding(
            manager=manager, mark_price_streams={"BTC/USDT:USDT": "btcusdt@markPrice@1s"}
        ),
        cache,
    )

    await prices.open()
    await prices.sync(("BTC/USDT:USDT",))
    await manager.stream_handlers["btcusdt@markPrice@1s"](
        StreamData(stream="btcusdt@markPrice@1s", timestamp=0, data={})
    )

    assert manager.subscribed == ["btcusdt@markPrice@1s"]
    assert cache.fresh("BTCUSDT", _NOW) == pytest.approx(60000.0)


async def test_a_shared_price_stream_is_subscribed_once() -> None:
    class _PriceManager(_Manager):
        def __init__(self) -> None:
            super().__init__()
            self.stream_handlers: dict[str, object] = {}

        def add_stream_data_handler(self, stream: str, callback) -> None:
            self.stream_handlers[stream] = callback

    manager = _PriceManager()
    binding = MarketStreamBinding(
        manager=manager,
        mark_price_streams={
            "BTC/USDT:USDT": "shared@price",
            "ETH/USDT:USDT": "shared@price",
        },
    )

    prices = StreamedPrices(binding, MarkPriceCache())
    await prices.open()
    await prices.sync(("BTC/USDT:USDT", "ETH/USDT:USDT"))

    assert manager.subscribed == ["shared@price"]
    assert list(manager.stream_handlers) == ["shared@price"]


async def test_price_stream_follows_held_positions_only() -> None:
    class _PriceManager(_Manager):
        def __init__(self) -> None:
            super().__init__()
            self.stream_handlers: dict[str, object] = {}
            self.unsubscribed: list[str] = []

        def add_stream_data_handler(self, stream: str, callback) -> None:
            self.stream_handlers[stream] = callback

        async def unsubscribe(self, stream: str) -> int:
            self.unsubscribed.append(stream)
            return 2

    manager = _PriceManager()
    prices = StreamedPrices(
        MarketStreamBinding(
            manager=manager,
            mark_price_streams={
                "AAA/USDT:USDT": "aaa@markPrice@1s",
                "ZZZ/USDT:USDT": "zzz@markPrice@1s",
            },
        ),
        MarkPriceCache(),
    )

    await prices.open()
    assert not manager.started
    assert manager.subscribed == []

    await prices.sync(("AAA/USDT:USDT",))
    await prices.sync(("AAA/USDT:USDT",))
    assert manager.started
    assert manager.subscribed == ["aaa@markPrice@1s"]

    await prices.sync(("ZZZ/USDT:USDT",))
    assert manager.unsubscribed == ["aaa@markPrice@1s"]
    assert manager.subscribed == ["aaa@markPrice@1s", "zzz@markPrice@1s"]
    assert prices.expected_streams == ("zzz@markPrice@1s",)


async def test_a_flat_pair_cannot_use_a_cached_price_from_an_old_subscription() -> None:
    class _PriceManager(_Manager):
        def add_stream_data_handler(self, stream: str, callback) -> None:
            pass

        async def unsubscribe(self, stream: str) -> int:
            return 2

    cache = MarkPriceCache()
    manager = _PriceManager()
    prices = StreamedPrices(
        MarketStreamBinding(
            manager=manager,
            mark_price_streams={"BTC/USDT:USDT": "btc@price"},
        ),
        cache,
        clean_symbol=lambda symbol: "BTCUSDT",
    )
    await prices.sync(("BTC/USDT:USDT",))
    cache.record(_mark(60000.0, _NOW, symbol="BTCUSDT"))

    await prices.sync(())

    assert cache.fresh("BTCUSDT", _NOW) is None
    cache.record(_mark(60001.0, _NOW, symbol="BTCUSDT"))
    assert cache.fresh("BTCUSDT", _NOW) is None


async def test_a_returning_position_resubscribes_after_an_unsubscribe_ack() -> None:
    class _PriceManager(_Manager):
        def __init__(self) -> None:
            super().__init__()
            self.subscriptions = SubscriptionManager()
            self.request_ids: list[int] = []

        def add_stream_data_handler(self, stream: str, callback) -> None:
            pass

        async def subscribe(self, stream: str) -> int:
            self.subscribed.append(stream)
            request_id = await self.subscriptions.subscribe(stream)
            self.request_ids.append(request_id)
            return request_id

        async def unsubscribe(self, stream: str) -> int:
            request_id = await self.subscriptions.unsubscribe(stream)
            self.request_ids.append(request_id)
            return request_id

        async def get_subscription_status(self):
            return {
                **(await self.subscriptions.get_subscription_status()),
                "registered": await self.subscriptions.get_registered_streams(),
            }

    manager = _PriceManager()
    prices = StreamedPrices(
        MarketStreamBinding(
            manager=manager,
            mark_price_streams={"BTC/USDT:USDT": "btc@price"},
        ),
        MarkPriceCache(),
    )

    await prices.sync(("BTC/USDT:USDT",))
    await manager.subscriptions.confirm_subscription(manager.request_ids[-1])
    await prices.sync(())
    unsubscribe_id = manager.request_ids[-1]
    await prices.sync(("BTC/USDT:USDT",))
    await manager.subscriptions.confirm_subscription(unsubscribe_id)
    await prices.sync(("BTC/USDT:USDT",))

    assert manager.subscribed == ["btc@price", "btc@price", "btc@price"]
    assert manager.request_ids[-1] != -1

    late_subscribe_id = manager.request_ids[-1]
    await prices.sync(())
    early_unsubscribe_id = manager.request_ids[-1]
    await manager.subscriptions.confirm_subscription(early_unsubscribe_id)
    await manager.subscriptions.confirm_subscription(late_subscribe_id)
    await prices.sync(())
    assert manager.request_ids[-1] != early_unsubscribe_id
    await manager.subscriptions.confirm_subscription(manager.request_ids[-1])

    assert await manager.subscriptions.get_registered_streams() == []


class _CountingVenue(ReplayVenue):
    """A real venue that counts how often it was asked what something is worth."""

    def __init__(self) -> None:
        super().__init__(candles())
        self.asked = 0
        self.price_override = 59000.0

    async def get_current_price(self, symbol: str) -> float:
        self.asked += 1
        return await super().get_current_price(symbol)


def _priced_view(cache: MarkPriceCache) -> tuple[object, _CountingVenue]:
    """The view a strategy reads, built the way a run builds it."""

    from ohlryn.application.live.orders import ReadOnlyExchange

    venue = _CountingVenue()
    return ReadOnlyExchange(venue, cache), venue


async def test_a_strategy_asking_three_times_a_tick_costs_the_venue_nothing() -> None:
    """The whole point of the cache, measured rather than asserted about.

    A strategy asks what an instrument is worth for its stop, to decide, and
    for its target. Each of those was a request against a budget the venue
    counts, and a price it pushed a moment ago answers all three.
    """

    cache = MarkPriceCache()
    view, venue = _priced_view(cache)
    cache.record(_mark(60000.0, datetime.now(tz=UTC), symbol=venue.clean_symbol(_SYMBOL)))

    prices = [await view.get_current_price(_SYMBOL) for _ in range(3)]

    assert prices == [pytest.approx(60000.0)] * 3
    assert venue.asked == 0


async def test_a_stale_cache_is_paid_for_rather_than_believed() -> None:
    cache = MarkPriceCache()
    view, venue = _priced_view(cache)
    cache.record(
        _mark(
            60000.0,
            datetime.now(tz=UTC) - PRICE_STALE_AFTER * 2,
            symbol=venue.clean_symbol(_SYMBOL),
        )
    )

    price = await view.get_current_price(_SYMBOL)

    assert price == pytest.approx(59000.0)
    assert venue.asked == 1


async def test_a_view_without_a_cache_asks_the_venue_as_it_always_did() -> None:
    # The default path, unchanged: a venue that pushes no prices leaves every
    # read exactly where it was before there was a cache to miss.
    from ohlryn.application.live.orders import ReadOnlyExchange

    venue = _CountingVenue()
    view = ReadOnlyExchange(venue)

    assert await view.get_current_price(_SYMBOL) == pytest.approx(59000.0)
    assert venue.asked == 1


def test_each_venue_spells_its_price_stream_the_way_that_venue_spells_it() -> None:
    """Casing is not cosmetic here, and getting it wrong fails silently.

    Binance names market streams in lower case and Bybit names topics in upper.
    A subscription with the wrong case is accepted and then delivers nothing,
    so the run keeps fetching every price and nothing says why. Pinned against
    the spellings a production bot has been running on.
    """

    from ohlryn.live import BinanceFuturesClient, BybitFuturesClient, Secret

    credentials = {"api_key": Secret("k"), "secret_key": Secret("s")}
    pair = "BTC/USDT:USDT"

    binance = BinanceFuturesClient(**credentials).market_stream([pair])
    bybit = BybitFuturesClient(**credentials).market_stream([pair])

    assert binance.mark_price_streams == {pair: "btcusdt@markPrice@1s"}
    assert bybit.mark_price_streams == {pair: "tickers.BTCUSDT"}


def test_a_price_stream_is_asked_for_every_instrument_the_run_names() -> None:
    from ohlryn.live import BinanceFuturesClient, Secret

    pairs = ["BTC/USDT:USDT", "ETH/USDT:USDT"]

    binding = BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s")).market_stream(pairs)

    assert sorted(binding.mark_price_streams) == sorted(pairs)


def test_a_large_binance_universe_keeps_pair_specific_price_stream_names() -> None:
    from ohlryn.live import BinanceFuturesClient, Secret

    pairs = [f"COIN{i}/USDT:USDT" for i in range(528)]
    binding = BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s")).market_stream(pairs)

    assert set(binding.mark_price_streams) == set(pairs)
    assert len(set(binding.mark_price_streams.values())) == len(pairs)


async def test_a_528_pair_universe_subscribes_only_ten_held_pairs() -> None:
    from ohlryn.live import BinanceFuturesClient, Secret

    class _PriceManager(_Manager):
        def add_stream_data_handler(self, stream: str, callback) -> None:
            pass

    pairs = [f"COIN{i}/USDT:USDT" for i in range(528)]
    names = BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s")).market_stream(pairs)
    manager = _PriceManager()
    prices = StreamedPrices(
        MarketStreamBinding(manager=manager, mark_price_streams=names.mark_price_streams),
        MarkPriceCache(),
    )

    await prices.sync(pairs[:10])

    assert set(manager.subscribed) == {names.mark_price_streams[pair] for pair in pairs[:10]}
    assert len(manager.subscribed) == 10


async def test_an_order_this_run_did_not_place_asks_for_the_account_to_be_looked_at() -> None:
    coordinator = await _managed_doge(OrderType.LIMIT)
    own = replace(_order("client-doge"), symbol="DOGEUSDT")
    foreign = replace(_order("web_manual_1"), order_id="999", symbol="DOGEUSDT")
    manager = _Manager(parsed=[own])
    requested: list[bool] = []
    fills = StreamedFills(
        OrderStreamBinding(manager=manager, order_events=("ORDER_TRADE_UPDATE",)),
        coordinator,
        on_foreign_update=lambda: requested.append(True),
    )
    await fills.open()

    await manager.handlers["ORDER_TRADE_UPDATE"](_event())
    assert requested == []

    manager._parsed = [foreign]
    await manager.handlers["ORDER_TRADE_UPDATE"](_event())
    assert requested == [True]


async def test_a_pushed_update_is_handed_to_the_queue_when_the_run_has_one() -> None:
    """With a queue, the handler records the update and the queue applies it, in order."""

    manager = _Manager(parsed=[_order("first"), _order("second")])
    coordinator = _Coordinator()
    queued: list = []

    def enqueue(apply, update) -> None:
        queued.append((apply, update))

    fills = StreamedFills(
        OrderStreamBinding(manager=manager, order_events=("ORDER_TRADE_UPDATE",)),
        coordinator,
        enqueue=enqueue,
    )
    await fills.open()
    await manager.handlers["ORDER_TRADE_UPDATE"](
        StreamData(stream="ORDER_TRADE_UPDATE", timestamp=0, data={})
    )

    # Nothing applied yet: the queue decides when.
    assert coordinator.applied == []
    assert [update.client_order_id for _, update in queued] == ["first", "second"]
    for apply, update in queued:
        await apply(update)
    assert [order.client_order_id for order in coordinator.applied] == ["first", "second"]


@pytest.mark.parametrize("order_type", ["STOP_MARKET", "TAKE_PROFIT_MARKET"])
def test_algo_event_preserves_type_and_outer_transaction_time(order_type):
    from datetime import UTC, datetime

    frame = _algo_frame("NEW", o=order_type, aq="0")
    frame.data["o"].pop("T")
    frame.data["T"] = 1700000000000
    frame.data["E"] = 1700000001000
    (order,) = _binance_manager().parse_order_streams(frame)
    assert order.type is OrderType(order_type)
    assert order.updated_at == datetime.fromtimestamp(1700000000, tz=UTC)


class _FilledOnLookup(_PendingExchange):
    async def get_order(self, **kwargs) -> ExchangeOrder:
        return replace(
            await self.create_order(
                client_order_id="client-doge",
                order_type="MARKET",
                side="BUY",
                price=0.2,
                amount=1.0,
            ),
            order_id="1",
            status=OrderStatus.FILLED,
            exec_qty=1.0,
            exec_quote=0.2,
            avg_price=0.2,
        )


async def test_a_fill_says_whether_the_stream_or_the_poll_applied_it(caplog) -> None:
    caplog.set_level("INFO")
    pushed = await _managed_doge(OrderType.LIMIT)
    update = replace(
        _order("client-doge"), symbol="DOGEUSDT", order_id="1", exec_qty=1.0, exec_quote=0.2
    )
    await pushed.on_exchange_update(update, source="stream")
    assert "fill applied: source=stream order=client-doge venue_order_id=1" in caplog.text
    caplog.clear()
    await pushed.on_exchange_update(update, source="stream")
    assert "fill applied" not in caplog.text
    assert "pushed fill added nothing: an earlier observation already applied it" in caplog.text

    caplog.clear()
    polled = LiveExecutionCoordinator(
        exchange=_FilledOnLookup(),  # type: ignore[arg-type]
        repository=MemoryRepository(),
        event_sink=NullEventSink(),
        instrument_symbols=_doge_symbols(),
    )
    await polled.submit(
        OrderIntent(
            client_order_id="client-doge",
            symbol="DOGE/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            amount=1.0,
        )
    )
    await polled.tick(datetime.now(tz=UTC) + timedelta(days=1))
    assert "fill applied: source=poll order=client-doge venue_order_id=1" in caplog.text
    assert "source=stream" not in caplog.text


async def test_a_pushed_fill_for_no_managed_order_is_said(caplog) -> None:
    caplog.set_level("INFO")
    coordinator = await _managed_doge(OrderType.LIMIT)
    await coordinator.on_exchange_update(
        replace(_order(""), symbol="DOGEUSDT", order_id="999"), source="stream"
    )
    assert "pushed fill matches no managed order: source=stream venue_order_id=999" in caplog.text
