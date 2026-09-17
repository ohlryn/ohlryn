"""What a venue inherits when it does not implement something.

The interface makes promises about absence: that an unknown maximum leverage
is ``None`` and not zero, that an empty pair list means "this connector does
not enumerate" and not "this venue lists none", and that a capability the venue
lacks refuses instead of answering emptily. Those promises are what a caller
guarding real orders relies on, and until now they were argued in prose only —
a connector that returned ``[]`` from a ledger read would have passed.

So these exercise the defaults through a venue that implements nothing beyond
what it must.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pandas as pd
import pytest

from ohlryn.live import (
    AccountBalance,
    AccountCashFlow,
    AccountCashFlowKind,
    ExchangeExecution,
    ExchangeOrder,
    ExchangePosition,
    IExchange,
    MarginMode,
    UnsupportedOperation,
)

_WINDOW = (datetime(2025, 1, 1, tzinfo=UTC), datetime(2025, 1, 2, tzinfo=UTC))


class BareVenue(IExchange):
    """A connector that implements only what the interface requires."""

    async def initialize(self) -> None: ...

    async def close(self) -> None: ...

    def get_min_order_quantity(self, symbol: str) -> float | None:
        return None

    def get_min_notional_value(self, symbol: str) -> float | None:
        return None

    def get_price_precision(self, symbol: str) -> int | None:
        return None

    async def set_leverage(self, symbol: str, leverage: int) -> None: ...

    async def set_margin_mode(self, symbol: str, margin_mode: MarginMode) -> None: ...

    async def get_balance(self, *, retry_rate_limit: bool = True) -> dict[str, AccountBalance]:
        return {}

    async def get_positions(self, *, retry_rate_limit: bool = True) -> list[ExchangePosition]:
        return []

    async def get_position(self, symbol: str) -> ExchangePosition | None:
        return None

    async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None) -> pd.DataFrame:
        return pd.DataFrame()

    async def get_current_price(self, symbol: str) -> float:
        return 0.0

    async def create_order(self, *args: Any, **kwargs: Any) -> ExchangeOrder:
        raise NotImplementedError

    async def cancel_order(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}

    async def cancel_all_open_orders(self, symbol: str) -> dict[str, Any]:
        return {}

    async def get_open_orders(
        self, symbol: str | None = None, *, retry_rate_limit: bool = True
    ) -> list[ExchangeOrder]:
        return []

    async def get_order(self, *args: Any, **kwargs: Any) -> ExchangeOrder | None:
        return None

    async def get_orders(self, *args: Any, **kwargs: Any) -> list[ExchangeOrder]:
        return []

    async def get_executions(self, symbol: str, order_id: str) -> list[ExchangeExecution]:
        return []


async def test_an_unknown_maximum_leverage_is_none_rather_than_a_number() -> None:
    """Zero would block every pair; a large number would wave bad orders through."""

    assert await BareVenue().get_max_leverage("BTC/USDT:USDT") is None


def test_a_connector_that_does_not_enumerate_pairs_returns_nothing() -> None:
    """Empty here means "not answered", which is why it must not be trusted."""

    assert BareVenue().get_all_futures_pairs() == []


async def test_a_ledger_read_the_venue_lacks_refuses_rather_than_reporting_zero() -> None:
    """An empty ledger and an unasked one are the same value and different facts.

    Returning ``[]`` would report the account as having been charged nothing.
    """

    venue = BareVenue()
    with pytest.raises(UnsupportedOperation):
        await venue.get_funding_fee_events("BTC/USDT:USDT", *_WINDOW)
    with pytest.raises(UnsupportedOperation):
        await venue.get_account_funding_fee_events(*_WINDOW)
    with pytest.raises(UnsupportedOperation):
        await venue.get_account_cash_flows(*_WINDOW)
    with pytest.raises(UnsupportedOperation):
        await venue.get_executions_window("BTC/USDT:USDT", *_WINDOW)


async def test_the_read_only_strategy_view_preserves_account_cash_flow_reads() -> None:
    """Order refusal must not erase a connector's read-only account ledger."""

    from ohlryn.application.live.orders import ReadOnlyExchange

    class CashFlowVenue(BareVenue):
        async def get_account_cash_flows(
            self, start_date: datetime, end_date: datetime
        ) -> list[AccountCashFlow]:
            return [
                AccountCashFlow(
                    exchange="fixture",
                    event_id="transfer-1",
                    kind=AccountCashFlowKind.DEPOSIT,
                    amount=100,
                    asset="USDT",
                    event_time=end_date,
                )
            ]

    flows = await ReadOnlyExchange(CashFlowVenue()).get_account_cash_flows(*_WINDOW)

    assert [(flow.kind, flow.amount) for flow in flows] == [(AccountCashFlowKind.DEPOSIT, 100)]


async def test_the_read_only_strategy_view_forwards_the_fail_fast_account_reads() -> None:
    """A read-only run ticks through this view, so dropping the flag restores the sleep.

    The wrapper redeclares every method rather than forwarding by attribute,
    which is what keeps the writing half unreachable -- and also what makes a
    silently dropped keyword possible.
    """

    from ohlryn.application.live.orders import ReadOnlyExchange

    asked: list[bool] = []

    class AskingVenue(BareVenue):
        async def get_positions(self, *, retry_rate_limit: bool = True) -> list[ExchangePosition]:
            asked.append(retry_rate_limit)
            return []

        async def get_open_orders(
            self, symbol: str | None = None, *, retry_rate_limit: bool = True
        ) -> list[ExchangeOrder]:
            asked.append(retry_rate_limit)
            return []

    view = ReadOnlyExchange(AskingVenue())
    await view.get_positions(retry_rate_limit=False)
    await view.get_open_orders(retry_rate_limit=False)

    assert asked == [False, False]


async def test_the_refusal_names_the_venue_even_if_it_never_set_one() -> None:
    """The error path must not itself fail with AttributeError."""

    with pytest.raises(UnsupportedOperation, match="does not support"):
        await BareVenue().get_account_funding_fee_events(*_WINDOW)


@pytest.mark.parametrize(
    "given, expected",
    [
        ("BTC/USDT:USDT", "BTCUSDT"),
        ("BTC/USDT", "BTCUSDT"),
        ("BTCUSDT", "BTCUSDT"),
        ("eth/usdt:usdt", "ethusdt"),
    ],
)
def test_a_pair_is_accepted_in_the_spellings_ohlryn_and_venues_use(
    given: str, expected: str
) -> None:
    assert BareVenue().clean_symbol(given) == expected


def test_an_unknown_price_precision_is_none_rather_than_invented() -> None:
    assert BareVenue().get_price_precision("UNKNOWN") is None


def test_a_connector_names_the_balance_currency_consumers_usually_select() -> None:
    """Returning every balance does not hide the venue's settlement currency."""

    assert BareVenue().balance_currency == "USDT"


async def test_strict_leverage_is_not_assumed_for_custom_venues():
    with pytest.raises(UnsupportedOperation):
        await BareVenue().set_leverage_strict("BTC/USDT:USDT", 5)


async def test_strict_open_orders_is_not_assumed_for_custom_venues():
    with pytest.raises(UnsupportedOperation):
        await BareVenue().get_open_orders_strict("BTC/USDT:USDT")
