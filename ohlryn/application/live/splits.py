"""A held instrument restated across a split, in the units it trades in after it.

A split changes the number of shares and the price of each, not what was paid
or what was made: two shares at half the price are the holding one share was.
The account shows the new count the morning after, and the ledger -- which only
moves on fills, and a split is not one -- still shows the old one, so every
strategy holding it reads a disagreement it cannot explain and stops.

Restating is the operator's word, or -- for a bot whose one strategy owns the
account -- the run's own, to whatever the account holds
(:func:`account_restatement`). What is written here is the quantity times the ratio and
every price divided by it, the money left alone.
The fills a holding is made of are restated with it, because a holding's
quantity is checked against the sum of its fills and a history kept in the old
units would fail that check for every holding that was ever added to.
"""

from __future__ import annotations

import copy
import math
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
                    order_type=request.order_type,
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
    the checkpoint neither plans nor records a round of ``symbol``. Its target quantity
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
    slots = state.get("slots") or {}
    if symbol not in amounts and symbol not in dust and symbol not in slots and not unsent:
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
    slot = (restated.get("slots") or {}).get(symbol)
    if slot is not None:
        # The round's start in the new units. Its earlier orders stay in the
        # old ones, so their fills no longer add up to the holding.
        slot.update(
            held=scaled(slot["held"], ratio),
            sized=scaled(slot["sized"], ratio),
            price=scaled(slot["price"], 1 / ratio),
            restated=True,
        )
    for held in (restated.get("result_snapshot") or {}).get("held", ()):
        if held.get("symbol") == symbol:
            held["amount"] = scaled(held["amount"], ratio)
    return restated


#: The ratios a split is suggested from: n-for-1 and 1-for-n up to fifty, and
#: any of two small sides (3-for-2, 5-for-4). ``23-for-47`` is a count, not a split.
_SPLIT_RATIOS = sorted(
    {
        *(Fraction(n) for n in range(2, 51)),
        *(Fraction(1, n) for n in range(2, 51)),
        *(Fraction(p, q) for p in range(1, 11) for q in range(1, 11) if p != q),
    },
    key=lambda ratio: (ratio.numerator + ratio.denominator, ratio),
)


def describe_split(ratio: Fraction, fraction: float = 0.0) -> str:
    """A split as an operator names it: ``2-for-1 split``, ``1-for-2 reverse split``.

    ``fraction`` is the part of a share the holding came to and the account
    paid in cash instead.
    """

    kind = "reverse split" if ratio < 1 else "split"
    text = f"{ratio.numerator}-for-{ratio.denominator} {kind}"
    return text if fraction <= 0 else f"{text} with {fraction:g} share paid in cash"


def likely_split(held: float, account: float) -> tuple[Fraction, float] | None:
    """The simplest split that turns ``held`` shares into ``account``, and the cashed fraction.

    A suggestion only: the ratio of whole numbers that, applied to the holding,
    leaves the account's count once the fraction is paid in cash -- an exact
    one first. ``None`` when no small ratio does.
    """

    if held <= 0 or account <= 0 or held == account:
        return None
    shares = Fraction(str(held))
    whole = Fraction(str(account))
    for exact in (True, False):
        for ratio in _SPLIT_RATIOS:
            fraction = shares * ratio - whole
            if fraction == 0 if exact else 0 < fraction < 1:
                return ratio, float(fraction)
    return None


def account_restatement(
    *, strategies: int, holders: int, held: float, strategy_held: float, account: float
) -> Fraction | str:
    """The ratio a lone strategy's holding is restated by to what the account holds, or why not.

    A bot whose one strategy owns the whole account trades on the account: a
    split, a fraction paid in cash or a share sold by hand changes the count
    the ledger has to follow, and which of them it was does not change what
    the strategy holds now. Its holding is restated to the account's count,
    the money paid for it unchanged -- so the average price is what it cost
    per share now. ``strategies`` is how many the bot declares and
    ``holders`` how many hold the instrument in the ledger -- a strategy
    removed from the document still owns its holding. Where more than one
    could own the difference, it cannot be given to any one of them, and
    neither can a part the operator holds by hand: those stay a difference
    for a person. So does a holding that vanished or appeared, which no
    ratio restates.
    """

    if strategies != 1 or holders > 1:
        # A strategy no longer declared still owns what it held: two owners.
        return "account_shared_by_strategies"
    if not all(math.isfinite(value) for value in (held, strategy_held, account)):
        return "quantity_not_finite"
    if abs(held - strategy_held) > 1e-9:
        return "operator_holds_part"
    if held == 0 or account == 0 or (held > 0) != (account > 0):
        return "holding_appeared_or_vanished"
    return Fraction(str(account)) / Fraction(str(held))


__all__ = [
    "SplitPortfolio",
    "account_restatement",
    "describe_split",
    "likely_split",
    "parse_ratio",
    "ratio_text",
    "restated_portfolio_state",
    "restated_trade",
    "scaled",
]
