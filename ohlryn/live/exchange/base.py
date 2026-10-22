"""The operations every live venue connector provides, and those only some do.

What is abstract here was decided by comparing two venues rather than one.
Binance and Bybit both publish instrument constraints, positions, balances,
order placement, cancellation, fills and funding, so those are required. Four
capabilities exist on one venue and not the other, and making them abstract
would force the other to answer a question it cannot:

- ``get_max_leverage`` — Binance publishes leverage brackets on an endpoint
  built for the question. Bybit states a maximum too, but by a different route,
  so a connector may have nothing to answer with. ``None`` therefore has to
  mean unknown.
- ``get_all_futures_pairs`` — Binance's exchange info enumerates perpetuals
  directly; not every venue offers that, and not every connector needs it.
- ``get_executions_window`` and the funding ledger reads — both venues have
  them, so these are optional for the narrower reason that a venue may have no
  account ledger at all, and must be able to say so rather than answer empty.

Those are not silently no-ops. A capability that returns a value returns one
that *names itself as unknown* and is documented so a caller does not read it
as a fact: ``None`` for an unknown maximum leverage, never a large number that
would let an order through. A capability with no meaningful empty answer raises
``UnsupportedOperation`` instead, so an unsupported ledger read fails loudly
rather than reporting a venue as having charged nothing.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from typing import Any, ClassVar

import pandas as pd

from ohlryn.live.catalog import InstrumentCatalogSnapshot
from ohlryn.live.errors import LiveError
from ohlryn.live.exchange.stream import MarketStreamBinding, OrderStreamBinding
from ohlryn.live.instruments import LINEAR_PERPETUAL_ID, InstrumentIdGrammar
from ohlryn.live.models import (
    AccountBalance,
    AccountCashFlow,
    ExchangeExecution,
    ExchangeOrder,
    ExchangePosition,
    FundingRate,
    MarginMode,
    ObservedCostEvent,
    TimeInForce,
)
from ohlryn.models.trade import OrderType


class UnsupportedOperation(LiveError):
    """Raised when a venue does not provide the capability that was asked for.

    Loud on purpose. The alternative — answering an unsupported ledger read
    with an empty list — reports "this venue charged nothing" for "this venue
    was never asked", and the two are indistinguishable downstream.
    """


# How far below a whole step a quantity may sit and still be that step. A held
# quantity written as 0.013 - 0.006 in floats reads 0.006999999999999999, and
# a closing order floored from it leaves one lot open.
STEP_TOLERANCE = Decimal("1e-9")


def floor_to_step(amount: float, step: Decimal, *, tolerance: Decimal = Decimal(0)) -> Decimal:
    """Whole steps of ``amount`` rounded down.

    With a ``tolerance``, a count that close below the next whole step is that
    step. Sizing against a budget passes none: its amount sits a float step
    under a lot on purpose, so the order never needs more margin than it has.
    """

    units = Decimal(str(amount)) / step
    ceiling = units.quantize(Decimal("1"), rounding=ROUND_CEILING)
    if ceiling - units <= tolerance:
        return ceiling * step
    return units.quantize(Decimal("1"), rounding=ROUND_DOWN) * step


class IExchange(ABC):
    """A live venue's account, instrument and order surface.

    Credentials are constructor arguments. This class never learns an
    environment variable name, an account profile, or where a deployment keeps
    its secrets: resolving those is the caller's job, and keeping it the
    caller's job is what lets one connector serve more than one deployment.

    **Every datetime crossing this interface is timezone-aware and UTC**, in
    both directions: the window arguments a caller passes and the timestamps a
    connector reports. Naive datetimes are not accepted and not produced.
    Without that rule, one venue reporting a naive local time and another an
    aware one cannot be sorted, compared, or deduplicated together, and the
    comparison raises only for some pairs of rows.

    A reported timestamp is the venue's, not this host's. A connector that has
    no venue timestamp for something says so rather than substituting
    ``datetime.now``.
    """

    #: The venue's own short name, used in the events it reports and in the
    #: refusals it raises. A default keeps an unfinished subclass from turning
    #: "this venue does not support X" into an AttributeError.
    name: str = "exchange"

    #: Keyword names a credential resolver must supply before constructing the
    #: connector. Each venue declares its own tuple without teaching the
    #: resolver venue-specific branches.
    REQUIRED_CREDENTIALS: ClassVar[tuple[str, ...]] = ()
    #: The ones reading the public market alone takes -- what a paper run
    #: builds the connector with. Empty where the market is read unsigned; a
    #: venue that signs its quotes names the keys that sign them, never the
    #: ones that name an account.
    MARKET_DATA_CREDENTIALS: ClassVar[tuple[str, ...]] = ()
    #: Whether this venue publishes the authoritative instrument catalog a
    #: dynamic universe is selected from. `False` is not "the catalog is
    #: elsewhere" -- it is that a strategy declaring a universe has no source
    #: here, which is refused while the run is still being assembled.
    INSTRUMENT_CATALOG_SUPPORTED: ClassVar[bool] = False

    #: What this venue's own rules allow an account to be leveraged to, or
    #: ``None`` where the venue states no account-wide ceiling.
    #:
    #: Stated by the venue rather than configured, because a constraint the
    #: venue enforces is not one an operator can choose to omit. The account
    #: ceiling an operator writes may only tighten this; a config asking for
    #: more than the venue permits is a contradiction rather than a request,
    #: and it is refused while the run is still being assembled.
    #:
    #: Distinct from :meth:`get_max_leverage`, which answers per instrument and
    #: over the network. This is a fact about the account type, known before
    #: any request, which is what lets assembly use it: a declared leverage
    #: decides every order's size, so a run that only discovers the ceiling at
    #: order entry has already sized everything against the wrong number.
    MAX_ACCOUNT_LEVERAGE: ClassVar[int | None] = None

    #: Whether margin is a thing this venue's account has at all.
    #:
    #: ``False`` is not "leave the margin mode alone" — it is "this account has
    #: no margin mode to be in", and the difference matters at the one place a
    #: run binds margin before it trades. A connector that answered the binding
    #: call quietly instead would report an account as configured when nothing
    #: had configured it.
    MARGIN_SUPPORTED: ClassVar[bool] = True

    #: Whether this venue lets an account sell what it does not hold.
    #:
    #: Read where an order is actually submitted, never at assembly. Strategies
    #: declare ``can_short`` true by default, so refusing on the declaration
    #: would turn "this account cannot short" into "this strategy cannot run
    #: here" for every strategy that never intended to.
    SHORT_SELLING_SUPPORTED: ClassVar[bool] = True

    #: Whether this venue takes a market order at all. A venue that declares
    #: ``False`` takes priced orders only. A portfolio strategy then has to
    #: declare its rebalance as limits priced to cross the book
    #: (``execution = LimitLadder(...)``), a price the strategy states rather
    #: than one a connector quietly chose; one sent at market is refused.
    #: Nothing else reads it yet: a candle strategy's market order still goes
    #: out and the venue refuses it.
    MARKET_ORDERS_SUPPORTED: ClassVar[bool] = True

    #: How this venue's instruments are named in a configuration. A run binds
    #: every configured id against it before it opens anything, so an id a
    #: venue does not use is refused at start rather than met as an unknown
    #: symbol on the first order.
    INSTRUMENT_ID_GRAMMAR: ClassVar[InstrumentIdGrammar] = LINEAR_PERPETUAL_ID

    CLIENT_ORDER_ID_SUPPORTED: ClassVar[bool] = True
    #: Whether the venue keeps a conditional order (``STOP_MARKET``,
    #: ``TAKE_PROFIT_MARKET``) on its own book until it triggers. A venue that
    #: declares ``False`` is given no such order: a ``venue`` placement on it
    #: is carried out by the engine watching the price stream and sending a
    #: market order when the level is reached.
    CONDITIONAL_ORDERS_SUPPORTED: ClassVar[bool] = True
    """Whether this venue stores an identifier the caller chose for an order.

    Most do, and a caller that sends one finds it again on every later read.
    A venue that does not carries only its own order id, and a connector for
    one refuses a `client_order_id` rather than echoing a value back from the
    call that no subsequent read will ever carry.

    It says what the venue *stores*, not what this framework can drive.
    `LiveExecutionCoordinator` keys its own book by the identifier it chose and
    registers an order under it *before* the venue is called, which is local
    and works either way; declaring `False` only stops that identifier from
    being sent, because a venue that would not store it would hand it back from
    the call and then carry it on no later read.

    **What a `False` venue costs is real: it removes a backstop, and what is
    left is narrower than the backstop was.** A venue that stores the caller's
    id rejects a second order carrying one it has already seen. Ohlryn has its
    own defences and they cover most of the same ground -- a runtime directory
    is held by one process (`RuntimeDirectory`), a restart restores the order
    book from its checkpoint so a re-submission of the same intent is refused
    in-process, and an allocation run refuses to plan at all while the account
    shows a resting order.

    What the exchange covered and these do not is **two independently
    configured processes on one account**: two live documents with their own
    runtime directories, or an allocation submission running beside a live
    driver. Each holds a different lock, neither sees the other, and on a
    `False` venue nothing downstream rejects the second order.

    The rest is narrower. A submission whose acknowledgement never arrived has
    no venue id either, so after a restart it cannot be attributed to this run
    -- the coordinator opens a recovery for it rather than letting it vanish,
    whether or not an `AmbiguousOrderSubmission` was raised. And a fill observed
    before its acknowledgement lives only in the unmatched-update buffer, which
    expires; on a venue that carries the id, that update would have matched by
    label instead.
    """

    #: The settlement currency a consumer usually selects from ``get_balance``.
    balance_currency: str = "USDT"

    # ---- lifecycle -------------------------------------------------------

    @abstractmethod
    async def initialize(self) -> None:
        """Load instrument constraints and rate limits before first use."""

    @abstractmethod
    async def close(self) -> None:
        """Release the connector's transport resources."""

    def clean_symbol(self, symbol: str) -> str:
        """``BTC/USDT:USDT`` -> ``BTCUSDT``.

        Ohlryn spells a perpetual with its settlement currency; exchanges want
        the bare symbol. Both spellings are accepted so a caller may pass
        either. This synchronous normalization is available before
        :meth:`initialize` so configuration collisions can be rejected before
        a connector makes private account requests.
        """

        base_symbol = symbol.split(":")[0] if ":" in symbol else symbol
        return base_symbol.replace("/", "")

    # ---- instrument constraints -----------------------------------------

    @abstractmethod
    def get_min_order_quantity(self, symbol: str) -> float | None:
        """Smallest quantity the venue will accept, or ``None`` if unknown."""

    @abstractmethod
    def get_min_notional_value(self, symbol: str) -> float | None:
        """Smallest order value the venue will accept, or ``None`` if unknown."""

    @abstractmethod
    def get_price_precision(self, symbol: str) -> int | None:
        """Decimal places the venue's price tick allows, or ``None`` if unknown."""

    def round_price(self, symbol: str, price: float) -> str:
        """Quantize a price to the venue's tick, as the string to send."""

        return str(price)

    def round_amount(self, symbol: str, amount: float) -> str:
        """Quantize a quantity to the venue's step, as the string to send."""

        return str(amount)

    def round_amount_down(self, symbol: str, amount: float) -> str:
        """Return a venue-valid quantity no greater than the supplied allocation.

        Connectors that round to nearest must override this with their lot step.
        Existing exact/downward implementations can use the conservative default.
        """

        rounded = self.round_amount(symbol, amount)
        if not float(rounded) <= amount:
            raise UnsupportedOperation("venue does not provide downward quantity normalization")
        return rounded

    # ---- account ---------------------------------------------------------

    @abstractmethod
    async def set_leverage(self, symbol: str, leverage: int) -> None:
        """Set a symbol's leverage. Already being at it is not an error."""

    async def set_leverage_strict(self, symbol: str, leverage: int) -> None:
        """Confirm a symbol binding or raise; legacy setters may tolerate refusals."""

        raise UnsupportedOperation("venue does not confirm strict leverage changes")

    @abstractmethod
    async def set_margin_mode(self, symbol: str, margin_mode: MarginMode) -> None:
        """Set a symbol's margin mode. Already being in it is not an error."""

    async def ensure_margin_mode(self, symbols: Sequence[str], margin_mode: MarginMode) -> None:
        """Assure the desired mode for a binding batch before leverage or orders.

        Scope belongs to the connector. The default sets each instrument's
        mode; account-scoped venues override this with a fresh account read
        and refuse a mismatch. This operation never authorizes account-wide
        margin changes. Failure must propagate to the caller.
        """

        for symbol in symbols:
            await self.set_margin_mode(symbol, margin_mode)

    async def get_max_leverage(self, symbol: str) -> int | None:
        """The venue's maximum leverage for a symbol, or ``None`` if unknown.

        ``None`` means unknown rather than zero, and a caller guarding order
        entry must let an unknown through: refusing on ``None`` would block
        every pair on every venue that does not publish brackets.
        """

        return None

    @abstractmethod
    async def get_balance(self, *, retry_rate_limit: bool = True) -> dict[str, AccountBalance]:
        """Every balance the venue reports, keyed by currency.

        ``retry_rate_limit`` means what it means on :meth:`get_positions`. The
        account's worth is read on the same loop a tick runs on, so a caller
        there asks for a refusal rather than a wait.
        """

    @abstractmethod
    async def get_positions(self, *, retry_rate_limit: bool = True) -> list[ExchangePosition]:
        """Every open position on the account.

        ``retry_rate_limit=False`` is how a caller on a clock asks for a
        refusal instead of a wait. A connector that answers a "you asked too
        often" refusal by sleeping and asking again is holding whatever called
        it, and the caller holding the trading loop cannot afford that: a tick
        that waits out a busy minute has missed the candle it was awake for.
        Such a caller catches :class:`~ohlryn.live.errors.ExchangeRateLimited`
        and goes without the reading rather than without the tick.
        """

    @abstractmethod
    async def get_position(self, symbol: str) -> ExchangePosition | None:
        """One symbol's open position, or ``None`` when flat."""

    # ---- market ----------------------------------------------------------

    @abstractmethod
    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        limit: int = 1000,
        since: datetime | None = None,
        *,
        adjusted: bool = True,
    ) -> pd.DataFrame:
        """Recent candles as ``date, open, high, low, close, volume``.

        Historical acquisition belongs to :mod:`ohlryn.acquisition`, which owns
        the canonical candle contract and each venue's quirks. This is the
        live read a running connector makes against the session it already has.
        When ``since`` is stated, the result is the earliest page at or after
        that cursor rather than the latest page before now, so a live loader
        can advance through a bounded history window without venue-specific
        pagination logic.

        ``adjusted`` is for a venue whose prices move at a corporate action:
        ``True`` asks for bars adjusted as of today, ``False`` for the prices
        that traded. A caller that adjusts the bars itself -- a live series
        whose store holds the factors -- asks for the traded ones, or every
        bar the venue already adjusted would be adjusted twice. A venue with
        no corporate actions answers both the same.
        """

    @abstractmethod
    async def get_current_price(self, symbol: str) -> float:
        """Last traded price."""

    def get_all_futures_pairs(self) -> list[str]:
        """Every tradable perpetual in Ohlryn pair spelling.

        Empty means "this connector does not enumerate pairs", not "this venue
        lists none"; a caller treating empty as an answer would silently trade
        nothing.
        """

        return []

    def get_instrument_catalog(self) -> InstrumentCatalogSnapshot:
        """The catalog loaded by :meth:`initialize`, or a loud refusal."""

        raise UnsupportedOperation(f"{self.name} does not publish an instrument catalog")

    def supported_time_in_force(self, order_type: OrderType) -> frozenset[TimeInForce]:
        """Declarative TIF values this connector can encode for an order type."""

        return frozenset()

    # ---- orders ----------------------------------------------------------

    @abstractmethod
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
        """Place an order and report it as the venue accepted it."""

    @abstractmethod
    async def cancel_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        """Cancel one order, identified either way."""

    async def cancel_algo_order(self, symbol: str, algo_id: str) -> dict[str, Any]:
        """Cancel a conditional order that does not live with the ordinary ones.

        Some venues keep stops and take profits on their own endpoint, with
        their own identifiers, and cancelling one through the ordinary path
        finds nothing. A venue whose conditional orders are ordinary orders
        does not implement this, and the caller falls back.
        """

        raise UnsupportedOperation(f"{self.name} keeps no separate conditional order book")

    def market_stream(self, symbols: Sequence[str]) -> MarketStreamBinding:
        """The public feed this venue publishes these instruments' prices on.

        The same bargain as :meth:`order_stream`, for the other half of what a
        tick costs: a strategy asks what an instrument is worth several times a
        tick, and every one of those is a request against a budget the venue
        counts. A pushed price answers them all for free, and a stale one is
        fetched rather than used.

        Takes the instruments because a public stream is per-instrument and the
        venue is the only thing that knows how it spells one.
        """

        raise UnsupportedOperation(f"{self.name} publishes no price stream")

    def order_stream(self) -> OrderStreamBinding:
        """The push feed this venue delivers its own order updates on.

        An accelerator, never a source of truth. What a fill *is* stays what
        the coordinator polled and reconciled; a stream only makes one visible
        in the second it happened rather than on the next poll. That is why a
        venue without one costs nothing but latency, and why nothing downstream
        may stop polling because a socket is open.

        A venue that pushes nothing does not implement this, and the caller
        falls back to polling alone.
        """

        raise UnsupportedOperation(f"{self.name} publishes no order stream")

    @abstractmethod
    async def cancel_all_open_orders(self, symbol: str) -> dict[str, Any]:
        """Cancel every open order on a symbol."""

    @abstractmethod
    async def get_open_orders(
        self, symbol: str | None = None, *, retry_rate_limit: bool = True
    ) -> list[ExchangeOrder]:
        """Open orders, for one symbol or the whole account.

        ``retry_rate_limit`` means what it means on :meth:`get_positions`, and
        for the same caller: these two reads are what a tick asks the venue
        about the account, so they are the two a tick has to be able to ask
        without being put to sleep.
        """

    async def get_open_orders_strict(self, symbol: str | None = None) -> list[ExchangeOrder]:
        """Return complete regular and conditional open orders, or raise."""

        raise UnsupportedOperation("venue does not confirm complete open-order observations")

    @abstractmethod
    async def get_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> ExchangeOrder | None:
        """One order, or ``None`` if the venue has no record of it."""

    @abstractmethod
    async def get_orders(
        self,
        symbol: str,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        limit: int = 500,
    ) -> list[ExchangeOrder]:
        """Historical orders for a symbol over a window."""

    # ---- fills and ledger ------------------------------------------------

    async def get_account_order_history(
        self, symbol: str, start_date: datetime, end_date: datetime
    ) -> Any:
        """Order lifecycle and per-fill evidence for external Manual tracking."""
        raise UnsupportedOperation(f"{self.name} does not support account order tracking")

    @abstractmethod
    async def get_executions(self, symbol: str, order_id: str) -> list[ExchangeExecution]:
        """Every fill against one order, which is where its fees are."""

    async def get_executions_window(
        self,
        symbol: str,
        start_date: datetime,
        end_date: datetime,
    ) -> list[ExchangeExecution]:
        """Every fill on a symbol over a window.

        Window collection exists because asking once per order does not scale
        to thousands of historical orders. Callers keep the window inside the
        venue's limit, which is typically seven days.
        """

        raise UnsupportedOperation(f"{self.name} does not support windowed execution collection")

    async def get_funding_fee_events(
        self,
        symbol: str,
        start_date: datetime,
        end_date: datetime,
    ) -> list[ObservedCostEvent]:
        """One symbol's funding ledger, signed as costs."""

        raise UnsupportedOperation(f"{self.name} does not support funding fee ledger collection")

    async def get_account_funding_fee_events(
        self,
        start_date: datetime,
        end_date: datetime,
    ) -> list[ObservedCostEvent]:
        """The whole account's funding ledger, signed as costs.

        One high-weight account-wide call instead of one call per symbol.
        Rows carry their own symbol, so a caller distributes them itself.
        """

        raise UnsupportedOperation(
            f"{self.name} does not support account-wide funding fee ledger collection"
        )

    async def get_funding_rates(
        self,
        symbol: str,
        start_date: datetime,
        end_date: datetime,
    ) -> list[FundingRate]:
        """The funding rates the venue settled for a symbol over a window.

        Public market data rather than an account's ledger, oldest first. What
        a paper book charges a position it simulates, because it has no
        account ledger at the venue to read instead.
        """

        raise UnsupportedOperation(f"{self.name} does not publish settled funding rates")

    async def get_account_cash_flows(
        self,
        start_date: datetime,
        end_date: datetime,
    ) -> list[AccountCashFlow]:
        """Deposits and withdrawals visible to this trading-account connector."""

        raise UnsupportedOperation(
            f"{self.name} does not support account cash-flow ledger collection"
        )


__all__ = ["IExchange", "UnsupportedOperation"]
