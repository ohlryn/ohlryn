"""Account net-position margin for independently owned one-way positions.

Virtual ownership is never collateral. Pending buys and sells form an interval:
any subset can fill, including protective, cancel-requested and ambiguous orders.
Only explicit linear current-margin evidence permits a position release credit.
"""

from __future__ import annotations

import asyncio
import math
from collections import defaultdict
from contextlib import asynccontextmanager
from decimal import Decimal

from ohlryn.application.live.handler import LiveContext
from ohlryn.live import ExchangePositionDirection, ExchangePositionSide, OrderSide, StrategyRisk
from ohlryn.models.trade import PositionSide
from ohlryn.strategy.portfolio import PortfolioTargetError


class AccountSubmission:
    """One account-wide submission turn, re-entrant only for its owning task."""

    def __init__(self):
        self._lock = asyncio.Lock()
        self._owner = None

    @asynccontextmanager
    async def hold(self):
        task = asyncio.current_task()
        if self._owner is task:
            yield
            return
        async with self._lock:
            self._owner = task
            try:
                yield
            finally:
                self._owner = None


def opposing_owners(context: LiveContext, orders=(), targets=(), strategy_id=None) -> bool:
    positions = context.ledger.positions()
    owners = defaultdict(set)
    for trade in positions:
        owners[trade.pair].add((trade.strategy_id, trade.side is PositionSide.LONG))
    for order in orders:
        held = context.ledger.position(order.symbol, order.strategy_id)
        side = (
            held.side is PositionSide.LONG
            if held is not None and order.logical_risk is StrategyRisk.DECREASE
            else order.side is OrderSide.BUY
        )
        owners[order.symbol].add((order.strategy_id, side))
    for weight in targets:
        owners[weight.instrument_id].add((strategy_id, weight.side is PositionSide.LONG))
    return any(
        a != b and sa != sb for values in owners.values() for a, sa in values for b, sb in values
    )


class NetMargin:
    """One fresh account observation and its conservative pending-fill envelope."""

    def __init__(self, context, observed, balance, prices, leverages):
        self.reflected = Decimal(0)
        self.context = context
        self.observed = observed
        self.balance = balance
        self.prices = prices
        self.leverages = leverages
        self.pending = tuple(context.order_book.pending(include_protective=True))
        self.net = {
            symbol: Decimal(str(p.position_amount))
            * (1 if p.direction is ExchangePositionDirection.LONG else -1)
            for symbol, p in observed.items()
        }

    @classmethod
    async def read(
        cls, context: LiveContext, symbols, leverage_for, *, observed=None, balance=None
    ):
        if observed is None:
            observed = {p.symbol: p for p in await context.market.get_positions()}
        # Normalize venue-native ids to the ledger/intent symbol before comparing.
        declared = set(symbols)
        symbols = set(declared)
        symbols.update(o.symbol for o in context.order_book.pending(include_protective=True))
        positions = {}
        prices = {}
        leverages = {}
        for symbol in symbols:
            p = observed.get(symbol) or observed.get(context.market.clean_symbol(symbol))
            if abs(context.ledger.external_residual(symbol, p)) > 1e-8:
                raise PortfolioTargetError(f"venue/ledger position mismatch for {symbol}")
            if p is not None:
                if (
                    p.position_side is not ExchangePositionSide.BOTH
                    or p.releasable_margin is None
                    or not math.isfinite(p.releasable_margin)
                    or p.releasable_margin < 0
                    or p.position_amount <= 0
                ):
                    raise PortfolioTargetError(
                        "opposing owners require linear current margin evidence"
                    )
                positions[symbol] = p
            price = float(await context.market.get_current_price(symbol))
            pending_leverages = {
                float(o.sizing_leverage or (p.leverage if p else leverage_for(symbol)))
                for o in context.order_book.pending(symbol, include_protective=True)
            }
            leverage = float(
                leverage_for(symbol)
                if symbol in declared
                else p.leverage
                if p
                else next(iter(pending_leverages), 1)
            )
            if any(value != leverage for value in pending_leverages):
                raise PortfolioTargetError("pending leverage differs from the shared binding")
            if (
                not math.isfinite(price)
                or price <= 0
                or not math.isfinite(leverage)
                or leverage < 1
            ):
                raise PortfolioTargetError("invalid net position price/leverage")
            if p is not None and p.leverage != leverage:
                raise PortfolioTargetError("net position leverage differs from the shared binding")
            prices[symbol] = Decimal(str(price))
            leverages[symbol] = Decimal(str(leverage))
        if balance is None:
            balances = await context.market.get_balance()
            balance = balances.get(context.market.balance_currency)
        if balance is None or not all(
            math.isfinite(v) for v in (balance.total_equity, balance.free, balance.used)
        ):
            raise PortfolioTargetError("fresh account equity and margin are required")
        for symbol in symbols:
            if abs(context.ledger.external_residual(symbol, positions.get(symbol))) > 1e-8:
                raise PortfolioTargetError("positions changed during margin observation")
        if any(
            context.order_book.has_pending_fill_projection(o.client_order_id)
            for o in context.order_book.all()
        ):
            raise PortfolioTargetError("margin requires every fill to reach the position ledger")
        snapshot = cls(context, positions, balance, prices, leverages)
        # Unrelated venue positions also consume used margin. An unknown one
        # prevents attributing any of used to pending reservations.
        snapshot.reflected = (
            max(
                Decimal(0),
                Decimal(str(balance.used))
                - sum((Decimal(str(p.releasable_margin)) for p in observed.values()), Decimal(0)),
            )
            if all(
                p.releasable_margin is not None
                and math.isfinite(p.releasable_margin)
                and p.releasable_margin >= 0
                for p in observed.values()
            )
            else Decimal(0)
        )
        return snapshot

    def cost(self, symbol, net):
        """Release only observed collateral; price any growth conservatively."""
        amount = abs(net)
        current = abs(self.net.get(symbol, Decimal(0)))
        unit = self.prices[symbol] / self.leverages[symbol]
        if not current:
            return amount * unit
        margin = Decimal(str(self.observed[symbol].releasable_margin))
        return margin * min(Decimal(1), amount / current) + max(Decimal(0), amount - current) * max(
            unit, margin / current
        )

    def envelope(self, orders, *, net=None):
        net = self.net if net is None else net
        buys = defaultdict(Decimal)
        sells = defaultdict(Decimal)
        for symbol, side, amount in orders:
            if symbol not in self.prices:
                raise PortfolioTargetError("margin observation is missing an order instrument")
            (buys if side is OrderSide.BUY else sells)[symbol] += Decimal(str(amount))
        costs = {}
        for symbol in self.prices:
            held = net.get(symbol, Decimal(0))
            costs[symbol] = max(
                self.cost(symbol, held),
                self.cost(symbol, held + buys[symbol]),
                self.cost(symbol, held - sells[symbol]),
            )
        return costs

    def pending_specs(self):
        return tuple(
            (
                o.symbol,
                o.side,
                max(
                    Decimal(0), Decimal(str(o.amount)) - Decimal(str(o.cumulative_filled_quantity))
                ),
            )
            for o in self.pending
        )

    def additional(self, orders):
        pending = self.pending_specs()
        base = self.envelope(pending)
        after = self.envelope((*pending, *orders))
        return sum((after[s] - base[s] for s in base), Decimal(0))

    @property
    def available(self):
        pending = self.envelope(self.pending_specs())
        reserve = sum(
            (pending[s] - self.cost(s, self.net.get(s, Decimal(0))) for s in pending), Decimal(0)
        )
        return max(
            Decimal(0), Decimal(str(self.balance.free)) - max(Decimal(0), reserve - self.reflected)
        )

    def preflight(self, strategy_id, targets):
        """Prove decreases can finish before spending their observed release.

        Each phase may fill in any order; releases from another symbol in the
        same phase cannot finance an order that might fill first.
        """
        own = {
            p.pair: Decimal(str(p.current_amount)) * (1 if p.side is PositionSide.LONG else -1)
            for p in self.context.ledger.positions_of(strategy_id)
        }
        phases = {phase: [] for phase in ("CLOSE", "REDUCE", "OPEN", "INCREASE")}
        for symbol in set(own) | set(targets):
            current = own.get(symbol, Decimal(0))
            desired = targets.get(symbol, Decimal(0))
            if current * desired <= 0:
                if current:
                    phases["CLOSE"].append((symbol, -current))
                if desired:
                    phases["OPEN"].append((symbol, desired))
            elif abs(desired) < abs(current):
                phases["REDUCE"].append((symbol, desired - current))
            elif abs(desired) > abs(current):
                phases["INCREASE"].append((symbol, desired - current))
        projected = dict(self.net)
        free = self.available
        pending = self.pending_specs()
        for phase, deltas in phases.items():
            base = self.envelope(pending, net=projected)
            orders = tuple(
                (s, OrderSide.BUY if d > 0 else OrderSide.SELL, abs(d)) for s, d in deltas
            )
            peak = self.envelope((*pending, *orders), net=projected)
            if sum((peak[s] - base[s] for s in base), Decimal(0)) > free:
                raise PortfolioTargetError(f"fresh margin cannot fund net portfolio {phase}")
            for symbol, delta in deltas:
                projected[symbol] = projected.get(symbol, Decimal(0)) + delta
            after = self.envelope(pending, net=projected)
            free += sum((base[s] - after[s] for s in base), Decimal(0))
