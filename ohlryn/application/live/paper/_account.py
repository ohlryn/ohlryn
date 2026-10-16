"""What an order does to a paper account, with no file, clock or market of its own.

Every rule the paper venue fills by lives here, as arithmetic on the state it
is handed: the wallet, the positions, the leverage set per instrument and the
orders resting. The venue reads prices and time, keeps the file and pushes the
stream; it asks this object what a price does and writes down the answer. So
a rule can be checked with a price and an order and nothing else.

**What is modelled, and how.**

- A market order fills at once at the price the run sees, moved against the
  order by ``slippage_bps``, and pays the taker fee. Both are the backtest's
  own arithmetic (``calculate_fill_cost``), so a paper fill and a backtest
  fill at the same price and costs are the same fill.
- A limit order that crosses the price fills at once as a taker, no worse than
  its limit. One that does not rests and fills at its own price, as a maker,
  once the price reaches it. A post-only order that would cross is expired;
  IOC and FOK orders that would rest are expired.
- A conditional order (``STOP_MARKET``, ``TAKE_PROFIT_MARKET``) rests until
  the price crosses its trigger, reports itself triggered, and fills as a
  market order. One that would trigger the moment it is placed is refused, as
  the venues refuse it.
- ``reduce_only`` is held to the position: an order that would not reduce is
  refused, and one larger than the position fills the position and expires the
  rest. An order that adds exposure the account cannot margin is refused.
- Margin is one pool across instruments: every position's unrealized result
  counts against new exposure, and a resting limit that adds exposure holds
  its margin back while it rests.
- A cash account (``cash=True``, a venue with no margin) has no pool: a buy
  is paid from cash -- the wallet less what the holdings cost and what resting
  buys hold back, never an unrealized gain -- at leverage one, and a sell
  takes off at most the shares held and not already offered by a resting
  sell, so nothing it does opens a short.

**What is not.** Order-book depth, queue position, partial fills,
liquidation and auto-deleveraging. A paper fill is a fill a real order could
have had, not the one it would have had.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from datetime import datetime
from decimal import Decimal
from types import MappingProxyType

from ohlryn.application.live.bot_config import PaperSettings
from ohlryn.application.live.paper._store import PaperOrder, PaperPosition
from ohlryn.backtest.accounting import calculate_fill_cost, calculate_funding_cost
from ohlryn.backtest.spec import CostComponentSpec, CostModelSpec, FundingCostSpec
from ohlryn.live import (
    AccountBalance,
    DefinitiveOrderRejection,
    ExchangePosition,
    ExchangePositionDirection,
    ExchangePositionSide,
    OrderSide,
    OrderStatus,
    TimeInForce,
)
from ohlryn.models.trade import OrderType, PositionEffect, PositionSide

logger = logging.getLogger("ohlryn.live")

#: The name a refusal from the paper book carries where a venue's would carry
#: the venue's, so an operator reading one knows no venue was asked.
BOOK = "paper"

CONDITIONAL = frozenset({OrderType.STOP_MARKET, OrderType.TAKE_PROFIT_MARKET})
SIMULATED = frozenset({OrderType.MARKET, OrderType.LIMIT, *CONDITIONAL})

#: How far a position that is flat within this is flat. Quantities are added
#: as the decimals they were written as, so this only absorbs a lot step that
#: was itself written with float residue.
_FLAT = Decimal("1e-12")

_NO_POSITION = PaperPosition(Decimal(0), Decimal(0))

_NONE = CostComponentSpec(False, "none", 0)


@dataclass(frozen=True, slots=True)
class PaperFill:
    """One fill the account made, for the venue to record."""

    order_id: str
    symbol: str
    side: OrderSide
    price: Decimal
    quantity: Decimal
    commission: Decimal
    #: What closing part of a position realized, before the commission.
    realized: Decimal
    maker: bool
    at: datetime


class PaperAccount:
    """The wallet, positions, leverage and resting orders of one paper book.

    ``marks`` wherever it is asked for is the price of each held instrument
    the caller knows to be current. An instrument missing from it is valued at
    its entry: a fill has no time to ask the market.
    """

    def __init__(
        self,
        settings: PaperSettings,
        *,
        wallet: Decimal,
        positions: Mapping[str, PaperPosition],
        leverage: Mapping[str, int],
        resting: Iterable[PaperOrder],
        cash: bool = False,
    ) -> None:
        self._settings = settings
        self._cash = cash
        # One component at a time: a taker's price moves by slippage before
        # its fee is known, and a limit that crossed is filled at no worse
        # than its limit, so the fee is charged on the price it filled at.
        self._slippage = _cost_model(slippage=settings.slippage_bps / 10_000)
        self._fee = {
            True: _cost_model(commission=settings.maker_fee),
            False: _cost_model(commission=settings.taker_fee),
        }
        self._wallet = wallet
        self._positions = dict(positions)
        self._leverage = dict(leverage)
        self._resting = {order.order_id: order for order in resting}

    # ---- state -------------------------------------------------------------

    @property
    def wallet(self) -> Decimal:
        return self._wallet

    @property
    def positions(self) -> Mapping[str, PaperPosition]:
        return MappingProxyType(self._positions)

    def position(self, symbol: str) -> PaperPosition:
        """The position on ``symbol``; flat where none is held."""

        return self._positions.get(symbol, _NO_POSITION)

    def resting(self, symbol: str | None = None) -> list[PaperOrder]:
        """Resting orders, in the order they were placed."""

        return [
            order for order in self._resting.values() if symbol is None or order.symbol == symbol
        ]

    def resting_symbols(self) -> set[str]:
        return {order.symbol for order in self._resting.values()}

    def find_resting(self, order_id: str | None, client_order_id: str | None) -> PaperOrder | None:
        for order in self._resting.values():
            if (order_id and order.order_id == order_id) or (
                client_order_id and order.client_order_id == client_order_id
            ):
                return order
        return None

    def rest(self, order: PaperOrder) -> None:
        """Keep an order that was accepted and did not end on arrival."""

        self._resting[order.order_id] = order

    def retire(self, order: PaperOrder) -> None:
        """Stop holding an order that has ended."""

        self._resting.pop(order.order_id, None)

    def set_leverage(self, symbol: str, leverage: int) -> None:
        self._leverage[symbol] = leverage

    @property
    def cash(self) -> bool:
        return self._cash

    def leverage_of(self, symbol: str) -> Decimal:
        return Decimal(1) if self._cash else Decimal(self._leverage.get(symbol, 1))

    @contextmanager
    def restored_on_failure(self, orders: Sequence[PaperOrder]) -> Iterator[None]:
        """Put the wallet, positions and ``orders`` back if the block raises.

        A fill moves the wallet and the position before the caller writes the
        rows that record it; a write that fails after that must not leave the
        account answering for a fill the file never kept.
        """

        wallet = self._wallet
        positions = dict(self._positions)
        before = [(order, replace(order)) for order in orders]
        try:
            yield
        except BaseException:
            self._wallet = wallet
            self._positions = positions
            for order, snapshot in before:
                for field in fields(PaperOrder):
                    setattr(order, field.name, getattr(snapshot, field.name))
            raise

    # ---- orders ------------------------------------------------------------

    def admit(
        self,
        order: PaperOrder,
        reference: float,
        marks: Mapping[str, float],
        *,
        in_session: bool = True,
    ) -> None:
        """Refuse what the venue would refuse before accepting an order.

        An order placed while the exchange is shut fills nothing on arrival,
        so it is held to what it can cost resting -- its limit -- rather than
        to the price it would cross now.
        """

        if order.type in CONDITIONAL and triggered(order, reference):
            raise DefinitiveOrderRejection(
                BOOK, "-2021", f"{order.type.value} at {order.price} would immediately trigger"
            )
        if order.reduce_only and self._reducible(order) <= 0:
            raise DefinitiveOrderRejection(
                BOOK, "-2022", "reduce-only order would not reduce the position"
            )
        if self._cash and order.side is OrderSide.SELL:
            free = self._reducible(order) - self._offered(order.symbol)
            if Decimal(str(order.orig_qty)) > free:
                raise DefinitiveOrderRejection(
                    BOOK,
                    "CASH",
                    f"a cash account sells only what it holds: {_plain(free)} of "
                    f"{order.symbol} is free to sell, not {_plain(Decimal(str(order.orig_qty)))}",
                )
        if order.type is OrderType.MARKET or (
            in_session and order.type is OrderType.LIMIT and _crosses(order, reference)
        ):
            if self._margin_short(order, reference, marks):
                raise DefinitiveOrderRejection(BOOK, "-2019", "margin is insufficient")
        elif order.type is OrderType.LIMIT and not order.reduce_only:
            increase = self._increase(order)
            if increase > 0:
                available = self._available({**marks, order.symbol: reference})
                needed = increase * Decimal(str(order.price)) / self.leverage_of(order.symbol)
                if self._cash:
                    needed += self._fee_reserve(increase, order.price)
                if needed > available:
                    raise DefinitiveOrderRejection(BOOK, "-2019", "margin is insufficient")

    def place(
        self, order: PaperOrder, reference: float, now: datetime, marks: Mapping[str, float]
    ) -> PaperFill | None:
        """What happens to an accepted order the moment it arrives."""

        if order.type is OrderType.MARKET:
            return self._fill(order, self._slipped(order.side, reference), maker=False, now=now)
        if order.type is OrderType.LIMIT and _crosses(order, reference):
            if order.time_in_force is TimeInForce.POST_ONLY:
                _expire(order, now)
                return None
            slipped = self._slipped(order.side, reference)
            fill = (
                min(slipped, order.price)
                if order.side is OrderSide.BUY
                else max(slipped, order.price)
            )
            return self._fill(order, fill, maker=False, now=now)
        if order.type is OrderType.LIMIT and order.time_in_force in {
            TimeInForce.IOC,
            TimeInForce.FOK,
        }:
            _expire(order, now)
        return None

    def react(
        self,
        order: PaperOrder,
        price: float,
        now: datetime,
        marks: Mapping[str, float],
        *,
        opened_through: bool = False,
    ) -> PaperFill | None:
        """What a resting order does at a price that :func:`reached` it.

        ``opened_through`` is a limit that was waiting for the exchange to
        open: the price it meets there is the first one it can trade at, so
        it fills as a taker at that price, no worse than its limit, as it
        would have had it arrived then.
        """

        if order.type is OrderType.LIMIT and opened_through:
            if order.time_in_force is TimeInForce.POST_ONLY:
                # It would take liquidity at the open, which it may not.
                _expire(order, now)
                return None
            slipped = self._slipped(order.side, price)
            fill = (
                min(slipped, order.price)
                if order.side is OrderSide.BUY
                else max(slipped, order.price)
            )
            return self._fill(order, fill, maker=False, now=now)
        if order.type is OrderType.LIMIT:
            return self._fill(order, order.price, maker=True, now=now)
        order.conditional_triggered = True
        if self._margin_short(order, price, marks):
            _expire(order, now)
            logger.warning(
                "paper %s %s on %s triggered without the margin to fill it; expired",
                order.type.value,
                order.order_id,
                order.symbol,
            )
            return None
        return self._fill(order, self._slipped(order.side, price), maker=False, now=now)

    def expire(self, order: PaperOrder, now: datetime) -> None:
        _expire(order, now)

    def cancel(self, order: PaperOrder, now: datetime) -> None:
        order.status = OrderStatus.CANCELED
        order.updated_at = now

    def charge(self, amount: Decimal) -> None:
        """Take a funding payment from the wallet; a negative one is received."""

        self._wallet -= amount

    # ---- reports -----------------------------------------------------------

    def balance(self, prices: Mapping[str, float]) -> AccountBalance:
        """The account at ``prices``; a position with no price counts no result."""

        unrealized = sum(
            (
                position.amount * (Decimal(str(prices[symbol])) - position.avg_price)
                for symbol, position in self._positions.items()
                if symbol in prices
            ),
            Decimal(0),
        )
        used = self._position_margin() + self._resting_margin()
        equity = self._wallet + unrealized
        # What a cash account can spend is its cash; a gain on paper is not.
        spendable = self._wallet if self._cash else equity
        return AccountBalance(
            total_equity=float(equity),
            total=float(self._wallet),
            free=float(max(spendable - used, Decimal(0))),
            used=float(used),
            unrealized_pnl=float(unrealized),
        )

    def position_report(self, symbol: str, price: float | None) -> ExchangePosition:
        """The position on ``symbol`` as a venue reports one, marked at ``price``."""

        position = self.position(symbol)
        mark = position.avg_price if price is None else Decimal(str(price))
        leverage = self.leverage_of(symbol)
        margin = abs(position.amount) * position.avg_price / leverage
        return ExchangePosition(
            symbol=symbol,
            leverage=float(leverage),
            mark_price=float(mark),
            avg_price=float(position.avg_price),
            position_side=ExchangePositionSide.BOTH,
            direction=(
                ExchangePositionDirection.LONG
                if position.amount > 0
                else ExchangePositionDirection.SHORT
            ),
            position_amount=float(abs(position.amount)),
            initial_margin=float(margin),
            maintenance_margin=0.0,
            unrealized_pnl=float(position.amount * (mark - position.avg_price)),
            releasable_margin=float(margin),
        )

    # ---- rules -------------------------------------------------------------

    def _fill(
        self, order: PaperOrder, price: float, *, maker: bool, now: datetime
    ) -> PaperFill | None:
        """Fill ``order`` whole at ``price``, or as much of it as reduce-only allows."""

        quantity = Decimal(str(order.orig_qty))
        if order.reduce_only or (self._cash and order.side is OrderSide.SELL):
            # A cash account's sell is held to the shares as a reduce-only one
            # is: one that outlived the holding it was placed against fills
            # what is left of it, and never sells short.
            reducible = self._reducible(order)
            if reducible <= 0:
                _expire(order, now)
                return None
            quantity = min(quantity, reducible)
        fill_price = Decimal(str(price))
        commission = Decimal(
            str(
                calculate_fill_cost(
                    self._fee[maker],
                    reference_price=price,
                    quantity=float(quantity),
                    multiplier=1,
                    side=PositionSide.LONG,
                    effect=_buying(order.side),
                ).commission
            )
        )
        signed = quantity if order.side is OrderSide.BUY else -quantity
        position, realized = apply_fill(self.position(order.symbol), signed, fill_price)
        self._wallet += realized - commission
        self._positions[order.symbol] = position
        if position.amount == 0:
            self._positions.pop(order.symbol)
        order.exec_qty = float(quantity)
        order.exec_quote = float(quantity * fill_price)
        order.commission = float(commission)
        order.status = (
            OrderStatus.FILLED if quantity == Decimal(str(order.orig_qty)) else OrderStatus.EXPIRED
        )
        order.updated_at = now
        return PaperFill(
            order_id=order.order_id,
            symbol=order.symbol,
            side=order.side,
            price=fill_price,
            quantity=quantity,
            commission=commission,
            realized=realized,
            maker=maker,
            at=now,
        )

    def _slipped(self, side: OrderSide, price: float) -> float:
        """The price a taker pays: moved against it by the configured slippage."""

        return float(
            calculate_fill_cost(
                self._slippage,
                reference_price=price,
                quantity=1,
                multiplier=1,
                side=PositionSide.LONG,
                effect=_buying(side),
            ).execution_price
        )

    def _held(self, symbol: str) -> Decimal:
        return self.position(symbol).amount

    def _reducible(self, order: PaperOrder) -> Decimal:
        """How much of the position this order's side can take off."""

        held = self._held(order.symbol)
        if held == 0 or (held > 0) == (order.side is OrderSide.BUY):
            return Decimal(0)
        return abs(held)

    def _offered(self, symbol: str) -> Decimal:
        """Shares resting sells on ``symbol`` already stand to sell."""

        return sum(
            (
                Decimal(str(order.orig_qty))
                for order in self._resting.values()
                if order.symbol == symbol and order.side is OrderSide.SELL
            ),
            Decimal(0),
        )

    def _increase(self, order: PaperOrder) -> Decimal:
        """How much exposure filling this order adds."""

        held = self._held(order.symbol)
        amount = Decimal(str(order.orig_qty))
        after = held + (amount if order.side is OrderSide.BUY else -amount)
        return max(abs(after) - abs(held), Decimal(0))

    def _position_margin(self) -> Decimal:
        return sum(
            (
                abs(position.amount) * position.avg_price / self.leverage_of(symbol)
                for symbol, position in self._positions.items()
            ),
            Decimal(0),
        )

    def _resting_margin(self) -> Decimal:
        """What resting limit orders that add exposure hold back, as the venues hold it.

        A cash account holds back the fee too: a buy that fills is paid in
        full, and cash spent on its fee is cash another order cannot spend.
        """

        return sum(
            (
                self._increase(order) * Decimal(str(order.price)) / self.leverage_of(order.symbol)
                + (
                    self._fee_reserve(self._increase(order), order.price)
                    if self._cash
                    else Decimal(0)
                )
                for order in self._resting.values()
                if order.type is OrderType.LIMIT and not order.reduce_only
            ),
            Decimal(0),
        )

    def _fee_reserve(self, quantity: Decimal, price: float) -> Decimal:
        """The larger of the two fees on ``quantity`` at ``price``: whichever the fill pays."""

        rate = max(self._settings.maker_fee, self._settings.taker_fee)
        return quantity * Decimal(str(price)) * Decimal(str(rate))

    def _available(self, marks: Mapping[str, float]) -> Decimal:
        """Free margin, counting every marked position's unrealized result.

        A cash account counts none: what it has to spend is its cash.
        """

        if self._cash:
            return self._wallet - self._position_margin() - self._resting_margin()
        unrealized = sum(
            (
                position.amount * (Decimal(str(marks[symbol])) - position.avg_price)
                for symbol, position in self._positions.items()
                if symbol in marks
            ),
            Decimal(0),
        )
        return self._wallet + unrealized - self._position_margin() - self._resting_margin()

    def _margin_short(self, order: PaperOrder, price: float, marks: Mapping[str, float]) -> bool:
        """Whether filling ``order`` at ``price`` needs more margin than is free."""

        if order.reduce_only:
            return False
        increase = self._increase(order)
        if increase <= 0:
            return False
        fill = Decimal(str(price))
        if self._cash:
            # Paid at what it fills at, which slippage moves against it -- up
            # to its limit -- not at the price it was asked at: a cash account
            # has nothing to cover the difference with.
            slipped = self._slipped(order.side, price)
            if order.type is OrderType.LIMIT:
                slipped = (
                    min(slipped, order.price)
                    if order.side is OrderSide.BUY
                    else max(slipped, order.price)
                )
            fill = Decimal(str(slipped))
        needed = increase * fill / self.leverage_of(order.symbol) + (
            Decimal(str(order.orig_qty)) * fill * Decimal(str(self._settings.taker_fee))
        )
        return needed > self._available({**marks, order.symbol: price})


def _plain(quantity: Decimal) -> str:
    return format(quantity.normalize(), "f")


def reached(order: PaperOrder, price: float) -> bool:
    """Whether ``price`` reaches a resting order: its limit, or its trigger."""

    if order.type is OrderType.LIMIT:
        return price <= order.price if order.side is OrderSide.BUY else price >= order.price
    return triggered(order, price)


def triggered(order: PaperOrder, price: float) -> bool:
    """Whether ``price`` has crossed a conditional order's trigger.

    A stop is protection against the price moving through it: a sell stop
    fires at or below its trigger, a buy stop at or above. A take-profit is
    the opposite on each side.
    """

    buy = order.side is OrderSide.BUY
    if order.type is OrderType.STOP_MARKET:
        return price >= order.price if buy else price <= order.price
    if order.type is OrderType.TAKE_PROFIT_MARKET:
        return price <= order.price if buy else price >= order.price
    return False


def apply_fill(
    held: PaperPosition, signed: Decimal, price: Decimal
) -> tuple[PaperPosition, Decimal]:
    """The position after one fill, and the profit the fill realized."""

    amount = held.amount
    if amount == 0 or (amount > 0) == (signed > 0):
        total = amount + signed
        average = (abs(amount) * held.avg_price + abs(signed) * price) / abs(total)
        return PaperPosition(total, average), Decimal(0)
    closing = min(abs(signed), abs(amount))
    realized = closing * (price - held.avg_price) * (1 if amount > 0 else -1)
    total = amount + signed
    if abs(total) <= _FLAT:
        return PaperPosition(Decimal(0), Decimal(0)), realized
    if (total > 0) != (amount > 0):
        # Through flat and out the other side: what is left opened here.
        return PaperPosition(total, price), realized
    return PaperPosition(total, held.avg_price), realized


def funding_charge(held: Decimal, price: float, rate: float) -> Decimal | None:
    """What a settlement takes from the wallet: positive paid, negative received.

    ``None`` for a position flat at the settlement. The amount is the
    backtest's (``calculate_funding_cost``): longs pay a positive rate.
    """

    if abs(held) <= _FLAT:
        return None
    if not price > 0:
        # A settlement with no usable price charges nothing and is still
        # recorded, so the next one is looked for rather than this one forever.
        return Decimal(0)
    cost = calculate_funding_cost(
        rate,
        notional=float(abs(held)) * price,
        side=PositionSide.LONG if held > 0 else PositionSide.SHORT,
    )
    return Decimal(str(cost))


def _cost_model(*, commission: float = 0.0, slippage: float = 0.0) -> CostModelSpec:
    return CostModelSpec(
        commission=CostComponentSpec(True, "proportional", commission) if commission else _NONE,
        slippage=CostComponentSpec(True, "proportional", slippage) if slippage else _NONE,
        funding=FundingCostSpec(False),
    )


def _buying(side: OrderSide) -> PositionEffect:
    """A venue side as the backtest prices a long's fill: only buying decides the sign."""

    return PositionEffect.OPEN if side is OrderSide.BUY else PositionEffect.CLOSE


def _crosses(order: PaperOrder, reference: float) -> bool:
    return reference <= order.price if order.side is OrderSide.BUY else reference >= order.price


def _expire(order: PaperOrder, now: datetime) -> None:
    order.status = OrderStatus.EXPIRED
    order.updated_at = now


__all__ = [
    "BOOK",
    "CONDITIONAL",
    "SIMULATED",
    "PaperAccount",
    "PaperFill",
    "apply_fill",
    "funding_charge",
    "reached",
    "triggered",
]
