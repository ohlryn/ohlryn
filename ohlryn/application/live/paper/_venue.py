"""A venue whose market is real and whose account is a book this process keeps.

A paper run is a live run in every respect but one: what it sends is filled
here, against the real market's price, instead of at the venue. Everything
above the venue -- strategies, driver, runner, coordinator, the ledger in
``trades.db``, protection orders, safety latches, monitoring -- runs the code a
funded run runs, because the difference is confined to this object.

**What is real.** Candles, prices, instrument rules and settled funding rates
are read from the venue connector's public half. The connector is held
privately and only those methods are ever called on it, so a paper run cannot
reach an order endpoint through this object; a connector built without
credentials refuses one besides.

**What is modelled.** The rules an order is filled by -- slippage, fees,
limits, triggers, reduce-only, margin -- are the paper account's
(:mod:`._account`); this object reads the price and the time, keeps the file
and pushes the stream, and asks the account what a price does.

**When the price is read.** Resting orders are checked whenever a price is
pushed on the run's market stream for their instrument -- once a second on the
venues this ships for -- before an order is placed or looked up, and once a
second against a price asked for by REST while no fresh one has been pushed.
Between two of those the path of the price is unknown, so a level crossed and
recrossed inside that gap is not seen. An account read never fills anything:
it reports the book as it stands, as a venue's account endpoint does.

**When the market is shut.** A venue whose orders rest for the session --
a broker's, handed the exchange's ``calendar`` -- fills nothing while the
exchange is closed, takes no market order then, and expires an order at the
close of the session it was placed for, as the broker cancels it. A limit
that would cross while the exchange is shut rests, and is filled at the first
price inside the next session that reaches it.

**How the run hears of it.** Whatever the book fills or expires on its own is
pushed on an in-process order stream the moment it happens, which is how a
funded run's venue reports its fills while its stream is connected.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pandas as pd

from ohlryn.application.live.bot_config import PaperSettings
from ohlryn.application.live.paper._account import (
    BOOK,
    CONDITIONAL,
    SIMULATED,
    PaperAccount,
    PaperFill,
    funding_charge,
    reached,
)
from ohlryn.application.live.paper._store import (
    PaperBookStore,
    PaperExecution,
    PaperFunding,
    PaperOrder,
)
from ohlryn.application.live.streams import PRICE_STALE_AFTER
from ohlryn.calendar import TradingCalendar, is_order_eligible, next_open, session_bounds
from ohlryn.live import (
    AccountBalance,
    AccountCashFlow,
    DefinitiveOrderRejection,
    ExchangeExecution,
    ExchangeOrder,
    ExchangePosition,
    ExchangePositionSide,
    IExchange,
    InstrumentCatalogSnapshot,
    MarginMode,
    MarketStreamBinding,
    MarketStreamManager,
    MarkPrice,
    ObservedCostEvent,
    OrderFill,
    OrderNotSent,
    OrderSide,
    OrderStatus,
    OrderStreamBinding,
    StreamData,
    TimeInForce,
    UnsupportedOperation,
)
from ohlryn.live.exchange.declarations import VenueDeclarations, declared
from ohlryn.models.trade import OrderType

logger = logging.getLogger("ohlryn.live")

#: How often settled funding is looked for while nobody asks for it. The
#: venues settle on the hour at the most often, so ten minutes charges a
#: settlement to the balance well inside the hour it happened in, at one
#: public request per traded instrument.
_FUNDING_SWEEP_INTERVAL = timedelta(minutes=10)
#: Where a US share's ex-date begins: midnight on the exchange's clock.
_EXCHANGE_TIME = ZoneInfo("America/New_York")

#: How often resting orders are checked against a price asked for by REST,
#: for an instrument whose pushed price has gone stale or never arrived. With a
#: healthy price stream this asks for nothing: every push is checked already.
WATCH_INTERVAL_SECONDS = 1.0


#: What the venue declares about itself, carried on its paper book. Not the
#: credentials: the book is built with none, whatever the connector needed.
_FORWARDED_DECLARATIONS = (
    "INSTRUMENT_CATALOG_SUPPORTED",
    "MAX_ACCOUNT_LEVERAGE",
    "MARGIN_SUPPORTED",
    "SHORT_SELLING_SUPPORTED",
    "CLIENT_ORDER_ID_SUPPORTED",
    "CONDITIONAL_ORDERS_SUPPORTED",
    "MARKET_ORDERS_SUPPORTED",
    "INSTRUMENT_ID_GRAMMAR",
)


def _session_close(calendar: TradingCalendar, placed_at: datetime) -> datetime:
    """When the session an order placed at ``placed_at`` is for closes.

    The one it was placed in, or -- placed while the exchange was shut -- the
    next one.
    """

    opens = next_open(calendar, placed_at)
    bounds = session_bounds(calendar, opens.astimezone(calendar.timezone).date())
    assert bounds is not None
    return bounds.closes_at


class _Default:
    """The watch interval nobody stated, read when the venue is built."""


_DEFAULT = _Default()

#: The one event the paper order stream publishes.
_ORDER_EVENT = "PAPER_ORDER_UPDATE"


class PaperExchange(IExchange):
    """A paper account in front of a real venue's public market."""

    REQUIRED_CREDENTIALS = ()

    def __init__(
        self,
        market: IExchange,
        *,
        settings: PaperSettings,
        path: Path,
        now: Callable[[], datetime] | None = None,
        watch_interval: float | None | _Default = _DEFAULT,
        calendar: TradingCalendar | None = None,
    ) -> None:
        if not isinstance(market, IExchange):
            raise TypeError("a paper venue reads the market of an IExchange")
        # Name-mangled for the reason `ReadOnlyExchange` mangles its delegate:
        # nothing that holds this object reaches the connector by accident,
        # and nothing in this class calls one of its account or order methods.
        self.__market = market
        # The venue's own rules, held as its: a book in front of a venue that
        # takes no market order takes none either, and whatever asks this
        # object what the venue allows is told what the venue says rather than
        # the permissive defaults of a class that declares nothing.
        self._declarations = VenueDeclarations.of(market)
        for name in _FORWARDED_DECLARATIONS:
            setattr(self, name, declared(market, name, getattr(IExchange, name)))
        self.name = market.name
        self.balance_currency = market.balance_currency
        self.paper = True
        self._calendar = calendar
        self._settings = settings
        self._store = PaperBookStore(path)
        self._now = now or (lambda: datetime.now(tz=UTC))
        self._lock = asyncio.Lock()
        self._opened = False
        #: Empty until the book is opened, then read from it.
        self._account = PaperAccount(
            settings,
            wallet=Decimal(0),
            positions={},
            leverage={},
            resting=(),
            cash=not self._declarations.margin_supported,
        )
        #: The last price pushed for each instrument and when it was pushed.
        self._pushed: dict[str, tuple[float, datetime]] = {}
        self._sweeping: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._funding_checked_at: datetime | None = None
        self._funding_unsupported_said = False
        self._dividends_checked_at: datetime | None = None
        self._stream = _PaperOrderStream()
        #: Orders whose fill has failed and been reported once.
        self._failing: set[str] = set()
        #: Seconds between stale-price checks; ``None`` turns them off.
        self._watch_interval = (
            WATCH_INTERVAL_SECONDS if isinstance(watch_interval, _Default) else watch_interval
        )
        self._watcher: asyncio.Task[None] | None = None

    @property
    def settings(self) -> PaperSettings:
        return self._settings

    @property
    def book_path(self) -> Path:
        return self._store.path

    # ---- lifecycle -------------------------------------------------------

    async def initialize(self) -> None:
        await self.__market.initialize()
        if self._opened:
            return
        created = self._store.open(
            starting_balance=self._settings.starting_balance, opened_at=self._now()
        )
        stated = self._store.meta("starting_balance")
        if not created and stated is not None and float(stated) != self._settings.starting_balance:
            logger.warning(
                "paper book %s opened with %s %s; the config now states %s, which applies only "
                "to a new book",
                self._store.path,
                stated,
                self.balance_currency,
                self._settings.starting_balance,
            )
        self._account = PaperAccount(
            self._settings,
            wallet=self._store.wallet(),
            positions=self._store.positions(),
            leverage=self._store.leverages(),
            resting=self._store.open_orders(),
            cash=not self._declarations.margin_supported,
        )
        self._opened = True
        if self._watch_interval is not None:
            self._watcher = asyncio.get_running_loop().create_task(
                self._watch(self._watch_interval), name="paper-venue-watch"
            )
        logger.info(
            "paper venue in front of %s: book %s, %d resting order(s), %d position(s)",
            self.name,
            self._store.path,
            len(self._account.resting()),
            len(self._account.positions),
        )

    async def close(self) -> None:
        # Nothing is pushed for a book that is closing.
        await self._stream.stop()
        watcher, self._watcher = self._watcher, None
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        for task in tuple(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._store.close()
        self._opened = False
        await self.__market.close()

    def clean_symbol(self, symbol: str) -> str:
        return self.__market.clean_symbol(symbol)

    # ---- instrument constraints: the venue's own ----------------------------

    def get_min_order_quantity(self, symbol: str) -> float | None:
        return self.__market.get_min_order_quantity(symbol)

    def get_min_notional_value(self, symbol: str) -> float | None:
        return self.__market.get_min_notional_value(symbol)

    def get_price_precision(self, symbol: str) -> int | None:
        return self.__market.get_price_precision(symbol)

    def get_instrument_catalog(self) -> InstrumentCatalogSnapshot:
        return self.__market.get_instrument_catalog()

    def supported_time_in_force(self, order_type: OrderType) -> frozenset[TimeInForce]:
        return self.__market.supported_time_in_force(order_type)

    def round_price(self, symbol: str, price: float) -> str:
        return self.__market.round_price(symbol, price)

    def round_amount(self, symbol: str, amount: float) -> str:
        return self.__market.round_amount(symbol, amount)

    def round_amount_down(self, symbol: str, amount: float) -> str:
        return self.__market.round_amount_down(symbol, amount)

    def get_all_futures_pairs(self) -> list[str]:
        return self.__market.get_all_futures_pairs()

    async def get_max_leverage(self, symbol: str) -> int | None:
        return await self.__market.get_max_leverage(symbol)

    # ---- market: the venue's own ---------------------------------------------

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        limit: int = 1000,
        since: datetime | None = None,
        *,
        adjusted: bool = True,
    ) -> pd.DataFrame:
        if adjusted:
            # Forwarded only when it asks for something other than the
            # default, so a venue written before the parameter still serves
            # every read that does not need it.
            return await self.__market.fetch_ohlcv(symbol, timeframe, limit=limit, since=since)
        return await self.__market.fetch_ohlcv(
            symbol, timeframe, limit=limit, since=since, adjusted=False
        )

    async def get_current_price(self, symbol: str) -> float:
        return await self.__market.get_current_price(symbol)

    def market_stream(self, symbols: Sequence[str]) -> MarketStreamBinding:
        """The venue's own price stream, with every price it pushes heard here too.

        The run subscribes to it for its strategies, and the instruments it
        subscribes are the ones that can have orders here, so a resting order
        is checked on every push without a second socket or a single request.
        """

        binding = self.__market.market_stream(symbols)
        return MarketStreamBinding(
            # Wrapped rather than given a handler of its own: a run that widens
            # its universe subscribes new streams on this same manager, and every
            # price it parses passes through here whichever stream carried it.
            manager=_PriceTap(binding.manager, self._heard),
            mark_price_streams=binding.mark_price_streams,
        )

    def order_stream(self) -> OrderStreamBinding:
        """Every fill, expiry and cancel the book makes on its own, pushed in-process.

        A fill the book makes when a pushed price crosses a resting order is
        delivered in the same moment, as a funded run's venue delivers its
        own: without it the run would learn of the fill on its next poll, and
        an account audit in between would read a position the ledger has not
        caught up with as a disagreement and hold that instrument's entries.
        """

        return OrderStreamBinding(manager=self._stream, order_events=(_ORDER_EVENT,))

    # ---- account -------------------------------------------------------------

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        await self.set_leverage_strict(symbol, leverage)

    async def set_leverage_strict(self, symbol: str, leverage: int) -> None:
        if type(leverage) is not int or leverage < 1:
            raise DefinitiveOrderRejection(BOOK, "LEVERAGE", f"invalid leverage {leverage!r}")
        if self._account.cash and leverage != 1:
            raise DefinitiveOrderRejection(
                BOOK, "LEVERAGE", f"{self.name} is a cash account, which borrows nothing"
            )
        venue_symbol = self.clean_symbol(symbol)
        async with self._lock:
            with self._store.transaction():
                self._store.save_leverage(venue_symbol, leverage)
            self._account.set_leverage(venue_symbol, leverage)

    async def set_margin_mode(self, symbol: str, margin_mode: MarginMode) -> None:
        # One account-wide pool of margin is what the book models; the mode a
        # run asks for is accepted rather than refused, because refusing it
        # would stop a paper run that a funded one would start.
        return None

    async def ensure_margin_mode(self, symbols: Sequence[str], margin_mode: MarginMode) -> None:
        return None

    async def get_balance(self, *, retry_rate_limit: bool = True) -> dict[str, AccountBalance]:
        await self._sweep_funding_quietly()
        prices = await self._prices_for(set(self._account.positions))
        async with self._lock:
            # Reported as the book holds it, never moved by this read: a fill
            # made here would be seen by the very audit that asked, before the
            # ledger could hear of it.
            return {self.balance_currency: self._account.balance(prices)}

    async def get_account_cash_flows(
        self, start_date: datetime, end_date: datetime
    ) -> list[AccountCashFlow]:
        # Nothing is deposited into or withdrawn from a paper book after it
        # opens. An empty answer is a fact here, not an unanswered question: a
        # dividend it is paid is a return on its shares, as a funded account's
        # is, and shows in its cash rather than as a flow.
        return []

    async def get_positions(self, *, retry_rate_limit: bool = True) -> list[ExchangePosition]:
        await self._sweep_funding_quietly()
        prices = await self._prices_for(set(self._account.positions))
        async with self._lock:
            return [
                self._account.position_report(symbol, prices.get(symbol))
                for symbol in sorted(self._account.positions)
            ]

    async def get_position(self, symbol: str) -> ExchangePosition | None:
        venue_symbol = self.clean_symbol(symbol)
        prices = await self._prices_for({venue_symbol} & set(self._account.positions))
        async with self._lock:
            if venue_symbol not in self._account.positions:
                return None
            return self._account.position_report(venue_symbol, prices.get(venue_symbol))

    # ---- orders --------------------------------------------------------------

    async def create_order(
        self,
        symbol: str,
        side: str,
        order_type: str,
        amount: float,
        client_order_id: str | None = None,
        price: float | None = None,
        params: dict | None = None,
        reduce_only: bool = False,
    ) -> ExchangeOrder:
        venue_symbol = self.clean_symbol(symbol)
        try:
            kind = OrderType(order_type.upper())
            order_side = OrderSide(side.upper())
        except ValueError as exc:
            raise OrderNotSent(BOOK, "not-sent", str(exc)) from exc
        if kind not in SIMULATED:
            raise UnsupportedOperation(f"the paper book does not simulate {kind.value} orders")
        if kind is OrderType.MARKET and not self._declarations.market_orders_supported:
            raise UnsupportedOperation(
                f"{self.name} takes no market order, and its paper book takes none either"
            )
        if kind in CONDITIONAL and not self._declarations.conditional_orders_supported:
            raise UnsupportedOperation(
                f"{self.name} holds no {kind.value} order, so its paper book does not"
            )
        if client_order_id is not None and not self._declarations.client_order_id_supported:
            raise UnsupportedOperation(f"{self.name} carries no client order id")
        time_in_force = _time_in_force((params or {}).get("timeInForce"))
        quantity = self._sendable_quantity(symbol, amount)
        if kind is not OrderType.MARKET and (price is None or not price > 0):
            what = "a limit price" if kind is OrderType.LIMIT else "a trigger price"
            raise OrderNotSent(BOOK, "not-sent", f"{kind.value} orders need {what}")
        if kind is not OrderType.MARKET and price is not None:
            # On the venue's tick, as the connector sends it: a limit or trigger
            # the venue would round is filled at the rounded price here too.
            try:
                price = float(self.round_price(symbol, price))
            except Exception as exc:
                raise OrderNotSent(BOOK, "not-sent", str(exc)) from exc
        reference = await self._price(venue_symbol)
        self._check_notional(symbol, quantity, price or reference, reduce_only)
        if kind is OrderType.MARKET and not self._in_session(self._now()):
            raise OrderNotSent(BOOK, "not-sent", f"{self.name}'s exchange is closed")
        async with self._lock:
            if client_order_id is not None and self._store.client_order_id_taken(client_order_id):
                raise DefinitiveOrderRejection(
                    BOOK, "DUPLICATE", f"client order id {client_order_id!r} is already used"
                )
            now = self._now()
            # Every symbol's: an order left from a session that has closed
            # holds back cash this one may need.
            self._publish(self._expire_ended_sessions(now))
            self._publish(self._evaluate(venue_symbol, reference, now))
            in_session = self._in_session(now)
            with self._atomic(()):
                order_id = self._store.next_id("order")
                order = PaperOrder(
                    order_id=order_id,
                    client_order_id=client_order_id or self._generated_client_id(order_id),
                    symbol=venue_symbol,
                    side=order_side,
                    type=kind,
                    price=0.0 if kind is OrderType.MARKET else float(price or 0.0),
                    orig_qty=quantity,
                    time_in_force=time_in_force,
                    reduce_only=reduce_only,
                    status=OrderStatus.PENDING,
                    created_at=now,
                    updated_at=now,
                )
                marks = self._marks()
                self._account.admit(order, reference, marks, in_session=in_session)
                if in_session:
                    self._record(order, self._account.place(order, reference, now, marks))
                else:
                    if time_in_force in {TimeInForce.IOC, TimeInForce.FOK}:
                        # Nothing can fill now, so there is nothing for it to
                        # fill immediately or not at all.
                        self._account.expire(order, now)
                    self._record(order, None)
            if order.status is OrderStatus.PENDING:
                self._account.rest(order)
            return self._report(order)

    async def cancel_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            order = self._account.find_resting(order_id, client_order_id)
            if order is None:
                # Already terminal or never here. The caller confirms what
                # happened with a read, so the answer is what the book holds.
                known = self._store.find_order(order_id=order_id, client_order_id=client_order_id)
                return {"status": "UNKNOWN" if known is None else known.status.value}
            with self._atomic((order,)):
                self._account.cancel(order, self._now())
                self._store.save_order(order)
            self._account.retire(order)
            self._publish([order])
            return {"orderId": order.order_id, "status": order.status.value}

    async def cancel_algo_order(self, symbol: str, algo_id: str) -> dict[str, Any]:
        raise UnsupportedOperation("the paper book keeps conditional orders with ordinary ones")

    async def cancel_all_open_orders(self, symbol: str) -> dict[str, Any]:
        venue_symbol = self.clean_symbol(symbol)
        async with self._lock:
            now = self._now()
            canceled = self._account.resting(venue_symbol)
            with self._atomic(canceled):
                for order in canceled:
                    self._account.cancel(order, now)
                    self._store.save_order(order)
            for order in canceled:
                self._account.retire(order)
            self._publish(canceled)
            return {"canceled": [order.order_id for order in canceled]}

    async def get_open_orders(
        self, symbol: str | None = None, *, retry_rate_limit: bool = True
    ) -> list[ExchangeOrder]:
        venue_symbol = None if symbol is None else self.clean_symbol(symbol)
        async with self._lock:
            self._publish(self._expire_ended_sessions(self._now()))
            return [self._report(order) for order in self._account.resting(venue_symbol)]

    async def get_open_orders_strict(self, symbol: str | None = None) -> list[ExchangeOrder]:
        # Every resting order lives in one book here, so the ordinary list is
        # already the complete one.
        return await self.get_open_orders(symbol)

    async def get_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> ExchangeOrder | None:
        await self._refresh({self.clean_symbol(symbol)})
        async with self._lock:
            order = self._account.find_resting(order_id, client_order_id) or self._store.find_order(
                order_id=order_id, client_order_id=client_order_id
            )
            return None if order is None else self._report(order)

    async def get_orders(
        self,
        symbol: str,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        limit: int = 500,
    ) -> list[ExchangeOrder]:
        venue_symbol = self.clean_symbol(symbol)
        async with self._lock:
            return [
                self._report(order)
                for order in self._store.orders_between(venue_symbol, start_date, end_date, limit)
            ]

    # ---- fills and ledger ------------------------------------------------------

    async def get_executions(self, symbol: str, order_id: str) -> list[ExchangeExecution]:
        async with self._lock:
            return [self._execution(row) for row in self._store.executions_of(order_id)]

    async def get_executions_window(
        self, symbol: str, start_date: datetime, end_date: datetime
    ) -> list[ExchangeExecution]:
        async with self._lock:
            return [
                self._execution(row)
                for row in self._store.executions_between(
                    self.clean_symbol(symbol), start_date, end_date
                )
            ]

    async def get_funding_fee_events(
        self, symbol: str, start_date: datetime, end_date: datetime
    ) -> list[ObservedCostEvent]:
        await self._sweep_funding(force=True)
        async with self._lock:
            return [
                self._cost(row)
                for row in self._store.funding_between(
                    start_date, end_date, self.clean_symbol(symbol)
                )
            ]

    async def get_account_funding_fee_events(
        self, start_date: datetime, end_date: datetime
    ) -> list[ObservedCostEvent]:
        await self._sweep_funding(force=True)
        async with self._lock:
            return [self._cost(row) for row in self._store.funding_between(start_date, end_date)]

    # ---- prices ----------------------------------------------------------------

    def _heard(self, price: MarkPrice) -> None:
        """A price the run's stream pushed: remember it, and check what rests on it."""

        moment = datetime.fromtimestamp(price.timestamp / 1000, tz=UTC)
        self._pushed[price.symbol] = (price.price, moment)
        if not self._opened or price.symbol in self._sweeping:
            return
        if price.symbol not in self._account.resting_symbols():
            return
        self._sweeping.add(price.symbol)
        task = asyncio.get_running_loop().create_task(self._on_push(price.symbol))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _on_push(self, symbol: str) -> None:
        try:
            async with self._lock:
                pushed = self._pushed.get(symbol)
                if pushed is not None:
                    self._publish(self._evaluate(symbol, pushed[0], self._now()))
        except Exception:
            logger.exception("paper venue could not check resting orders on %s", symbol)
        finally:
            self._sweeping.discard(symbol)

    def _fresh(self, symbol: str) -> float | None:
        pushed = self._pushed.get(symbol)
        if pushed is None:
            return None
        age = self._now() - pushed[1]
        if age > PRICE_STALE_AFTER or age < -PRICE_STALE_AFTER:
            return None
        return pushed[0]

    async def _price(self, symbol: str) -> float:
        """What the market is at now: a pushed price while it is fresh, else asked."""

        fresh = self._fresh(symbol)
        if fresh is not None:
            return fresh
        try:
            return float(await self.__market.get_current_price(symbol))
        except Exception as exc:
            raise OrderNotSent(
                BOOK, "no-price", f"the paper book could not read a price for {symbol}: {exc}"
            ) from exc

    async def _prices_for(self, symbols: set[str]) -> dict[str, float]:
        prices: dict[str, float] = {}
        for symbol in sorted(symbols):
            try:
                prices[symbol] = await self._price(symbol)
            except OrderNotSent:
                logger.warning("paper venue has no price for %s; its orders wait", symbol)
        return prices

    async def _refresh(self, symbols: set[str]) -> None:
        """Check resting orders against the price now, and push what that changed."""

        wanted = symbols & self._account.resting_symbols()
        if not wanted:
            return
        prices = await self._prices_for(wanted)
        async with self._lock:
            now = self._now()
            for symbol, price in prices.items():
                self._publish(self._evaluate(symbol, price, now))

    async def _watch(self, interval: float) -> None:
        """Ask for a price where no fresh one has been pushed, while orders rest on it.

        What keeps a stop working while the price stream is down, or on a
        venue that has none. A healthy stream leaves nothing stale, so this
        costs no request.
        """

        while True:
            await asyncio.sleep(interval)
            try:
                async with self._lock:
                    self._publish(self._expire_ended_sessions(self._now()))
                stale = {
                    symbol
                    for symbol in self._account.resting_symbols()
                    if self._fresh(symbol) is None
                }
                await self._refresh(stale)
            except Exception:
                logger.exception("paper venue could not check its resting orders")

    def _publish(self, orders: Sequence[PaperOrder]) -> None:
        """Push each order's state on the paper order stream, after this call returns.

        Scheduled rather than awaited: a stream consumer may ask this venue
        about the order it was told of, and that question waits for the lock
        the caller is holding.
        """

        if not orders or not self._stream.connected:
            return
        reports = [self._report(order) for order in orders]
        task = asyncio.get_running_loop().create_task(self._stream.publish(reports))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ---- matching ------------------------------------------------------------

    def _evaluate(self, symbol: str, price: float, now: datetime) -> list[PaperOrder]:
        """Fill whatever rests on ``symbol`` that ``price`` reaches, oldest first.

        Returns the orders it changed, for the caller to push.
        """

        changed = self._expire_ended_sessions(now, symbol)
        if not self._in_session(now):
            return changed
        resting = sorted(self._account.resting(symbol), key=lambda order: int(order.order_id))
        marks = self._marks()
        for order in resting:
            # Placed while the exchange was shut and not yet looked at inside
            # a session: the price it meets now is the first it can trade at,
            # and it trades there rather than at its own limit. Looked at once,
            # it is an ordinary resting order -- marked by its update time, so
            # a restart does not hand it the open again.
            opened_through = self._awaiting_open(order)
            if not reached(order, price):
                if opened_through:
                    try:
                        with self._atomic((order,)):
                            order.updated_at = now
                            self._store.save_order(order)
                    except Exception:
                        # Still awaiting the open, and marked on the next price;
                        # what this pass already filled is still pushed.
                        logger.exception("paper venue could not mark order %s", order.order_id)
                continue
            try:
                with self._atomic((order,)):
                    self._record(
                        order,
                        self._account.react(
                            order, price, now, marks, opened_through=opened_through
                        ),
                    )
            except Exception:
                # Left resting, in the file and in memory alike, and asked
                # again on the next price; the orders already filled in this
                # pass are still returned to be pushed. Said in full once per
                # order, because a cause that persists recurs on every price.
                if order.order_id in self._failing:
                    logger.debug("paper order %s still cannot be filled", order.order_id)
                else:
                    self._failing.add(order.order_id)
                    logger.exception("paper venue could not fill order %s", order.order_id)
                continue
            if order.status is not OrderStatus.PENDING:
                self._account.retire(order)
                changed.append(order)
        return changed

    def _awaiting_open(self, order: PaperOrder) -> bool:
        return (
            self._calendar is not None
            and order.updated_at == order.created_at
            and not is_order_eligible(self._calendar, order.created_at)
        )

    def _in_session(self, now: datetime) -> bool:
        return self._calendar is None or is_order_eligible(self._calendar, now)

    def _expire_ended_sessions(self, now: datetime, symbol: str | None = None) -> list[PaperOrder]:
        """Expire what rests past the close of the session it was placed for."""

        if self._calendar is None:
            return []
        ended = [
            order
            for order in self._account.resting(symbol)
            if _session_close(self._calendar, order.created_at) <= now
        ]
        if ended:
            with self._atomic(ended):
                for order in ended:
                    self._account.expire(order, now)
                    self._store.save_order(order)
            for order in ended:
                self._account.retire(order)
        return ended

    def _marks(self) -> dict[str, float]:
        """The fresh pushed price of every held instrument, for margin inside a fill."""

        marks: dict[str, float] = {}
        for symbol in self._account.positions:
            price = self._fresh(symbol)
            if price is not None:
                marks[symbol] = price
        return marks

    def _record(self, order: PaperOrder, fill: PaperFill | None) -> None:
        """Write what the account just did to ``order``, inside the open transaction."""

        if fill is not None:
            self._store.add_execution(
                PaperExecution(
                    execution_id=self._store.next_id("execution"),
                    order_id=fill.order_id,
                    symbol=fill.symbol,
                    side=fill.side,
                    price=float(fill.price),
                    amount=float(fill.quantity),
                    quote=float(fill.quantity * fill.price),
                    commission=float(fill.commission),
                    realized_pnl=float(fill.realized),
                    is_maker=fill.maker,
                    executed_at=fill.at,
                )
            )
            self._store.save_position(fill.symbol, self._account.position(fill.symbol))
            self._store.set_wallet(self._account.wallet)
        self._store.save_order(order)

    @contextmanager
    def _atomic(self, orders: Sequence[PaperOrder]) -> Iterator[None]:
        """One store transaction, with the account restored if it rolls back."""

        with self._account.restored_on_failure(orders), self._store.transaction():
            yield

    def _generated_client_id(self, order_id: str) -> str:
        """A client id for an order sent without one, never one already in the book."""

        candidate = f"paper-{order_id}"
        while self._store.client_order_id_taken(candidate):
            candidate = f"paper-{order_id}-{uuid4().hex[:8]}"
        return candidate

    def _sendable_quantity(self, symbol: str, amount: float) -> float:
        """The quantity the venue would accept, refused as the connector refuses it."""

        try:
            rounded = Decimal(self.round_amount(symbol, amount))
        except Exception as exc:
            raise OrderNotSent(BOOK, "not-sent", str(exc)) from exc
        if rounded <= 0:
            raise OrderNotSent(
                BOOK,
                "not-sent",
                f"order amount {amount} for {symbol} rounds to zero at the venue's step",
            )
        minimum = self.get_min_order_quantity(symbol)
        if minimum is not None and rounded < Decimal(str(minimum)):
            raise OrderNotSent(
                BOOK, "not-sent", f"order amount {rounded} is below minimum {minimum} for {symbol}"
            )
        return float(rounded)

    def _check_notional(
        self, symbol: str, quantity: float, price: float, reduce_only: bool
    ) -> None:
        minimum = self.get_min_notional_value(symbol)
        if reduce_only or minimum is None:
            return
        if Decimal(str(quantity)) * Decimal(str(price)) < Decimal(str(minimum)):
            raise OrderNotSent(
                BOOK, "not-sent", f"order value is below minimum {minimum} for {symbol}"
            )

    # ---- funding ---------------------------------------------------------------

    async def _sweep_funding_quietly(self) -> None:
        try:
            await self._sweep_funding(force=False)
        except Exception as exc:
            logger.warning("paper venue could not read settled funding yet: %s", exc)
        try:
            await self._credit_dividends()
        except Exception as exc:
            logger.warning("paper venue could not read dividends yet: %s", exc)

    async def _credit_dividends(self) -> None:
        """Pay the book the cash dividends on the shares it held going ex.

        Read from a market that states them (``fetch_dividends(symbol, start=,
        end=)``, a broker's rights read): the shares held at the start of the
        ex-date -- bought before it, read from the fills -- times the amount
        per share, once per dividend, into cash. Paid when the market first
        states the amount, which a broker does around the payment; gross, as
        the backtest's adjusted prices count it.
        """

        reader = getattr(self.__market, "fetch_dividends", None)
        if reader is None:
            return
        now = self._now()
        if (
            self._dividends_checked_at is not None
            and now - self._dividends_checked_at < _FUNDING_SWEEP_INTERVAL
        ):
            return
        self._dividends_checked_at = now
        today = now.astimezone(_EXCHANGE_TIME).date()
        async with self._lock:
            firsts = {
                symbol: self._store.first_execution(symbol)
                for symbol in self._store.traded_symbols()
            }
        for symbol, first in firsts.items():
            if first is None:
                continue
            start = first.astimezone(_EXCHANGE_TIME).date()
            try:
                dividends = await reader(symbol, start=start, end=today)
            except Exception as exc:
                # One instrument the market no longer answers for -- delisted,
                # renamed -- must not keep every later one unpaid. Asked again
                # on the next sweep, from the same start, so nothing is lost.
                logger.warning("paper venue could not read %s dividends yet: %s", symbol, exc)
                continue
            for dividend in dividends:
                if dividend.ex_date > today:
                    continue
                if dividend.currency != self.balance_currency:
                    logger.warning(
                        "paper venue skips a %s dividend on %s paid in %s",
                        dividend.ex_date,
                        symbol,
                        dividend.currency,
                    )
                    continue
                going_ex = datetime.combine(dividend.ex_date, time(), tzinfo=_EXCHANGE_TIME)
                async with self._lock:
                    shares = self._store.position_at(symbol, going_ex)
                    if shares <= 0:
                        continue
                    with self._atomic(()):
                        if self._store.add_dividend(
                            symbol,
                            dividend.ex_date,
                            kind=str(getattr(dividend, "kind", "cash")),
                            per_share=Decimal(dividend.amount),
                            shares=shares,
                            credited_at=now,
                        ):
                            self._account.charge(-(Decimal(dividend.amount) * shares))
                            self._store.set_wallet(self._account.wallet)

    async def _sweep_funding(self, *, force: bool) -> None:
        """Charge every settlement published since the last one charged.

        A position's funding is charged on the position it held at the
        settlement instant -- read from the fills, not from what is held now --
        at the rate and price the venue settled at. Positive rates are paid by
        longs, the sign rule the backtest's ``calculate_funding_cost`` uses.
        """

        now = self._now()
        if (
            not force
            and self._funding_checked_at is not None
            and now - self._funding_checked_at < _FUNDING_SWEEP_INTERVAL
        ):
            return
        self._funding_checked_at = now
        async with self._lock:
            symbols = self._store.traded_symbols()
            cursors = {
                symbol: self._store.funding_cursor(symbol) or self._store.first_execution(symbol)
                for symbol in symbols
            }
        for symbol in symbols:
            start = cursors[symbol]
            if start is None:
                continue
            if symbol not in self._account.positions and not await self._held_since(
                symbol, start, now
            ):
                continue
            try:
                rates = await self.__market.get_funding_rates(symbol, start, now)
            except UnsupportedOperation:
                if not self._funding_unsupported_said:
                    self._funding_unsupported_said = True
                    logger.warning(
                        "%s publishes no settled funding rates; this paper book charges none",
                        self.name,
                    )
                return
            settled = [rate for rate in rates if start < rate.funding_time <= now]
            for rate in settled:
                price = rate.mark_price
                if price is None:
                    price = await self._price_at(symbol, rate.funding_time)
                async with self._lock:
                    held = self._store.position_at(symbol, rate.funding_time)
                    with self._atomic(()):
                        amount = funding_charge(held, price, rate.rate)
                        if amount is not None:
                            recorded = self._store.add_funding(
                                PaperFunding(
                                    event_id=(
                                        f"paper-funding:{symbol}:"
                                        f"{int(rate.funding_time.timestamp() * 1000)}"
                                    ),
                                    symbol=symbol,
                                    rate=rate.rate,
                                    mark_price=float(price),
                                    position=held,
                                    amount=float(amount),
                                    funding_time=rate.funding_time,
                                )
                            )
                            if recorded:
                                self._account.charge(amount)
                                self._store.set_wallet(self._account.wallet)
                        self._store.set_funding_cursor(symbol, rate.funding_time)

    async def _held_since(self, symbol: str, start: datetime, now: datetime) -> bool:
        """Whether anything was held on ``symbol`` at any point since ``start``."""

        async with self._lock:
            return self._store.position_at(symbol, start) != 0 or bool(
                self._store.executions_between(symbol, start, now)
            )

    async def _price_at(self, symbol: str, moment: datetime) -> float:
        """The market at a settlement the venue published no price beside."""

        try:
            frame = await self.__market.fetch_ohlcv(symbol, "1m", limit=1, since=moment)
            if not frame.empty:
                return float(frame.iloc[0]["open"])
        except Exception:
            logger.warning(
                "paper venue could not read %s at %s; using the price now", symbol, moment
            )
        return await self._price(symbol)

    # ---- reports ---------------------------------------------------------------

    def _report(self, order: PaperOrder) -> ExchangeOrder:
        executions = self._store.executions_of(order.order_id) if order.exec_qty else []
        fills = tuple(
            OrderFill(qty=row.amount, price=row.price, commission=row.commission)
            for row in executions
        )
        last = executions[-1] if executions else None
        return ExchangeOrder(
            order_id=order.order_id,
            client_order_id=order.client_order_id,
            symbol=order.symbol,
            status=order.status,
            type=order.type,
            side=order.side,
            position_side=ExchangePositionSide.BOTH,
            price=order.price,
            avg_price=order.exec_quote / order.exec_qty if order.exec_qty else 0.0,
            orig_qty=order.orig_qty,
            exec_qty=order.exec_qty,
            exec_quote=order.exec_quote,
            time_in_force=order.time_in_force,
            updated_at=order.updated_at,
            commission=order.commission,
            commission_asset=self.balance_currency,
            last_fill_qty=0.0 if last is None else last.amount,
            last_fill_price=0.0 if last is None else last.price,
            last_fill_commission=0.0 if last is None else last.commission,
            fills=fills,
            conditional_triggered=order.conditional_triggered,
        )

    def _execution(self, row: PaperExecution) -> ExchangeExecution:
        return ExchangeExecution(
            symbol=row.symbol,
            order_id=row.order_id,
            execution_id=f"paper-{row.execution_id}",
            price=row.price,
            amount=row.amount,
            quote_amount=row.quote,
            commission=row.commission,
            commission_asset=self.balance_currency,
            realized_pnl=row.realized_pnl,
            side=row.side,
            is_maker=row.is_maker,
        )

    def _cost(self, row: PaperFunding) -> ObservedCostEvent:
        return ObservedCostEvent(
            exchange=self.name,
            symbol=row.symbol,
            event_type="funding_fee",
            event_id=row.event_id,
            amount=row.amount,
            asset=self.balance_currency,
            event_time=row.funding_time,
        )


class _PaperOrderStream:
    """The paper book's order stream: in-process, so connected while the run is.

    It has the members a run reads from a venue's stream manager and nothing
    else, because there is no socket behind it to keep.
    """

    def __init__(self) -> None:
        self._handlers: dict[str, list[Callable[[StreamData], Any]]] = {}
        self.connected = False
        #: How many times the stream has been started. A run compares it to
        #: the count its last audit covered, so a restarted stream is audited.
        self.connection_epoch = 0

    async def start(self) -> None:
        self.connected = True
        self.connection_epoch += 1

    async def stop(self) -> None:
        self.connected = False

    def add_user_stream_event_handler(self, event_type: str, callback: Callable) -> None:
        handlers = self._handlers.setdefault(event_type, [])
        if callback not in handlers:
            handlers.append(callback)

    async def subscribe(self, stream: str) -> int:
        return 1

    async def get_subscription_status(self) -> dict[str, Any]:
        return {
            "connection_state": "connected" if self.connected else "disconnected",
            "registered": [],
            "active": [],
            "pending": [],
            "failed": {},
        }

    def parse_order_streams(self, stream_data: StreamData) -> list[ExchangeOrder]:
        data = stream_data.data
        if not isinstance(data, dict):
            return []
        return list(data.get("orders", ()))

    async def publish(self, orders: Sequence[ExchangeOrder]) -> None:
        if not self.connected:
            return
        event = StreamData(
            stream=_ORDER_EVENT,
            timestamp=int(datetime.now(tz=UTC).timestamp() * 1000),
            data={"orders": list(orders)},
        )
        for handler in tuple(self._handlers.get(_ORDER_EVENT, ())):
            await handler(event)


class _PriceTap:
    """The venue's market stream manager, with each parsed price also handed here.

    Everything else is the manager's own: subscribing, reconnecting, closing.
    """

    def __init__(self, manager: MarketStreamManager, heard: Callable[[MarkPrice], None]) -> None:
        self._manager = manager
        self._heard = heard
        # Only where the manager has it: a run reads a manager without one as
        # one whose subscriptions it cannot see, and so must this.
        status = getattr(manager, "get_subscription_status", None)
        if callable(status):
            self.get_subscription_status = status

    async def start(self) -> None:
        await self._manager.start()

    async def stop(self) -> None:
        await self._manager.stop()

    async def subscribe(self, stream: str) -> int:
        return await self._manager.subscribe(stream)

    async def unsubscribe(self, stream: str) -> int:
        return await self._manager.unsubscribe(stream)

    def add_stream_data_handler(self, stream: str, callback: Callable) -> None:
        self._manager.add_stream_data_handler(stream, callback)

    def parse_mark_price_stream(self, stream_data: StreamData) -> MarkPrice | None:
        price = self._manager.parse_mark_price_stream(stream_data)
        if price is not None:
            try:
                self._heard(price)
            except Exception:
                logger.exception("paper venue could not take a pushed price")
        return price


def _time_in_force(value: object) -> TimeInForce:
    if value is None:
        return TimeInForce.GTC
    try:
        normalized = TimeInForce(str(getattr(value, "value", value)).upper())
        if normalized is TimeInForce.GTE_GTC:
            raise ValueError("the paper book does not simulate Binance's GTE_GTC lifetime")
        return normalized
    except ValueError:
        if str(value).upper() == "GTX":
            return TimeInForce.POST_ONLY
        raise OrderNotSent(BOOK, "not-sent", f"unknown time in force {value!r}") from None


__all__ = ["PaperExchange"]
