"""The push feed that tells a run its orders filled, and the poll behind it.

A venue that publishes its own order updates says "this filled" in the second
it happened. While that feed is healthy it is how the run learns of fills, and
the REST reads behind it are a safety net on a slow cadence: they catch an
update the socket did not deliver and an order the run did not place. Polling
every resting order every few seconds as well cost three grid bots on one IP
half of the venue's request budget, and a budget spent that way is the one a
restart or a candle close runs out of.

Correctness never rests on the feed alone. A socket drops, misses frames, and
reconnects with a gap, so both paths apply updates through the same
cumulative watermark, a dead socket is noticed by its own keepalive, a
reconnection makes the runner reconcile every open order at once, and while
the feed is down the runner goes back to the fast poll. What a healthy feed
buys is that the fast poll is not needed; what it cannot buy is that the slow
one is not.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta

from ohlryn.live import (
    ExchangeOrder,
    ExecutionOrderSnapshot,
    LiveExecutionCoordinator,
    MarketStreamBinding,
    MarkPrice,
    OrderStreamBinding,
    StreamData,
)
from ohlryn.live.exchange.base import UnsupportedOperation

logger = logging.getLogger("ohlryn.live")


#: How old a pushed price may be before it is fetched again. A mark price
#: stream publishes about once a second, so a minute of silence is the stream
#: having stopped rather than the market having stopped. The same bound
#: a long-lived live process can run, and it is chosen to be far longer than the gap it
#: tolerates and far shorter than a candle.
PRICE_STALE_AFTER = timedelta(seconds=60)


class MarkPriceCache:
    """The last price the venue pushed for each instrument, and how old it is.

    Read in place of a REST call, which is the whole point: a strategy asks
    what an instrument is worth several times a tick -- once for its stop, once
    to decide, once for its target -- and every one of those was a request
    against a budget the venue counts.

    Kept honest by an age. A cached price that is older than the stream's own
    cadence is not a cheap price, it is a wrong one, and the run pays for a
    fresh one rather than acting on it. Nothing here decides *that* a price is
    good; it decides only that it is recent.
    """

    def __init__(self, *, stale_after: timedelta = PRICE_STALE_AFTER) -> None:
        self._stale_after = stale_after
        self._prices: dict[str, MarkPrice] = {}
        self._fetched: dict[str, datetime] = {}
        self._failing: set[str] = set()
        self._allowed: set[str] | None = None

    def restrict_to(self, symbols: set[str]) -> None:
        """Keep pushed prices only for instruments using the feed now."""

        self._allowed = symbols
        self._prices = {
            symbol: price for symbol, price in self._prices.items() if symbol in symbols
        }
        self._fetched = {symbol: at for symbol, at in self._fetched.items() if symbol in symbols}
        self._failing &= symbols

    def record(self, price: MarkPrice) -> None:
        if self._allowed is not None and price.symbol not in self._allowed:
            return
        self._prices[price.symbol] = price

    def fetched(self, symbol: str, at: datetime) -> None:
        self._fetched[symbol] = at
        self._failing.discard(symbol)

    def fetch_failed(self, symbol: str) -> None:
        self._failing.add(symbol)

    def failing(self, symbol: str) -> bool:
        return symbol in self._failing

    def received_at(self, symbol: str, now: datetime) -> datetime | None:
        held = self._prices.get(symbol)
        pushed = None if held is None else datetime.fromtimestamp(held.timestamp / 1000, tz=UTC)
        if pushed is not None and pushed - now > self._stale_after:
            pushed = None
        return max(
            (at for at in (pushed, self._fetched.get(symbol)) if at is not None), default=None
        )

    def latest(self, symbol: str, now: datetime) -> MarkPrice | None:
        """The whole pushed reading -- mark, index, funding -- while it is recent."""

        held = self._prices.get(symbol)
        if held is None or self.fresh(symbol, now) is None:
            return None
        return held

    def fresh(self, symbol: str, now: datetime) -> float | None:
        """The pushed price for this instrument, or ``None`` to go and ask.

        ``symbol`` is the venue's own spelling: what a stream publishes and
        what :meth:`IExchange.clean_symbol` produces are the same string, and
        the caller does that conversion because only it knows the venue.
        """

        held = self._prices.get(symbol)
        if held is None:
            return None
        age = now - datetime.fromtimestamp(held.timestamp / 1000, tz=UTC)
        if age > self._stale_after or age < -self._stale_after:
            # Too old, or stamped in the future by a clock this run does not
            # share. Neither is a price to act on.
            return None
        return held.price


class StreamedPrices:
    """One venue's market stream, keeping a price cache warm."""

    def __init__(
        self,
        binding: MarketStreamBinding,
        cache: MarkPriceCache,
        *,
        clean_symbol: Callable[[str], str] | None = None,
        on_price: Callable[[MarkPrice], None] | None = None,
    ) -> None:
        self._binding = binding
        self._cache = cache
        self._clean_symbol = clean_symbol
        # Told after the cache holds the price, so what it wakes reads the
        # price that woke it. Synchronous: it only records that prices moved.
        self._announce_price = on_price
        self._streams = dict(binding.mark_price_streams)
        self._started = False
        self._requested: set[str] = set()
        self._unsubscribing: set[str] = set()
        self._expected: set[str] = set()

    @property
    def expected_streams(self) -> tuple[str, ...]:
        return tuple(sorted(self._expected))

    def covers(self, symbol: str) -> bool:
        return self._streams.get(symbol) in self._expected

    def add_symbols(self, binding: MarketStreamBinding) -> None:
        """Add names discovered by a refreshed instrument universe."""

        self._streams.update(binding.mark_price_streams)

    async def open(self) -> None:
        """Wait for the runner to supply strategy and held-position demand."""

        await self.sync(())

    async def sync(self, symbols: Sequence[str]) -> None:
        """Subscribe to demanded instruments and release streams no longer needed."""

        desired = {self._streams[symbol] for symbol in symbols if symbol in self._streams}
        if self._clean_symbol is not None:
            self._cache.restrict_to({self._clean_symbol(symbol) for symbol in symbols})
        self._expected = desired
        if not desired and not self._started:
            return
        manager = self._binding.manager
        if not self._started:
            await manager.start()
            self._started = True
        status = getattr(manager, "get_subscription_status", None)
        if callable(status):
            snapshot = await status()
            present = set(snapshot.get("registered", ()))
            present.update(snapshot.get("active", ()))
            present.update(snapshot.get("pending", ()))
            present.update(snapshot.get("failed", ()))
            self._requested.intersection_update(present)
            self._unsubscribing.intersection_update(snapshot.get("pending", ()))
            self._requested.update(present - desired - self._unsubscribing)
        for stream in sorted(self._requested - desired):
            if await manager.unsubscribe(stream) != -1:
                self._requested.remove(stream)
                self._unsubscribing.add(stream)
        for stream in sorted(desired - self._requested):
            manager.add_stream_data_handler(stream, self._on_price)
            await manager.subscribe(stream)
            self._requested.add(stream)
            logger.info("reading strategy prices from %s", stream)

    async def close(self) -> None:
        if self._started:
            await self._binding.manager.stop()

    async def _on_price(self, event: StreamData) -> None:
        if event.stream not in self._expected:
            return
        try:
            price = self._binding.manager.parse_mark_price_stream(event)
        except Exception:
            logger.exception("could not read a price pushed by the venue")
            return
        if price is not None:
            self._cache.record(price)
            if self._announce_price is not None:
                try:
                    self._announce_price(price)
                except Exception:
                    logger.exception("could not announce a pushed price")


class StreamedFills:
    """One venue's order stream, feeding what it hears to the coordinator."""

    def __init__(
        self,
        binding: OrderStreamBinding,
        coordinator: LiveExecutionCoordinator,
        *,
        before_update: Callable[[], Awaitable[None]] | None = None,
        after_update: Callable[[], Awaitable[None]] | None = None,
        after_projection: Callable[[str, ExecutionOrderSnapshot | None], Awaitable[object]]
        | None = None,
        on_foreign_update: Callable[[], None] | None = None,
        on_reconnect: Callable[[int], None] | None = None,
        enqueue: Callable[[Callable[[ExchangeOrder], Awaitable[None]], ExchangeOrder], None]
        | None = None,
    ) -> None:
        self._binding = binding
        self._coordinator = coordinator
        self._before_update = before_update
        self._after_update = after_update
        self._after_projection = after_projection
        self._on_foreign_update = on_foreign_update
        # Where an update is applied: handed to the run's queue when there is
        # one, so a fill is never applied beside a decision reading the
        # ledger; applied here otherwise. Order is kept either way.
        self._enqueue = enqueue
        # Told with the new socket count when the stream comes back after a
        # drop, on a manager that announces it. The gap a reconnection leaves
        # is what nobody pushed, and the run reconciles it on this signal
        # rather than on a clock.
        self._on_reconnect = on_reconnect

    async def open(self) -> None:
        """Connect, ask for what must be asked for, and start listening."""

        manager = self._binding.manager
        for event in self._binding.order_events:
            manager.add_user_stream_event_handler(event, self._on_order_event)
        listen = getattr(manager, "add_connection_listener", None)
        if self._on_reconnect is not None and callable(listen):
            listen(self._on_reconnect)
        await manager.start()
        for topic in self._binding.subscriptions:
            await manager.subscribe(topic)
        logger.info(
            "listening for order updates on the venue's %s events; while connected, "
            "orders are also polled on the slower safety-net cadence",
            ", ".join(self._binding.order_events),
        )

    async def close(self) -> None:
        await self._binding.manager.stop()

    async def _on_order_event(self, event: StreamData) -> None:
        """Apply one pushed order update, without letting it end the stream.

        A frame this run cannot read is a frame, not an outage. Raising here
        would take down the socket for every other instrument over one payload
        -- and take down the *accelerator*, leaving the run correct and slow
        with nothing saying why.
        """

        try:
            observations = self._binding.manager.parse_order_streams(event)
        except Exception:
            logger.exception("could not read an order update pushed by the venue")
            return
        for observation in observations:
            if self._on_foreign_update is not None and not self._coordinator.knows(observation):
                # Somebody else's order moved on this account. Said before it is
                # applied, because applying one this run does not know is at most
                # a buffered update -- the account audit is what looks at it.
                self._on_foreign_update()
            if self._enqueue is not None:
                self._enqueue(self.apply, observation)
            else:
                await self.apply(observation)

    async def apply(self, observation: ExchangeOrder) -> None:
        """Apply one pushed update and carry on what was waiting for it."""

        await self._transition(self._before_update)
        try:
            snapshot = await self._coordinator.on_exchange_update(observation, source="stream")
        except Exception:
            logger.exception(
                "could not apply the pushed update for order %s; polling will still see it",
                observation.client_order_id or observation.order_id,
            )
        else:
            try:
                await self._resume(observation.symbol, snapshot)
            except Exception:
                logger.exception(
                    "could not resume a deferred decrease after the pushed update for %s; "
                    "polling and restart recovery will retry it",
                    observation.client_order_id or observation.order_id,
                )
        finally:
            await self._transition(self._after_update)

    async def _resume(self, symbol: str, snapshot: ExecutionOrderSnapshot | None) -> None:
        if self._after_projection is None:
            return
        await self._after_projection(symbol, snapshot)

    async def _transition(self, callback: Callable[[], Awaitable[None]] | None) -> None:
        if callback is None:
            return
        try:
            await callback()
        except Exception:
            logger.exception("could not publish the observation boundary for an order update")


def market_stream_binding(venue: object, symbols: Sequence[str]) -> MarketStreamBinding | None:
    """What this venue pushes prices on, or ``None`` if it pushes none."""

    ask = getattr(venue, "market_stream", None)
    if ask is None:
        return None
    try:
        binding = ask(symbols)
    except UnsupportedOperation as exc:
        logger.debug("this venue publishes no price stream, so prices are fetched: %s", exc)
        return None
    except Exception:
        logger.exception("could not open this venue's price stream; prices are fetched")
        return None
    if not isinstance(binding, MarketStreamBinding):
        logger.warning(
            "this venue answered market_stream with %s rather than a MarketStreamBinding; "
            "prices are fetched",
            type(binding).__name__,
        )
        return None
    return binding


def order_stream_binding(venue: object) -> OrderStreamBinding | None:
    """What this venue pushes order updates on, or ``None`` if it pushes none.

    A venue is a plugin, and most of them are somebody else's. Asking for a
    capability it never claimed is how a run finds out it does not have one,
    and finding that out must cost the run nothing.
    """

    ask = getattr(venue, "order_stream", None)
    if ask is None:
        return None
    try:
        binding = ask()
    except UnsupportedOperation as exc:
        # Debug, not info: having no stream is ordinary, and the doctor report
        # this run prints at startup already says so in words. Saying it twice
        # on every run of every venue without one is how a log stops being read.
        logger.debug("this venue publishes no order stream, so fills are polled for: %s", exc)
        return None
    except Exception:
        logger.exception("could not open this venue's order stream; fills are polled for")
        return None
    if not isinstance(binding, OrderStreamBinding):
        logger.warning(
            "this venue answered order_stream with %s rather than an OrderStreamBinding; "
            "fills are polled for",
            type(binding).__name__,
        )
        return None
    return binding


__all__ = [
    "PRICE_STALE_AFTER",
    "MarkPriceCache",
    "StreamedFills",
    "StreamedPrices",
    "market_stream_binding",
    "order_stream_binding",
]
