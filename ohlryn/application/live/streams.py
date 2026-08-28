"""The push feed beside the poll, and why it is only ever beside it.

A venue that publishes its own order updates can say "this filled" in the
second it happened, where polling says it a tick later. That latency is worth
having: a stop that is acted on a tick late is a stop that was late.

What this must never become is the answer to "did it fill". A socket drops,
misses frames, reconnects with a gap, and gives no way to tell a quiet account
from a quiet connection. The coordinator's polling already answers that
question and keeps answering it while this is open, so nothing here is load
bearing -- a stream that dies costs the run its latency and none of its
correctness. That is the whole design, and it is why this file has no
reconnect-and-resync path: there is nothing to resync, because nothing was
ever only known here.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta

from ohlryn.live import (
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
#: vector's live runs on, and it is chosen to be far longer than the gap it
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

    def record(self, price: MarkPrice) -> None:
        self._prices[price.symbol] = price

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

    def __init__(self, binding: MarketStreamBinding, cache: MarkPriceCache) -> None:
        self._binding = binding
        self._cache = cache

    async def open(self) -> None:
        manager = self._binding.manager
        for stream in self._binding.mark_price_streams.values():
            manager.add_stream_data_handler(stream, self._on_price)
        await manager.start()
        for stream in self._binding.mark_price_streams.values():
            await manager.subscribe(stream)
        logger.info(
            "reading prices from the venue's %s stream; a price older than %gs is fetched instead",
            ", ".join(sorted(self._binding.mark_price_streams.values())),
            PRICE_STALE_AFTER.total_seconds(),
        )

    async def close(self) -> None:
        await self._binding.manager.stop()

    async def _on_price(self, event: StreamData) -> None:
        try:
            price = self._binding.manager.parse_mark_price_stream(event)
        except Exception:
            logger.exception("could not read a price pushed by the venue")
            return
        if price is not None:
            self._cache.record(price)


class StreamedFills:
    """One venue's order stream, feeding what it hears to the coordinator."""

    def __init__(
        self,
        binding: OrderStreamBinding,
        coordinator: LiveExecutionCoordinator,
        *,
        before_update: Callable[[], Awaitable[None]] | None = None,
        after_update: Callable[[], Awaitable[None]] | None = None,
        after_projection: Callable[[str], Awaitable[object]] | None = None,
    ) -> None:
        self._binding = binding
        self._coordinator = coordinator
        self._before_update = before_update
        self._after_update = after_update
        self._after_projection = after_projection

    async def open(self) -> None:
        """Connect, ask for what must be asked for, and start listening."""

        manager = self._binding.manager
        for event in self._binding.order_events:
            manager.add_user_stream_event_handler(event, self._on_order_event)
        await manager.start()
        for topic in self._binding.subscriptions:
            await manager.subscribe(topic)
        logger.info(
            "listening for order updates on the venue's %s events; polling continues beside it",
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
            await self._transition(self._before_update)
            try:
                await self._coordinator.on_exchange_update(observation)
            except Exception:
                logger.exception(
                    "could not apply the pushed update for order %s; polling will still see it",
                    observation.client_order_id or observation.order_id,
                )
            else:
                try:
                    await self._resume(observation.symbol)
                except Exception:
                    logger.exception(
                        "could not resume a deferred decrease after the pushed update for %s; "
                        "polling and restart recovery will retry it",
                        observation.client_order_id or observation.order_id,
                    )
            finally:
                await self._transition(self._after_update)

    async def _resume(self, symbol: str) -> None:
        if self._after_projection is None:
            return
        await self._after_projection(symbol)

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
