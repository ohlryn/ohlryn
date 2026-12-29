"""A stateful margin account and the portfolio transaction run against it."""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import timedelta

from test_live_portfolio import PAIRS, PortfolioVenue, Run

from ohlryn.application.live.portfolio import PortfolioRebalancer
from ohlryn.live import AccountBalance, OrderSide
from ohlryn.live.errors import DefinitiveOrderRejection
from ohlryn.models.trade import PositionSide
from ohlryn.strategy.portfolio import PortfolioRequest, PortfolioTarget, PortfolioWeight

LONG, SHORT = PositionSide.LONG, PositionSide.SHORT


class MarginAccount(PortfolioVenue):
    """Marks every position at one price and refuses an order its free balance cannot pay."""

    def __init__(self, *, wallet=10_000.0, moves=(), refuse_order=None):
        super().__init__()
        self.wallet = wallet
        self.moves = dict(moves)
        self.refuse_order = refuse_order
        self.signed: dict[str, tuple[float, float]] = {}
        self.sent: list[tuple[str, float, float]] = []
        self.unfunded = 0
        self.reported_free: float | None = None

    @property
    def equity_now(self):
        return self.wallet + sum(
            q * (self.price_override - entry) for q, entry in self.signed.values()
        )

    @property
    def free(self):
        return self.equity_now - sum(abs(q) * self.price_override for q, _ in self.signed.values())

    async def get_balance(self, **kwargs):
        used = sum(abs(q) * self.price_override for q, _ in self.signed.values())
        free = max(0.0, self.free) if self.reported_free is None else self.reported_free
        return {
            "USDT": AccountBalance(
                self.equity_now, self.wallet, free, used, self.equity_now - self.wallet
            )
        }

    async def get_positions(self, **kwargs):
        return [
            replace(p, releasable_margin=p.position_amount * self.price_override)
            for p in self.positions.values()
        ]

    def round_amount_down(self, symbol, amount):
        return f"{math.floor(amount * 100 + 1e-9) / 100:.2f}"

    def _apply_fill(self, symbol, side, amount, price):
        super()._apply_fill(symbol, side, amount, price)
        change = amount if OrderSide(side) is OrderSide.BUY else -amount
        held, entry = self.signed.get(symbol, (0.0, 0.0))
        if held * change >= 0:
            total = abs(held) + amount
            entry = (entry * abs(held) + price * amount) / total
        else:
            self.wallet += math.copysign(min(abs(held), amount), held) * (price - entry)
        if abs(held + change) < 1e-9:
            self.signed.pop(symbol, None)
        else:
            self.signed[symbol] = (held + change, entry)

    async def create_order(self, symbol, side, order_type, amount, client_order_id=None, **kwargs):
        if len(self.sent) == self.refuse_order:
            self.refuse_order = None
            raise DefinitiveOrderRejection("fake", -1, "refused once")
        change = amount if OrderSide(side) is OrderSide.BUY else -amount
        held = self.signed.get(symbol, (0.0, 0.0))[0]
        if (abs(held + change) - abs(held)) * self.price_override > self.free + 1e-6:
            self.unfunded += 1
            raise DefinitiveOrderRejection("fake", -2019, "margin is insufficient")
        order = await super().create_order(
            symbol, side, order_type, amount, client_order_id, price=self.price_override
        )
        self.sent.append((symbol, amount, self.price_override))
        self.price_override = self.moves.get(len(self.sent), self.price_override)
        return order


def target_of(run, sides):
    return PortfolioTarget(
        "portfolio",
        PortfolioRequest(
            run.now - timedelta(hours=1),
            "price-moves",
            "synthetic",
            run.now,
            sum(side is LONG for side in sides),
            sum(side is SHORT for side in sides),
            0,
        ),
        tuple(
            PortfolioWeight(pair, side, 1 / len(sides))
            for pair, side in zip(PAIRS, sides, strict=False)
        ),
        0.0,
    )


class PriceMoveRun(Run):
    def __init__(self, venue=None, *, sides=(LONG, SHORT), weight=0.95, **kwargs):
        super().__init__(venue or MarginAccount(), **kwargs)
        self.weight = weight
        self.target = target_of(self, sides)
        self.restart()

    def restart(self):
        self.handler = PortfolioRebalancer("portfolio", self.weight, lambda symbol: 1)

    @property
    def state(self):
        return self.handler.state

    @property
    def held(self):
        return {
            p.pair: p.side.value * p.current_amount for p in self.ledger.positions_of("portfolio")
        }

    async def hold(self, pair, signed, owner="portfolio"):
        await self._book(pair, signed, owner, f"{owner}-{pair}")

    async def hold_fill(self, pair, signed, entry):
        await self._book(pair, signed, "portfolio", entry["client_order_id"])

    async def _book(self, pair, signed, owner, identity):
        side = OrderSide.BUY if signed > 0 else OrderSide.SELL
        price = self.venue.price_override
        self.venue._apply_fill(pair, side, abs(signed), price)
        await self.ledger.apply_fill(
            pair=pair,
            strategy_id=owner,
            side=side,
            quantity=abs(signed),
            price=price,
            at=self.now,
            order_id=identity,
            client_order_id=identity,
        )

    async def plan(self):
        self.now += timedelta(seconds=15)
        self.clock.set(self.now)
        self.venue.now = self.now
        return await self.handler.tick(self.context(), self.target)

    async def dispatch(self, commands):
        for command in commands:
            identity = command.intent.client_order_id
            if not await self.handler.prepare_submission(self.context(), identity):
                return
            self.commands.append(command.intent)
            try:
                await self.coordinator.submit(command.intent)
            except DefinitiveOrderRejection:
                pass
            if not await self.handler.submission_result(self.context(), identity):
                return

    async def until(self, *statuses, ticks=60):
        for _ in range(ticks):
            await self.dispatch(await self.plan())
            if self.state["status"] in statuses:
                return self.state["status"]
        return self.state["status"]
