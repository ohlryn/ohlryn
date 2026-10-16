"""A held instrument restated across a split, in the units it trades in after it.

A split changes the number of shares and the price of each, not what was paid
or what was made: two shares at half the price are the holding one share was.
The account shows the new count the morning after, and the ledger -- which only
moves on fills, and a split is not one -- still shows the old one, so every
strategy holding it reads a disagreement it cannot explain and stops.

Restating is the operator's word, never inferred: what is written here is the
quantity times the ratio and every price divided by it, the money left alone.
The fills a holding is made of are restated with it, because a holding's
quantity is checked against the sum of its fills and a history kept in the old
units would fail that check for every holding that was ever added to.
"""

from __future__ import annotations

import copy
from fractions import Fraction
from typing import TYPE_CHECKING, Any, Protocol

from ohlryn.models.trade import TakeProfitRequest, Trade

if TYPE_CHECKING:
    from ohlryn.application.live.handler import LiveContext


class SplitPortfolio(Protocol):
    """What a strategy holding a portfolio target gives a split restatement."""

    def begin_portfolio_split(self, symbol: str) -> None: ...

    def end_portfolio_split(self, symbol: str) -> None: ...

    def portfolio_split_refusal(self, symbol: str) -> str | None: ...

    def portfolio_split_writes(self, symbol: str, ratio: Fraction) -> dict[str, Any] | None: ...

    def adopt_portfolio_split(self, symbol: str, ratio: Fraction) -> None: ...

    async def save_portfolio(self, context: LiveContext) -> None: ...


def parse_ratio(value: object) -> Fraction:
    """A split ratio: new shares per old share, as ``2``, ``0.1`` or ``"1/10"``.

    Read through its decimal spelling, so ``0.1`` is one tenth rather than the
    binary number nearest it.
    """

    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ValueError("ratio must be a number or a fraction such as '1/10'")
    try:
        ratio = Fraction(str(value).strip())
    except (ValueError, ZeroDivisionError):
        raise ValueError("ratio must be a number or a fraction such as '1/10'") from None
    if ratio <= 0 or ratio == 1:
        raise ValueError("ratio must be positive and not 1")
    return ratio


def ratio_text(ratio: Fraction) -> str:
    return str(ratio.numerator) if ratio.denominator == 1 else f"{ratio}"


def scaled(value: float, ratio: Fraction) -> float:
    """``value`` times ``ratio``, exact in decimal before it becomes a float again."""

    return float(Fraction(str(value)) * ratio)


def restated_trade(trade: Trade, ratio: Fraction) -> Trade:
    """``trade`` in post-split units: quantities times ``ratio``, prices divided by it.

    Stakes, profit, fees and dates are what happened and stay as they are.
    """

    restated = copy.deepcopy(trade)
    restated.amount = scaled(trade.amount, ratio)
    restated.current_amount = scaled(trade.current_amount, ratio)
    restated.entry_price = scaled(trade.entry_price, 1 / ratio)
    restated.current_average_price = scaled(trade.current_average_price, 1 / ratio)
    for name in ("stop_loss", "initial_stop_loss", "exit_price"):
        value = getattr(trade, name)
        if value is not None:
            setattr(restated, name, scaled(value, 1 / ratio))
    for name in ("take_profit_request", "initial_take_profit_request"):
        request: TakeProfitRequest | None = getattr(trade, name)
        if request is not None:
            setattr(
                restated,
                name,
                TakeProfitRequest(
                    price=scaled(request.price, 1 / ratio),
                    percent=request.percent,
                    amount=None if request.amount is None else scaled(request.amount, ratio),
                    tag=request.tag,
                ),
            )
    for order in restated.orders:
        order.amount = scaled(order.amount, ratio)
        order.price = scaled(order.price, 1 / ratio)
        order.avg_price = scaled(order.avg_price, 1 / ratio)
        if order.reference_price is not None:
            order.reference_price = scaled(order.reference_price, 1 / ratio)
    return restated


def restated_portfolio_state(
    state: dict[str, Any] | None, symbol: str, ratio: Fraction
) -> dict[str, Any] | None:
    """A portfolio checkpoint with ``symbol``'s target quantity in post-split units.

    Its orders of ``symbol`` that were never sent are released. ``None`` when
    the checkpoint plans nothing of ``symbol``. Its target quantity
    is what a finished rebalance is compared against: left in the old units, a
    holding restated to twice as many shares reads as a portfolio that changed
    behind the strategy's back, and the strategy halts.
    """

    if not state:
        return None
    amounts = state.get("amounts") or {}
    dust = state.get("dust") or {}
    unsent = [
        index
        for index, entry in enumerate(state.get("orders") or ())
        if entry.get("symbol") == symbol
        and not entry.get("retired")
        and entry.get("status") in ("planned", "blocked")
    ]
    if symbol not in amounts and symbol not in dust and not unsent:
        return None
    restated = copy.deepcopy(state)
    # An order that never left the run was sized in the old units. It is let
    # go, and the phase is planned again from the restated account -- what a
    # limit ladder does with an unsent order whose price went stale.
    for index in unsent:
        restated["orders"][index].update(retired=True, reserved_margin=0.0)
    if symbol in amounts:
        restated["amounts"][symbol] = scaled(amounts[symbol], ratio)
    if symbol in dust:
        # The same notional, in shares of the new size.
        restated["dust"][symbol]["quantity"] = scaled(dust[symbol]["quantity"], ratio)
    for held in (restated.get("result_snapshot") or {}).get("held", ()):
        if held.get("symbol") == symbol:
            held["amount"] = scaled(held["amount"], ratio)
    return restated


__all__ = [
    "SplitPortfolio",
    "parse_ratio",
    "ratio_text",
    "restated_portfolio_state",
    "restated_trade",
    "scaled",
]
