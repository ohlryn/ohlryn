"""Whether this process can write an order at all, decided once at startup.

The default is not a flag the run consults before each order. It is the *type*
of the object the run holds: without authorization the venue capability handed
downstream is a :class:`ReadOnlyExchange`, which has no order-writing method
that can succeed, and whose delegate is reachable only by spelling out a
name-mangled attribute. Turning writes on is therefore not editing a boolean --
it is being given a different object, and only :func:`build_venue` can produce
one.

Two independent things have to agree before that happens:

* the config states ``orders: "enabled"`` -- the standing declaration;
* every strategy still matches the verified run it names.

The declaration and verification evidence are authored by different acts, so
neither a config edit nor a stale run artifact opens the write path alone.

A venue that states ``paper`` in place of ``credentials`` -- a paper account --
passes the same two gates and is granted a different authorization type.
:func:`build_venue` answers that one with a
:class:`~ohlryn.application.live.paper.PaperExchange` -- a book this process
keeps -- and never with the venue connector, so a paper grant cannot be spent
on a real order.

The verified-run gate is deliberately narrower than an account authorization.
It holds the referenced run to its published shape and ``verified`` verdict,
requires the engine about to run, and compares the resolved strategy component
fingerprints. No field in that evidence names an account, so it proves which
strategy was verified, not which account it was intended for. ``live doctor``
prints that boundary rather than leaving a reader to assume the stronger one.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import pandas as pd

from ohlryn.application.live.bot_config import PaperSettings
from ohlryn.application.live.errors import OrdersNotEnabledError
from ohlryn.application.live.streams import MarkPriceCache
from ohlryn.calendar import TradingCalendar
from ohlryn.live import (
    AccountBalance,
    AccountCashFlow,
    ExchangeExecution,
    ExchangeOrder,
    ExchangePosition,
    IExchange,
    InstrumentCatalogSnapshot,
    MarginMode,
    ObservedCostEvent,
    OrderStreamBinding,
    Secret,
    TimeInForce,
)
from ohlryn.live.exchange.declarations import credential_names
from ohlryn.models.trade import OrderType


@dataclass(frozen=True, slots=True)
class PaperBook:
    """Where a paper run keeps its account, and how that account fills."""

    settings: PaperSettings
    path: Path
    #: The exchange hours its orders fill in and expire at the close of, on a
    #: venue whose orders rest for the session; ``None`` where the market
    #: never closes.
    calendar: TradingCalendar | None = None


# Held by an authorization rather than accepted as an argument, so an
# authorization cannot be constructed by a caller that did not go through
# :func:`decide_order_gate`.
_GRANT: Final = object()


@dataclass(frozen=True, slots=True)
class OrderAuthorization:
    """Evidence that every independent order gate was passed.

    Constructing one directly raises. That is not a security boundary against
    code running in this process -- nothing in Python is -- but it does mean a
    write path cannot be opened by accident, by a default argument, or by a
    refactor that happens to pass ``True``.
    """

    account_id: str
    grant: object = None

    def __post_init__(self) -> None:
        if self.grant is not _GRANT:
            raise TypeError("an order authorization is granted by decide_order_gate only")


@dataclass(frozen=True, slots=True)
class PaperAuthorization:
    """Evidence that every gate was passed by a run that trades on paper.

    A type of its own rather than a flag on :class:`OrderAuthorization`, so
    the one function that turns a grant into a venue cannot hand this one the
    connector: there is no field to forget to check.
    """

    account_id: str
    grant: object = None

    def __post_init__(self) -> None:
        if self.grant is not _GRANT:
            raise TypeError("a paper authorization is granted by decide_order_gate only")


@dataclass(frozen=True, slots=True)
class OrderGateDecision:
    """What the gate decided, and -- when it stayed closed -- why."""

    authorization: OrderAuthorization | PaperAuthorization | None
    reasons: tuple[str, ...]

    @property
    def orders_enabled(self) -> bool:
        """Whether this run writes orders at all, to the venue or to its paper book."""

        return self.authorization is not None

    @property
    def paper(self) -> bool:
        return isinstance(self.authorization, PaperAuthorization)

    @property
    def mode(self) -> str:
        """``disabled``, ``paper`` or ``enabled``: what this run actually does."""

        if self.authorization is None:
            return "disabled"
        return "paper" if self.paper else "enabled"

    @property
    def summary(self) -> str:
        return self.mode


def decide_order_gate(
    *,
    account_id: str,
    mode: str,
    verified: bool,
) -> OrderGateDecision:
    """Open order writes only when both gates agree, and say what closed one.

    Two gates rather than three. The config is where the operator says this
    process may trade -- a deployed bot is started by a unit file written once,
    so a flag that had to be typed every time lived in that file anyway, and a
    gate that is always satisfied is ceremony. What remains are the two that
    are facts rather than restatements of intent: the config asks, and the
    strategy still matches the run that verified it.
    """

    if mode not in ("disabled", "paper", "enabled"):
        raise ValueError(f"unknown order mode {mode!r}")
    reasons: list[str] = []
    if mode == "disabled":
        reasons.append("config states runtime.orders 'disabled'")
    if not verified:
        # Returned here rather than after the other so an unverified strategy
        # is the one thing that both closes the gate and makes an authorization
        # unconstructible: there is no branch below that could still open it.
        reasons.append("no strategy was held against the run that verified it")
        return OrderGateDecision(authorization=None, reasons=tuple(reasons))
    if reasons:
        return OrderGateDecision(authorization=None, reasons=tuple(reasons))
    if mode == "paper":
        return OrderGateDecision(
            authorization=PaperAuthorization(account_id=account_id, grant=_GRANT),
            reasons=(),
        )
    return OrderGateDecision(
        authorization=OrderAuthorization(account_id=account_id, grant=_GRANT),
        reasons=(),
    )


def missing_credentials(venue: IExchange, credentials: Mapping[str, Secret]) -> tuple[str, ...]:
    """Credential keywords the venue declares and the profile did not supply.

    Asked before a run rather than at the first authenticated call, which is
    what makes it answerable without a network.
    """

    # One declaration, not the whole record. Building the record here would make
    # a credential check fail on a malformed `MARGIN_SUPPORTED`, and this
    # function's whole virtue is being answerable on its own.
    required = credential_names(venue, "REQUIRED_CREDENTIALS")
    return tuple(sorted(name for name in required if name not in credentials))


class ReadOnlyExchange(IExchange):
    """A venue capability whose order-writing half does not exist.

    Reads delegate. Writes raise, and no method or property hands the delegate
    back, so holding one of these is not "a connector with a flag set" -- it is
    a capability that was never granted. Nothing in Python hides an attribute
    from code that means to find it; what the mangling buys is that no ordinary
    edit, refactor or duck-typed caller reaches the writing half by accident.
    """

    def __init__(self, delegate: IExchange, prices: MarkPriceCache | None = None) -> None:
        if not isinstance(delegate, IExchange):
            raise TypeError("a read-only venue wraps an IExchange")
        # Name-mangled: reachable from this class's own methods and from
        # nothing that merely holds the object.
        self.__delegate = delegate
        self.name = delegate.name
        self.balance_currency = delegate.balance_currency
        # Where a pushed price lands, when this run has a stream to push one.
        # Held here rather than beside the venue because this is what a
        # strategy asks, and asking twice for one number is the cost being cut.
        self.__prices = prices

    def with_prices(self, prices: MarkPriceCache) -> ReadOnlyExchange:
        """The same view again, reading a price cache this run has since opened.

        Built here rather than by the caller because the delegate never leaves
        this class -- that is the whole of what the mangling buys, and a caller
        reaching in for it to rebuild the wrapper would be the first edit that
        hands the writing half back.
        """

        return ReadOnlyExchange(self.__delegate, prices)

    # ---- lifecycle -------------------------------------------------------

    async def initialize(self) -> None:
        await self.__delegate.initialize()

    async def close(self) -> None:
        await self.__delegate.close()

    def clean_symbol(self, symbol: str) -> str:
        return self.__delegate.clean_symbol(symbol)

    # ---- instrument constraints -----------------------------------------

    def get_min_order_quantity(self, symbol: str) -> float | None:
        return self.__delegate.get_min_order_quantity(symbol)

    def get_min_notional_value(self, symbol: str) -> float | None:
        return self.__delegate.get_min_notional_value(symbol)

    def get_price_precision(self, symbol: str) -> int | None:
        return self.__delegate.get_price_precision(symbol)

    def get_instrument_catalog(self) -> InstrumentCatalogSnapshot:
        return self.__delegate.get_instrument_catalog()

    def supported_time_in_force(self, order_type: OrderType) -> frozenset[TimeInForce]:
        return self.__delegate.supported_time_in_force(order_type)

    def round_price(self, symbol: str, price: float) -> str:
        return self.__delegate.round_price(symbol, price)

    def round_amount(self, symbol: str, amount: float) -> str:
        return self.__delegate.round_amount(symbol, amount)

    def round_amount_down(self, symbol: str, amount: float) -> str:
        return self.__delegate.round_amount_down(symbol, amount)

    # ---- account ---------------------------------------------------------

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        raise OrdersNotEnabledError(_refusal("set the leverage of"))

    async def set_margin_mode(self, symbol: str, margin_mode: MarginMode) -> None:
        raise OrdersNotEnabledError(_refusal("set the margin mode of"))

    async def get_max_leverage(self, symbol: str) -> int | None:
        return await self.__delegate.get_max_leverage(symbol)

    async def get_balance(self, *, retry_rate_limit: bool = True) -> dict[str, AccountBalance]:
        return await self.__delegate.get_balance(retry_rate_limit=retry_rate_limit)

    async def get_account_cash_flows(
        self,
        start_date: datetime,
        end_date: datetime,
    ) -> list[AccountCashFlow]:
        """Preserve the account ledger read while withholding every write."""

        return await self.__delegate.get_account_cash_flows(start_date, end_date)

    async def get_positions(self, *, retry_rate_limit: bool = True) -> list[ExchangePosition]:
        return await self.__delegate.get_positions(retry_rate_limit=retry_rate_limit)

    def order_stream(self) -> OrderStreamBinding:
        """Forwarded, because watching fills arrive is a read.

        A run without the order opt-in still owns the orders a previous one
        left behind, and seeing one fill is the whole reason somebody restarts
        read-only. Withholding the stream here would make the safe run the
        blind one.
        """

        return self.__delegate.order_stream()

    async def get_position(self, symbol: str) -> ExchangePosition | None:
        return await self.__delegate.get_position(symbol)

    # ---- market ----------------------------------------------------------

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
            return await self.__delegate.fetch_ohlcv(symbol, timeframe, limit=limit, since=since)
        return await self.__delegate.fetch_ohlcv(
            symbol, timeframe, limit=limit, since=since, adjusted=False
        )

    async def get_current_price(self, symbol: str) -> float:
        """The last price pushed for this instrument, or one fetched now.

        A strategy asks this several times a tick -- for its stop, to decide,
        for its target -- and each ask was a request against a budget the venue
        counts. A price the venue pushed a moment ago answers all of them and
        costs nothing.

        A price too old to trust is not a cheap price, it is a wrong one, so
        the age is checked and a stale one is fetched. That is why this reads
        the cache and never writes it: what is in there is what the venue said,
        and a value this method put there would be a price vouching for itself.
        """

        if self.__prices is None:
            return await self.__delegate.get_current_price(symbol)
        venue_symbol = self.clean_symbol(symbol)
        pushed = self.__prices.fresh(venue_symbol, datetime.now(tz=UTC))
        if pushed is not None:
            return pushed
        try:
            price = await self.__delegate.get_current_price(symbol)
        except Exception:
            self.__prices.fetch_failed(venue_symbol)
            raise
        self.__prices.fetched(venue_symbol, datetime.now(tz=UTC))
        return price

    def get_all_futures_pairs(self) -> list[str]:
        return self.__delegate.get_all_futures_pairs()

    # ---- orders ----------------------------------------------------------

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
        raise OrdersNotEnabledError(_refusal("place an order on"))

    async def cancel_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        raise OrdersNotEnabledError(_refusal("cancel an order on"))

    async def cancel_algo_order(self, symbol: str, algo_id: str) -> dict[str, Any]:
        raise OrdersNotEnabledError(_refusal("cancel a conditional order of"))

    async def cancel_all_open_orders(self, symbol: str) -> dict[str, Any]:
        raise OrdersNotEnabledError(_refusal("cancel orders on"))

    async def get_open_orders(
        self, symbol: str | None = None, *, retry_rate_limit: bool = True
    ) -> list[ExchangeOrder]:
        return await self.__delegate.get_open_orders(symbol, retry_rate_limit=retry_rate_limit)

    async def get_open_orders_strict(self, symbol: str | None = None) -> list[ExchangeOrder]:
        return await self.__delegate.get_open_orders_strict(symbol)

    async def get_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> ExchangeOrder | None:
        return await self.__delegate.get_order(
            symbol, order_id=order_id, client_order_id=client_order_id
        )

    async def get_orders(
        self,
        symbol: str,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        limit: int = 500,
    ) -> list[ExchangeOrder]:
        return await self.__delegate.get_orders(
            symbol, start_date=start_date, end_date=end_date, limit=limit
        )

    # ---- fills and ledger ------------------------------------------------

    async def get_account_order_history(
        self, symbol: str, start_date: datetime, end_date: datetime
    ) -> Any:
        return await self.__delegate.get_account_order_history(symbol, start_date, end_date)

    def begin_account_order_history_batch(self) -> None:
        begin = getattr(self.__delegate, "begin_account_order_history_batch", None)
        if callable(begin):
            begin()

    async def get_account_order_history_resumable(
        self,
        symbol: str,
        start_date: datetime,
        end_date: datetime,
        store: Any,
        *,
        pending_order_ids: Sequence[str] = (),
    ) -> Any:
        read = getattr(self.__delegate, "get_account_order_history_resumable", None)
        if callable(read):
            return await read(
                symbol, start_date, end_date, store, pending_order_ids=pending_order_ids
            )
        return await self.get_account_order_history(symbol, start_date, end_date)

    async def commit_account_order_history(self, symbol: str, store: Any) -> None:
        commit = getattr(self.__delegate, "commit_account_order_history", None)
        if callable(commit):
            await commit(symbol, store)

    async def get_executions(self, symbol: str, order_id: str) -> list[ExchangeExecution]:
        return await self.__delegate.get_executions(symbol, order_id)

    async def get_executions_window(
        self, symbol: str, start_date: datetime, end_date: datetime
    ) -> list[ExchangeExecution]:
        return await self.__delegate.get_executions_window(symbol, start_date, end_date)

    async def get_funding_fee_events(
        self, symbol: str, start_date: datetime, end_date: datetime
    ) -> list[ObservedCostEvent]:
        return await self.__delegate.get_funding_fee_events(symbol, start_date, end_date)

    async def get_account_funding_fee_events(
        self, start_date: datetime, end_date: datetime
    ) -> list[ObservedCostEvent]:
        return await self.__delegate.get_account_funding_fee_events(start_date, end_date)


def build_venue(
    delegate: IExchange,
    authorization: OrderAuthorization | PaperAuthorization | None,
    *,
    paper: PaperBook | None = None,
) -> IExchange:
    """The only way a write-capable venue reaches a live run.

    Without an authorization the delegate is wrapped and never handed on, so
    there is no path from a default ``ohlryn live run`` to an order write. A
    paper authorization is answered with a paper venue reading the delegate's
    public market, and never with the delegate itself.
    """

    if not isinstance(delegate, IExchange):
        raise TypeError("a live venue must implement IExchange")
    if authorization is None:
        if paper is not None:
            raise TypeError("a paper book needs a paper authorization")
        return ReadOnlyExchange(delegate)
    if isinstance(authorization, PaperAuthorization):
        if paper is None:
            raise TypeError("a paper authorization needs the paper book it trades on")
        from ohlryn.application.live.paper import PaperExchange

        return PaperExchange(
            delegate, settings=paper.settings, path=paper.path, calendar=paper.calendar
        )
    if not isinstance(authorization, OrderAuthorization):
        raise TypeError("order authorization must be an OrderAuthorization")
    if paper is not None:
        raise TypeError("an order authorization trades the venue, not a paper book")
    return delegate


def _refusal(action: str) -> str:
    return (
        f"this run cannot {action} a venue: it holds a read-only venue capability. "
        "Orders open only with runtime.orders 'enabled' in the config and "
        "every strategy still matching the run that verified it."
    )


__all__ = [
    "OrderAuthorization",
    "OrderGateDecision",
    "PaperAuthorization",
    "PaperBook",
    "ReadOnlyExchange",
    "build_venue",
    "decide_order_gate",
    "missing_credentials",
]
