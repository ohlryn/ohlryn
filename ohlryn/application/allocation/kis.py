"""A KIS account, read into the shape the allocation kernel plans against.

The kernel is pure: `ohlryn.allocation` takes an `AccountSnapshot` and answers
integer order intents, and its own documentation says that KIS transport,
credentials and account reads are outside it. This is the outside — the one
place that turns three venue reads into that snapshot.

Read-only is enforced twice here, on purpose, because the two catch different
mistakes:

- `KisAccountReadClient` declares three methods and no more, so a process
  holding one **cannot name** a write. That is a type error at the call site,
  before anything runs.
- The kernel it feeds cannot submit either, and a fake client in the tests
  fails on any write it is asked for.

Neither is redundant. One is about what code can be written; the other is about
what a run actually did.
"""

from __future__ import annotations

import asyncio
import hmac
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Protocol

import pandas as pd

from ohlryn.allocation.models import (
    AccountSnapshot,
    HoldingSnapshot,
    OpenOrderSnapshot,
    PlannedOrderSide,
)
from ohlryn.live.models import AccountBalance, ExchangeOrder, ExchangePosition, OrderSide


class KisAccountReadClient(Protocol):
    """The venue methods a dry-run process is permitted to name.

    Deliberately narrower than `IExchange`. A connector satisfies it, but a
    caller that holds only this cannot reach `create_order` — not because it
    refuses at runtime, but because the name is not there to write.
    """

    async def get_balance(self, *, retry_rate_limit: bool = True) -> dict[str, AccountBalance]: ...

    async def get_positions(self, *, retry_rate_limit: bool = True) -> list[ExchangePosition]: ...

    async def get_open_orders(
        self, symbol: str | None = None, *, retry_rate_limit: bool = True
    ) -> list[ExchangeOrder]: ...


class KisAllocationClient(KisAccountReadClient, Protocol):
    """Everything a dry-run is permitted to name on the venue, and nothing else.

    Wider than `KisAccountReadClient` because planning needs candles, a current
    price and a connection lifecycle as well as the three account reads. Still
    a closed list, and that is the point: the run holds this type rather than
    the concrete connector, so `create_order` is not a name in scope at the one
    place where ordering code would be added.

    This replaces a claim with a check. "The connector refuses every write" was
    true only because `KisUsStockClient.create_order` currently raises
    `UnsupportedOperation` — a refusal that wiring order submission is meant to
    remove, at which point the sentence would quietly become false and nothing
    would fail. A name absent from a Protocol cannot come back that way.
    """

    @property
    def account_fingerprint(self) -> str: ...

    @property
    def masked_account(self) -> str: ...

    async def initialize(self) -> None: ...

    async def close(self) -> None: ...

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        limit: int = 1000,
        since: datetime | None = None,
    ) -> pd.DataFrame: ...

    async def get_current_price(self, symbol: str) -> float: ...


class KisAllocationTrader(KisAllocationClient, Protocol):
    """A client that may also place an order, for the one run that does.

    Separate from `KisAllocationClient` so that widening is something a caller
    asks for by name. A dry-run holds the narrower type and cannot write
    `create_order` at all; only the submission path names this one, and that
    difference is visible in its signature rather than in a comment.

    Still closed. Cancellation is not here: the run that submits does not take
    anything back, and an operator undoing a rebalance does it deliberately
    rather than through a path that was open by default.
    """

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
    ) -> ExchangeOrder: ...


def require_expected_account(actual: str, expected: str) -> None:
    """Refuse an account this run was not pointed at, in constant time.

    Shared by the reader and by the run that builds it, because the two refuse
    at different moments and both matter: the reader defends itself whatever
    the caller does, and the run refuses before it has spent anything on the
    wrong account.

    A dry-run that planned against the wrong account would produce a plan that
    looks entirely reasonable — right shapes, plausible numbers — for an
    account nobody meant to touch.
    """

    if not hmac.compare_digest(actual, expected):
        raise ValueError(
            "kis allocation account fingerprint does not match the one this run expects"
        )


def _integer_quantity(value: float, *, label: str) -> int:
    """A share count as an integer, refusing anything that is not one.

    The kernel plans in whole shares. A fractional quantity here is not
    something to round — it means the account holds something this planner
    cannot reason about, and rounding it would plan against a position that
    does not exist.
    """

    quantity = Decimal(str(value))
    integral = quantity.to_integral_value()
    if quantity != integral or integral < 0:
        raise ValueError(f"kis allocation {label} must be a whole, non-negative number of shares")
    return int(integral)


@dataclass(frozen=True, slots=True)
class KisAllocationReader:
    """Reads one account into an `AccountSnapshot`, and nothing else."""

    client: KisAccountReadClient
    account_fingerprint: str = field(repr=False)
    expected_account_fingerprint: str = field(repr=False)

    async def read_snapshot(self) -> AccountSnapshot:
        """Cash, holdings and resting orders, after confirming the account.

        The fingerprint is compared first and in constant time, whatever the
        caller already checked.
        """

        require_expected_account(self.account_fingerprint, self.expected_account_fingerprint)

        balances, positions, open_orders = await asyncio.gather(
            self.client.get_balance(),
            self.client.get_positions(),
            self.client.get_open_orders(),
        )
        usd = balances.get("USD")
        if usd is None:
            raise ValueError("kis allocation account reports no USD balance")

        holdings = tuple(
            sorted(
                (
                    HoldingSnapshot(
                        symbol=position.symbol,
                        quantity=_integer_quantity(
                            position.position_amount, label=f"holding {position.symbol}"
                        ),
                        mark_price=Decimal(str(position.mark_price)),
                    )
                    for position in positions
                    if position.position_amount > 0
                ),
                key=lambda holding: holding.symbol,
            )
        )

        resting: list[OpenOrderSnapshot] = []
        for order in open_orders:
            remaining = _integer_quantity(
                order.orig_qty - order.exec_qty, label=f"open order {order.order_id}"
            )
            if remaining == 0:
                continue
            resting.append(
                OpenOrderSnapshot(
                    symbol=order.symbol,
                    side=(
                        PlannedOrderSide.BUY
                        if order.side is OrderSide.BUY
                        else PlannedOrderSide.SELL
                    ),
                    quantity=remaining,
                )
            )

        return AccountSnapshot(
            account_fingerprint=self.account_fingerprint,
            # The venue's own answer to "what may I open with", which is what
            # the planner sizes against.
            cash_usd=Decimal(str(usd.free)),
            holdings=holdings,
            open_orders=tuple(sorted(resting, key=lambda order: (order.symbol, order.side.value))),
        )


__all__ = [
    "KisAccountReadClient",
    "KisAllocationClient",
    "KisAllocationReader",
    "KisAllocationTrader",
    "require_expected_account",
]
