"""An offline venue, so the live guide can be followed without an account.

This is a teaching fixture, not a paper-trading venue. It answers from a fixed
price and fills whatever it is given, it has no market, no latency and no
rejections, and nothing here reaches a network. Do not point it at anything you
care about, and do not read a run against it as evidence about a real one.

A real deployment names ``binance`` or ``bybit`` as its account profile's
exchange and needs no ``connector`` line at all; this file exists to show what
the plugin seam is for.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd

from ohlryn.live import (
    ExchangeOrder,
    ExchangePositionSide,
    IExchange,
    MarginMode,
    OrderSide,
    OrderStatus,
    Secret,
    TimeInForce,
)
from ohlryn.models.trade import OrderType

PRICE = 100.0

#: What this fixture's price gains per candle. A bar's price is a function of
#: the bar, never of how many bars were asked for: a venue that answered the
#: same candle differently in a short request than in a long one would let a
#: refresh rewrite the history it is there to extend, and this fixture used to.
#: Small enough that a full page of history stays well above zero.
_DRIFT = 0.05

#: The timeframes this fixture answers about. A real connector spells a venue's
#: own vocabulary; this one only has to serve the example.
_STEP = {"1h": timedelta(hours=1), "1d": timedelta(days=1), "1m": timedelta(minutes=1)}


class DemoVenue(IExchange):
    """A venue that lives entirely in this process."""

    name = "demo"
    REQUIRED_CREDENTIALS = ("api_key", "secret_key")

    def __init__(self, api_key: Secret | None = None, secret_key: Secret | None = None) -> None:
        # Taken as values and never revealed: this fixture has nothing to sign.
        # A paper run builds it with neither, as it builds every connector.
        self._credentials = (api_key, secret_key)
        self._orders: dict[str, ExchangeOrder] = {}
        self.opened = False

    # ---- lifecycle -------------------------------------------------------

    async def initialize(self) -> None:
        self.opened = True

    async def close(self) -> None:
        self.opened = False

    # ---- instrument constraints -----------------------------------------

    def get_min_order_quantity(self, symbol: str) -> float | None:
        return 0.001

    def get_min_notional_value(self, symbol: str) -> float | None:
        return 5.0

    def get_price_precision(self, symbol: str) -> int | None:
        return 2

    # ---- account ---------------------------------------------------------

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        return None

    async def set_margin_mode(self, symbol: str, margin_mode: MarginMode) -> None:
        return None

    async def get_balance(self, *, retry_rate_limit: bool = True) -> dict[str, Any]:
        return {}

    async def get_positions(self, *, retry_rate_limit: bool = True) -> list[Any]:
        return []

    async def get_position(self, symbol: str) -> None:
        return None

    # ---- market ----------------------------------------------------------

    async def fetch_ohlcv(
        self, symbol: str, timeframe: str, limit: int = 1000, since: datetime | None = None
    ) -> pd.DataFrame:
        """A deterministic series ending at the candle now in progress.

        Anchored to the clock rather than to a fixed date so the candles a
        reader gets are always ones a live run can have closed. The prices are
        a formula, not a market: they rise toward ``PRICE`` at the candle in
        progress, so the strategy this example ships always wants to be long
        and the chapter has an order to talk about.
        """

        step = _STEP[timeframe]
        opened = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)
        offsets = list(reversed(range(limit)))
        opens = [opened - step * offset for offset in offsets]
        closes = [PRICE - _DRIFT * offset for offset in offsets]
        return pd.DataFrame(
            {
                "date": pd.DatetimeIndex(opens),
                "open": [value - 0.5 for value in closes],
                "high": [value + 0.5 for value in closes],
                "low": [value - 1.0 for value in closes],
                "close": closes,
                "volume": [1_000.0] * limit,
            }
        )

    async def get_current_price(self, symbol: str) -> float:
        return PRICE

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
        fill_price = PRICE if price is None else price
        order = ExchangeOrder(
            order_id=f"demo-{len(self._orders) + 1}",
            client_order_id=client_order_id or "",
            symbol=symbol,
            status=OrderStatus.FILLED,
            type=OrderType(order_type),
            side=OrderSide(side),
            position_side=ExchangePositionSide.BOTH,
            price=0.0 if price is None else price,
            avg_price=fill_price,
            orig_qty=amount,
            exec_qty=amount,
            exec_quote=amount * fill_price,
            time_in_force=TimeInForce.GTC,
            updated_at=datetime.now(tz=UTC),
        )
        self._orders[order.order_id] = order
        return order

    async def cancel_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        return {"status": "canceled"}

    async def cancel_all_open_orders(self, symbol: str) -> dict[str, Any]:
        return {"status": "canceled"}

    async def get_open_orders(
        self, symbol: str | None = None, *, retry_rate_limit: bool = True
    ) -> list[ExchangeOrder]:
        return []

    async def get_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> ExchangeOrder | None:
        return self._orders.get(order_id or "")

    async def get_orders(
        self,
        symbol: str,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        limit: int = 500,
    ) -> list[ExchangeOrder]:
        return list(self._orders.values())

    # ---- fills and ledger ------------------------------------------------

    async def get_executions(self, symbol: str, order_id: str) -> list[Any]:
        return []


def make_connector(api_key: Secret | None = None, secret_key: Secret | None = None) -> DemoVenue:
    """What the live config's ``connector`` reference names.

    The keywords are the ones the account profile's credential fields resolve
    to, so a venue that needs a passphrase declares ``passphrase_env`` and
    receives ``passphrase`` here. A paper run passes none.
    """

    return DemoVenue(api_key=api_key, secret_key=secret_key)
