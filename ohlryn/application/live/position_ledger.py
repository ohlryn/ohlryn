"""What each strategy holds, on an account that reports one position per symbol.

A venue nets. It answers "this account is long 3 BTC" and will not say which
strategy asked for which part, because it was never told. A backtest has no
such problem -- ``EnsemblePositionManager`` keeps an independent position per
strategy on the same pair -- so an engine that runs an ensemble in research and
cannot live is an engine whose two modes disagree about what a position *is*.

This is the live half of that. Each strategy's position is a ``Trade`` keyed by
``(pair, strategy_id)``, built only from managed fills of the orders it asked
for. The venue remains authoritative for the account, while the attribution
ledger satisfies ``Q_exchange = ΣQ_strategy + Q_manual + Q_external``. The
external residual is advisory evidence: it is never adopted, flattened, or used
to stop the strategy loop.

``Q_manual`` is what the operator holds on the account as their own, kept under
the reserved ``MANUAL_OWNER`` beside the strategies and never as one of them. It
grows from orders placed in that owner's name and from a residual the operator
explicitly registers (``adopt``); nothing here moves quantity into it unasked,
and no strategy decision reads it.

Two things follow from keeping ``Trade`` rather than a lighter record:

- The strategy callbacks that take a position take a ``Trade``. A lighter
  representation would have to be converted at every callback, and the two
  shapes would drift.
- Scaling in and scaling out are already ``Trade.add_order``'s job, and it is
  the same code the backtest runs. A partial entry and a partial exit are
  therefore accounted for identically in both modes rather than twice.

A single fill never flips a virtual position's sign. A strategy reversing from
long to short is two decisions -- close to flat, then open -- and the driver
issues them as two orders on two candles. A fill larger than what the strategy
holds is reported rather than absorbed, because absorbing it would invent the
accounting for the excess.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Iterable, Mapping
from copy import deepcopy
from datetime import datetime, timedelta
from fractions import Fraction
from typing import Any

from ohlryn.application.live.config import MANUAL_OWNER, POSITION_DISAGREEMENT_MARK
from ohlryn.application.live.manual_attribution import external_client_id
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import (
    EntryCapital,
    EventSink,
    ExchangePosition,
    ExchangePositionDirection,
    ExecutionEvent,
    ExecutionEventKind,
    OrderSide,
    PositionExpectation,
)
from ohlryn.live._quantity import quantity_difference, quantity_total
from ohlryn.models.trade import Order, OrderType, PositionEffect, PositionSide, Trade

logger = logging.getLogger("ohlryn.live")

#: How far a virtual sum may sit from the venue's net before it is a
#: disagreement rather than floating-point noise. Quantities are venue step
#: sizes, so anything real is far larger than this.
NET_TOLERANCE = 1e-9

#: How long after a fill a gap between the ledger and the venue is read as the
#: venue catching up rather than as an account nobody understands. The same
#: window the execution coordinator gives a position it expects and cannot see,
#: because it is the same lag being waited out.
RECENT_FILL_GRACE = timedelta(seconds=30)


def disagreeing_instruments(
    evidence: Mapping[str, tuple[datetime, float]],
    trades: Iterable[Trade],
    *,
    grace: timedelta = RECENT_FILL_GRACE,
) -> frozenset[str]:
    """Instruments whose ledger quantity is not what the account holds, by the latest reading.

    ``evidence`` is :meth:`SqliteTradeStore.position_disagreements`. A reading
    taken within ``grace`` of the instrument's last fill is the venue's
    position endpoint catching up, not a disagreement. Whatever is priced off
    the ledger's quantity -- an unrealized result -- is not what the account
    holds for these.
    """

    last_fill: dict[str, datetime] = {}
    for trade in trades:
        for order in trade.orders:
            if order.is_filled and (
                trade.pair not in last_fill or order.timestamp > last_fill[trade.pair]
            ):
                last_fill[trade.pair] = order.timestamp
    return frozenset(
        symbol
        for symbol, (observed_at, _residual) in evidence.items()
        if symbol not in last_fill or observed_at > last_fill[symbol] + grace
    )


class LivePositionLedger:
    """Every strategy's virtual position, and the sum they have to make."""

    def __init__(self, store: SqliteTradeStore) -> None:
        self._store = store
        self._open: dict[tuple[str, str], Trade] = {}
        # Round trips that ended since somebody last asked. Held rather than
        # announced, because the ledger is shared by every strategy in a run
        # and each one is entitled to hear only about its own.
        self._closed: dict[tuple[str, str], list[Trade]] = {}
        # When this ledger last saw a fill on each instrument. A venue's
        # position endpoint is a separate read from the fill stream and lags it,
        # so this is what tells a disagreement that has just been caused apart
        # from one that has been standing.
        self._last_fill: dict[str, datetime] = {}
        #: Told whenever the operator's own holding changes and is stored:
        #: the holding, what the change was, the tag of what changed it, when.
        self.on_manual_change: (
            Callable[[Trade, PositionEffect, str | None, datetime], Awaitable[None]] | None
        ) = None

    async def restore(self) -> None:
        """Take back the open positions a previous process left behind.

        The store is the source of truth rather than a cache of it: a run that
        rebuilt its positions from the venue could not tell whose they were.
        """

        self._open = {}
        self._closed = {}
        # When each instrument last filled, as the store kept it -- a holding
        # closed by that fill included: a run that restarted seconds after one
        # would otherwise read the venue's lagging position as a difference of
        # its own.
        self._last_fill = await self._store.last_fills()
        for trade in await self._store.get_trades(is_open=True):
            if trade.strategy_id is None:
                logger.warning(
                    "an open trade on %s has no strategy_id and cannot be attributed; "
                    "it is left out of the ledger",
                    trade.pair,
                )
                continue
            self._open[(trade.pair, trade.strategy_id)] = trade

    def position(self, pair: str, strategy_id: str) -> Trade | None:
        """What this strategy holds of this instrument, or nothing."""

        return self._open.get((pair, strategy_id))

    def positions(self, pair: str | None = None) -> tuple[Trade, ...]:
        return tuple(
            trade
            for (held_pair, _sid), trade in sorted(self._open.items())
            if pair is None or held_pair == pair
        )

    def last_fill_at(self, pair: str) -> datetime | None:
        """When this ledger last applied a venue fill on this instrument."""

        return self._last_fill.get(pair)

    def take_closed(self, pair: str, strategy_id: str) -> tuple[Trade, ...]:
        """The round trips of one strategy that ended since this was last asked.

        Taken rather than read: a close is announced once, and the caller that
        takes it is the one that tells the strategy about it.
        """

        return tuple(self._closed.pop((pair, strategy_id), ()))

    def positions_of(self, strategy_id: str) -> tuple[Trade, ...]:
        """Everything one strategy holds, across every instrument it trades.

        What an open-position cap counts, and the one question a venue cannot
        answer at all: it knows the account's positions and not whose they are.
        """

        return tuple(
            trade for (_pair, sid), trade in sorted(self._open.items()) if sid == strategy_id
        )

    def manual_positions(self) -> tuple[Trade, ...]:
        """What the operator holds as their own, across every instrument."""

        return self.positions_of(MANUAL_OWNER)

    def net(self, pair: str) -> float:
        """The signed quantity every owner -- strategies and manual -- holds of one instrument."""

        return quantity_total(
            trade.current_amount * trade.side.value for trade in self.positions(pair)
        )

    def strategy_net(self, pair: str) -> float:
        """The signed quantity the strategies alone hold, the operator's own left out."""

        return quantity_total(
            trade.current_amount * trade.side.value
            for trade in self.positions(pair)
            if trade.strategy_id != MANUAL_OWNER
        )

    def expectation(self, pair: str) -> PositionExpectation | None:
        """The account position implied by every strategy's durable ledger."""

        quantity = self.net(pair)
        if abs(quantity) <= NET_TOLERANCE:
            return None
        return PositionExpectation(
            symbol=pair,
            direction=(
                ExchangePositionDirection.LONG if quantity > 0 else ExchangePositionDirection.SHORT
            ),
            quantity=abs(quantity),
        )

    async def apply_fill(
        self,
        *,
        pair: str,
        strategy_id: str,
        side: OrderSide,
        quantity: float,
        price: float,
        at: datetime,
        order_id: str,
        client_order_id: str,
        order_type: OrderType = OrderType.MARKET,
        leverage: int = 1,
        multiplier: float = 1.0,
        fees: float = 0.0,
        tag: str | None = None,
        event_id: str | None = None,
        cumulative_filled_quantity: float | None = None,
        terminal: bool = False,
        entry_capital: EntryCapital | None = None,
        reference_price: float | None = None,
        provenance: dict[str, Any] | None = None,
    ) -> Trade | None:
        """Apply one venue fill to the strategy that asked for it.

        Which of the four effects it is follows from what the strategy already
        holds, not from what the order said: an order is a request and a fill
        is what happened, and the position is the only thing that knows whether
        this quantity opened, grew, trimmed or ended it.

        A zero-delta terminal confirmation records only the cost reconcile
        intent for a fill that is already durable; it never changes ownership.
        """

        if quantity <= 0 and (
            not terminal
            or event_id is None
            or cumulative_filled_quantity is None
            or cumulative_filled_quantity <= 0
        ):
            return None
        if quantity <= 0:
            trade = next(
                (
                    candidate
                    for candidate in reversed(
                        await self._store.get_trades(pair=pair, strategy_id=strategy_id)
                    )
                    if any(order.client_order_id == client_order_id for order in candidate.orders)
                ),
                None,
            )
            if trade is None:
                return None
            await self._persist_fill(
                trade,
                event_id=event_id,
                client_order_id=client_order_id,
                cumulative_filled_quantity=cumulative_filled_quantity,
                applied_at=at,
                terminal=True,
            )
            return trade
        if event_id is not None and cumulative_filled_quantity is not None:
            applied = getattr(self._store, "fill_projection_applied", None)
            if callable(applied) and await applied(
                event_id=event_id,
                client_order_id=client_order_id,
                cumulative_quantity=cumulative_filled_quantity,
            ):
                return self._open.get((pair, strategy_id))
        key = (pair, strategy_id)
        previous_last_fill = self._last_fill.get(pair)
        self._last_fill[pair] = max(at, previous_last_fill or at)
        held = self._open.get(key)
        direction = PositionSide.LONG if side is OrderSide.BUY else PositionSide.SHORT
        stake = quantity * price * multiplier / max(leverage, 1)

        if held is None:
            trade = Trade(
                pair=pair,
                entry_date=at,
                entry_price=price,
                side=direction,
                stake_amount=stake,
                amount=quantity,
                leverage=leverage,
                multiplier=multiplier,
                fees=fees,
                strategy_id=strategy_id,
            )
            trade.add_order(
                _order(
                    PositionEffect.OPEN,
                    direction,
                    pair=pair,
                    quantity=quantity,
                    price=price,
                    stake=stake,
                    at=at,
                    order_id=order_id,
                    client_order_id=client_order_id,
                    order_type=order_type,
                    fees=fees,
                    tag=tag,
                    reference_price=reference_price,
                    multiplier=multiplier,
                    provenance=provenance,
                )
            )
            trade.slippage = trade.orders[0].slippage
            if entry_capital is not None:
                trade.entry_account_capital = entry_capital.account_capital
                trade.entry_account_unrealized_pnl = entry_capital.account_unrealized_pnl
                trade.entry_capital_weight = entry_capital.weight
            self._open[key] = trade
            try:
                persisted = await self._persist_fill(
                    trade,
                    event_id=event_id,
                    client_order_id=client_order_id,
                    cumulative_filled_quantity=cumulative_filled_quantity,
                    applied_at=at,
                    terminal=terminal,
                )
            except BaseException:
                self._open.pop(key, None)
                self._restore_last_fill(pair, previous_last_fill)
                raise
            if not persisted:
                self._open.pop(key, None)
                self._restore_last_fill(pair, previous_last_fill)
            else:
                await self._manual_changed(trade, PositionEffect.OPEN, tag, at)
            return trade

        before = deepcopy(held)
        if direction is held.side:
            effect, applied = PositionEffect.ADD, quantity
        elif quantity + NET_TOLERANCE < held.current_amount:
            effect, applied = PositionEffect.REDUCE, quantity
        else:
            effect, applied = PositionEffect.CLOSE, held.current_amount
            if quantity > held.current_amount + NET_TOLERANCE:
                # Reported rather than absorbed: the excess belongs to
                # something this ledger does not own, and folding it into this
                # position would invent the accounting for it.
                logger.warning(
                    "%s on %s filled %g against a virtual position of %g; the excess %g "
                    "is not this strategy's and is not recorded",
                    strategy_id,
                    pair,
                    quantity,
                    held.current_amount,
                    quantity - held.current_amount,
                )

        held.add_order(
            _order(
                effect,
                direction,
                pair=pair,
                quantity=applied,
                price=price,
                stake=applied * price * held.multiplier / max(held.leverage, 1),
                at=at,
                order_id=order_id,
                client_order_id=client_order_id,
                order_type=order_type,
                fees=fees,
                tag=tag,
                reference_price=reference_price,
                multiplier=held.multiplier,
                provenance=provenance,
            )
        )
        if effect is PositionEffect.CLOSE:
            self._open.pop(key, None)
            self._closed.setdefault(key, []).append(held)
        try:
            persisted = await self._persist_fill(
                held,
                event_id=event_id,
                client_order_id=client_order_id,
                cumulative_filled_quantity=cumulative_filled_quantity,
                applied_at=at,
                terminal=terminal,
            )
        except BaseException:
            self._rollback_existing_fill(key, held, before, previous_last_fill)
            raise
        if not persisted:
            self._rollback_existing_fill(key, held, before, previous_last_fill)
        else:
            await self._manual_changed(held, effect, tag, at)
        return held

    async def _manual_changed(
        self, trade: Trade, effect: PositionEffect, tag: str | None, at: datetime
    ) -> None:
        if trade.strategy_id != MANUAL_OWNER or self.on_manual_change is None:
            return
        try:
            await self.on_manual_change(trade, effect, tag, at)
        except Exception:
            logger.exception("%s: a listener to the manual holding failed", trade.pair)

    def _rollback_existing_fill(
        self,
        key: tuple[str, str],
        changed: Trade,
        before: Trade,
        previous_last_fill: datetime | None,
    ) -> None:
        changed.__dict__.clear()
        changed.__dict__.update(deepcopy(before.__dict__))
        closed = self._closed.get(key)
        if closed and closed[-1] is changed:
            closed.pop()
            if not closed:
                self._closed.pop(key, None)
        self._open[key] = changed
        self._restore_last_fill(key[0], previous_last_fill)

    def _restore_last_fill(self, pair: str, previous: datetime | None) -> None:
        if previous is None:
            self._last_fill.pop(pair, None)
        else:
            self._last_fill[pair] = previous

    async def _persist_fill(
        self,
        trade: Trade,
        *,
        event_id: str | None,
        client_order_id: str,
        cumulative_filled_quantity: float | None,
        applied_at: datetime,
        terminal: bool,
    ) -> bool:
        projected = getattr(self._store, "save_projected_fill", None)
        if event_id is not None and cumulative_filled_quantity is not None and callable(projected):
            return bool(
                await projected(
                    trade,
                    event_id=event_id,
                    client_order_id=client_order_id,
                    cumulative_quantity=cumulative_filled_quantity,
                    applied_at=applied_at,
                    terminal=terminal,
                )
            )
        await self._store.save_trade(trade)
        return True

    async def adopt(
        self,
        pair: str,
        quantity: float,
        *,
        price: float,
        at: datetime,
        client_order_id: str,
        leverage: int = 1,
        owner: str = MANUAL_OWNER,
    ) -> Trade:
        """Book a signed quantity the operator says is theirs to their manual holding.

        Or, naming a strategy as ``owner``, to that strategy's holding: what
        the operator entered by hand for it, which it then counts as its own.
        Only an operator's explicit registration calls this; it never sends an
        order. Registered against an opposite holding, it reduces that first and
        opens the rest on the other side -- what the account itself would hold.
        """

        if not math.isfinite(quantity) or abs(quantity) <= NET_TOLERANCE:
            raise ValueError("a registered quantity must be nonzero and finite")
        return await self._book_signed(
            pair,
            quantity,
            price=price,
            at=at,
            client_order_id=client_order_id,
            tag="manual_adopt",
            leverage=leverage,
            owner=owner,
        )

    async def attribute_external(
        self,
        pair: str,
        *,
        order_id: str,
        side: OrderSide,
        cumulative_quantity: float,
        cumulative_quote: float,
        at: datetime,
        leverage: int = 1,
        execution_id: str | None = None,
        provenance: dict[str, Any] | None = None,
        fees: float = 0.0,
        order_type: OrderType = OrderType.MARKET,
    ) -> float:
        """Book what a venue order placed outside Ohlryn has filled and is not yet booked.

        Booked under the venue's own order id, so the same fill heard twice --
        pushed, then read back from the account's history -- is booked once:
        only the cumulative quantity beyond what that order has booked counts.
        Returns the quantity booked now.
        """

        client_order_id = external_client_id(order_id)
        if execution_id is not None:
            client_order_id += ":fill:" + execution_id
        booked, booked_quote = await self._booked(pair, client_order_id)
        delta = quantity_difference(cumulative_quantity, booked)
        if delta <= NET_TOLERANCE:
            return 0.0
        price = (cumulative_quote - booked_quote) / delta
        if not math.isfinite(price) or price <= 0:
            price = cumulative_quote / cumulative_quantity
        await self._book_signed(
            pair,
            delta if side is OrderSide.BUY else -delta,
            price=price,
            at=at,
            client_order_id=client_order_id,
            tag="manual_external",
            leverage=leverage,
            order_id=order_id,
            provenance=provenance,
            fees=fees * delta / cumulative_quantity,
            order_type=order_type,
        )
        return delta

    async def booked_external(self, pair: str, order_id: str) -> float:
        """How much of a venue order placed outside Ohlryn is already booked as manual."""

        return (await self._booked(pair, external_client_id(order_id)))[0]

    async def _booked(self, pair: str, client_order_id: str) -> tuple[float, float]:
        rows = await self._store.external_booking_rows(pair, client_order_id)
        return quantity_total(amount for amount, _ in rows), sum(
            amount * price for amount, price in rows
        )

    async def _book_signed(
        self,
        pair: str,
        quantity: float,
        *,
        price: float,
        at: datetime,
        client_order_id: str,
        tag: str,
        leverage: int,
        order_id: str = "",
        owner: str = MANUAL_OWNER,
        provenance: dict[str, Any] | None = None,
        fees: float = 0.0,
        order_type: OrderType = OrderType.MARKET,
    ) -> Trade:
        """Book a signed quantity to ``owner``'s holding as the account would hold it.

        Against an opposite holding it reduces that first and opens the rest on
        the other side.
        """

        side = OrderSide.BUY if quantity > 0 else OrderSide.SELL
        remaining = abs(quantity)
        total = remaining
        held = self.position(pair, owner)
        if held is not None and (held.side is PositionSide.LONG) != (quantity > 0):
            taken = min(remaining, held.current_amount)
            await self._book(
                pair,
                side,
                taken,
                price,
                at,
                client_order_id,
                tag,
                leverage,
                order_id,
                owner,
                provenance=provenance,
                fees=fees * taken / total,
                order_type=order_type,
            )
            remaining = quantity_difference(remaining, taken)
            client_order_id += ":rest"
        if remaining > NET_TOLERANCE:
            await self._book(
                pair,
                side,
                remaining,
                price,
                at,
                client_order_id,
                tag,
                leverage,
                order_id,
                owner,
                provenance=provenance,
                fees=fees * remaining / total,
                order_type=order_type,
            )
        trade = self.position(pair, owner)
        if trade is None:
            # Exactly offset: the holding closed and nothing is left on either side.
            return self._closed[(pair, owner)][-1]
        return trade

    async def release(
        self, pair: str, *, price: float, at: datetime, client_order_id: str
    ) -> Trade | None:
        """Forget the operator's holding of one instrument without sending an order.

        What was held becomes unexplained again: if the account still holds it,
        the next audit reports it as a disagreement, which is the point.
        """

        held = self.position(pair, MANUAL_OWNER)
        if held is None:
            return None
        side = OrderSide.SELL if held.side is PositionSide.LONG else OrderSide.BUY
        return await self._book(
            pair,
            side,
            held.current_amount,
            price,
            at,
            client_order_id,
            "manual_release",
            held.leverage,
        )

    async def _book(
        self,
        pair: str,
        side: OrderSide,
        quantity: float,
        price: float,
        at: datetime,
        client_order_id: str,
        tag: str,
        leverage: int,
        order_id: str = "",
        owner: str = MANUAL_OWNER,
        *,
        provenance: dict[str, Any] | None = None,
        fees: float = 0.0,
        order_type: OrderType = OrderType.MARKET,
    ) -> Trade | None:
        previous_last_fill = self._last_fill.get(pair)
        trade = await self.apply_fill(
            pair=pair,
            strategy_id=owner,
            side=side,
            quantity=quantity,
            price=price,
            at=at,
            order_id=order_id,
            client_order_id=client_order_id,
            leverage=leverage,
            tag=tag,
            provenance=provenance,
            fees=fees,
            order_type=order_type,
        )
        # A booking is not a fill: no venue position endpoint is catching up
        # with it, so a gap seen right after one is not excused as lag.
        self._restore_last_fill(pair, previous_last_fill)
        return trade

    async def restate_split(
        self,
        pair: str,
        ratio: Fraction,
        *,
        state: Mapping[str, Any] | None = None,
        on_stored: Callable[[], None] | None = None,
        on_failed: Callable[[], None] | None = None,
        mark: Callable[[Trade], None] | None = None,
    ) -> tuple[Trade, ...]:
        """Every owner's holding of ``pair`` in post-split units, stored together.

        ``state`` is strategy state written in the same transaction -- a
        portfolio target that counts this holding -- and ``on_stored`` is told
        once it is, to take that state in; ``on_failed`` once it is known not
        to have been, whoever is still waiting. The trades are rewritten in place,
        so whoever holds one sees the restated holding. ``mark`` is given
        each restated trade before it is written, to note something about it
        in the same transaction.

        What is held in memory follows the store, not the caller: the write
        runs on a thread that commits whether or not the command awaiting it
        is cancelled, so it is taken in when the commit lands. A cancelled
        caller that skipped it would leave the old units here over a store in
        the new ones, for the next save of either to write back half of.
        """

        from ohlryn.application.live.splits import restated_trade

        held = self.positions(pair)
        restated = [restated_trade(trade, ratio) for trade in held]
        if mark is not None:
            # Written with the quantities: a mark stored apart could be lost
            # between the two, and the restated cost read as one paid.
            for trade in restated:
                mark(trade)

        def stored(write: asyncio.Future[None]) -> None:
            if write.cancelled() or write.exception() is not None:
                if on_failed is not None:
                    on_failed()
                return
            for trade, after in zip(held, restated, strict=True):
                trade.__dict__.update(after.__dict__)
            if on_stored is not None:
                on_stored()

        write = asyncio.ensure_future(self._store.restate_trades(restated, state or {}))
        write.add_done_callback(stored)
        await asyncio.shield(write)
        return held

    def external_residual(self, pair: str, observed: ExchangePosition | None) -> float:
        """The account quantity no managed fill and no manual holding attributes.

        ``Q_external = Q_exchange - ΣQ_strategy - Q_manual``. It is evidence
        only; this ledger never converts it into a position or order command.
        Only an operator's ``adopt`` turns it into a manual holding.
        """

        return quantity_difference(_signed(observed), self.net(pair))

    async def record_residual_evidence(
        self,
        pair: str,
        observed: ExchangePosition | None,
        *,
        at: datetime,
    ) -> None:
        """Persist attribution evidence without changing any strategy position."""

        await self._store.record_position_residual(
            symbol=pair,
            observed_at=at,
            residual=self.external_residual(pair, observed),
        )

    def report_disagreements(
        self,
        observed: Iterable[ExchangePosition],
        *,
        now: datetime | None = None,
        grace: timedelta = RECENT_FILL_GRACE,
    ) -> None:
        """Say so when the sum and the venue have parted company.

        Reported and not corrected. A ledger that silently adopted the venue's
        number would attribute someone's position to whichever strategy it
        adjusted, and a ledger that overrode the venue would trade against a
        book that does not exist. Which of the two is wrong is an operator's
        call, and this is what puts it in front of them.

        A fill this ledger has just applied is the one case where the two are
        expected to differ. A venue's position endpoint is a separate read from
        the fill stream and catches up afterwards, so a gap seconds after a fill
        is very likely the endpoint lagging rather than an account nobody
        understands. That is said differently rather than not said: an operator
        told to check the account every time a position opens stops reading the
        line that matters.
        """

        by_pair: Mapping[str, ExchangePosition] = {
            position.symbol: position for position in observed
        }
        for pair in sorted({*by_pair, *(trade.pair for trade in self.positions())}):
            self.report_disagreement(pair, by_pair.get(pair), now=now, grace=grace)

    def report_disagreement(
        self,
        pair: str,
        observed: ExchangePosition | None,
        *,
        now: datetime | None = None,
        grace: timedelta = RECENT_FILL_GRACE,
    ) -> bool:
        """Say so once for one account snapshot the caller found changed.

        True when it was said as a disagreement, rather than not at all or as
        the endpoint lag a fill that just landed explains.
        """

        gap = self.external_residual(pair, observed)
        if abs(gap) <= NET_TOLERANCE:
            return False
        last_fill = self._last_fill.get(pair)
        if now is not None and last_fill is not None and now - last_fill <= grace:
            logger.info(
                "%s: this run's strategies together hold %g and the venue reports %g. "
                "A fill landed %.1fs ago, so endpoint lag is one possible cause; the "
                "difference remains advisory while the venue stays authoritative",
                pair,
                self.net(pair),
                _signed(observed),
                (now - last_fill).total_seconds(),
            )
            return False
        logger.warning(
            "%s: " + POSITION_DISAGREEMENT_MARK + " %g%s and the venue reports %g, a "
            "difference of %g. The venue remains authoritative for actual account state "
            "and the ledger remains strategy attribution; this advisory does not stop orders",
            pair,
            self.strategy_net(pair),
            self.manual_clause(pair),
            _signed(observed),
            gap,
        )
        return True

    def manual_clause(self, pair: str) -> str:
        """How a sentence about the strategies' sum names the operator's own part, if any."""

        manual = quantity_difference(self.net(pair), self.strategy_net(pair))
        return "" if abs(manual) <= NET_TOLERANCE else f", the operator holds {manual:g} manually,"


def _signed(position: ExchangePosition | None) -> float:
    if position is None:
        return 0.0
    sign = 1.0 if position.direction is ExchangePositionDirection.LONG else -1.0
    return position.position_amount * sign


def _order(
    effect: PositionEffect,
    side: PositionSide,
    *,
    pair: str,
    quantity: float,
    price: float,
    stake: float,
    at: datetime,
    order_id: str,
    client_order_id: str,
    order_type: OrderType,
    fees: float,
    tag: str | None,
    reference_price: float | None,
    multiplier: float,
    provenance: dict[str, Any] | None = None,
) -> Order:
    if reference_price is not None and not all(
        math.isfinite(value) and value > 0
        for value in (reference_price, price, quantity, multiplier)
    ):
        reference_price = None
    return Order(
        order_id=order_id,
        client_order_id=client_order_id,
        timestamp=at,
        order_type=order_type,
        position_effect=effect,
        symbol=pair,
        side=side,
        price=price,
        avg_price=price,
        amount=quantity,
        stake_amount=stake,
        fees=fees,
        tag=tag,
        reference_price=reference_price,
        provenance=dict(provenance or {}),
        slippage=(
            abs(price - reference_price) * quantity * multiplier
            if reference_price is not None
            else 0.0
        ),
    )


class LedgerFedSink:
    """Every execution event, applied to the ledger and then passed on.

    The ledger is fed from the same events the log records, so a fill cannot
    reach one and miss the other. It is applied *before* the sink so a run
    whose sink is slow still has an accurate ledger. A projection failure is
    still delivered to the operator sink, then propagated so the coordinator's
    durable outbox retains the event for retry. Operations evidence is therefore
    at-least-once while strategy ownership remains exactly-once.
    """

    def __init__(
        self,
        ledger: LivePositionLedger,
        delegate: EventSink,
        leverage: Mapping[str | tuple[str, str], int],
        *,
        on_projected: Callable[[ExecutionEvent], None] | None = None,
    ) -> None:
        self._ledger = ledger
        self._delegate = delegate
        self._leverage = leverage
        self._on_projected = on_projected

    async def emit(self, event: ExecutionEvent) -> None:
        projection_error: Exception | None = None
        if event.kind is ExecutionEventKind.FILL_APPLIED or (
            event.kind is ExecutionEventKind.TERMINAL_CONFIRMED
            and event.cumulative_filled_quantity > 0
        ):
            try:
                await self._apply(event)
            except Exception as exc:
                projection_error = exc
                logger.exception(
                    "a fill on %s could not be recorded in the position ledger; the "
                    "ledger and the venue will disagree until this is reconciled",
                    event.symbol,
                )
        await self._delegate.emit(event)
        if projection_error is not None:
            raise projection_error
        if self._on_projected is not None and event.kind in (
            ExecutionEventKind.FILL_APPLIED,
            ExecutionEventKind.TERMINAL_CONFIRMED,
        ):
            # The coordinator still holds its lock: signal only, never re-enter.
            self._on_projected(event)

    async def _apply(self, event: ExecutionEvent) -> None:
        if event.strategy_id is None or event.side is None:
            logger.warning(
                "a fill on %s names no strategy and cannot be attributed to one",
                event.symbol,
            )
            return
        await self._ledger.apply_fill(
            pair=event.symbol,
            strategy_id=event.strategy_id,
            provenance={"origin": "manual_tab"} if event.strategy_id == MANUAL_OWNER else {},
            side=event.side,
            quantity=event.fill_quantity,
            price=event.fill_price,
            at=event.occurred_at,
            order_id=event.order_id or "",
            client_order_id=event.client_order_id or "",
            order_type=event.order_type or OrderType.MARKET,
            leverage=event.sizing_leverage
            or self._leverage.get(
                (event.strategy_id, event.symbol),
                self._leverage.get(event.strategy_id, 1),
            ),
            tag=event.tag,
            entry_capital=event.entry_capital,
            reference_price=event.reference_price,
            event_id=event.event_id,
            cumulative_filled_quantity=event.cumulative_filled_quantity,
            terminal=event.status is not None and event.status.is_terminal,
        )


__all__ = ["NET_TOLERANCE", "RECENT_FILL_GRACE", "LedgerFedSink", "LivePositionLedger"]
