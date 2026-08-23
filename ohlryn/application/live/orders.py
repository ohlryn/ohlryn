"""Whether this process can write an order at all, decided once at startup.

The default is not a flag the run consults before each order. It is the *type*
of the object the run holds: without authorization the venue capability handed
downstream is a :class:`ReadOnlyExchange`, which has no order-writing method
that can succeed, and whose delegate is reachable only by spelling out a
name-mangled attribute. Turning writes on is therefore not editing a boolean --
it is being given a different object, and only :func:`build_venue` can produce
one.

Three independent things have to agree before that happens:

* the config states ``orders.mode: "enabled"`` -- the standing declaration;
* the command states ``--enable-orders`` -- this invocation's own decision;
* a ``release.lock`` is accepted -- see below for exactly what that proves.

Each is authored by a different act, so no single edit, no single flag and no
single file opens the write path.

What the third gate is *not*: the lock is held to its published shape, its
``verified`` verdict and the engine about to run, and nothing more. No field in
it names an account, a config or a strategy, so it cannot bind the release to
*this* run -- doing that needs the resolved-bundle preflight in
``spec/shared-backtest-live-config.md``, which has no runtime yet. Treat this
gate as "a verified release of this engine exists and was deliberately pointed
at", not as "this exact run was verified". ``live doctor`` prints the same
distinction rather than leaving a reader to assume the stronger one.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

import pandas as pd

from ohlryn.application.live.errors import LiveConfigError, OrdersNotEnabledError
from ohlryn.live import (
    AccountBalance,
    ExchangeExecution,
    ExchangeOrder,
    ExchangePosition,
    IExchange,
    MarginMode,
    ObservedCostEvent,
    Secret,
)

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
    release_semantic_fingerprint: str
    grant: object = None

    def __post_init__(self) -> None:
        if self.grant is not _GRANT:
            raise TypeError("an order authorization is granted by decide_order_gate only")


@dataclass(frozen=True, slots=True)
class OrderGateDecision:
    """What the gate decided, and -- when it stayed closed -- why."""

    authorization: OrderAuthorization | None
    reasons: tuple[str, ...]

    @property
    def orders_enabled(self) -> bool:
        return self.authorization is not None

    @property
    def summary(self) -> str:
        return "enabled" if self.orders_enabled else "disabled"


def decide_order_gate(
    *,
    account_id: str,
    config_requested: bool,
    command_requested: bool,
    release_semantic_fingerprint: str | None,
) -> OrderGateDecision:
    """Open order writes only when every gate agrees, and say what closed it.

    A command that asks for orders against a config that forbids them is a
    disagreement rather than a safe default: the two say different things about
    the same run, so it is refused rather than quietly downgraded. The reverse
    -- a config that allows orders started without the flag -- is the intended
    everyday shape, and runs read-only with the reason reported.
    """

    if command_requested and not config_requested:
        raise LiveConfigError(
            "--enable-orders was given but the config states orders.mode 'disabled'; "
            "change the config or drop the flag rather than running something neither states"
        )

    reasons: list[str] = []
    if not config_requested:
        reasons.append("config states orders.mode 'disabled'")
    if not command_requested:
        reasons.append("the command was run without --enable-orders")
    if release_semantic_fingerprint is None:
        # Returned here rather than after the others so the absent lock is the
        # one thing that both closes the gate and makes an authorization
        # unconstructible: there is no branch below that could still open it.
        reasons.append("no verified release lock was accepted")
        return OrderGateDecision(authorization=None, reasons=tuple(reasons))
    if reasons:
        return OrderGateDecision(authorization=None, reasons=tuple(reasons))
    return OrderGateDecision(
        authorization=OrderAuthorization(
            account_id=account_id,
            release_semantic_fingerprint=release_semantic_fingerprint,
            grant=_GRANT,
        ),
        reasons=(),
    )


def missing_credentials(venue: IExchange, credentials: Mapping[str, Secret]) -> tuple[str, ...]:
    """Credential keywords the venue declares and the profile did not supply.

    Asked before a run rather than at the first authenticated call, which is
    what makes it answerable without a network.
    """

    return tuple(sorted(name for name in venue.REQUIRED_CREDENTIALS if name not in credentials))


class ReadOnlyExchange(IExchange):
    """A venue capability whose order-writing half does not exist.

    Reads delegate. Writes raise, and no method or property hands the delegate
    back, so holding one of these is not "a connector with a flag set" -- it is
    a capability that was never granted. Nothing in Python hides an attribute
    from code that means to find it; what the mangling buys is that no ordinary
    edit, refactor or duck-typed caller reaches the writing half by accident.
    """

    def __init__(self, delegate: IExchange) -> None:
        if not isinstance(delegate, IExchange):
            raise TypeError("a read-only venue wraps an IExchange")
        # Name-mangled: reachable from this class's own methods and from
        # nothing that merely holds the object.
        self.__delegate = delegate
        self.name = delegate.name
        self.balance_currency = delegate.balance_currency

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

    def round_price(self, symbol: str, price: float) -> str:
        return self.__delegate.round_price(symbol, price)

    def round_amount(self, symbol: str, amount: float) -> str:
        return self.__delegate.round_amount(symbol, amount)

    # ---- account ---------------------------------------------------------

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        raise OrdersNotEnabledError(_refusal("set the leverage of"))

    async def set_margin_mode(self, symbol: str, margin_mode: MarginMode) -> None:
        raise OrdersNotEnabledError(_refusal("set the margin mode of"))

    async def get_max_leverage(self, symbol: str) -> int | None:
        return await self.__delegate.get_max_leverage(symbol)

    async def get_balance(self) -> dict[str, AccountBalance]:
        return await self.__delegate.get_balance()

    async def get_positions(self) -> list[ExchangePosition]:
        return await self.__delegate.get_positions()

    async def get_position(self, symbol: str) -> ExchangePosition | None:
        return await self.__delegate.get_position(symbol)

    # ---- market ----------------------------------------------------------

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        limit: int = 1000,
        since: datetime | None = None,
    ) -> pd.DataFrame:
        return await self.__delegate.fetch_ohlcv(symbol, timeframe, limit=limit, since=since)

    async def get_current_price(self, symbol: str) -> float:
        return await self.__delegate.get_current_price(symbol)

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

    async def cancel_all_open_orders(self, symbol: str) -> dict[str, Any]:
        raise OrdersNotEnabledError(_refusal("cancel orders on"))

    async def get_open_orders(self, symbol: str | None = None) -> list[ExchangeOrder]:
        return await self.__delegate.get_open_orders(symbol)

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


def build_venue(delegate: IExchange, authorization: OrderAuthorization | None) -> IExchange:
    """The only way a write-capable venue reaches a live run.

    Without an authorization the delegate is wrapped and never handed on, so
    there is no path from a default ``ohlryn live run`` to an order write.
    """

    if not isinstance(delegate, IExchange):
        raise TypeError("a live venue must implement IExchange")
    if authorization is None:
        return ReadOnlyExchange(delegate)
    if not isinstance(authorization, OrderAuthorization):
        raise TypeError("order authorization must be an OrderAuthorization")
    return delegate


def _refusal(action: str) -> str:
    return (
        f"this run cannot {action} a venue: it holds a read-only venue capability. "
        "Orders open only with orders.mode 'enabled' in the config, --enable-orders "
        "on the command, and an accepted release lock."
    )


__all__ = [
    "OrderAuthorization",
    "OrderGateDecision",
    "ReadOnlyExchange",
    "build_venue",
    "decide_order_gate",
    "missing_credentials",
]
